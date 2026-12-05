"""One-time backfill: capture per-part video durations for already-uploaded multi-part
meetings (TRA-201).

Going forward ``upload_video`` records each uploaded part's duration
(``video_duration.<type>.<key>.<part>``) so the enrich stage and the summary PDF can map
a meeting-global transcript timestamp to the right part + offset. Meetings uploaded
before that capture existed have no durations, so their multi-part per-item "watch from
here" links can't be placed. This script ffprobes the compressed segments still on disk
and fills the missing duration keys.

It only touches meetings recorded in **more than one part** (a single-part meeting needs
no duration — its timestamp is already the offset) and only parts that actually have a
``video_link`` (so a duration never dangles without an uploaded video). Idempotent:
a part whose duration is already stored is skipped. Durations are read locally with
ffprobe; nothing is fetched from YouTube.

Read-only audit by default; ``--execute`` applies.

    python scripts/backfill_video_durations.py                 # audit all types
    python scripts/backfill_video_durations.py --execute
    python scripts/backfill_video_durations.py --type cc_mtg --execute
"""

from __future__ import annotations

import argparse
import os
import re
from collections import defaultdict


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--type", dest="type_key", help="one type key (e.g. cc_mtg); default: all"
    )
    parser.add_argument(
        "--execute", action="store_true", help="apply (default: read-only audit)"
    )
    args = parser.parse_args()

    # Imported here so --help works without Redis/ffmpeg available.
    import ffmpeg

    from celery_app import r
    from src.settings import COMPRESSED_DIR
    from src.storage_layout import iter_stage_files
    from src.types import MEETING_TYPE_BY_SOURCE, type_stubs
    from src.util import (
        get_date_or_datetime_string_from_string,
        get_part_num_from_string,
    )

    types = [
        (source, mt)
        for source, mt in MEETING_TYPE_BY_SOURCE.items()
        if not args.type_key or mt.key == args.type_key
    ]
    if args.type_key and not types:
        valid = ", ".join(mt.key for mt in MEETING_TYPE_BY_SOURCE.values())
        raise SystemExit(f"Unknown --type {args.type_key!r}; choose one of: {valid}")

    mode = "EXECUTE (writes)" if args.execute else "AUDIT (read-only)"
    print(f"Backfill video durations — mode: {mode}")

    for source_type, meeting_type in types:
        stub = type_stubs.get(source_type, "")
        # Index the compressed segments on disk by the (meeting_key, part_num) they
        # derive to — the SAME derivation the uploader uses to key video_link — so we can
        # look up the file for a given link. A part may map to 0, 1, or (messy legacy
        # dirs) several files; we only probe when exactly one matches, never guessing.
        files_by_kp: dict[tuple[str, int], list[str]] = defaultdict(list)
        for full in iter_stage_files(COMPRESSED_DIR, meeting_type.disk_bucket):
            name = os.path.basename(full)
            if stub not in name or not re.search(
                meeting_type.compressed_title_prefix, name
            ):
                continue
            key = get_date_or_datetime_string_from_string(name)
            if key:
                files_by_kp[(key, get_part_num_from_string(name))].append(full)

        # Authoritative multi-part set: the uploaded video_link keys (not the disk).
        prefix = f"video_link.{meeting_type.key}."
        parts_by_key: dict[str, list[int]] = defaultdict(list)
        for link_key in r.scan_iter(match=prefix + "*"):
            link_s = (
                link_key.decode("utf-8") if isinstance(link_key, bytes) else link_key
            )
            meeting_key, _, part_text = link_s[len(prefix) :].rpartition(".")
            try:
                parts_by_key[meeting_key].append(int(part_text))
            except ValueError:
                continue
        multi = {k: sorted(v) for k, v in parts_by_key.items() if len(v) > 1}

        to_set = skipped_have = skipped_nofile = skipped_ambiguous = 0
        for meeting_key, parts in sorted(multi.items()):
            for part_num in parts:
                dur_key = meeting_type.video_duration_key_template.format(
                    meeting_key=meeting_key, part_num=part_num
                )
                if r.exists(dur_key):
                    skipped_have += 1
                    continue
                candidates = files_by_kp.get((meeting_key, part_num), [])
                if len(candidates) != 1:
                    label = "no compressed file" if not candidates else "ambiguous file"
                    print(f"    ? {meeting_key} part {part_num}: {label} — skipped")
                    if candidates:
                        skipped_ambiguous += 1
                    else:
                        skipped_nofile += 1
                    continue
                try:
                    duration = float(ffmpeg.probe(candidates[0])["format"]["duration"])
                except Exception as exc:  # noqa: BLE001
                    print(f"    ! {meeting_key} part {part_num}: probe failed ({exc})")
                    continue
                print(
                    f"    {meeting_key} part {part_num}: {duration:.0f}s"
                    + ("" if args.execute else "  (would set)")
                )
                if args.execute:
                    r.set(dur_key, duration)
                to_set += 1
        print(
            f"  {meeting_type.display_name}: {len(multi)} multi-part meeting(s); "
            f"{to_set} duration(s) to set, {skipped_have} already stored, "
            f"{skipped_nofile} missing a compressed file, "
            f"{skipped_ambiguous} ambiguous (multiple files)"
        )
    if not args.execute:
        print("Audit only — re-run with --execute to apply.")


if __name__ == "__main__":
    main()
