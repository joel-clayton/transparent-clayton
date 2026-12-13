"""The MediaWiki (wikitext) emitter: page model → wikitext.

This is the existing wiki rendering, lifted out of ``WikiUpdater`` so it is a pure
function of the backend-agnostic :mod:`page_model` (no Redis, no pywikibot I/O). It
produces exactly the same wikitext as before — ``WikiUpdater`` now gathers the data,
builds a :class:`~page_model.MeetingContent`, and calls :func:`render_meeting_section`.
"""

from __future__ import annotations

import re
from typing import Any, List, Mapping

from pywikibot.textlib import Section

from src.processors.constants import (
    WIKI_AI_SECTION,
    WIKI_AI_SECTION_TITLE,
    WIKI_MTG_CANCELLED,
    WIKI_MTG_SECTION_TITLE,
    WIKI_MTG_TABLE_CLOSE,
    WIKI_MTG_TABLE_DATA,
    WIKI_MTG_TABLE_OPEN,
    WIKI_NO_AUDIO_INTRO,
    WIKI_NO_AUDIO_NOTE,
    WIKI_NO_AUDIO_SECTION_TITLE,
    WIKI_NO_MATERIALS_EMPTY,
    WIKI_NO_MATERIALS_INTRO,
)
from src.processors.rendering.page_model import (
    AssetLink,
    MeetingContent,
    TransparencyContent,
    build_asset_links,
    humanize_meeting_key,
)
from src.util import (
    get_date_or_datetime_string_from_string,
    get_date_string_from_string,
    get_datetime_string_from_string,
)

_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*$")
_MD_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
# Inline Markdown link ``[label](url)`` -> MediaWiki external link ``[url label]``.
# The enrich stage emits per-section "watch from here" deep links this way; without
# conversion they would render as literal ``[label](url)`` text on the wiki. The URL
# must carry an http(s) scheme, so a non-link ``[text](parenthetical)`` in summary
# prose (e.g. an aside like ``[A](Resolution 24-15)``) is left untouched rather than
# rewritten into a broken external link.
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)]+)\)")


def markdown_to_mediawiki(text: str) -> str:
    """Convert the small Markdown subset the section summaries emit — ATX headings
    (``## Item N: ...``), ``**bold**`` and inline ``[label](url)`` links — to
    MediaWiki markup (``=== ... ===``, ``'''bold'''`` and ``[url label]``). Without
    this the wiki shows the literal ``##``/``**``/``[...](...)`` (and ``#`` at line
    start is a MediaWiki ordered-list marker, so it mis-renders). The AI summary sits
    under a level-3 (``===``) section header, so a Markdown ``##`` item heading maps
    to level 4 (``====``) to nest beneath it rather than render as a sibling.
    Non-heading lines pass through with inline links and bold converted."""
    out: list[str] = []
    for line in text.splitlines():
        m = _MD_HEADING_RE.match(line)
        if m:
            eq = "=" * min(len(m.group(1)) + 2, 6)
            out.append(f"{eq} {m.group(2).strip()} {eq}")
        else:
            line = _MD_LINK_RE.sub(r"[\2 \1]", line)
            out.append(_MD_BOLD_RE.sub(r"'''\1'''", line))
    return "\n".join(out)


def render_asset_cells(assets: List[AssetLink]) -> str:
    """The ` || `-joined wikitable cells (``[url label]``) for a meeting's assets."""
    return " || ".join(f"[{a.url} {a.label}]" for a in assets)


def render_meeting_table_row(
    meeting_details: Mapping[str, Any],
    video_backups: list[str],
    doc_links: Mapping[str, str] | None = None,
) -> str:
    """Build the ` || `-joined wikitable cells from whichever assets exist.

    Thin wrapper kept for callers/tests: resolves the neutral asset links
    (:func:`~page_model.build_asset_links`), then formats them as wikitext cells.
    """
    return render_asset_cells(
        build_asset_links(meeting_details, video_backups, doc_links)
    )


def _ai_summary_text(content: MeetingContent) -> str:
    """The AI-summary body for the wiki: convert a Markdown ``.md`` summary to MediaWiki
    markup, pass a legacy ``.txt`` through unchanged, and fall back to ``TBD``."""
    if content.summary_text is None:
        return "TBD"
    if content.summary_is_markdown:
        return markdown_to_mediawiki(content.summary_text)
    return content.summary_text


