"""Enrich stage: turn a generated summary into the wiki's publishable artifact.

Purpose
-------
Sits between SUMMARIZE (which writes the canonical ``sections.json`` + base
``Summaries/*.md``) and UPDATE_WIKI. It augments each section of the ``.md`` the
wiki renders with deep links and owns the wiki-refresh trigger the summary stage
used to set directly — decoupling "generate the summary" from "publish it" (the
summary stage no longer touches the wiki).

Key features
------------
* **Video deep links** — a "▶ Watch from here" link into the backup video at each
  section's timestamp. Single-part recordings only; multi-part per-part offset
  mapping is a later increment inside :meth:`process_for_date`.
* **Transcript deep links** — a "📄 Read transcript" link into the meeting's
  transcript Google Doc at that agenda item. The Doc starts flat (raw turns), so
  the first enrichment rewrites it into one ``HEADING_2`` per agenda item and
  records each heading's anchor id in the Redis hash
  ``transcript_anchor.<type>.<key>`` (field = item index). Structuring happens
  exactly once — gated on stored anchors — so a heading's id, and any published
  link, stays stable.
* **Best-effort & idempotent** — rebuilt from ``sections.json`` each run (not a
  cumulative edit). A legacy summary (no ``sections.json``) or one with nothing to
  link is a clean pass-through: the base ``.md`` publishes and only the wiki
  trigger is set. Video-link and transcript-link failures are independent, and
  neither withholds the summary. Idempotency is the ENRICHED_KEY ledger; the
  summary stage invalidates a date here when it regenerates that summary.

Usage
-----
Diagnose "transcript links didn't appear" — check, in order:
  1. Docs scope consented? The shared Drive token needs the Google ``documents``
     scope — run ``scripts/reauth_drive_docs.py``. Without it ``_docs_service()``
     returns None and structuring is skipped (the video-only summary still
     publishes).
  2. Meeting has a transcript Doc + raw ``.txt``? No ``transcript_link.<type>.<key>``
     or a missing transcript file yields ``{}`` — nothing to anchor.
  3. Already structured? If ``transcript_anchor.<type>.<key>`` exists the Doc is
     NOT re-structured; links are rebuilt from the stored anchors.

Backfill an old meeting's deep links (keep its summary, just re-enrich)::

    redis-cli HDEL enriched.cc_mtg "2026-10-06 07_00 PM"

Clears only that enriched-ledger field; the next enrich pass re-links the meeting
(and, with no stored anchors, structures its transcript Doc once) and re-renders
the wiki. Do NOT clear the whole ``enriched.<type>`` hash — that re-enriches and
re-renders every meeting at once. To force fresh heading ids, also delete
``transcript_anchor.<type>.<key>`` before re-enriching.
"""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List

from celery_app import r
from src.constants import ENRICHED_KEY, WIKI_REFRESH_KEY
from src.processors.helpers.enrich_links import (
    assemble_enriched_markdown,
    video_deep_link,
)
from src.processors.helpers.section_summary import NOT_TAKEN_UP
from src.processors.helpers.video_links import resolve_video_parts
from src.processors.process import Processor
from src.processors.rag_index import SECTIONS_SUFFIX, scan_summaries
from src.settings import SUMMARIES_DIR, TRANSCRIBED_DIR
from src.storage_layout import resolve_existing_file
from src.types import MEETING_TYPE_BY_SOURCE, JobType, SourceType

# Pull the Google Doc id out of a transcript webViewLink.
_DOC_ID_RE = re.compile(r"/document/d/([^/]+)")


