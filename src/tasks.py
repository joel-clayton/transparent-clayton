import json
import logging
from datetime import datetime, timedelta
from typing import Any

from celery import chain
from celery.exceptions import Ignore
from celery.schedules import crontab

from celery_app import app, r
from src.constants import SCRAPED_KEY, EXITED_EARLY
from src.meeting_types import MeetingType
from src.processors.compress import Compressor
from src.processors.dispatch import run_across_types
from src.processors.download import Downloader
from src.processors.download_docs import DocumentDownloader
from src.processors.extract import Extractor
from src.processors.helpers.ollama_client import unload
from src.processors.enrich import Enricher
from src.processors.rag_index import RagIndexer
from src.processors.transcribe import Transcriber
from src.publishers import PUBLISHERS, run_publisher
from src.scrapers.cc_meetings import get_latest_downloaded_date, parse_meetings_from_url
from src.scrapers.alerting import AlertLevel, alert
from src.scrapers.constants import (
    CIVIC_CLERK_TZ,
    RECHECK_WINDOW_DAYS,
)
from src.scrapers.errors import SiteStructureError, TransientScrapeError
from src.scrapers.models import PipelineClass
from src.settings import (
    KEYWORD_MODEL,
    PIPELINE_START,
    SECTION_SUMMARY_MODEL,
    SEGMENTER_MODEL,
)
from src.types import MEETING_TYPE_BY_SOURCE, Meeting
from src.util import get_datetime_from_string, send_to_discord_bots

logger = logging.getLogger(__name__)

# Fallback scrape watermark for a meeting type with no downloads yet (a brand-new
# type has no file to derive "latest downloaded" from). CivicClerk-era start.
NEW_TYPE_SCRAPE_START = PIPELINE_START


def _scrape_type_for_download(meeting_type: MeetingType) -> list[Meeting]:
    """Scrape one meeting type, publishing its FULL (video) dates to the A/V
    worklist. Returns the meetings found (FULL + DOCS_ONLY) this run."""
    latest_date_str = get_latest_downloaded_date(meeting_type)
    if latest_date_str:
        latest_date = get_datetime_from_string(latest_date_str)
        if latest_date is None:
            raise Exception(
                f"Could not parse a date from {latest_date_str!r}; skipping"
            )
    else:
        # No downloads yet for this type — scrape from the fallback start so it
        # bootstraps (and catches up any backlog) rather than never running.
        latest_date = NEW_TYPE_SCRAPE_START
        logger.info(
            "No downloaded %s meetings yet; scraping from %s",
            meeting_type.display_name,
            latest_date,
        )
    # Always reconsider at least the last RECHECK_WINDOW_DAYS, even if the
    # watermark is more recent, so late-posted assets on an already-passed
    # meeting are still picked up (the watermark only advances on downloaded
    # video, and can move past a docs-only meeting before its video appears).
    recheck_floor = datetime.now(CIVIC_CLERK_TZ).replace(tzinfo=None) - timedelta(
        days=RECHECK_WINDOW_DAYS
    )
    latest_date = min(latest_date, recheck_floor)
    # The forward pipeline starts at PIPELINE_START; earlier history is backfilled
    # deliberately (TRA-169), never pulled by the hourly scrape. Clamping to
    # PIPELINE_START also keeps a type whose watermark regressed below it — e.g. one that
    # gained older downloads from the date-only canonicalization (TRA-168) — on the
    # OData path instead of the retired Granicus (Selenium) workflow.
    latest_date = max(latest_date, NEW_TYPE_SCRAPE_START)
    meetings = parse_meetings_from_url(latest_date, meeting_type)
    # Only FULL (video) meetings drive the A/V pipeline; docs-only meetings are
    # handled by the wiki/archival stages and must never be downloaded.
    video_dates = sorted(
        m["key"]
        for m in meetings
        if m.get("pipeline_class") == PipelineClass.FULL.value
        and (parsed := get_datetime_from_string(m["key"])) is not None
        and parsed > latest_date
    )
    r.set(meeting_type.redis_key(SCRAPED_KEY), json.dumps(video_dates))
    return meetings


