"""Upload meeting documents to Google Drive for durable, shareable links.

Documents scraped from CivicClerk are signed blob URLs that expire (~1 week), so
the wiki can't safely link to them directly. This uploads each meeting's on-disk
documents to a per-meeting Drive folder, recording the durable ``webViewLink``
per document. The wiki then links to those copies. The documents themselves are
fetched to disk by the documents-to-disk stage (see
:mod:`src.processors.download_docs`); this uploader sources from those copies.

Applies to any meeting that has documents (FULL or DOCS_ONLY). Reuses the
headless Drive auth (:mod:`src.processors.helpers.google_auth`) and the
transcript uploader's Drive client/token, so this shares one Drive consent with
transcripts.

Runs unattended only once the OAuth consent screen is published (see
``google_auth``). Each meeting's documents are created in its folder under the
meeting type's own folder (e.g. "GHAD Meetings") in the shared Source Material
parent, alongside that meeting's transcript (TRA-166).
"""

import io
import json
import logging
from typing import Mapping, cast

from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

from celery_app import r
from src.constants import (
    DETAIL_KEY,
    DOCS_ARCHIVED_KEY,
)
from src.processors.batch import run_batch
from src.processors.helpers.document_store import (
    ARCHIVABLE_PIPELINE_CLASSES as _ARCHIVABLE,
    docs_to_archive,
    document_mimetype,
    ensure_document_on_disk,
)
from src.processors.helpers.drive_folders import (
    document_file_name,
    escape_drive_query_value,
    find_or_create_meeting_folder,
    find_or_create_type_folder,
    meeting_folder_name,
)
from src.processors.helpers.google_auth import load_credentials
from src.processors.upload_transcript import (
    DESKTOP_APP_CLIENT_SECRET,
    DRIVE_TOKEN_FILE,
    SCOPES,
)
from src.types import MEETING_TYPE_BY_SOURCE, SourceType
from src.util import get_year_string_from_string

logger = logging.getLogger(__name__)

# ``docs_to_archive`` lives in helpers.document_store and is re-exported here so
# existing importers keep working.
__all__ = ["DocumentUploader", "docs_to_archive"]


def _drive_view_link(file_id: str) -> str:
    """The canonical Drive view link for a file id — used when a create/list
    response omits ``webViewLink``, so a reused or just-created file still yields a
    usable, reconcile-parseable link instead of an empty string."""
    return f"https://drive.google.com/file/d/{file_id}/view"


def _file_link_or_raise(resource: dict, name: str) -> str:
    """A usable view link for a Drive file resource (found or just created): its
    ``webViewLink``, else one constructed from its id, else a loud error — never a
    falsy link (that would mark a meeting archived with an incomplete doc_link
    hash)."""
    link = resource.get("webViewLink")
    if link:
        return link
    file_id = resource.get("id")
    if file_id:
        return _drive_view_link(file_id)
    raise RuntimeError(f"Drive file {name!r} has neither id nor webViewLink")


