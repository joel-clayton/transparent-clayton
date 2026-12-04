from enum import Enum
from typing import TypedDict, List

from src.constants import (
    AUDIO_TRANSCRIBED_CC_MTG_KEY,
    COMPRESSED_CC_MTG_KEY,
    DOWNLOADED_CC_MTG_KEY,
    EXTRACTED_CC_MTG_KEY,
    SCRAPED_CC_MTG_KEY,
    SUMMARIZED_CC_MTG_KEY,
    SUMMARY_PDF_SHARED_CC_MTG_KEY,
    TRANSCRIPT_UPLOADED_CC_MTG_KEY,
    VIDEO_UPLOADED_CC_MTG_KEY,
)
from src.meeting_types import (
    BUDGET_AND_AUDIT,
    CITY_COUNCIL,
    CITY_SPONSORED_SPECIAL_EVENTS,
    FINANCIAL_SUSTAINABILITY,
    GENERAL,
    GHAD,
    PLANNING_COMMISSION,
    TRAILS_AND_LANDSCAPING,
    MeetingType,
)
from src.settings import (
    COMPRESSED_DIR,
    DOWNLOADED_DIR,
    EXTRACTED_AUDIO_DIR,
    SUMMARIES_DIR,
    TRANSCRIBED_DIR,
)


class SourceType(Enum):
    CITY_COUNCIL_MEETING = 1
    BUDGET_AND_AUDIT_MEETING = 2
    PLANNING_COMMISSION = 3
    CITY_SPONSORED_SPECIAL_EVENTS = 4
    FINANCIAL_SUSTAINABILITY = 5
    TRAILS_AND_LANDSCAPING = 6
    GHAD = 7
    GENERAL = 8


# Bridge the enum (used as a dict key across the pipeline) to the MeetingType
# config that is the single source of every per-type string. Every configured
# CivicClerk category the city posts is routed here; the pipeline iterates these
# and scrapes/classifies each type on its own pass.
MEETING_TYPE_BY_SOURCE: dict[SourceType, MeetingType] = {
    SourceType.CITY_COUNCIL_MEETING: CITY_COUNCIL,
    SourceType.PLANNING_COMMISSION: PLANNING_COMMISSION,
    SourceType.BUDGET_AND_AUDIT_MEETING: BUDGET_AND_AUDIT,
    SourceType.CITY_SPONSORED_SPECIAL_EVENTS: CITY_SPONSORED_SPECIAL_EVENTS,
    SourceType.FINANCIAL_SUSTAINABILITY: FINANCIAL_SUSTAINABILITY,
    SourceType.TRAILS_AND_LANDSCAPING: TRAILS_AND_LANDSCAPING,
    SourceType.GHAD: GHAD,
    SourceType.GENERAL: GENERAL,
}


type_stubs = {source: mt.file_stub for source, mt in MEETING_TYPE_BY_SOURCE.items()}


class JobType(Enum):
    SCRAPE = 1
    DOWNLOAD = 2
    COMPRESS = 3
    EXTRACT_AUDIO = 4
    TRANSCRIBE_AUDIO = 5
    UPLOAD_TRANSCRIPT = 6
    UPLOAD_VIDEO = 7
    UPDATE_WIKI = 8
    SUMMARIZE = 9
    # Enrich a generated summary into the wiki's publishable artifact (section deep
    # links). Runs after SUMMARIZE, before UPDATE_WIKI. No distinct file output — it
    # augments the summary's own .md in place — so it has no job_paths/file-template
    # entry; its idempotency ledger is ENRICHED_KEY. See src/processors/enrich.py.
    ENRICH = 10
    # Render the shareable summary PDF, upload it to Drive, post the link to Discord.
    # Runs after UPDATE_WIKI; opt-in publisher. Its idempotency ledger is
    # SUMMARY_PDF_SHARED_KEY. See src/processors/publish_summary_pdf.py.
    PUBLISH_SUMMARY_PDF = 11


job_paths = {
    JobType.DOWNLOAD: DOWNLOADED_DIR,
    JobType.COMPRESS: COMPRESSED_DIR,
    JobType.EXTRACT_AUDIO: EXTRACTED_AUDIO_DIR,
    JobType.TRANSCRIBE_AUDIO: TRANSCRIBED_DIR,
    JobType.SUMMARIZE: SUMMARIES_DIR,
}


source_file_templates = {
    source: mt.file_template for source, mt in MEETING_TYPE_BY_SOURCE.items()
}

source_job_file_templates = {
    source: {
        JobType.DOWNLOAD: mt.file_template,
        JobType.COMPRESS: mt.compressed_segmented_template,
        JobType.EXTRACT_AUDIO: mt.file_template,
        JobType.TRANSCRIBE_AUDIO: mt.file_template,
        JobType.SUMMARIZE: mt.file_template,
    }
    for source, mt in MEETING_TYPE_BY_SOURCE.items()
}

job_file_formats = {
    JobType.DOWNLOAD: ".mp4",
    JobType.COMPRESS: ".mp4",
    JobType.EXTRACT_AUDIO: ".m4a",
    JobType.TRANSCRIBE_AUDIO: ".txt",
    JobType.SUMMARIZE: ".md",
}

job_redis_keys = {
    JobType.SCRAPE: SCRAPED_CC_MTG_KEY,
    JobType.DOWNLOAD: DOWNLOADED_CC_MTG_KEY,
    JobType.COMPRESS: COMPRESSED_CC_MTG_KEY,
    JobType.EXTRACT_AUDIO: EXTRACTED_CC_MTG_KEY,
    JobType.TRANSCRIBE_AUDIO: AUDIO_TRANSCRIBED_CC_MTG_KEY,
    JobType.SUMMARIZE: SUMMARIZED_CC_MTG_KEY,
    JobType.UPLOAD_TRANSCRIPT: TRANSCRIPT_UPLOADED_CC_MTG_KEY,
    JobType.UPLOAD_VIDEO: VIDEO_UPLOADED_CC_MTG_KEY,
    JobType.PUBLISH_SUMMARY_PDF: SUMMARY_PDF_SHARED_CC_MTG_KEY,
}


class Meeting(TypedDict):
    key: str
    duration: str
    agenda: str
    minutes_and_supplemental_materials: dict | None
    video: str
    agenda_packet: str
    clip_id: str
    source_type: str
    cancelled: bool
    name: str


class WikiMeeting(Meeting):
    video_backup_links: List[str]
    transcript_link: str
