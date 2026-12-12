"""Fetch each meeting's documents to disk (Phase 3, TRA-134).

This is an always-on pipeline stage (independent of any publishing destination):
it saves agenda packets, minutes, and staff reports under ``DOCUMENTS_DIR`` so the
on-disk store holds every wiki-linked artifact even on a disk-only install. The
Google Drive archiver then uploads from these copies.
"""

import logging

from src.processors.batch import run_batch
from src.processors.helpers.document_store import (
    docs_to_archive,
    ensure_document_on_disk,
    meetings_with_documents,
)
from src.types import MEETING_TYPE_BY_SOURCE, SourceType


class DocumentDownloader:
    # Not a Processor subclass (it loops over documents, not meeting dates), but it
    # shares the one dispatch contract: constructed from a SourceType, run via
    # process(). It derives its MeetingType the same way the base Processor does.
    def __init__(self, source_type: SourceType) -> None:
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.logger = logging.getLogger(f"{__name__}::DocumentDownloader")

    def process(self) -> None:
        # One item per document (TRA-134/126). The shared batch contract isolates
        # each document's failure, leaves it absent for retry, and raises one
        # batched actionable alert so persistent failures are visible, not just
        # logged.
        items = [
            (meeting_key, label, url)
            for meeting_key, detail in meetings_with_documents(self.meeting_type)
            for label, url in docs_to_archive(detail).items()
        ]

        def save(item: tuple[str, str, str]) -> None:
            meeting_key, label, url = item
            ensure_document_on_disk(self.meeting_type, meeting_key, label, url)

        run_batch(
            items,
            save,
            label=f"{self.meeting_type.display_name} document(s)",
            logger=self.logger,
            describe=lambda item: f"{item[0]} / {item[1]}",
        )
