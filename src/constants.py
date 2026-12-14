DETAIL_KEY = "detail"
SCRAPED_KEY = "scraped"
DOWNLOADED_KEY = "downloaded"
COMPRESSED_KEY = "compressed"
EXTRACTED_KEY = "extracted"
AUDIO_TRANSCRIBED_KEY = "audio_transcribed"
SUMMARIZED_KEY = "summarized"  # LLM summary generated (TRA-176)
# Summary enriched into the publishable artifact (section deep links to the
# transcript Doc + backup video), the wiki's actual input. The enrich stage owns
# the wiki-refresh trigger; the summary stage only invalidates this ledger when a
# summary is (re)generated so the enrich stage re-runs. See src/processors/enrich.py.
ENRICHED_KEY = "enriched"
# Meeting keys whose summary predates this stage (a different/older generator); the
# new Summarizer leaves them in place, but records them here so they can be
# selectively regenerated later if the new output proves higher quality.
LEGACY_SUMMARY_KEY = "legacy_summary"
VIDEO_UPLOADED_KEY = "video_uploaded"
TRANSCRIPT_UPLOADED_KEY = "transcript_uploaded"
WIKI_UPDATED_KEY = "wiki_updated"
# Static-site (Zensical) meeting pages rendered to the publisher-owned subtree
# (TRA-161 M1). The static backend is a pure re-render of the on-disk store, so
# this ledger is advisory only — the updater re-emits every meeting each run.
STATIC_SITE_UPDATED_KEY = "static_site_updated"
# Summary PDF rendered, uploaded to Drive, and its link posted to Discord (TRA-194).
SUMMARY_PDF_SHARED_KEY = "summary_pdf_shared"
COMPLETED_KEY = "completed"
# Asset-routing tracks (Phase 2): a meeting can be handled in stages, so each
# asset track is recorded separately rather than one blanket "seen" flag.
AV_SEEN_KEY = "av_seen"  # video handed off to the A/V pipeline
DOCS_ARCHIVED_KEY = "docs_archived"  # documents downloaded + archived
NO_ASSETS_KEY = "no_assets"  # meetings the city posted with no published materials
NO_AUDIO_KEY = "no_audio"  # video has no spoken audio -> recorded, not transcribed
WIKI_REFRESH_KEY = (
    # meeting to re-render on the wiki: its assets grew (e.g. a video posted late)
    # or its AI summary was (re)generated (TRA-178)
    "wiki_refresh"
)

CC_MTG_KEY = "cc_mtg"

DETAIL_CC_MTG_KEY = f"{DETAIL_KEY}.{CC_MTG_KEY}"
SCRAPED_CC_MTG_KEY = f"{SCRAPED_KEY}.{CC_MTG_KEY}"
# Redis set of meeting ids whose video was handed off to the A/V pipeline, for
# idempotent re-runs. A no-video meeting is NOT added here, so a later run still
# picks up its video once the city posts it.
AV_SEEN_CC_MTG_KEY = f"{AV_SEEN_KEY}.{CC_MTG_KEY}"
# Redis set of meeting ids whose documents have been archived.
DOCS_ARCHIVED_CC_MTG_KEY = f"{DOCS_ARCHIVED_KEY}.{CC_MTG_KEY}"
# Redis set of meeting keys currently classified as having no published assets;
# the transparency wiki page is regenerated from this set each run.
NO_ASSETS_CC_MTG_KEY = f"{NO_ASSETS_KEY}.{CC_MTG_KEY}"
DOWNLOADED_CC_MTG_KEY = f"{DOWNLOADED_KEY}.{CC_MTG_KEY}"
COMPRESSED_CC_MTG_KEY = f"{COMPRESSED_KEY}.{CC_MTG_KEY}"
EXTRACTED_CC_MTG_KEY = f"{EXTRACTED_KEY}.{CC_MTG_KEY}"
AUDIO_TRANSCRIBED_CC_MTG_KEY = f"{AUDIO_TRANSCRIBED_KEY}.{CC_MTG_KEY}"
SUMMARIZED_CC_MTG_KEY = f"{SUMMARIZED_KEY}.{CC_MTG_KEY}"
ENRICHED_CC_MTG_KEY = f"{ENRICHED_KEY}.{CC_MTG_KEY}"
LEGACY_SUMMARY_CC_MTG_KEY = f"{LEGACY_SUMMARY_KEY}.{CC_MTG_KEY}"
VIDEO_UPLOADED_CC_MTG_KEY = f"{VIDEO_UPLOADED_KEY}.{CC_MTG_KEY}"
TRANSCRIPT_UPLOADED_CC_MTG_KEY = f"{TRANSCRIPT_UPLOADED_KEY}.{CC_MTG_KEY}"
WIKI_UPDATED_CC_MTG_KEY = f"{WIKI_UPDATED_KEY}.{CC_MTG_KEY}"
SUMMARY_PDF_SHARED_CC_MTG_KEY = f"{SUMMARY_PDF_SHARED_KEY}.{CC_MTG_KEY}"
COMPLETED_CC_MTG_KEY = f"{COMPLETED_KEY}.{CC_MTG_KEY}"
VIDEO_LINK_CC_MTG_KEY_TEMPLATE = "video_link.cc_mtg.{meeting_key}.{part_num}"
TRANSCRIPT_LINK_CC_MTG_KEY_TEMPLATE = "transcript_link.cc_mtg.{meeting_key}"
# Per-meeting shareable Drive link to the summary PDF posted to Discord (TRA-194).
SUMMARY_PDF_LINK_CC_MTG_KEY_TEMPLATE = "summary_pdf_link.cc_mtg.{meeting_key}"
# Per-meeting Redis hash of {document label: durable Drive link} once archived.
DOC_LINK_CC_MTG_KEY_TEMPLATE = "doc_link.cc_mtg.{meeting_key}"

