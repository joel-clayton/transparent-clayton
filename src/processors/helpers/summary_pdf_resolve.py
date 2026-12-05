"""Resolve a meeting's on-disk summary into a ready-to-render :class:`PdfMeeting`.

Impure companion to the pure renderer in ``summary_pdf.py``: it gathers the pieces
the renderer needs but can't compute itself — the display title and the public wiki
URL for the "read the full summary online" QR — from settings and the meeting type.
Both the on-demand CLI (``scripts/generate_summary_pdf.py``) and the pipeline stage
(``publish_summary_pdf.py``) build the PdfMeeting through here so the two can't drift.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, List, Mapping

from celery_app import r
from src.constants import DATE_FORMAT, DATETIME_FORMAT
from src.meeting_types import MeetingType
from src.processors.constants import NATURAL_DATE_FORMAT
from src.processors.helpers.enrich_links import VideoPart, video_deep_link
from src.processors.helpers.summary_pdf import PdfMeeting
from src.processors.helpers.video_links import resolve_video_parts
from src.settings import WIKI_PUBLIC_BASE
from src.util import get_year_string_from_string

logger = logging.getLogger(__name__)


def _wiki_section_anchor(meeting_key: str) -> str:
    """The wiki section heading for this meeting, as ``update_wiki`` renders it for the
    common one-meeting-per-day case (``WikiUpdater.derive_correct_date_header`` →
    ``NATURAL_DATE_FORMAT``, i.e. date only, *no* time). The PDF's "read online" anchor
    must match that heading, not the full humanized datetime used in the title — else
    the fragment never lands on the section."""
    for fmt in (DATETIME_FORMAT, DATE_FORMAT):
        try:
            return datetime.strptime(meeting_key, fmt).strftime(NATURAL_DATE_FORMAT)
        except ValueError:
            continue
    return meeting_key


def summary_public_url(meeting_type: MeetingType, meeting_key: str) -> str | None:
    """Best-effort public URL of the meeting's wiki entry (year page + date anchor).
    MediaWiki turns spaces into underscores in both the page title and the section
    anchor, so both halves are underscored (raw spaces break a QR-encoded URL)."""
    if not WIKI_PUBLIC_BASE:
        return None
    page = meeting_type.wiki_year_template.format(
        get_year_string_from_string(meeting_key)
    )
    anchor = _wiki_section_anchor(meeting_key)
    return f"{WIKI_PUBLIC_BASE}/{page.replace(' ', '_')}#{anchor.replace(' ', '_')}"


def resolve_transcript_links(
    meeting_type: MeetingType, meeting_key: str
) -> Dict[int, str]:
    """``{item_index: transcript-Doc deep link}`` from the anchors the enrich stage
    already stored — the same ``<doc_url>#heading=<id>`` links the wiki summary carries.

    Read-only: unlike ``Enricher._transcript_links`` this never structures the Doc (that
    is the enrich stage's job). A meeting that hasn't been enriched yet (no transcript
    Doc link or no stored anchors), or any Redis hiccup, simply yields ``{}`` — the PDF's
    transcript links are additive and best-effort, like its video links."""
    try:
        raw_url = r.get(
            meeting_type.transcript_link_key_template.format(meeting_key=meeting_key)
        )
        if not raw_url:
            return {}
        doc_url = raw_url.decode("utf-8") if isinstance(raw_url, bytes) else raw_url
        raw = r.hgetall(
            meeting_type.transcript_anchor_key_template.format(meeting_key=meeting_key)
        )
        links: Dict[int, str] = {}
        for field, value in (raw or {}).items():
            item = field.decode("utf-8") if isinstance(field, bytes) else field
            heading_id = value.decode("utf-8") if isinstance(value, bytes) else value
            links[int(item)] = f"{doc_url}#heading={heading_id}"
        return links
    except Exception:
        logger.warning(
            "Transcript deep links skipped for %s", meeting_key, exc_info=True
        )
        return {}


def build_pdf_meeting(
    meeting_type: MeetingType,
    meeting_key: str,
    sections: List[Mapping],
    generated_on: str = "",
    tldr: str | None = None,
    transcript_links: Mapping[int, str] | None = None,
    parts: List[VideoPart] | None = None,
) -> PdfMeeting:
    """Assemble the :class:`PdfMeeting` for one meeting from its resolved parts.

    ``parts`` (ordered ``(url, duration | None)`` per uploaded video part) and
    ``transcript_links`` (``{item_index: Doc deep link}``) each default to a read-only
    Redis lookup; a caller can pass an explicit value (e.g. ``[]``/``{}`` in a test) to
    stay off Redis. Per-item "watch from here" deep links are resolved for single- *and*
    multi-part meetings via :func:`video_deep_link` (a multi-part item maps to its part +
    offset using the captured durations; an item that can't be placed is omitted). The
    ordered part URLs (``video_parts``) drive the whole-meeting QR + "watch part N"
    links, and ``video_url`` is the single-part convenience the renderer falls back to
    when no explicit per-item link is present."""
    # Imported here (not at module scope) to avoid an import cycle: update_wiki pulls
    # in the publisher registry, which pulls in this module.
    from src.processors.update_wiki import _humanize_meeting_key

    if parts is None:
        parts = resolve_video_parts(meeting_type, meeting_key)
    if transcript_links is None:
        transcript_links = resolve_transcript_links(meeting_type, meeting_key)

    urls = [url for url, _ in parts]
    item_video_links: Dict[int, str] = {}
    for section in sections:
        item = section.get("item_index")
        t_start = section.get("t_start")
        if item is None or t_start is None:
            continue
        link = video_deep_link(parts, int(t_start))
        if link:
            item_video_links[int(item)] = link

    human = _humanize_meeting_key(meeting_key)
    return PdfMeeting(
        title=f"Clayton {meeting_type.display_name} - {human}",
        sections=sections,
        video_url=urls[0] if len(urls) == 1 else None,
        video_parts=urls,
        item_video_links=item_video_links,
        summary_url=summary_public_url(meeting_type, meeting_key),
        transcript_links=transcript_links,
        tldr=tldr,
        generated_on=generated_on,
    )
