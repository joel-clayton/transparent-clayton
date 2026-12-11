import json
import os
import re
import shutil
import subprocess
from typing import Any, List

import requests

from celery_app import r
from src.constants import DETAIL_KEY, SCRAPED_KEY, DOWNLOADED_KEY
from src.processors.process import Processor
from src.settings import DOWNLOADED_DIR
from src.storage_layout import write_dir_for_bucket
from src.types import JobType, SourceType, MEETING_TYPE_BY_SOURCE

PLAYER_URL = (
    "https://claytonca.granicus.com/player/clip/{clip_id}?view_id=1&redirect=true"
)
# outtmpl is set per-download from the meeting type's yt-dlp filename template.
YTDL_OPTS: dict[str, Any] = {
    "recodevideo": "mp4",
    "format": "bestvideo[ext=mp4]+bestaudio[ext=mp4]/best[ext=mp4]",
    "extractor_args": {"youtube": {"player_client": ["android", "web"]}},
}

# yt-dlp needs a JS runtime for some YouTube clients. Prefer an explicit
# DENO_PATH, else discover deno on PATH; omit the option entirely if absent so
# this runs on any host rather than a hardcoded developer path.
DENO_PATH = os.environ.get("DENO_PATH") or shutil.which("deno")
if DENO_PATH:
    YTDL_OPTS["js_runtimes"] = {"deno": {"path": DENO_PATH}}


class Downloader(Processor):
    def __init__(
        self, source_type: SourceType = SourceType.CITY_COUNCIL_MEETING
    ) -> None:
        self.job_type = JobType.DOWNLOAD
        self.source_type = source_type
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.redis_key = self.meeting_type.redis_key(DOWNLOADED_KEY)
        super().__init__()

    def gather_input_dates(self) -> List:
        dates_to_upload = r.get(self.meeting_type.redis_key(SCRAPED_KEY))
        if dates_to_upload:
            return json.loads(dates_to_upload)
        return []

    def gather_output_dates(self) -> List:
        return self.gather_dates(DOWNLOADED_DIR)

    # Downloads are gated by the scraped worklist (SCRAPED_KEY), which is already
    # bounded, so the base loop must not additionally drop dates below its floor.
    applies_floor = False

    def process_for_date(self, date: str) -> None:
        outfile = self.construct_filepath_for_date(date)
        if os.path.exists(outfile):
            # Already on disk (rare — gather_output_dates normally excludes it);
            # nothing to download, and the base loop still records it as done.
            self.logger.info("Found %s, skipping download", outfile)
            return
        # Let yt-dlp/ffmpeg/Granicus errors propagate; the base loop isolates this
        # meeting's failure, leaves it unmarked for retry, and batches the alert.
        self._download_one(date, outfile)

    def _download_one(self, date: str, outfile: str) -> None:
        details_str: bytes | None = r.hget(
            self.meeting_type.redis_key(DETAIL_KEY), date
        )
        if not details_str:
            raise Exception(f"Could not parse meeting details from Redis for {date}")
        details = json.loads(details_str.decode("utf-8"))

        # CivicClerk stores a direct media URL in `video` (progressive MP4 on
        # cpmedia.azureedge.net). Granicus stores a player-page URL there and
        # requires resolving the HLS playlist via clip_id.
        video = details.get("video") or ""
        if "youtube" in video:
            self.logger.info("Trying youtube-dl method")
            from yt_dlp import YoutubeDL

            download_dir = write_dir_for_bucket(
                DOWNLOADED_DIR, self.meeting_type.disk_bucket
            )
            # Unlike ffmpeg (which errors on a missing dir), yt-dlp creates its
            # output tree itself, so guard the unmounted-volume case explicitly —
            # otherwise the download would land on the boot disk.
            if not os.path.isdir(download_dir):
                raise RuntimeError(
                    f"Storage volume not mounted; refusing to download to {download_dir}"
                )
            opts = {
                **YTDL_OPTS,
                "outtmpl": os.path.join(
                    download_dir, self.meeting_type.file_template_yt_dlp
                ).format(date),
            }
            # Let yt-dlp errors propagate so a failed download is treated as a
            # failure (not swallowed and then marked complete).
            with YoutubeDL(opts) as ydl:
                ydl.download([video])
        elif video.endswith((".mp4", ".m3u8")):
            self.logger.debug("Trying civicclerk method")
            self.get_media_stream(video, outfile)
        else:
            self.logger.debug("Trying granicus method")
            clip_id = details.get("clip_id")
            if not clip_id:
                raise Exception("No Clip ID found in City Council Meeting details")
            media_url = self.get_m3u_url(clip_id)
            if not media_url:
                raise Exception(f"Unable to find media url for date {date}")
            self.get_media_stream(media_url, outfile)

    def get_m3u_url(self, clip_id: str) -> str:
        response = requests.get(PLAYER_URL.format(clip_id=clip_id))
        response.raise_for_status()
        pattern = r"(https://archive-stream.*?playlist\.m3u8)"
        matches = re.findall(pattern, response.text)
        if matches:
            base = os.path.dirname(matches[0])
            url = base + "/chunklist.m3u8"
            return url
        return ""

    def get_media_stream(self, stream_url: str, output_file: str) -> None:
        ffmpeg_command = [
            "ffmpeg",
            "-i",
            stream_url,
            "-codec",
            "copy",
            f"{output_file}",
        ]
        # check=True so a failed ffmpeg (network error, or a missing output dir when
        # the storage volume is unmounted) raises instead of being swallowed — the
        # caller then records it as a failure rather than marking the date complete.
        subprocess.run(ffmpeg_command, check=True)