def render_meeting_section(content: MeetingContent) -> List[Section]:
    """Render one meeting as MediaWiki sections (the date section, plus an AI-summary
    subsection when a transcript exists). Pure: a function of ``content`` only."""
    title = WIKI_MTG_SECTION_TITLE.format(meeting_key=content.display_header)
    # For types that hold distinct events (General: Town Halls, etc.), show the
    # meeting's own name under the date heading, above whatever follows.
    name_prefix = (
        f"\n'''{content.meeting_name}'''\n"
        if (content.show_name and content.meeting_name)
        else ""
    )
    # A cancelled meeting reads "Cancelled" instead of an asset table (there were no
    # proceedings), and gets no AI-summary section. The city's cancellation notice is
    # still linked when one was published.
    if content.cancelled:
        notice_links = render_asset_cells(content.assets)
        marker = WIKI_MTG_CANCELLED.strip()
        body = f"{marker} — {notice_links}" if notice_links else marker
        return [Section(title=title, content=f"{name_prefix}\n{body}\n")]

    table_data = render_asset_cells(content.assets)
    section_content = name_prefix + " ".join(
        [
            WIKI_MTG_TABLE_OPEN,
            WIKI_MTG_TABLE_DATA.format(table_data=table_data),
            WIKI_MTG_TABLE_CLOSE,
        ]
    )
    # A no-usable-audio meeting keeps its video row but gets a note explaining the
    # missing transcript (and no AI-summary section follows, since it has no transcript).
    if content.no_audio:
        section_content += WIKI_NO_AUDIO_NOTE
    sections = [Section(title=title, content=section_content)]

    # Only meetings with a transcript get an AI-summary section.
    if content.transcript_link:
        sections.append(
            Section(
                title=WIKI_AI_SECTION_TITLE,
                content=WIKI_AI_SECTION.format(
                    ai_summary_text=_ai_summary_text(content),
                    transcript_link=content.transcript_link,
                ),
            )
        )
    return sections


def _no_materials_rows(entries: list[tuple[str, str]]) -> str:
    return "\n".join(
        f"* {humanize_meeting_key(key)} — {display}"
        for display, key in sorted(entries, key=lambda entry: entry[1], reverse=True)
    )


def render_no_materials_page(
    entries: list[tuple[str, str]],
    no_audio_entries: list[tuple[str, str]] | None = None,
) -> str:
    """Build the transparency page body from (meeting-type display, key) entries.

    One combined page across all meeting types; each row is labelled with its type so
    a City Council and a Planning Commission meeting on the same date are
    distinguishable. ``entries`` are meetings with no published materials at all;
    ``no_audio_entries`` are meetings published with video but no usable audio,
    rendered in their own section.
    """
    no_audio_entries = no_audio_entries or []
    if not entries and not no_audio_entries:
        return WIKI_NO_MATERIALS_EMPTY
    blocks: list[str] = []
    if entries:
        blocks.append(f"{WIKI_NO_MATERIALS_INTRO}\n\n{_no_materials_rows(entries)}")
    if no_audio_entries:
        blocks.append(
            f"{WIKI_NO_AUDIO_SECTION_TITLE}\n{WIKI_NO_AUDIO_INTRO}\n\n"
            f"{_no_materials_rows(no_audio_entries)}"
        )
    return "\n\n".join(blocks) + "\n"


def render_transparency_page(content: TransparencyContent) -> str:
    """Render the transparency page from the neutral :class:`TransparencyContent`."""
    return render_no_materials_page(content.entries, content.no_audio_entries)


def remove_section_by_date(text: str, meeting_key: str) -> tuple[str, bool]:
    """Remove the level-2 date section (and its subsections) for ``meeting_key`` from
    wiki page ``text``. Returns ``(new_text, removed?)``.

    Matches the section whose heading date equals ``meeting_key`` — as either the
    date-only or the date+time normalization, since the heading may carry a time only
    when there were same-day meetings.
    """
    forms = {
        f
        for f in (
            get_date_string_from_string(meeting_key),
            get_datetime_string_from_string(meeting_key),
        )
        if f
    }
    for match in re.finditer(r"(?m)^==\s*([^=].*?)\s*==\s*$", text):
        header = match.group(1)
        if get_date_or_datetime_string_from_string(header) in forms:
            pattern = re.compile(
                r"^==\s*" + re.escape(header) + r"\s*==.*?(?=^==[^=]|\Z)",
                re.S | re.M,
            )
            new_text, count = pattern.subn("", text, count=1)
            if count:
                return new_text, True
    return text, False


def insert_sections_in_date_order(
    current_sections: List[Section],
    new_section_group: List[Section],
    new_section_key: str,
) -> List[Section]:
    """Insert ``new_section_group`` into ``current_sections`` in descending date order
    (newest first).

    ``new_section_key`` and the existing section titles are compared as the same
    internal date string (``get_date_or_datetime_string_from_string``), so a re-added
    older date lands in its chronological slot rather than at the top.
    """
    dates = [
        get_date_or_datetime_string_from_string(s.title)
        for s in current_sections
        if get_date_or_datetime_string_from_string(s.title)
    ]
    dates.append(new_section_key)
    dates = sorted(dates, reverse=True)

    # If the new date is the oldest, it goes at the end; otherwise it goes just before
    # the next-oldest date's section.
    if dates.index(new_section_key) + 1 == len(dates):
        return current_sections + new_section_group
    next_date = dates[dates.index(new_section_key) + 1]
    first_index = next(
        (
            i
            for i, x in enumerate(current_sections)
            if get_date_or_datetime_string_from_string(x.title) == next_date
        ),
        None,
    )
    return (
        current_sections[:first_index]
        + new_section_group
        + current_sections[first_index:]
    )
