"""Pipeline stage: render each meeting's summary PDF, upload it to Drive, post it.

Purpose
-------
Runs after UPDATE_WIKI (so the online summary the PDF's QR points at is already
live). For each summarized meeting it renders the shareable summary PDF (see
``helpers/summary_pdf.py``), writes it under ``PDFS_DIR``, uploads it into the
meeting's existing Drive folder as a publicly-viewable file, stores the link in
Redis (``summary_pdf_link.<type>.<key>``), and posts that link to Discord.

Key features
------------
* **On-demand parity** — builds the same :class:`PdfMeeting` the CLI
  (``scripts/generate_summary_pdf.py``) does, via ``summary_pdf_resolve``, so the
  pipeline PDF and a hand-run PDF are identical.
* **Opt-in & best-effort** — an outward-facing publisher (Drive + Discord): it is
  OFF until ``SUMMARY_PDF_ENABLED`` is set and, once on, is skipped like any
  destination named in ``DISABLED_PUBLISHERS``. A legacy summary (no
  ``sections.json``) is skipped; one meeting's failure never aborts the batch
  (base :class:`Processor` collects and alerts).
* **Stable link** — the Drive file is matched by name and its content updated in
  place on a re-run, so the posted/stored URL stays stable. Idempotency is the
  SUMMARY_PDF_SHARED_KEY ledger (once per meeting).

Usage
-----
Enable in production — **first seed the ledger**, then set the env flag (and keep
``summary_pdf``/``all`` out of ``DISABLED_PUBLISHERS``). The ledger seed is required:
without it the first enabled run would render + upload + Discord-post every historical
summarized meeting at once (empty ledger = whole backlog is "unshared")::

    python scripts/seed_summary_pdf_ledger.py --execute   # worker stopped; marks the
                                                          # backlog as already shared
    SUMMARY_PDF_ENABLED=true                               # now only NEW meetings post

Backfill / re-post one meeting (regenerate the PDF and re-post the link)::

    redis-cli HDEL summary_pdf_shared.cc_mtg "2026-10-06 07_00 PM"

The next run re-renders it, updates the same Drive file in place (URL unchanged),
and posts again. Do NOT clear the whole ``summary_pdf_shared.cc_mtg`` hash unless
you intend to re-post every meeting to Discord at once.
"""

from __future__ import annotations

import json
import os
from datetime import date
from typing import Any, List

import googleapiclient.discovery
from googleapiclient.http import MediaFileUpload

from celery_app import r
from src.constants import SUMMARY_PDF_SHARED_KEY
from src.processors.helpers.drive_folders import (
    escape_drive_query_value,
    find_or_create_meeting_folder,
    find_or_create_type_folder,
    meeting_folder_name,
    summary_pdf_file_name,
)
from src.processors.helpers.google_auth import load_credentials
from src.processors.helpers.summary_pdf import render_summary_pdf
from src.processors.helpers.summary_pdf_resolve import build_pdf_meeting
from src.processors.process import Processor
from src.processors.rag_index import SECTIONS_SUFFIX, scan_summaries
from src.processors.upload_transcript import (
    DESKTOP_APP_CLIENT_SECRET,
    DRIVE_TOKEN_FILE,
    SCOPES,
)
from src.settings import PDFS_DIR, SUMMARIES_DIR
from src.storage_layout import resolve_existing_file, write_dir_for_bucket
from src.types import MEETING_TYPE_BY_SOURCE, JobType, SourceType
from src.util import send_to_discord_bots


