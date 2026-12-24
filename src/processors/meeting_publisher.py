"""Backend-agnostic meeting gathering, shared by every publishing backend.

``WikiUpdater`` (MediaWiki) and ``StaticSiteUpdater`` (Zensical/Markdown) differ
only in *where* a meeting's rendered page goes; they gather the exact same data
from Redis and disk and build the exact same backend-neutral
:class:`~src.processors.rendering.page_model.MeetingContent`. That gathering used
to live inside ``WikiUpdater``; it is lifted here so a second backend reuses it
without inheriting any MediaWiki/pywikibot concern (TRA-161 M1 Slice 2).

Each concrete publisher adds only its output side: ``WikiUpdater`` emits wikitext
into year pages via pywikibot; ``StaticSiteUpdater`` emits Markdown files into a
docs tree. The roadmap retires the MediaWiki backend at cutover (M5), at which
point this base plus the static updater remain.
"""

import json
import os
from collections import Counter
from datetime import datetime
from typing import List

from celery_app import r

from src.constants import (
    DATETIME_FORMAT,
    DETAIL_KEY,
    NATURAL_DATE_FORMAT,
    NATURAL_DATETIME_FORMAT,
    NO_ASSETS_KEY,
    NO_AUDIO_KEY,
)
from src.processors.process import Processor
from src.processors.rag_index import SECTIONS_SUFFIX
from src.processors.rendering.page_model import (
    MeetingContent,
    aggregate_keywords,
    TransparencyContent,
    build_asset_links,
)
from src.scrapers.models import PipelineClass
from src.settings import SUMMARIES_DIR, TRANSCRIBED_DIR
from src.storage_layout import resolve_existing_file
from src.types import SourceType, WikiMeeting, MEETING_TYPE_BY_SOURCE
from src.util import (
    get_date_or_datetime_string_from_string,
    get_date_string_from_string,
    get_year_string_from_string,
)


def _decode(member: bytes | str) -> str:
    return member.decode("utf-8") if isinstance(member, bytes) else member


