"""Concrete publishers and the registry the workflow dispatches through.

Each publisher names the processor it wraps; the base ``Publisher.run`` fans that
processor out across every meeting type via ``run_across_types`` — the same loop
the non-publishing stages use. So the publisher layer no longer copies the task
layer: the same processors run, in the same order, across the same meeting types.
"""

import logging

from src import settings
from src.processors.dispatch import run_across_types
from src.processors.publish_summary_pdf import SummaryPdfSharer
from src.processors.update_static_site import StaticSiteUpdater
from src.processors.update_wiki import WikiUpdater
from src.processors.upload_docs import DocumentUploader
from src.processors.upload_transcript import TranscriptUploader
from src.processors.upload_video import VideoUploader
from src.publishers.base import Publisher
from src.types import MEETING_TYPE_BY_SOURCE

logger = logging.getLogger(__name__)


class VideoUploadPublisher(Publisher):
    name = "upload_video"
    destination = "youtube"
    processor_class = VideoUploader


class TranscriptUploadPublisher(Publisher):
    name = "upload_transcript"
    destination = "google_docs"
    processor_class = TranscriptUploader


class DocumentUploadPublisher(Publisher):
    name = "upload_docs"
    destination = "google_docs"
    processor_class = DocumentUploader


class WikiPublisher(Publisher):
    name = "update_wiki"
    destination = "wiki"
    processor_class = WikiUpdater


class ZensicalPublisher(Publisher):
    name = "update_static_site"
    destination = "static_site"
    processor_class = StaticSiteUpdater

    def run(self) -> None:
        """Render every meeting type's pages (like any publisher), then emit the
        site-wide pages once. The per-type ``run_across_types`` pass writes the
        meeting pages and each type's index; the site-wide pass writes the meetings
        root and the combined transparency page, which depend on which type pages
        exist and so must come after. One extra ``StaticSiteUpdater`` builds them;
        its source type is immaterial (the site-wide gather spans all types)."""
        run_across_types(self.processor_class)
        any_source = next(iter(MEETING_TYPE_BY_SOURCE))
        StaticSiteUpdater(any_source).write_site_pages()


class SummaryPdfPublisher(Publisher):
    name = "publish_pdf"
    destination = "summary_pdf"
    processor_class = SummaryPdfSharer

    def is_enabled(self) -> bool:
        # Opt-in: this outward-facing stage (Drive + Discord) stays off until
        # SUMMARY_PDF_ENABLED is set, and then still honours DISABLED_PUBLISHERS
        # (including the "all" disk-only token) like every other destination.
        return settings.SUMMARY_PDF_ENABLED and super().is_enabled()


# Registry keyed by stage name; the workflow dispatches through run_publisher.
PUBLISHERS: dict[str, Publisher] = {
    publisher.name: publisher
    for publisher in (
        VideoUploadPublisher(),
        TranscriptUploadPublisher(),
        DocumentUploadPublisher(),
        WikiPublisher(),
        ZensicalPublisher(),
        SummaryPdfPublisher(),
    )
}


def run_publisher(name: str) -> None:
    """Run a registered publisher if its destination is enabled, else skip it.

    Every destination is enabled by default, so this reproduces the previous
    behavior until a destination is turned off via DISABLED_PUBLISHERS (TRA-133
    will build out the fuller config).
    """
    publisher = PUBLISHERS[name]
    if not publisher.is_enabled():
        logger.info(
            "Skipping disabled publisher %r (destination %r)",
            name,
            publisher.destination,
        )
        return
    publisher.run()
