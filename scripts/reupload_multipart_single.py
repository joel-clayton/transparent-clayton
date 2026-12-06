"""One-time migration (TRA-203 Part B): re-upload a multi-part meeting as ONE video.

Part A made new meetings single-part; this repoints the existing multi-part backlog to
single videos and regenerates our own links. Per meeting it:

1. Re-compresses the on-disk download to a single file (Part A's compressor now emits one
   ``… - 000`` part). Done first, so a compress/size failure aborts with the old videos
   still live rather than stranding the meeting with nothing visible.
2. Retires the old part videos *reversibly*: backs up each one's title to
   ``reupload_old_title.<type>.<key>.<part>``, then renames it out of the link sync's
   title match (so the hourly sync stops re-deriving part links from it), **unlists** it,
   and removes it from the year playlist. Undo = relist + restore the backed-up title.
3. Uploads that single file and repoints ``video_link.<type>.<key>.1`` to it.
4. Deletes the now-stale ``video_link.<key>.2..N`` and ``video_duration.<key>.*`` keys.
5. Clears the enrich + summary-PDF ledgers for the meeting and flags the wiki, so the
   published summary/PDF links regenerate against the single video.

Canary-first: target ONE meeting with ``--key`` before doing the rest. Audit (read-only,
no YouTube/ffmpeg/Redis writes) by default; ``--execute`` applies. A meeting whose raw
download is missing is reported and skipped (nothing to re-compress).

    python scripts/reupload_multipart_single.py                      # audit all multi-part
    python scripts/reupload_multipart_single.py --key "2026-11-17 06_30 PM"
    python scripts/reupload_multipart_single.py --key "2026-11-17 06_30 PM" --execute
"""

from __future__ import annotations

import argparse
import os
import re
from collections import defaultdict
from typing import Any, Dict, List