class MeetingPublisher(Processor):
    """A publishing stage that renders meetings to some backend.

    Holds all the per-meeting data gathering (video backups, durable document
    links, transcript link, no-audio status, docs-only detection, the on-disk
    summary) and assembles the neutral :class:`MeetingContent`. Subclasses provide
    the backend-specific output (``process_for_date``) and whatever
    ``get_most_recent_missing_dates`` means for their destination.
    """

    def __init__(self, source_type: SourceType) -> None:
        super().__init__(source_type)
        self.video_backup_links: dict[str, str] = {}
        self.transcript_links: dict[str, str] = {}
        self.input_keys: list[str] = []
        self.output_keys: list[str] = []
        self._no_audio_cache: set[str] | None = None

    # --- Redis / disk gathering ---------------------------------------------

    def retrieve_video_backup_links(self) -> dict[str, str]:
        if self.video_backup_links:
            return self.video_backup_links

        b_keys = sorted(
            list(r.scan_iter(match=f"video_link.{self.meeting_type.key}.*"))
        )
        b_values = r.mget(b_keys)
        for b_redis_key, b_value in zip(b_keys, b_values):
            if not b_value:
                self.logger.error(f"Could not find video link for {b_redis_key!r}")
                continue
            redis_key = b_redis_key.decode("utf-8")
            date = redis_key.split(".")[2]

            part_num = int(redis_key.split(".")[3])
            if part_num > 1:
                date += f" part {part_num}"

            self.video_backup_links[date] = b_value.decode("utf-8")
        return self.video_backup_links

    def get_video_backup_links_for_key(self, meeting_key: str) -> list[str]:
        if not self.video_backup_links:
            self.retrieve_video_backup_links()

        matches = []
        for meeting, link in self.video_backup_links.items():
            if meeting_key == get_date_or_datetime_string_from_string(meeting):
                matches.append(link)

        return matches

    def get_doc_links_for_key(self, meeting_key: str) -> dict[str, str]:
        """Durable archived document links ({label: Drive link}) for a meeting."""
        raw = r.hgetall(
            self.meeting_type.doc_link_key_template.format(meeting_key=meeting_key)
        )
        return {
            (k.decode("utf-8") if isinstance(k, bytes) else k): (
                v.decode("utf-8") if isinstance(v, bytes) else v
            )
            for k, v in (raw or {}).items()
        }

    def get_transcript_link(self, date: str) -> str | None:
        link = self.transcript_links.get(date)
        if link:
            return link

        res = list(r.scan_iter(match=f"transcript_link.{self.meeting_type.key}.*"))
        for b_redis_key in res:
            redis_key = b_redis_key.decode("utf-8")
            redis_date = redis_key.split(".")[2]
            if redis_date == date:
                b_link = r.get(redis_key)
                return b_link.decode("utf-8") if b_link else ""

        return None

    def gather_meeting_details(self, date: str) -> WikiMeeting:
        details_str: bytes | None = r.hget(
            self.meeting_type.redis_key(DETAIL_KEY), date
        )
        if not details_str:
            raise Exception(
                f"Could not find meeting details for {self.source_type}-- {date}"
            )
        details = json.loads(details_str.decode("utf-8"))

        details["video_backup_links"] = self.get_video_backup_links_for_key(date)
        details["transcript_link"] = self.get_transcript_link(date)
        wiki_meeting: WikiMeeting = details
        return wiki_meeting

    def derive_correct_date_header(self, key: str) -> str:
        dt = datetime.strptime(key, DATETIME_FORMAT)
        input_dates_counter = Counter(
            [get_date_string_from_string(k) for k in self.input_keys]
        )
        if input_dates_counter.get(key, 1) > 1:
            return dt.strftime(NATURAL_DATETIME_FORMAT)
        return dt.strftime(NATURAL_DATE_FORMAT)

    def gather_input_dates(self) -> List:
        """Meetings eligible for a year-page entry: video meetings (via their
        transcript files) plus docs-only meetings (from detail), so a docs-only
        meeting gets an entry even though it has no transcript. No-spoken-audio
        video meetings are included too, listed video-only (no transcript).
        """
        transcribed = self.gather_dates(TRANSCRIBED_DIR)
        return sorted(
            set(transcribed)
            | set(self._gather_docs_only_keys())
            | set(self._gather_no_audio_keys())
        )

    def _gather_no_audio_keys(self) -> list[str]:
        """Meeting keys recorded as having no usable audio (a video that yielded
        no transcript). They still have a video, so they get a video-only
        year-page entry (with a note) rather than being dropped."""
        return [
            _decode(m)
            for m in (r.smembers(self.meeting_type.redis_key(NO_AUDIO_KEY)) or set())
        ]

    def _no_audio_key_set(self) -> set[str]:
        """Memoized set of this type's no-usable-audio meeting keys."""
        if self._no_audio_cache is None:
            self._no_audio_cache = set(self._gather_no_audio_keys())
        return self._no_audio_cache

    def _gather_docs_only_keys(self) -> list[str]:
        keys: list[str] = []
        for _field, raw in (
            r.hgetall(self.meeting_type.redis_key(DETAIL_KEY)) or {}
        ).items():
            try:
                detail = json.loads(raw.decode("utf-8"))
            except (ValueError, AttributeError):
                continue
            if detail.get(
                "pipeline_class"
            ) == PipelineClass.DOCS_ONLY.value and detail.get("key"):
                keys.append(detail["key"])
        return keys

    # --- neutral content assembly -------------------------------------------

    def _build_meeting_content(self, meeting_details: WikiMeeting) -> MeetingContent:
        """Assemble the neutral :class:`MeetingContent` from this meeting's gathered
        data (durable doc links, video backups, no-audio status, on-disk summary).

        Mirrors the original control flow: a cancelled meeting short-circuits before
        any video-backup / no-audio / summary lookup (there were no proceedings), so
        those are only read for a real meeting.
        """
        key = meeting_details.get("key")
        if not key:
            raise Exception(
                f"key missing from meeting_details object {meeting_details}"
            )
        name = meeting_details.get("name") or ""
        show_name = bool(self.meeting_type.list_meeting_name and name)
        display_header = self.derive_correct_date_header(key)
        doc_links = self.get_doc_links_for_key(key)

        if meeting_details.get("cancelled"):
            return MeetingContent(
                key=key,
                display_header=display_header,
                meeting_name=name,
                show_name=show_name,
                cancelled=True,
                assets=build_asset_links(meeting_details, [], doc_links),
            )

        assets = build_asset_links(
            meeting_details, self.get_video_backup_links_for_key(key), doc_links
        )
        transcript_link = meeting_details.get("transcript_link")
        summary_text: str | None = None
        summary_is_markdown = False
        if transcript_link:
            summary = self._summary_source(key)
            if summary is not None:
                summary_text, summary_is_markdown = summary
        return MeetingContent(
            key=key,
            display_header=display_header,
            meeting_name=name,
            show_name=show_name,
            no_audio=key in self._no_audio_key_set(),
            assets=assets,
            summary_text=summary_text,
            summary_is_markdown=summary_is_markdown,
            transcript_link=transcript_link,
            keywords=self._keywords_for_key(key) if transcript_link else [],
        )

    def _keywords_for_key(self, key: str) -> List[str]:
        """Keyword tags from the meeting's ``.sections.json`` sidecar (written next
        to its summary ``.md`` by the section engine). Missing or unreadable data
        yields ``[]``; never raises."""
        try:
            md_name = self.meeting_type.file_template.format(key, ".md")
            path = resolve_existing_file(
                SUMMARIES_DIR,
                self.meeting_type.disk_bucket,
                md_name[: -len(".md")] + SECTIONS_SUFFIX,
            )
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
            return aggregate_keywords(payload.get("sections"))
        except Exception:
            return []

    def _summary_source(self, key: str) -> tuple[str, bool] | None:
        """The meeting's on-disk summary as ``(raw_text, is_markdown)`` — a new ``.md``
        from the section engine or a legacy ``.txt``, whichever is present (new
        preferred). Returns the *raw* text: the wikitext emitter converts Markdown to
        MediaWiki markup (a ``.txt`` passes through), and the Markdown emitter uses it
        as-is. Returns None so the caller falls back to ``TBD``."""
        bucket = self.meeting_type.disk_bucket
        for ext in (".md", ".txt"):
            name = self.meeting_type.file_template.format(key, ext)
            path = resolve_existing_file(SUMMARIES_DIR, bucket, name)
            if os.path.exists(path):
                with open(path, encoding="utf-8") as handle:
                    text = handle.read().strip()
                if text:
                    return text, ext == ".md"
        return None

    def gather_transparency_content(self) -> TransparencyContent:
        """The combined transparency data across *every* configured meeting type:
        meetings the city posted with no materials, and meetings with video but no
        usable audio. Backend-neutral, so each publisher renders it its own way.
        """
        entries: list[tuple[str, str]] = []
        no_audio_entries: list[tuple[str, str]] = []
        for meeting_type in MEETING_TYPE_BY_SOURCE.values():
            for member in r.smembers(meeting_type.redis_key(NO_ASSETS_KEY)) or set():
                entries.append((meeting_type.display_name, _decode(member)))
            for member in r.smembers(meeting_type.redis_key(NO_AUDIO_KEY)) or set():
                no_audio_entries.append((meeting_type.display_name, _decode(member)))
        return TransparencyContent(entries=entries, no_audio_entries=no_audio_entries)

    def _year_of(self, key: str) -> str:
        return get_year_string_from_string(key)