VIDEO_PLAYLIST_NAME_TEMPLATE = "{} City Council Meetings"
VIDEO_LINK_TEMPLATE = "https://www.youtube.com/watch?v={}"
PART_NUMBER_TITLE_PATTERN = r"part [0-9]*"

CC_MTG_FILE_FORMAT = "City Council Meeting %Y-%m-%d - City of Clayton{}"
CC_MTG_FILE_STUB = "City Council Meeting"

# Re-exported from the central settings surface (env-overridable). Kept here so
# any importer of src.constants keeps finding the name.
from src.settings import CC_MTG_PARENT_FOLDER_ID  # noqa: E402,F401

EXITED_EARLY = "Exited early with no meetings"
"""
Redis key schema

INPUT
[x] scrapers.cc_meetings task writes:
- detail.cc_mtg: {<date>: json(cc_mtg info)}
- scraped.cc_mtg: <json(sorted list of unprocessed cc_mtg dates)>

[x] av.download task reads:
- determines dates by file structure
writes:
- downloaded.cc_mtg: {<date>: 1}

PROCESSING
[x] av.compressed task reads:
- determines dates by file structure
writes:
- compressed.cc_mtg: {<date>: 1}

[] av.extract_audio task reads:
- determines dates by file structure
writes:
- extracted.cc_mtg: {<date>: 1}

[] av.transcriber task reads:
- determines dates by file structure
writes:
- transcribed.cc_mtg: {<date>: 1}

OUTPUT
[] av.docs_uploader task reads:
- determines dates by file structure and drive query
writes:
- transcript_uploaded.cc_mtg: {<date>: 1}

[] av.yt_uploader task reads:
- determines dates by file structure and yt query
writes:
- video_uploaded.cc_mtg: {<date>: 1}

LAST STEP
deletes:
- scraped.cc_mtg
"""

FILE_LIST_MISMATCH = (
    "Mismatch between Redis and file paths for downloaded videos to be compressed"
)
DATE_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
DATETIME_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}_[0-9]{2} [APM]{2}"
DATETIME_OUTPUT_PATTERN = r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} [APM]{2}"
YEAR_PATTERN = r"\b\d{4}\b"
DATETIME_FORMAT = "%Y-%m-%d %I_%M %p"
DATE_FORMAT = "%Y-%m-%d"
DATETIME_TITLE_PATTERN = "%Y-%m-%d %I:%M %p"

# Human-readable ("natural"/"formal") date forms, e.g. "January 5, 2026 7:00 PM",
# as they appear in scraped wiki/agenda text. Co-located with the ISO patterns
# above so every date pattern lives in one base module (importers depend downward
# on src.constants, never up into a leaf package).
FORMAL_DATE_PATTERN = r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4}"
FORMAL_DATETIME_PATTERN = r"(?:January|February|March|April|May|June|July|August|September|October|November|December) \d{1,2}, \d{4} \d{1,2}:\d{2} (?:AM|PM)"
TIME_PATTERN = r"\d{1,2}[:_]\d{2} (?:AM|PM)"
NATURAL_DATE_FORMAT = "%B %d, %Y"
NATURAL_DATETIME_FORMAT = "%B %d, %Y %I:%M %p"