@app.task()
def get_meeting_details_for_download() -> None:
    try:
        # Scrape each configured meeting type into its own worklist. Inside the
        # try so an unmounted volume (get_latest_downloaded_date raises) surfaces
        # as a transient error rather than crashing uncaught.
        found_any = False
        for meeting_type in MEETING_TYPE_BY_SOURCE.values():
            meetings = _scrape_type_for_download(meeting_type)
            logger.info(
                "%s meetings to process: %s", meeting_type.display_name, meetings
            )
            if meetings:
                found_any = True
        if not found_any:
            raise Ignore(EXITED_EARLY)
        return
    except Ignore:
        # "No new meetings" (EXITED_EARLY) is the normal empty result — stay quiet.
        logger.info("No new meetings to process; exiting quietly")
        raise
    except SiteStructureError as e:
        # The page loaded but the parser found nothing it recognised — retrying
        # won't help, a human needs to look at the changed markup.
        alert(
            AlertLevel.ACTIONABLE,
            f"Site structure changed; scraper needs attention: {e}",
        )
        raise Ignore(f"Site structure changed; scraper needs attention: {e}")
    except TransientScrapeError as e:
        # Network/WebDriver flakiness that survived the retry ceiling.
        alert(AlertLevel.ACTIONABLE, f"Transient scrape failure after retries: {e}")
        raise Ignore(f"Transient scrape failure after retries: {e}")
    except Exception as e:
        alert(AlertLevel.ACTIONABLE, f"Unexpected scraper failure: {e}")
        raise Ignore(f"Something has gone pear-shaped: {e}")


# Each stage runs once per configured meeting type via run_across_types (the one
# place the per-type fan-out lives); every processor is keyed by the SourceType
# enum and derives its MeetingType internally.
@app.task
def download_meeting_video() -> None:
    run_across_types(Downloader)


@app.task
def compress_meeting_video() -> None:
    run_across_types(Compressor)


@app.task
def upload_meeting_video() -> None:
    run_publisher("upload_video")


@app.task
def extract_meeting_audio() -> None:
    run_across_types(Extractor)


@app.task
def transcribe_meeting_audio() -> None:
    run_across_types(Transcriber)


@app.task
def download_meeting_docs() -> None:
    # Always-on: persist each meeting's documents to disk regardless of whether
    # Google Drive publishing is enabled.
    run_across_types(DocumentDownloader)


@app.task
def upload_meeting_transcript() -> None:
    run_publisher("upload_transcript")


@app.task
def upload_meeting_docs() -> None:
    run_publisher("upload_docs")


@app.task
def summarize_meeting() -> None:
    # Section engine (TRA-176 increment 2): per-agenda-item summaries + RAG index,
    # writing the same Summaries/*.md the wiki consumes. Supersedes the whole-meeting
    # Summarizer at this stage slot.
    run_across_types(RagIndexer)
    # Free the large generate models once the stage is done so the ~15GB section
    # model does not sit resident (Ollama's default keep-alive) while the rest of the
    # pipeline needs memory. The embedding model (nomic, ~275MB) is left for Ollama's
    # idle unload: it is tiny and does not serve /api/generate, so an unload call
    # there would error. Best-effort.
    for model in {SEGMENTER_MODEL, SECTION_SUMMARY_MODEL, KEYWORD_MODEL}:
        try:
            unload(model)
        except Exception as exc:
            logger.warning("Could not unload Ollama model %s: %s", model, exc)


@app.task
def enrich_meeting() -> None:
    # Turn each generated summary into the wiki's publishable artifact and own the
    # wiki-refresh trigger (decoupling summary generation from publishing). Currently
    # a pass-through over the summary's .md; section deep links land here later.
    # Always-on local stage, like summarize — it degrades to a no-op flag when a
    # meeting has nothing extra to link.
    run_across_types(Enricher)


@app.task
def update_meeting_wiki() -> None:
    run_publisher("update_wiki")


@app.task
def update_meeting_static_site() -> None:
    run_publisher("update_static_site")


@app.task
def publish_meeting_summary_pdf() -> None:
    run_publisher("publish_pdf")


