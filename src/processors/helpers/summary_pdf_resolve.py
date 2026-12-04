"""Resolve a meeting's on-disk summary into a ready-to-render :class:`PdfMeeting`.

Impure companion to the pure renderer in ``summary_pdf.py``: it gathers the pieces
the renderer needs but can't compute itself — the display title and the public wiki
URL for the "read the full summary online" QR — from settings and the meeting type.
Both the on-demand CLI (``scripts/generate_summary_pdf.py``) and the pipeline stage
(``publish_summary_pdf.py``) build the PdfMeeting through here so the two can't drift.
"""

from __future__ import annotations

from datetime import datetime
from typing import List, Mapping

from src.constants import DATE_FORMAT, DATETIME_FORMAT
from src.meeting_types import MeetingType
from src.processors.constants import NATURAL_DATE_FORMAT
from src.processors.helpers.summary_pdf import PdfMeeting
from src.settings import WIKI_PUBLIC_BASE
from src.util import get_year_string_from_string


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


def build_pdf_meeting(
    meeting_type: MeetingType,
    meeting_key: str,
    sections: List[Mapping],
    video_url: str | None,
    generated_on: str = "",
    tldr: str | None = None,
) -> PdfMeeting:
    """Assemble the :class:`PdfMeeting` for one meeting from its resolved parts."""
    # Imported here (not at module scope) to avoid an import cycle: update_wiki pulls
    # in the publisher registry, which pulls in this module.
    from src.processors.update_wiki import _humanize_meeting_key

    human = _humanize_meeting_key(meeting_key)
    return PdfMeeting(
        title=f"Clayton {meeting_type.display_name} - {human}",
        sections=sections,
        video_url=video_url,
        summary_url=summary_public_url(meeting_type, meeting_key),
        tldr=tldr,
        generated_on=generated_on,
    )