class SummaryPdfSharer(Processor):
    def __init__(
        self, source_type: SourceType = SourceType.CITY_COUNCIL_MEETING
    ) -> None:
        self.job_type = JobType.PUBLISH_SUMMARY_PDF
        self.source_type = source_type
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.redis_key = self.meeting_type.redis_key(SUMMARY_PDF_SHARED_KEY)
        self.service = self._authenticate()
        self.type_parent_id = find_or_create_type_folder(
            self.service, self.meeting_type
        )
        super().__init__()

    # --- worklist ---------------------------------------------------------------
    def gather_input_dates(self) -> List:
        """Meetings with a section-engine summary (``sections.json``) on disk — the
        PDF is built from the section data, so a legacy ``.md``-only summary has
        nothing to render and is excluded."""
        indexed, _legacy = scan_summaries(self.meeting_type)
        return sorted(indexed)

    def gather_output_dates(self) -> List:
        """Dates already shared (the ledger the base ``process`` marks on success)."""
        return [
            k.decode("utf-8") if isinstance(k, bytes) else k
            for k in (r.hkeys(self.redis_key) or [])
        ]

    # --- paths (no job_paths entry; resolve like the wiki/enrich stages do) ------
    def _summary_path(self, date: str, ext: str) -> str:
        name = self.meeting_type.file_template.format(date, ext)
        return resolve_existing_file(SUMMARIES_DIR, self.meeting_type.disk_bucket, name)

    def _single_part_video_url(self, date: str) -> str | None:
        """The backup video link for a single-part meeting, else ``None`` (mirrors
        ``Enricher._single_part_video_url``: zero keys = no video, >1 = multi-part,
        whose per-part offsets are a later increment)."""
        keys = sorted(r.scan_iter(match=f"video_link.{self.meeting_type.key}.{date}.*"))
        if len(keys) != 1:
            return None
        value = r.get(keys[0])
        return value.decode("utf-8") if isinstance(value, bytes) else value

    # --- the stage ---------------------------------------------------------------
    def process_for_date(self, date: str) -> None:
        sections_path = self._summary_path(date, SECTIONS_SUFFIX)
        if not os.path.exists(sections_path):
            self.logger.info("No sections.json for %s (legacy) — skipping PDF", date)
            return
        with open(sections_path, encoding="utf-8") as fh:
            sections = json.load(fh).get("sections", [])
        if not sections:
            self.logger.info("Empty sections.json for %s — skipping PDF", date)
            return

        meeting = build_pdf_meeting(
            self.meeting_type,
            date,
            sections,
            video_url=self._single_part_video_url(date),
            generated_on=date_today_iso(),
        )
        pdf_path = self._write_pdf(date, render_summary_pdf(meeting))
        link = self._upload_and_share(date, pdf_path)
        # The whole point of the stage is the shared link; a missing one is a failure
        # (raise so the base Processor leaves the date unmarked and retries it).
        if not link:
            raise RuntimeError(f"Drive upload returned no webViewLink for {date}")
        r.set(
            self.meeting_type.summary_pdf_link_key_template.format(meeting_key=date),
            link,
        )
        send_to_discord_bots(f"📄 New summary PDF — {meeting.title}\n{link}")

    def _write_pdf(self, date: str, data: bytes) -> str:
        write_dir = write_dir_for_bucket(PDFS_DIR, self.meeting_type.disk_bucket)
        path = os.path.join(
            write_dir, self.meeting_type.file_template.format(date, ".pdf")
        )
        tmp = f"{path}.part"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, path)
        return path

    # --- Drive -------------------------------------------------------------------
    def _authenticate(self) -> Any:
        credentials = load_credentials(
            scopes=SCOPES,
            client_secret_path=DESKTOP_APP_CLIENT_SECRET,
            token_path=DRIVE_TOKEN_FILE,
        )
        return googleapiclient.discovery.build("drive", "v3", credentials=credentials)

    def _upload_and_share(self, date: str, pdf_path: str) -> str | None:
        """Upload (or update in place) the PDF in the meeting's Drive folder, make it
        anyone-with-link readable, and return its ``webViewLink``."""
        dt = self.extract_datetime_object(date)
        if dt is None:
            raise RuntimeError(f"Could not parse a date from {date}")
        parent_id = find_or_create_meeting_folder(
            self.service,
            self.type_parent_id,
            dt.strftime("%Y"),
            meeting_folder_name(self.meeting_type, date),
        )
        name = summary_pdf_file_name(self.meeting_type, date)
        media = MediaFileUpload(pdf_path, mimetype="application/pdf", resumable=True)

        existing_id = self._find_file_id(parent_id, name)
        if existing_id:
            # Update the existing file's bytes so its URL (already posted/stored)
            # stays stable rather than minting a second PDF on a re-run.
            file = (
                self.service.files()
                .update(
                    fileId=existing_id,
                    media_body=media,
                    fields="id, webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )
        else:
            file = (
                self.service.files()
                .create(
                    body={"name": name, "parents": [parent_id]},
                    media_body=media,
                    fields="id, webViewLink",
                    supportsAllDrives=True,
                )
                .execute()
            )
        self._make_anyone_readable(file["id"])
        return file.get("webViewLink")

    def _find_file_id(self, parent_id: str, name: str) -> str | None:
        query = (
            f"name = '{escape_drive_query_value(name)}' and "
            f"'{parent_id}' in parents and trashed = false"
        )
        results = (
            self.service.files()
            .list(
                q=query,
                spaces="drive",
                fields="files(id)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files = results.get("files", [])
        return files[0]["id"] if files else None

    def _make_anyone_readable(self, file_id: str) -> None:
        """Grant anyone-with-the-link read access so the Discord link opens for
        everyone. Idempotent: Drive no-ops a duplicate 'anyone' reader grant."""
        self.service.permissions().create(
            fileId=file_id,
            body={"type": "anyone", "role": "reader"},
            fields="id",
            supportsAllDrives=True,
        ).execute()


def date_today_iso() -> str:
    """Today's date as ISO text (indirection kept trivial so tests can monkeypatch)."""
    return date.today().isoformat()