@app.task
def notify_success() -> None:
    logger.info("Completed processing 🎉")


@app.task
def meeting_workflow() -> None:
    workflow.apply_async()


@app.task
def log_error(request: object, exc: BaseException, traceback: object) -> None:
    print(f"request: {request}, exc: {exc}, traceback: {traceback}")
    if EXITED_EARLY in exc.args:
        # Normal empty run ("no new meetings"): the scrape stage raised
        # Ignore(EXITED_EARLY) on purpose. Stay quiet — nothing to alert.
        logger.info("No new meetings to process, exiting")
        return
    # A genuine chain failure: send the full diagnostics, not just the request.
    # One message keeps the three lines together (send_to_discord_bots truncates
    # to Discord's 2000-char limit); the exception and traceback are the parts a
    # human actually needs to debug the break.
    send_to_discord_bots(
        f"REQUEST: {request}\nEXCEPTION: {exc}\nTRACEBACK: {traceback}"
    )


# The pipeline stages in order. A publishing stage carries the name of the
# publisher it dispatches to; it is included in the chain only when that
# destination is enabled. The non-publishing stages (scrape/download/compress/
# extract/transcribe) and notify always run — disabling every destination yields
# a disk-only pipeline that still produces every artifact locally.
_STAGES: list[tuple[Any, str | None]] = [
    (get_meeting_details_for_download, None),
    (download_meeting_video, None),
    (compress_meeting_video, None),
    (upload_meeting_video, "upload_video"),
    (extract_meeting_audio, None),
    (transcribe_meeting_audio, None),
    (download_meeting_docs, None),
    (upload_meeting_transcript, "upload_transcript"),
    (upload_meeting_docs, "upload_docs"),
    # Summarize after the transcript and documents are in place, before the wiki
    # renders (it embeds the summary). Always-on local stage, like transcribe.
    (summarize_meeting, None),
    # Enrich the summary into the wiki's publishable artifact (section deep links)
    # and flag the wiki — the trigger the summary stage used to set. Between
    # summarize and the wiki; always-on, degrades to a pass-through flag.
    (enrich_meeting, None),
    (update_meeting_wiki, "update_wiki"),
    # Re-render the Zensical static site from the same gathered data (TRA-161 M1).
    # After the wiki so the two publish in parallel for A/B during the migration;
    # independently toggled via DISABLED_PUBLISHERS ("static_site").
    (update_meeting_static_site, "update_static_site"),
    # After the wiki page is live (the PDF's "read online" link/QR resolves),
    # render the shareable summary PDF, upload it to Drive, and post the link to
    # Discord. Opt-in publisher (SUMMARY_PDF_ENABLED) — dropped from the chain when
    # disabled, like any destination.
    (publish_meeting_summary_pdf, "publish_pdf"),
    (notify_success, None),
]


def build_workflow() -> chain:
    """Assemble the workflow chain from the enabled stages.

    A publishing stage is dropped when its destination is disabled (see
    DISABLED_PUBLISHERS), so a chain built with everything disabled is the
    disk-only pipeline. Built once at import; a config change takes effect on the
    next process start.
    """
    steps = [
        task.si().on_error(log_error.s())
        for task, publisher_name in _STAGES
        if publisher_name is None or PUBLISHERS[publisher_name].is_enabled()
    ]
    return chain(*steps)


workflow = build_workflow()


# Expire a queued run just under the hourly interval: if beat keeps enqueuing
# while no worker is consuming (e.g. the worker is down), each run self-drops
# instead of piling up in the Redis broker and then thrashing on startup — we
# once accumulated ~265 stale runs this way. 55 min < the 60 min cadence, so a
# run that hasn't started by the next tick is discarded rather than stacked.
WORKFLOW_EXPIRES_SECONDS = 55 * 60

app.conf.beat_schedule = {
    "meeting-workflow": {
        "task": "src.tasks.meeting_workflow",
        "schedule": crontab(hour="*,8-18", minute=0),
        "options": {"expires": WORKFLOW_EXPIRES_SECONDS},
    },
}