def _video_id(url: str) -> str:
    m = re.search(r"[?&]v=([^&]+)", url or "")
    return m.group(1) if m else ""


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--type", dest="type_key", default="cc_mtg", help="e.g. cc_mtg")
    parser.add_argument("--key", dest="meeting_key", help="one meeting; default: all")
    parser.add_argument(
        "--execute", action="store_true", help="apply (default: read-only audit)"
    )
    args = parser.parse_args()

    # Imported here so --help works without Redis/ffmpeg/Google available.
    from celery_app import r
    from src.constants import (
        ENRICHED_KEY,
        SUMMARY_PDF_SHARED_KEY,
        VIDEO_LINK_TEMPLATE,
        WIKI_REFRESH_KEY,
    )
    from src.processors.compress import Compressor
    from src.processors.constants import MIN_COMPRESSED_VIDEO_MB
    from src.processors.upload_video import VideoUploader
    from src.settings import COMPRESSED_DIR
    from src.storage_layout import iter_stage_files
    from src.types import JobType, MEETING_TYPE_BY_SOURCE
    from src.util import get_file_size_in_mb

    source_type = next(
        (s for s, mt in MEETING_TYPE_BY_SOURCE.items() if mt.key == args.type_key),
        None,
    )
    if source_type is None:
        valid = ", ".join(mt.key for mt in MEETING_TYPE_BY_SOURCE.values())
        raise SystemExit(f"Unknown --type {args.type_key!r}; choose one of: {valid}")
    mt = MEETING_TYPE_BY_SOURCE[source_type]

    # Current multi-part meetings, from the authoritative video_link keys.
    prefix = f"video_link.{mt.key}."
    parts_by_key: Dict[str, Dict[int, str]] = defaultdict(dict)
    for link_key in r.scan_iter(match=prefix + "*"):
        link_s = link_key.decode("utf-8") if isinstance(link_key, bytes) else link_key
        meeting_key, _, part_text = link_s[len(prefix) :].rpartition(".")
        try:
            part = int(part_text)
        except ValueError:
            continue
        value = r.get(link_key)
        if value:
            parts_by_key[meeting_key][part] = (
                value.decode("utf-8") if isinstance(value, bytes) else value
            )
    multi = {k: v for k, v in parts_by_key.items() if len(v) > 1}
    if args.meeting_key:
        multi = {k: v for k, v in multi.items() if k == args.meeting_key}
        if not multi:
            raise SystemExit(
                f"{args.meeting_key!r} is not a current multi-part meeting"
            )

    mode = "EXECUTE (writes)" if args.execute else "AUDIT (read-only)"
    print(f"Re-upload multi-part → single — type: {mt.display_name}  mode: {mode}")

    compressor = Compressor(source_type)
    uploader: VideoUploader | None = None  # created lazily, only when executing

    def _download_path(key: str) -> str:
        return compressor.construct_filepath_for_date(key, job_type=JobType.DOWNLOAD)

    def _single_compressed_path(key: str) -> str:
        # COMPRESS template carries a literal %03d; the single segment is "… - 000".
        return compressor.construct_filepath_for_date(key).replace("%03d", "000")

    def _old_compressed_files(key: str) -> List[str]:
        out = []
        for full in iter_stage_files(COMPRESSED_DIR, mt.disk_bucket):
            name = os.path.basename(full)
            if key in name and re.search(mt.compressed_title_prefix, name):
                out.append(full)
        return out

    for meeting_key, parts in sorted(multi.items()):
        download = _download_path(meeting_key)
        have_download = os.path.exists(download)
        part_nums = sorted(parts)
        print(
            f"\n{meeting_key}: parts {part_nums}  download={'yes' if have_download else 'MISSING'}"
        )
        if not have_download:
            print("  skipped — no raw download on disk to re-compress")
            continue
        for p in part_nums:
            print(f"    part {p} -> unlist + rename + drop from playlist: {parts[p]}")
        print(
            "    then: upload single video, repoint video_link.…1, delete …2+ and "
            "video_duration.*, clear enrich/PDF ledgers + flag wiki"
        )
        if not args.execute:
            continue

        # --- execute ---------------------------------------------------------------
        if uploader is None:
            uploader = VideoUploader(source_type)
            uploader.service = uploader.authenticate()
            uploader.get_playlists()
        svc = uploader.service

        # 1. Re-compress to a single file FIRST — no YouTube changes yet. Doing this
        #    before retiring the old parts means a compress/size failure aborts the
        #    meeting with its old videos still live, instead of stranding it with
        #    nothing visible after an irreversible-until-manual retire.
        for old in _old_compressed_files(meeting_key):
            os.remove(old)
        compressor.process_for_date(meeting_key)
        single = _single_compressed_path(meeting_key)
        if not os.path.exists(single):
            print(
                f"    ! single compressed file not found at {single} — "
                "aborting (old parts untouched)"
            )
            continue
        if get_file_size_in_mb(single) < MIN_COMPRESSED_VIDEO_MB:
            print(
                "    ! single compressed file below min upload size — "
                "aborting (old parts untouched)"
            )
            continue

        # The pipeline only ever adds a video to its year playlist; resolve that one
        # (without creating it) so retired parts can be dropped from it.
        year_playlist_id = uploader.playlists_by_year.get(meeting_key[:4])

        # 2. Retire the old parts (reversibly) now that the single file is ready to
        #    upload, so the title sync and the channel no longer surface them. Any
        #    failure here `break`s (not `continue`): continuing would let the for/else
        #    delete this part's video_link key while the video stays live + title-
        #    matching, and the next title sync would resurrect a stale multi-part link.
        for p in part_nums:
            vid = _video_id(parts[p])
            if not vid:
                print(
                    f"    ! part {p}: could not parse video id from {parts[p]} "
                    "— aborting this meeting"
                )
                break
            try:
                meta = svc.videos().list(part="snippet,status", id=vid).execute()
                items = meta.get("items", [])
                if not items:
                    print(
                        f"    ! part {p}: video {vid} not found on channel "
                        "— aborting this meeting"
                    )
                    break
                snippet = items[0]["snippet"]
                r.set(
                    f"reupload_old_title.{mt.key}.{meeting_key}.{p}", snippet["title"]
                )
                snippet["title"] = f"[superseded by single-video upload] {vid}"
                svc.videos().update(
                    part="snippet,status",
                    body={
                        "id": vid,
                        "snippet": snippet,
                        "status": {"privacyStatus": "unlisted"},
                    },
                ).execute()
                if year_playlist_id:
                    _remove_from_playlist(svc, year_playlist_id, vid)
                print(f"    part {p}: unlisted + renamed {vid}")
            except Exception as exc:  # noqa: BLE001
                print(f"    ! part {p}: retire failed ({exc}) — aborting this meeting")
                break
        else:
            # 3. Upload the single file; repoint the link to it. process_for_date
            #    RAISES on failure (HttpError, or "No Video ID returned") — catch it so
            #    an upload that fails after the old parts are already retired prints the
            #    restore guidance instead of crashing the whole run with a traceback.
            try:
                uploader.process_for_date(single)
            except Exception as exc:  # noqa: BLE001
                print(f"    ! upload raised after retiring old parts ({exc})")
                uploader.last_uploaded_video_id = None
            new_id = uploader.last_uploaded_video_id
            if not new_id:
                print(
                    "    ! no live video for this meeting (upload failed AFTER retiring "
                    "old parts). Restore via reupload_old_title.* (relist each old part "
                    "+ rename it back), then re-run."
                )
                continue
            r.set(
                mt.video_link_key_template.format(meeting_key=meeting_key, part_num=1),
                VIDEO_LINK_TEMPLATE.format(new_id),
            )
            # 4. Delete the now-stale multi-part keys. Skip part 1 entirely: its
            #    video_link was just repointed to the new single, and process_for_date
            #    just wrote video_duration.<key>.1 for that single ("… - 000" -> part 1),
            #    so deleting it would clobber the fresh value.
            for p in part_nums:
                if p == 1:
                    continue
                r.delete(
                    mt.video_link_key_template.format(
                        meeting_key=meeting_key, part_num=p
                    )
                )
                r.delete(
                    mt.video_duration_key_template.format(
                        meeting_key=meeting_key, part_num=p
                    )
                )
            # 5. Regenerate our links: re-enrich (wiki) + re-render PDF, flag the wiki.
            r.hdel(mt.redis_key(ENRICHED_KEY), meeting_key)
            r.hdel(mt.redis_key(SUMMARY_PDF_SHARED_KEY), meeting_key)
            r.sadd(mt.redis_key(WIKI_REFRESH_KEY), meeting_key)
            print(f"    done — now single video {new_id}; links will regenerate")

    if not args.execute:
        print("\nAudit only — re-run with --execute (and --key for a canary) to apply.")


def _remove_from_playlist(svc: Any, playlist_id: str, video_id: str) -> None:
    """Best-effort: remove ``video_id`` from ``playlist_id`` (the year playlist the
    pipeline added it to), so the retired part stops showing there. Never raises.

    ``playlistItems.list`` requires a ``playlistId`` — the ``forVideoId`` filter is only
    valid *in conjunction with* it, so a video-only query 400s. Scope to the known year
    playlist and filter it by ``videoId``."""
    try:
        req = svc.playlistItems().list(
            part="id", playlistId=playlist_id, videoId=video_id, maxResults=50
        )
        while req is not None:
            resp = req.execute()
            for item in resp.get("items", []):
                svc.playlistItems().delete(id=item["id"]).execute()
            req = svc.playlistItems().list_next(req, resp)
    except Exception:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
