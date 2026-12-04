"""Resolve a meeting's on-disk summary into a ready-to-render :class:`PdfMeeting`.

Impure companion to the pure renderer in ``summary_pdf.py``: it gathers the pieces
the renderer needs but can't compute itself — the display title and the public wiki
URL for the "read the full summary online" QR — from settings and the meeting type.
Both the on-demand CLI (``scripts/generate_summary_pdf.py``) and the pipeline stage
(``publish_summary_pdf.py``) build the PdfMeeting through here so the two can't drift.
"""

from __future__ import annotations

from typing import List, Mapping

from src.meeting_types import MeetingType
from src.processors.helpers.summary_pdf import PdfMeeting
from src.settings import WIKI_PUBLIC_BASE
from src.util import get_year_string_from_string


def summary_public_url(
    meeting_type: MeetingType, meeting_key: str, human: str
) -> str | None:
    """Best-effort public URL of the meeting's wiki entry (year page + date anchor).
    MediaWiki section anchors are the header with spaces turned to underscores."""
    if not WIKI_PUBLIC_BASE:
        return None
    page = meeting_type.wiki_year_template.format(
        get_year_string_from_string(meeting_key)
    )
    return f"{WIKI_PUBLIC_BASE}/{page}#{human.replace(' ', '_')}"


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
        summary_url=summary_public_url(meeting_type, meeting_key, human),
        tldr=tldr,
        generated_on=generated_on,
    )
