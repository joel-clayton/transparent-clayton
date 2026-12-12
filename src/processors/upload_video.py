import json
import os
import random
import re
import time
from datetime import datetime
from typing import Any, List
from urllib.request import Request

import httplib2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from src.processors.helpers.google_auth import load_credentials

from celery_app import r
from src.constants import (
    DETAIL_KEY,
    VIDEO_UPLOADED_KEY,
    DATETIME_FORMAT,
    DATE_FORMAT,
    VIDEO_LINK_TEMPLATE,
)
from src.processors.process import Processor
from src.settings import COMPRESSED_DIR, YOUTUBE_CLIENT_SECRET_FILE
from src.storage_layout import iter_stage_files
from src.types import JobType, SourceType, type_stubs, Meeting, MEETING_TYPE_BY_SOURCE
from src.processors.constants import (
    PUBLIC_VIDEO_STATUS,
    VIDEO_CATEGORY_ID,
    MIN_COMPRESSED_VIDEO_MB,
)
from src.util import (
    get_year_string_from_string,
    get_date_string_from_string,
    get_date_or_datetime_string_from_string,
    get_datetime_string_from_string,
    send_to_discord_bots,
    get_part_num_from_string,
    get_file_size_in_mb,
)

# Explicitly tell the underlying HTTP transport library not to retry, since
# we are handling retry logic ourselves.
httplib2.RETRIES = 1

# Maximum number of times to retry before giving up.
MAX_RETRIES = 10

# Resumable-upload chunk size. A finite size (vs. -1 = whole file in one request) lets
# a large single-file meeting upload chunk-by-chunk and resume from the last good chunk
# on a transient failure, instead of restarting the whole upload (TRA-203 made meetings
# one video, so uploads are bigger). Must be a multiple of 256 KB per the YouTube API;
# 100 MB = 400 * 256 KB.
UPLOAD_CHUNKSIZE = 100 * 1024 * 1024

# Always retry when these exceptions are raised.
RETRIABLE_EXCEPTIONS = (httplib2.HttpLib2Error, IOError)

# Always retry when an apiclient.errors.HttpError with one of these status
# codes is raised.
RETRIABLE_STATUS_CODES = [500, 502, 503, 504]
VALID_PRIVACY_STATUSES = ("public", "private", "unlisted")


DESCRIPTION = "Unedited video from claytonca.gov"
KEYWORDS = "news, politics"
# Per-machine OAuth client-secret path; overridable via YOUTUBE_CLIENT_SECRET_FILE
# (see src.settings). Name kept for importers (reconcile.py, tests).
CLIENT_SECRETS_FILE = YOUTUBE_CLIENT_SECRET_FILE
# Cached OAuth token so uploads run headless after a one-time consent.
YOUTUBE_TOKEN_FILE = os.environ.get("YOUTUBE_TOKEN_FILE") or os.path.join(
    os.path.dirname(CLIENT_SECRETS_FILE), "youtube_token.json"
)

# This OAuth 2.0 access scope allows an application to upload files to the
# authenticated user's YouTube channel, but doesn't allow other types of access.\
SCOPES = ["https://www.googleapis.com/auth/youtube"]
API_SERVICE_NAME = "youtube"
API_VERSION = "v3"

RESULT_COUNT = 50  # page size for the uploads list (see get_recent_video_titles)
MAX_UPLOADS_PAGES = 200  # safety cap on pagination (~10k videos at 50/page)


