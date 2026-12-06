"""Render a meeting's section summaries into a shareable PDF (TRA-194).

A self-contained, mobile-legible recap a resident can post to Facebook groups,
WhatsApp threads or Nextdoor. Built from the canonical ``sections.json``, but a focused
subset of the wiki summary: ``_substantive`` drops procedural one-liners and items not
taken up, so the shared recap stays on what happened (the wiki page remains the complete
record, reachable via the "read online" QR). Each content item carries a "watch from
here" deep link into the backup video, and the page carries QR codes (video + online
summary) for reshared or printed copies where tapped links don't survive. Every page
carries an "unofficial, AI-generated" disclaimer pointing back to the official record.

Pure-Python rendering (fpdf2 + segno), no native libraries, so it stays portable to a
Pi. fpdf2's built-in fonts are latin-1, so :func:`_latin1` folds the handful of
typographic characters the model emits down to that range (a vendored Unicode font for
full fidelity is a follow-up). The render function is pure — it takes resolved data and
URLs and returns PDF bytes — so it is testable without Redis, disk, or the wiki.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from typing import List, Mapping

import segno
from fpdf import FPDF
from fpdf.enums import XPos, YPos

from src.processors.helpers.enrich_links import format_hms, youtube_at
from src.processors.helpers.section_summary import NOT_TAKEN_UP

ACCENT = (11, 83, 148)  # headings + links
INK = (33, 33, 33)
MUTED = (110, 110, 110)
RULE = (208, 208, 208)

DISCLAIMER = (
    "Unofficial, AI-generated summary - not the official record. "
    "Official agendas, minutes, and video are at claytonca.gov. "
    "Produced by Transparent Clayton."
)

# Typographic characters the section model emits -> latin-1-safe equivalents.
_SANITIZE = {
    "’": "'",
    "‘": "'",
    "“": '"',
    "”": '"',
    "–": "-",
    "—": "-",
    "…": "...",
    " ": " ",
    "▶": ">",
}


def _latin1(text: str) -> str:
    """Fold text into the latin-1 range fpdf2's core fonts can render: swap the common
    smart quotes/dashes/ellipsis, then replace anything still outside the range (a rare
    non-latin name) with ``?`` rather than let fpdf2 raise."""
    for bad, good in _SANITIZE.items():
        text = text.replace(bad, good)
    return text.encode("latin-1", "replace").decode("latin-1")


@dataclass
class PdfMeeting:
    """Everything the renderer needs, already resolved by the caller."""

    title: str
    sections: List[Mapping]
    # Single-video timeline for the per-item "Watch from HH:MM:SS" deep links; set only
    # for a single-part meeting (a multi-part one can't map a global offset to a part).
    video_url: str | None = None
    # All backup-video URLs in order; drives the "watch the meeting" QR + part links.
    # None falls back to [video_url] so a directly-constructed single-video meeting works.
    video_parts: List[str] | None = None
    # {item_index: full video deep link} — per-item "Watch from HH:MM:SS". Works for
    # multi-part meetings (each item resolves to its own part + offset); when absent the
    # renderer falls back to video_url + the section offset (single-part meetings).
    item_video_links: Mapping[int, str] | None = None
    summary_url: str | None = None
    # {item_index: transcript-Doc deep link}; the per-item "Read the transcript" links,
    # same form the wiki summary carries. Empty/missing for an un-enriched meeting.
    transcript_links: Mapping[int, str] | None = None
    tldr: str | None = None  # filled by the TL;DR step (TRA-195); omitted when absent
    generated_on: str = ""


def _substantive(sections: List[Mapping]) -> List[Mapping]:
    """Only the content items — drop procedural one-liners and items not taken up, the
    same filter the TL;DR uses, so the public recap stays focused on what happened."""
    return [
        s
        for s in sections
        if not s.get("procedural") and str(s.get("summary", "")).strip() != NOT_TAKEN_UP
    ]


class _SummaryPDF(FPDF):
    def footer(self) -> None:
        self.set_y(-16)
        self.set_font("Helvetica", "I", 7)
        self.set_text_color(*MUTED)
        self.multi_cell(0, 3.2, _latin1(DISCLAIMER), align="C")
        self.set_y(-7)
        self.cell(0, 4, f"Page {self.page_no()}/{{nb}}", align="C")


def _qr_png(data: str, scale: int = 4) -> io.BytesIO:
    buf = io.BytesIO()
    segno.make(data, error="m").save(buf, kind="png", scale=scale, border=2)
    buf.seek(0)
    return buf


def render_summary_pdf(meeting: PdfMeeting) -> bytes:
    pdf = _SummaryPDF(format="Letter")
    pdf.set_title(_latin1(meeting.title))
    pdf.set_auto_page_break(auto=True, margin=24)
    pdf.add_page()
    epw = pdf.epw

    # Masthead
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(*ACCENT)
    pdf.multi_cell(0, 9, _latin1(meeting.title), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.set_font("Helvetica", "I", 10)
    pdf.set_text_color(*MUTED)
    sub = "Unofficial AI-generated summary"
    if meeting.generated_on:
        sub += f"  -  generated {meeting.generated_on}"
    pdf.cell(0, 6, _latin1(sub), new_x=XPos.LMARGIN, new_y=YPos.NEXT)
    pdf.ln(2)
    pdf.set_draw_color(*RULE)
    pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + epw, pdf.get_y())
    pdf.ln(4)

    # TL;DR block (TRA-195 fills this; the renderer just leaves room for it)
    if meeting.tldr:
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(*ACCENT)
        pdf.cell(0, 6, "In brief", new_x=XPos.LMARGIN, new_y=YPos.NEXT)
        pdf.set_font("Helvetica", "", 10)
        pdf.set_text_color(*INK)
        pdf.multi_cell(
            0, 5, _latin1(meeting.tldr.strip()), new_x=XPos.LMARGIN, new_y=YPos.NEXT
        )
        pdf.ln(3)

    # One block per content item
    for s in _substantive(meeting.sections):
        pdf.set_font("Helvetica", "B", 13)
        pdf.set_text_color(*INK)
        pdf.multi_cell(
            0,
            6.5,
            _latin1(str(s.get("agenda_item", ""))),
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
        )
        t_start = s.get("t_start")
        # Prefer an explicit per-item deep link (multi-part aware); else the single-part
        # fallback of video_url + this section's offset.
        item_index = s.get("item_index")
        watch_url = (
            (meeting.item_video_links or {}).get(item_index)
            if item_index is not None
            else None
        )
        if watch_url is None and meeting.video_url and t_start is not None:
            watch_url = youtube_at(meeting.video_url, int(t_start))
        if watch_url and t_start is not None:
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(*ACCENT)
            pdf.cell(
                0,
                5,
                _latin1(f"Watch from {format_hms(int(t_start))}"),
                new_x=XPos.LMARGIN,
                new_y=YPos.NEXT,
                link=watch_url,
            )
        item_index = s.get("item_index")
        transcript_url = (
            (meeting.transcript_links or {}).get(item_index)
            if item_index is not None
            else None
        )
        if transcript_url:
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(*ACCENT)
            pdf.cell(
                0,
                5,
                _latin1("Read the transcript"),
                new_x=XPos.LMARGIN,
                new_y=YPos.NEXT,
                link=transcript_url,
            )
        pdf.set_font("Helvetica", "", 10.5)
        pdf.set_text_color(*INK)
        pdf.multi_cell(
            0,
            5,
            _latin1(str(s.get("summary", "")).strip()),
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
        )
        pdf.ln(4)

    # The backup-video URLs: an explicit parts list, else the single video_url (so a
    # directly-constructed single-video meeting still gets a QR).
    parts = (
        list(meeting.video_parts)
        if meeting.video_parts is not None
        else ([meeting.video_url] if meeting.video_url else [])
    )

    # QR codes: video (part 1 for a multi-part meeting) + online summary. Always at most
    # two QRs so the row stays legible; extra video parts become tappable links below.
    n_parts = len(parts)
    video_caption = (
        "Watch the full meeting"
        if n_parts <= 1
        else f"Watch the meeting - part 1 of {n_parts}"
    )
    qrs: list[tuple[str, str]] = []
    for url, caption in (
        (parts[0] if parts else None, video_caption),
        (meeting.summary_url, "Read the full summary online"),
    ):
        if url:
            qrs.append((url, caption))
    if qrs:
        if pdf.get_y() > pdf.h - 58:
            pdf.add_page()
        pdf.set_draw_color(*RULE)
        pdf.line(pdf.l_margin, pdf.get_y(), pdf.l_margin + epw, pdf.get_y())
        pdf.ln(5)
        y0 = pdf.get_y()
        size = 26
        col = epw / len(qrs)
        for i, (url, caption) in enumerate(qrs):
            x = pdf.l_margin + i * col
            pdf.image(_qr_png(url), x=x, y=y0, w=size, h=size, link=url)
            pdf.set_xy(x + size + 3, y0 + size / 2 - 5)
            pdf.set_font("Helvetica", "", 9)
            pdf.set_text_color(*MUTED)
            pdf.multi_cell(col - size - 6, 4.5, _latin1(caption))
        pdf.set_y(y0 + size + 4)

    # A multi-part meeting has no single "full meeting" video, so the remaining parts
    # (2..N) are listed as tappable links beneath the QR row (part 1 is the QR above).
    if n_parts > 1:
        pdf.ln(1)
        pdf.set_font("Helvetica", "", 9)
        pdf.set_text_color(*MUTED)
        pdf.cell(
            0,
            5,
            _latin1(f"This meeting was recorded in {n_parts} parts:"),
            new_x=XPos.LMARGIN,
            new_y=YPos.NEXT,
        )
        pdf.set_text_color(*ACCENT)
        for i, url in enumerate(parts[1:], start=2):
            pdf.cell(
                0,
                5,
                _latin1(f"Watch part {i} of {n_parts}"),
                new_x=XPos.LMARGIN,
                new_y=YPos.NEXT,
                link=url,
            )

    return bytes(pdf.output())