class DocumentUploader:
    # Not a Processor subclass (it loops over archivable meetings, not dates), but
    # it shares the one dispatch contract: constructed from a SourceType, run via
    # process(). It derives its MeetingType the same way the base Processor does.
    def __init__(self, source_type: SourceType) -> None:
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.logger = logging.getLogger(f"{__name__}::DocumentUploader")
        credentials = load_credentials(
            scopes=SCOPES,
            client_secret_path=DESKTOP_APP_CLIENT_SECRET,
            token_path=DRIVE_TOKEN_FILE,
        )
        self.service = build("drive", "v3", credentials=credentials)
        # This type's folder (e.g. "GHAD Meetings") under the shared Source Material
        # parent — the SAME folder the transcript uploader uses, so a meeting's docs
        # and transcript share one <year>/<meeting> folder (TRA-166). No override
        # here: a different parent would split docs from the transcript.
        self.type_parent_id = find_or_create_type_folder(
            self.service, self.meeting_type
        )

    def process(self) -> None:
        # One item per meeting. The shared batch contract isolates each meeting's
        # failure (it stays out of docs_archived — marked inside _archive_meeting
        # only on success — and is retried next run) and raises one batched alert,
        # which this stage previously lacked (it only logged failures).
        def archive(item: tuple[str, dict]) -> None:
            self._archive_meeting(item[0], item[1])

        run_batch(
            self._unarchived_meetings(),
            archive,
            label=f"{self.meeting_type.display_name} document upload(s)",
            logger=self.logger,
            describe=lambda item: item[0],
        )

    def _unarchived_meetings(self) -> list[tuple[str, dict]]:
        archived = {
            m.decode("utf-8") if isinstance(m, bytes) else m
            for m in (
                r.smembers(self.meeting_type.redis_key(DOCS_ARCHIVED_KEY)) or set()
            )
        }
        out: list[tuple[str, dict]] = []
        for _field, raw in (
            r.hgetall(self.meeting_type.redis_key(DETAIL_KEY)) or {}
        ).items():
            try:
                detail = json.loads(raw.decode("utf-8"))
            except (ValueError, AttributeError):
                continue
            key = detail.get("key")
            if not key or key in archived:
                continue
            if detail.get("pipeline_class") not in _ARCHIVABLE:
                continue
            if docs_to_archive(detail):
                out.append((key, detail))
        return out

    def _archive_meeting(self, meeting_key: str, detail: dict) -> None:
        folder_id = self._ensure_meeting_folder(meeting_key)
        links: dict[str, str] = {}
        for label, url in docs_to_archive(detail).items():
            links[label] = self._archive_one(folder_id, meeting_key, label, url)
        if links:
            r.hset(
                self.meeting_type.doc_link_key_template.format(meeting_key=meeting_key),
                mapping=cast("Mapping[str | bytes, str]", links),
            )
        # Reaching here means every document archived: _archive_one returns a usable
        # link for each (reusing an existing file by id, or constructing one) or
        # raises — and a raise aborts above (caught in process()), leaving the
        # meeting unarchived so the next run retries. So a meeting is marked archived
        # only when its doc_link hash is complete, never with gaps (the bug TRA-154
        # set out to fix: a meeting stuck in DOCS_ARCHIVED with empty/partial links
        # that reconcile reported as MISSING_DOC forever).
        r.sadd(self.meeting_type.redis_key(DOCS_ARCHIVED_KEY), meeting_key)
        self.logger.info("Archived %d document(s) for %s", len(links), meeting_key)

    def _archive_one(
        self, folder_id: str, meeting_key: str, label: str, url: str
    ) -> str:
        # Explicit, type-tagged Drive name: "<meeting display> - <city label>", so
        # each document's existence is verifiable by name (TRA-166).
        doc_name = document_file_name(self.meeting_type, meeting_key, label)
        # Idempotent: if a retry already uploaded this doc, reuse it (by id, so a
        # file that exists but whose listing omitted webViewLink is still reused
        # rather than re-created into a duplicate).
        existing = self._find_file(folder_id, doc_name)
        if existing:
            return existing
        # Source from the on-disk copy (downloaded once, shared with the
        # documents-to-disk stage) rather than re-fetching from CivicClerk.
        path = ensure_document_on_disk(self.meeting_type, meeting_key, label, url)
        with open(path, "rb") as handle:
            content = handle.read()
        media = MediaIoBaseUpload(
            io.BytesIO(content),
            mimetype=document_mimetype(path),
            resumable=True,
        )
        created = (
            self.service.files()
            .create(
                body={"name": doc_name, "parents": [folder_id]},
                media_body=media,
                fields="id, webViewLink",
                supportsAllDrives=True,
            )
            .execute()
        )
        return _file_link_or_raise(created, doc_name)

    def _ensure_meeting_folder(self, meeting_key: str) -> str:
        # The meeting's documents share one folder with its transcript, under the
        # year: <type>/<year>/<meeting folder> (TRA-166).
        year = get_year_string_from_string(meeting_key)
        if not year:
            # Don't create a folder named "" under the type folder; a key with no
            # parseable year is a data error, not something to file blindly.
            raise ValueError(f"No parseable year in meeting key {meeting_key!r}")
        name = meeting_folder_name(self.meeting_type, meeting_key)
        return find_or_create_meeting_folder(
            self.service, self.type_parent_id, year, name
        )

    def _find_file(self, folder_id: str, name: str) -> str | None:
        query = (
            f"name = '{escape_drive_query_value(name)}' and "
            f"'{folder_id}' in parents and trashed = false"
        )
        results = (
            self.service.files()
            .list(
                q=query,
                spaces="drive",
                fields="files(id, webViewLink)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        files = results.get("files", [])
        if not files:
            return None
        # Reuse by id so a retry never re-creates (duplicates) an already-uploaded
        # file; fall back to the canonical view link when the listing omits one.
        return _file_link_or_raise(files[0], name)