class VideoUploader(Processor):
    source_dir: str
    job_type: JobType
    source_type: SourceType
    redis_key: str

    def __init__(
        self, source_type: SourceType = SourceType.CITY_COUNCIL_MEETING
    ) -> None:
        self.job_type = JobType.UPLOAD_VIDEO
        self.source_type = source_type
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.redis_key = self.meeting_type.redis_key(VIDEO_UPLOADED_KEY)
        self.service = self.authenticate()
        # year -> playlist id, for this meeting type only; populated by get_playlists.
        self.playlists_by_year: dict[str, str] = {}
        # Whether get_playlists has run this instance. An empty playlists_by_year is
        # ambiguous (not-fetched vs. this type has none yet), so track fetched
        # explicitly to avoid re-listing the whole channel on every resolve.
        self._playlists_fetched = False
        # Whether the last listing hit the page cap (so a not-found year can't be
        # safely created — the real playlist may be on an unlisted page).
        self._playlists_truncated = False
        self.videos: dict = {}
        super().__init__()

    def authenticate(self):  # type: ignore
        credentials = load_credentials(
            scopes=SCOPES,
            client_secret_path=CLIENT_SECRETS_FILE,
            token_path=YOUTUBE_TOKEN_FILE,
        )
        return build(API_SERVICE_NAME, API_VERSION, credentials=credentials)

    def get_playlists(self) -> None:
        # Page through ALL playlists: with one page per the API default, once the
        # channel exceeds it this type's playlist could fall off the listing and
        # get_playlist_for_year would create a duplicate every run.
        request = self.service.playlists().list(
            mine=True, part="snippet,contentDetails", maxResults=RESULT_COUNT
        )
        pages = 0
        while request is not None and pages < MAX_UPLOADS_PAGES:
            response = request.execute()
            for item in response.get("items", []):
                title = item["snippet"]["title"]
                year_str = get_year_string_from_string(title)
                if not year_str:
                    continue
                # Only record playlists that belong to THIS meeting type.
                # Previously EVERY year-titled playlist (e.g. all the City Council
                # ones) was mapped to this type's video_playlist key, so a
                # non-City-Council upload resolved to a City Council playlist.
                # Exact title match, kept identical to scripts/repair_playlists.py
                # so the uploader and the audit/repair tool agree on ownership.
                if title != self.meeting_type.playlist_name_template.format(year_str):
                    continue
                self._cache_playlist(item["id"], year_str)
            request = self.service.playlists().list_next(request, response)
            pages += 1
        # Record truncation rather than raising here: a found playlist is still
        # usable, so only CREATING one for a not-found year is unsafe when truncated
        # (that is guarded in get_playlist_for_year) — don't abort uploads for a type
        # whose playlist was already listed.
        self._playlists_truncated = request is not None
        self._playlists_fetched = True

    def _cache_playlist(self, playlist_id: str, year_str: str) -> None:
        # Kept only in-memory for this run. get_playlists re-lists every run, so
        # the old video_playlist Redis pointer never actually saved an API call;
        # it's dropped here (nothing reads it) rather than left as dead state.
        # setdefault keeps the first playlist seen for a year if the channel somehow
        # has two with the same title (deterministic, matching the prior list order).
        self.playlists_by_year.setdefault(year_str, playlist_id)

    def create_playlist_for_year(self, year_str: str) -> str:
        request = self.service.playlists().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": self.meeting_type.playlist_name_template.format(year_str),
                },
                "status": {"privacyStatus": "public"},
            },
        )
        response = request.execute()
        playlist_id: str = response["id"]
        self._cache_playlist(playlist_id, year_str)
        return playlist_id

    def get_playlist_for_year(self, year_str: str) -> str:
        if not self._playlists_fetched:
            self.get_playlists()
        # Resolve only from playlists get_playlists confirmed belong to this type
        # this run, so a stale/mismapped video_playlist pointer (from the old
        # cross-type bug) is ignored rather than used. If none matches, create it.
        if year_str in self.playlists_by_year:
            return self.playlists_by_year[year_str]
        if self._playlists_truncated:
            # The listing was capped, so this year's playlist may already exist on an
            # unlisted page; refuse to create a possible duplicate.
            raise RuntimeError(
                f"Playlist listing hit the {MAX_UPLOADS_PAGES}-page cap, so the "
                f"{year_str} playlist can't be safely created (it may exist on an "
                "unlisted page). Raise MAX_UPLOADS_PAGES and re-run."
            )
        return self.create_playlist_for_year(year_str)

    def add_video_to_playlist(self, playlist_id: str, video_id: str) -> str:
        self.logger.info(f"playlist_id: {playlist_id}, video_id: {video_id}")
        body = {
            "snippet": {
                "playlistId": playlist_id,
                "resourceId": {
                    "kind": "youtube#video",
                    "videoId": video_id,
                },
            },
        }

        playlist_items_insert_request = self.service.playlistItems().insert(
            part="snippet", body=body
        )
        try:
            response = playlist_items_insert_request.execute()
            return response["id"]
        except Exception as e:
            self.logger.error(
                e, extra={"playlist_id": playlist_id, "video_id": video_id}
            )
        return ""

    def initialize_upload(self, options: dict[str, Any]) -> str:
        tags = None
        if options["keywords"]:
            tags = options["keywords"].split(",")

        body = dict(
            snippet=dict(
                title=options["title"],
                description=options["description"],
                tags=tags,
            ),
        )
        if options.get("recording_date"):
            body.update(
                {
                    "recordingDetails": {
                        "recordingDate": options[
                            "recording_date"
                        ],  # YYYY-MM-DDThh:mm:ss.sssZ
                    },
                }
            )

        # Call the API's videos.insert method to create and upload the video.
        insert_request = self.service.videos().insert(
            part=",".join(body.keys()),
            body=body,
            # Chunked resumable upload (UPLOAD_CHUNKSIZE per request) so a large
            # single-file meeting resumes from the last good chunk on a transient
            # failure rather than restarting. (-1 would send the whole file in one
            # request — fine when meetings were split into ~1-hour parts, risky now
            # that each meeting is one video.)
            media_body=MediaFileUpload(
                options["file"], chunksize=UPLOAD_CHUNKSIZE, resumable=True
            ),
        )

        return self.resumable_upload(insert_request)

    def resumable_upload(self, request: Request) -> str:
        response = None
        error = None
        retry = 0
        video_id = ""
        while response is None:
            # Reset per chunk: with chunked uploads this loop runs once per chunk, so a
            # transient error on one chunk must not make every later (successful) chunk
            # re-enter the retry branch and eventually exit() mid-upload.
            error = None
            try:
                self.logger.info("Uploading file...")
                status, response = request.next_chunk()  # type: ignore
                if response is not None:
                    if "id" in response:
                        video_id = response["id"]
                        self.logger.info(
                            'Video id "%s" was successfully uploaded.' % video_id
                        )
                    else:
                        # Raise (not exit()/SystemExit) so callers' `except Exception`
                        # can catch it — e.g. the migration script that must report and
                        # move on rather than die with a bare traceback.
                        raise RuntimeError(
                            "The upload failed with an unexpected response: %s"
                            % response
                        )
            except HttpError as e:
                if e.resp.status in RETRIABLE_STATUS_CODES:
                    error = "A retriable HTTP error %d occurred:\n%s" % (
                        e.resp.status,
                        e.content,
                    )
                else:
                    raise
            except RETRIABLE_EXCEPTIONS as e:
                error = "A retriable error occurred: %s" % e

            if error is not None:
                self.logger.error(error)
                retry += 1
                if retry > MAX_RETRIES:
                    # Raise (not exit()/SystemExit) so callers can catch it.
                    raise RuntimeError(
                        "No longer attempting to retry after %d retries." % retry
                    )

                max_sleep = 2**retry
                sleep_seconds = random.random() * max_sleep
                self.logger.debug(
                    "Sleeping %f seconds and then retrying..." % sleep_seconds
                )
                time.sleep(sleep_seconds)
            else:
                # A chunk succeeded: clear the consecutive-failure budget so MAX_RETRIES
                # caps a run of back-to-back failures, not total blips across a large
                # multi-chunk upload that is otherwise making steady progress.
                retry = 0
        return video_id

    def gather_dates(self, dir_path: str) -> List:
        """Absolute paths of this type's compressed files to upload. Reads the
        per-type bucket plus the legacy flat layout (transition fallback)."""
        file_name_stub = type_stubs.get(self.source_type, "")
        # Keyed by filename so a compressed file present in BOTH the per-type bucket
        # and the legacy flat dir mid-transition counts once (bucket wins — it is
        # yielded first); otherwise a duplicate would consume an upload slot.
        by_name: dict[str, str] = {}
        for full in iter_stage_files(dir_path, self.meeting_type.disk_bucket):
            name = os.path.basename(full)
            if file_name_stub not in name:
                continue
            if re.search(self.meeting_type.compressed_title_prefix, name):
                by_name.setdefault(name, full)
        return sorted(by_name.values())

    def gather_input_dates(self) -> List:
        return sorted(self.gather_dates(COMPRESSED_DIR), reverse=True)[:RESULT_COUNT]

    def get_my_uploads_list(self) -> List | None:
        # Retrieve the contentDetails part of the channel resource for the
        # authenticated user's channel.
        channels_response = (
            self.service.channels()
            .list(
                mine=True,
                part="contentDetails",
            )
            .execute()
        )

        for channel in channels_response["items"]:
            # From the API response, extract the playlist ID that identifies the list
            # of videos uploaded to the authenticated user's channel.
            return channel["contentDetails"]["relatedPlaylists"]["uploads"]

        return None

    def _record_video_duration(self, title: str, filepath: str) -> None:
        """Best-effort: probe the just-uploaded part's local playback length and store
        it next to its ``video_link`` (same meeting_key + part_num), so a multi-part
        meeting's transcript timestamps can later be mapped to the right part + offset
        (TRA-201). Keyed off ``title`` exactly as ``update_video_links_in_redis`` keys
        the link, so the two always line up. Never fails the upload."""
        try:
            import ffmpeg

            duration = float(ffmpeg.probe(filepath)["format"]["duration"])
            key = self.meeting_type.video_duration_key_template.format(
                meeting_key=get_date_or_datetime_string_from_string(title),
                part_num=get_part_num_from_string(title),
            )
            r.set(key, duration)
        except Exception:
            self.logger.warning(
                "Could not record video duration for %r", title, exc_info=True
            )

    def update_video_links_in_redis(self, video_ids: dict[str, str]) -> None:
        for title, video_id in video_ids.items():
            meeting_key = get_date_or_datetime_string_from_string(title)
            part_num = get_part_num_from_string(title)
            redis_key = self.meeting_type.video_link_key_template.format(
                meeting_key=meeting_key,
                part_num=part_num,
            )

            r.set(redis_key, VIDEO_LINK_TEMPLATE.format(video_id))

    def get_recent_video_titles(
        self, uploads_playlist_id: List, result_count: int = RESULT_COUNT
    ) -> List:
        # Page through the ENTIRE uploads list, not just the most recent page:
        # the idempotency check must see every already-uploaded video, or once
        # the channel exceeds one page the pipeline re-uploads (duplicating)
        # anything that has scrolled off. ``result_count`` is the page size.
        self.logger.debug("Videos in list %s" % uploads_playlist_id)
        video_titles = []
        video_ids = {}
        request = self.service.playlistItems().list(
            playlistId=uploads_playlist_id,
            part="snippet",
            maxResults=result_count,
        )
        pages = 0
        while request is not None and pages < MAX_UPLOADS_PAGES:
            response = request.execute()
            for playlist_item in response["items"]:
                title = playlist_item["snippet"]["title"]
                video_titles.append(title)
                video_ids[title] = playlist_item["snippet"]["resourceId"]["videoId"]
            request = self.service.playlistItems().list_next(request, response)
            pages += 1
        # Only record links for THIS type's videos; the uploads list spans every
        # type, and attributing another type's video here would misfile its link.
        typed_ids = {
            title: vid
            for title, vid in video_ids.items()
            if self.meeting_type.compressed_title_prefix in title
        }
        self.update_video_links_in_redis(typed_ids)
        return video_titles

    def get_output_title_from_input(self, filepath: str) -> str:
        absolute_path_parts = os.path.split(filepath)
        filename = absolute_path_parts[-1]
        # derive output title format from input file
        # todo handle different date formats in different time periods
        try:
            datetime_str = get_datetime_string_from_string(filename)
            dt = datetime.strptime(datetime_str, DATETIME_FORMAT)
            output_title = dt.strftime(self.meeting_type.video_title_datetime_format)
        except Exception:
            self.logger.info(f"Failed to parse date from {filepath}")
            date_str = get_date_string_from_string(filename)
            dt = datetime.strptime(date_str, DATE_FORMAT)
            output_title = dt.strftime(self.meeting_type.video_title_date_format)

        # convert part number to title part number if necessary. A single-file
        # video has no ``NNN.`` segment marker, so default to no suffix (otherwise
        # part_str is unbound and the title lookup raises for every such meeting).
        part_str = ""
        part_match = re.search(r"[0-9]{3}\.", filename)
        if part_match:
            part_num = int(part_match.group(0).replace(".", ""))
            if part_num > 0:
                part_str = f" part {part_num + 1}"
        return output_title + part_str

    def gather_output_dates(self) -> List:
        uploads_playlist_id = self.get_my_uploads_list()
        titles = []
        if uploads_playlist_id:
            uploaded_titles = self.get_recent_video_titles(uploads_playlist_id)
            for uploaded in uploaded_titles:
                title_match = re.search(
                    self.meeting_type.compressed_title_prefix, uploaded
                )
                if title_match:
                    titles.append(uploaded)
        return sorted(titles)

    def get_most_recent_missing_dates(self) -> List[str]:
        input_dates = sorted(self.gather_input_dates())
        output_dates = sorted(self.gather_output_dates())
        inputs = dict(
            [
                (
                    f"{get_date_or_datetime_string_from_string(input_date)}_{get_part_num_from_string(input_date)}",
                    input_date,
                )
                for input_date in input_dates
            ]
        )
        outputs = dict(
            [
                (
                    f"{get_date_or_datetime_string_from_string(output_date)}_{get_part_num_from_string(output_date)}",
                    output_date,
                )
                for output_date in output_dates
            ]
        )
        missing_output_dates = sorted(list(set(inputs.keys()) - set(outputs.keys())))
        return [inputs[date] for date in inputs if date in missing_output_dates]

    def get_publish_datetime(self, date: str) -> str:
        """
        Get this from the redis data for a given date
        """
        cc_meeting_detail_str = r.hget(self.meeting_type.redis_key(DETAIL_KEY), date)
        if not cc_meeting_detail_str:
            self.logger.warning(
                f"Date set for video upload is missing details in Redis -- {date}"
            )
            return ""
        cc_meeting_detail: Meeting = json.loads(cc_meeting_detail_str)
        if not cc_meeting_detail or not isinstance(cc_meeting_detail, dict):
            self.logger.warning(
                f"Malformed City Council Meeting details in Redis -- {date}"
            )
            return ""
        return cc_meeting_detail.get("key", "")

    def process_for_date(self, date: str) -> None:
        # The id of the video uploaded on the most recent call, or None if skipped.
        # The stage ignores it; the TRA-203 Part B re-upload migration reads it to
        # repoint video_link to the fresh single video.
        self.last_uploaded_video_id: str | None = None
        if not self.service:
            self.service = self.authenticate()  # reassign, not a no-op
        if not self._playlists_fetched:
            self.get_playlists()
        if get_file_size_in_mb(date) < MIN_COMPRESSED_VIDEO_MB:
            self.logger.info(f"Skipping {date}, video file size is below minimum")
            return None
        date_str = get_date_string_from_string(date)
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        options = {
            "file": date,
            "title": self.get_output_title_from_input(date),
            "description": DESCRIPTION,
            "keywords": KEYWORDS,
            "privacy_status": PUBLIC_VIDEO_STATUS,
            "category": VIDEO_CATEGORY_ID,
        }
        publish_date = self.get_publish_datetime(date)
        if publish_date:
            options.update(recording_date=publish_date)

        # Resolve (and if needed create) the year playlist BEFORE uploading, so a
        # truncated listing raises here rather than orphaning an already-uploaded
        # video (which channel-level idempotency would then skip forever).
        year_str = datetime.strftime(dt, "%Y")
        playlist_id = self.get_playlist_for_year(year_str)

        try:
            self.logger.info(f"Uploading video for {dt}")
            video_id = self.initialize_upload(options)
            if not video_id:
                raise Exception("No Video ID returned")
            # The video is live now — record it before the best-effort playlist/duration
            # steps, so a failure there doesn't make a caller (the TRA-203 migration)
            # treat an already-live upload as failed and roll the wrong things back.
            self.last_uploaded_video_id = video_id
            # Persist this video's link right now, keyed by title exactly as the
            # start-of-stage resync (get_recent_video_titles) does. That resync only
            # lists videos already on the channel when the stage *began*, so without
            # this write a just-uploaded video's link would not land until the next
            # cycle — and a meeting that finishes enrich/wiki/PDF in this same cycle
            # would publish with no video links (TRA-206). The resync still runs next
            # cycle as the self-healing reconciler for channel drift.
            self.update_video_links_in_redis({str(options["title"]): video_id})
            self.add_video_to_playlist(playlist_id, video_id)
            self._record_video_duration(str(options["title"]), date)
        except HttpError as e:
            # Do NOT report success on a failed upload (e.g. hitting YouTube's
            # daily upload limit). Previously the error was swallowed here and the
            # code fell through to "completed", so the date was marked done and
            # silently skipped. Raise instead: the stage records the failure,
            # alerts, and leaves the date unmarked so the next run retries it.
            raise Exception(
                f"YouTube upload failed for {date}: HTTP {e.resp.status} {e.content!r}"
            ) from e

        self.log_complete_for_date(date=date)
        send_to_discord_bots(f"{self.job_type.name} completed for {date}")
        return None