class Enricher(Processor):
    def __init__(
        self, source_type: SourceType = SourceType.CITY_COUNCIL_MEETING
    ) -> None:
        self.job_type = JobType.ENRICH
        self.source_type = source_type
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.redis_key = self.meeting_type.redis_key(ENRICHED_KEY)
        # Lazily built Docs API client, cached for the run (None if the documents
        # scope hasn't been consented yet); ``_docs_tried`` makes auth at most one
        # attempt per run so a missing scope doesn't re-hammer the flow per meeting.
        self._docs: Any = None
        self._docs_tried = False
        super().__init__()

    def gather_input_dates(self) -> List:
        """Meetings with a publishable summary on disk — section-engine
        (``sections.json``) or legacy (``.md``) alike; both give the wiki a ``.md``
        to render, and a legacy summary still wants its wiki trigger owned here."""
        indexed, legacy = scan_summaries(self.meeting_type)
        return sorted(indexed | legacy)

    def gather_output_dates(self) -> List:
        """Dates already enriched (the ledger the base ``process`` marks on success)."""
        return [
            k.decode("utf-8") if isinstance(k, bytes) else k
            for k in (r.hkeys(self.redis_key) or [])
        ]

    # --- paths (ENRICH has no job_paths entry; resolve the summary files the way
    #     the wiki does, via file_template under SUMMARIES_DIR) --------------------
    def _summary_path(self, date: str, ext: str) -> str:
        name = self.meeting_type.file_template.format(date, ext)
        return resolve_existing_file(SUMMARIES_DIR, self.meeting_type.disk_bucket, name)

    def _video_links(self, date: str, sections: List) -> Dict[int, str]:
        """``{item_index: video deep link}`` for this meeting's sections — a
        ``youtube_at`` link at each agenda item's timestamp. Works for a multi-part
        recording too: ``video_deep_link`` maps the meeting-global ``t_start`` to the
        right part + offset using the captured per-part durations (TRA-201). Returns
        ``{}`` for a meeting with no video, and omits any item it can't place (e.g. a
        multi-part meeting whose durations aren't captured yet) — additive, like the
        transcript links; an item that was never taken up gets no link."""
        parts = resolve_video_parts(self.meeting_type, date)
        if not parts:
            return {}
        links: Dict[int, str] = {}
        for section in sections:
            item = section.get("item_index")
            t_start = section.get("t_start")
            if item is None or t_start is None:
                continue
            if section.get("summary") == NOT_TAKEN_UP:
                continue
            link = video_deep_link(parts, int(t_start))
            if link:
                links[int(item)] = link
        return links

    def process_for_date(self, date: str) -> None:
        # Rebuild the enriched .md from the canonical sections.json whenever a
        # sidecar exists and there is something to add — a single-part video (watch
        # deep links) and/or transcript heading anchors (read-transcript deep
        # links). Otherwise (legacy summary, or nothing to link) leave the base .md
        # untouched — a clean pass-through. Enrichment is best-effort: if it fails
        # (e.g. a corrupt sections.json, or Google/Docs is unreachable), log and
        # still flag the wiki so the perfectly good base .md is published — the
        # summary is never withheld for want of links.
        try:
            sections_path = self._summary_path(date, SECTIONS_SUFFIX)
            if os.path.exists(sections_path):
                with open(sections_path, encoding="utf-8") as fh:
                    sections = json.load(fh).get("sections", [])
                video_links = self._video_links(date, sections) if sections else {}
                transcript_links = (
                    self._transcript_links(date, sections) if sections else {}
                )
                if sections and (video_links or transcript_links):
                    self._atomic_write(
                        self._summary_path(date, ".md"),
                        assemble_enriched_markdown(
                            sections,
                            transcript_links=transcript_links,
                            video_links=video_links,
                        ),
                    )
        except Exception:
            self.logger.exception(
                "Enrichment failed for %s; publishing the base summary", date
            )
        # Always flag the wiki to (re-)render this meeting from the .md on disk.
        r.sadd(self.meeting_type.redis_key(WIKI_REFRESH_KEY), date)

    # --- transcript deep links --------------------------------------------------
    def _transcript_links(self, date: str, sections: List) -> Dict[int, str]:
        """``{item_index: transcript-Doc deep link}`` for this meeting's sections.

        The transcript Doc is structured (one heading per agenda item) exactly once
        — gated on stored anchors — so a heading's id, and any already-published
        link, stays stable. Returns ``{}`` for a meeting with no transcript Doc, and
        on any Google/Docs failure (best-effort, and independently guarded so a
        transcript problem never drops the video deep links or withholds the
        summary)."""
        try:
            doc_url = self._transcript_doc_url(date)
            if not doc_url:
                return {}
            anchors = self._stored_transcript_anchors(date)
            if not anchors:
                anchors = self._structure_transcript_doc(date, sections, doc_url)
            return {
                item: f"{doc_url}#heading={heading_id}"
                for item, heading_id in anchors.items()
            }
        except Exception:
            self.logger.warning(
                "Transcript deep links skipped for %s", date, exc_info=True
            )
            return {}

    def _transcript_doc_url(self, date: str) -> str | None:
        raw = r.get(
            self.meeting_type.transcript_link_key_template.format(meeting_key=date)
        )
        if not raw:
            return None
        return raw.decode("utf-8") if isinstance(raw, bytes) else raw

    def _stored_transcript_anchors(self, date: str) -> Dict[int, str]:
        """Previously captured ``{item_index: heading_id}`` from the per-meeting
        anchor hash, if any."""
        raw = r.hgetall(
            self.meeting_type.transcript_anchor_key_template.format(meeting_key=date)
        )
        anchors: Dict[int, str] = {}
        for field, value in (raw or {}).items():
            item = field.decode("utf-8") if isinstance(field, bytes) else field
            heading_id = value.decode("utf-8") if isinstance(value, bytes) else value
            anchors[int(item)] = heading_id
        return anchors

    def _structure_transcript_doc(
        self, date: str, sections: List, doc_url: str
    ) -> Dict[int, str]:
        """Rewrite the transcript Doc into anchorable headings and persist the
        resulting ``{item_index: heading_id}``. Needs the raw transcript on disk and
        a Docs service; returns ``{}`` (storing nothing) if either is unavailable —
        the meeting still publishes with whatever links it has. Like the video
        links, transcript anchoring is retried only when the meeting is next
        (re)enriched: a meeting enriched before the documents scope was consented
        keeps its video-only summary until its ``enriched.<type>`` entry is cleared
        (reset_summary / re-summarize), the same backfill step existing meetings
        need."""
        from src.processors.helpers.transcript_doc import structure_transcript_doc

        match = _DOC_ID_RE.search(doc_url)
        if not match:
            return {}
        transcript_text = self._transcript_text(date)
        docs = self._docs_service()
        if transcript_text is None or docs is None:
            return {}
        anchors = structure_transcript_doc(
            docs, match.group(1), sections, transcript_text
        )
        if anchors:
            # One atomic write: a partial store would leave some items anchored
            # and gate out a re-structure, stranding the rest without links.
            r.hset(
                self.meeting_type.transcript_anchor_key_template.format(
                    meeting_key=date
                ),
                mapping={str(item): heading_id for item, heading_id in anchors.items()},
            )
        return anchors

    def _transcript_text(self, date: str) -> str | None:
        name = self.meeting_type.file_template.format(date, ".txt")
        try:
            path = resolve_existing_file(
                TRANSCRIBED_DIR, self.meeting_type.disk_bucket, name
            )
        except Exception:
            return None
        if not path or not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def _docs_service(self) -> Any:
        """A Google Docs API client, or ``None`` if auth/libs are unavailable (the
        documents scope needs a one-time re-consent of the shared Drive token — see
        ``scripts/reauth_drive_docs.py``)."""
        if self._docs_tried:
            return self._docs
        self._docs_tried = True
        try:
            import googleapiclient.discovery

            from src.processors.helpers.google_auth import load_credentials
            from src.processors.upload_transcript import (
                DESKTOP_APP_CLIENT_SECRET,
                DRIVE_TOKEN_FILE,
            )

            # interactive=False: on a headless worker the browser consent fallback
            # would block forever, so a missing/unscoped token must raise (caught
            # below) rather than hang. The documents scope is consented out-of-band
            # by scripts/reauth_drive_docs.py.
            # Request the full consented superset (matches reauth_drive_docs.py and
            # upload_transcript), not just what enrich needs: this token is shared
            # with the transcript uploader, and _persist rewrites its stored scopes
            # on refresh — a narrower set here would drop drive.file from the file.
            creds = load_credentials(
                scopes=[
                    "https://www.googleapis.com/auth/drive",
                    "https://www.googleapis.com/auth/drive.file",
                    "https://www.googleapis.com/auth/documents",
                ],
                client_secret_path=DESKTOP_APP_CLIENT_SECRET,
                token_path=DRIVE_TOKEN_FILE,
                interactive=False,
            )
            self._docs = googleapiclient.discovery.build(
                "docs", "v1", credentials=creds
            )
        except Exception:
            self.logger.warning(
                "Docs service unavailable; transcript deep links skipped", exc_info=True
            )
            self._docs = None
        return self._docs

    @staticmethod
    def _atomic_write(path: str, text: str) -> None:
        tmp = f"{path}.part"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
