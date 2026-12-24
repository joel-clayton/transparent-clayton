"""The Markdown (Zensical / MkDocs) emitter: page model → Markdown.

The second backend of the TRA-161 M1 seam. It consumes the same backend-agnostic
:mod:`page_model` the wikitext emitter does, so both backends agree on asset
ordering, the no-audio note, the "show the event name" rule, and the AI-summary
source — only the surface syntax and the page *organization* differ. MediaWiki
appends a ``== date ==`` section onto a shared year page; the static site writes
one standalone Markdown file per meeting plus generated index pages, linked into a
deterministic, stable URL tree.

Pure functions only: no Redis, no disk, no network. The publisher
(:mod:`src.processors.update_static_site`) gathers the data and decides *where*
each rendered string is written.
"""

from __future__ import annotations

import datetime
import re
from typing import List, Tuple

from src.processors.rendering.page_model import (
    AssetLink,
    MeetingContent,
    TransparencyContent,
    humanize_meeting_key,
)

# --- URL / path scheme -------------------------------------------------------
# A meeting lives at ``meetings/<type-slug>/<year>/<key-slug>.md``, which MkDocs
# serves at ``/meetings/<type-slug>/<year>/<key-slug>/``. The scheme is
# deterministic and stable: it is a pure function of the meeting type and the
# meeting key, so the same meeting always renders to the same URL (M5 can map old
# MediaWiki URLs onto it with static redirects).

_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")


def slugify(text: str) -> str:
    """Lowercase, collapse any run of non-alphanumerics to a single hyphen, and
    trim leading/trailing hyphens. Deterministic and filesystem/URL safe.

    Meeting keys ('2026-05-08 07_00 PM') become '2026-05-08-07-00-pm'; type display
    names ('City Council') become 'city-council'. Distinct keys never collide
    because the date and time digits are preserved in order.
    """
    return _SLUG_STRIP_RE.sub("-", text.lower()).strip("-")


def meeting_rel_path(type_slug: str, year: str, key: str) -> str:
    """The meeting page's path relative to the docs root (POSIX, forward slashes),
    e.g. ``meetings/city-council/2026/2026-05-08-07-00-pm.md``."""
    return f"meetings/{type_slug}/{year}/{slugify(key)}.md"


# --- inline helpers ----------------------------------------------------------

_MD_ESCAPE_RE = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>])")
_MD_HEADING_RE = re.compile(r"^(#{1,6})(\s+\S.*)$")


def shift_headings(text: str, by: int = 1) -> str:
    """Demote every ATX heading in ``text`` by ``by`` levels (capped at 6). The
    section summaries emit their items as ``##`` headings; on a meeting page those
    sit beneath the ``## AI Summary`` heading, so shifting them one level keeps the
    page outline nested (mirroring the wikitext emitter, which bumps the same ``##``
    to ``====`` under its level-3 AI-summary header). Non-heading lines are left
    untouched."""
    out: List[str] = []
    for line in text.splitlines():
        m = _MD_HEADING_RE.match(line)
        if m:
            level = min(len(m.group(1)) + by, 6)
            out.append("#" * level + m.group(2))
        else:
            out.append(line)
    return "\n".join(out)


def escape_inline(text: str) -> str:
    """Escape Markdown control characters in a plain string used as link text or a
    heading, so a meeting name or label containing ``*`` / ``[`` / ``|`` renders
    literally rather than as markup."""
    return _MD_ESCAPE_RE.sub(r"\\\1", text)


def render_asset_item(asset: AssetLink) -> str:
    """One asset as a Markdown list item: ``- [label](url)``."""
    return f"- [{escape_inline(asset.label)}]({asset.url})"


def render_asset_list(assets: List[AssetLink]) -> str:
    """The meeting's assets as a Markdown bullet list (one link per line)."""
    return "\n".join(render_asset_item(a) for a in assets)


def _ai_summary_body(content: MeetingContent) -> str:
    """The AI-summary body for Markdown: a ``.md`` summary is already Markdown and
    passes through verbatim; a legacy ``.txt`` is prose, emitted as-is; a missing
    summary falls back to ``TBD`` (matching the wiki)."""
    if content.summary_text is None:
        return "_TBD_"
    if content.summary_is_markdown:
        # Nest the summary's own headings under the page's "## AI Summary" h2.
        return shift_headings(content.summary_text, by=1)
    return content.summary_text


# --- page renderers ----------------------------------------------------------


def _yaml_dq(text: str) -> str:
    """Escape ``text`` for a double-quoted YAML scalar."""
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _front_matter(
    title: str, tags: List[str] | None = None, date: str | None = None
) -> str:
    """A minimal YAML front-matter block. The title drives the page ``<h1>`` and the
    nav label, so it is not repeated as a Markdown heading in the body. ``tags``, when
    given, feeds Material's ``tags`` plugin (the tags index at ``/tags/``); omitting it
    leaves the page untagged (index/transparency pages carry no tags). ``date`` (ISO
    ``YYYY-MM-DD``), when given, is what mkdocs-rss-plugin reads for the feed."""
    lines = [f'title: "{_yaml_dq(title)}"']
    if date:
        lines.append(f"date: {date}")
    if tags:
        lines.append("tags:")
        lines.extend(f'  - "{_yaml_dq(tag)}"' for tag in tags)
    return "---\n" + "\n".join(lines) + "\n---\n"


def _meeting_tags(
    key: str, type_display: str, keywords: List[str] | None = None
) -> List[str]:
    """The tag set for a meeting page: its type, its year when the key starts
    with a four-digit year (every CivicClerk key does — ``YYYY-MM-DD ...``), then
    any LLM keyword tags (deduped against the earlier tags)."""
    tags = [type_display]
    year = key[:4]
    if year.isdigit():
        tags.append(year)
    seen = {t.casefold() for t in tags}
    for kw in keywords or []:
        if kw.casefold() not in seen:
            seen.add(kw.casefold())
            tags.append(kw)
    return tags


def _meeting_date(key: str) -> str | None:
    """The ISO date from a key's leading ``YYYY-MM-DD``, or None if absent/invalid."""
    try:
        return datetime.date.fromisoformat(key[:10]).isoformat()
    except ValueError:
        return None


def render_meeting_page(content: MeetingContent, *, type_display: str) -> str:
    """Render one meeting as a standalone Markdown page.

    Mirrors the wikitext emitter's decisions: a cancelled meeting shows a
    ``Cancelled`` note and any cancellation-notice links but no materials list and
    no AI summary; a no-audio meeting keeps its materials and gets the explanatory
    note but no AI summary; the AI-summary section renders only when a transcript
    exists.
    """
    title = f"{type_display} — {content.display_header}"
    tags = _meeting_tags(content.key, type_display, content.keywords)
    parts: List[str] = [
        _front_matter(title, tags, _meeting_date(content.key)),
        f"# {escape_inline(title)}\n",
    ]

    if content.show_name and content.meeting_name:
        parts.append(f"**{escape_inline(content.meeting_name)}**\n")

    if content.cancelled:
        if content.assets:
            parts.append("**Cancelled**\n")
            parts.append("## Notice\n")
            parts.append(render_asset_list(content.assets) + "\n")
        else:
            parts.append("**Cancelled**\n")
        return "\n".join(parts)

    parts.append("## Materials\n")
    if content.assets:
        parts.append(render_asset_list(content.assets) + "\n")
    else:
        parts.append("_No published materials._\n")

    if content.no_audio:
        parts.append(
            "!!! note\n"
            "    This meeting was recorded but had no usable spoken audio, so no "
            "transcript or AI summary is available.\n"
        )

    if content.transcript_link:
        parts.append("## AI Summary\n")
        parts.append(_ai_summary_body(content) + "\n")
        parts.append(f"[View the full transcript]({content.transcript_link})\n")

    return "\n".join(parts)


def _meeting_list(items: List[Tuple[str, str]]) -> str:
    """A newest-first bullet list of links from ``(display, relative-url)`` pairs."""
    return "\n".join(f"- [{escape_inline(display)}]({url})" for display, url in items)


def render_year_index(
    type_display: str, year: str, meetings: List[Tuple[str, str]]
) -> str:
    """The per-type/per-year index: one entry per meeting, newest first. ``meetings``
    is ``(display header, link relative to this index)`` already in display order."""
    title = f"{type_display} Meetings — {year}"
    body = _meeting_list(meetings) if meetings else "_No meetings._"
    return f"{_front_matter(title)}# {escape_inline(title)}\n\n{body}\n"


def render_type_index(type_display: str, years: List[Tuple[str, str]]) -> str:
    """The per-type landing page: one entry per year (newest first). ``years`` is
    ``(year, link relative to this index)``."""
    title = f"{type_display} Meetings"
    body = _meeting_list(years) if years else "_No meetings._"
    return f"{_front_matter(title)}# {escape_inline(title)}\n\n{body}\n"


def render_meetings_index(types: List[Tuple[str, str]]) -> str:
    """The meetings root: one entry per meeting type. ``types`` is
    ``(display name, link relative to this index)``."""
    title = "Meetings"
    body = _meeting_list(types) if types else "_No meetings yet._"
    return f"{_front_matter(title)}# {escape_inline(title)}\n\n{body}\n"


def _transparency_rows(entries: List[Tuple[str, str]]) -> str:
    return "\n".join(
        f"- {escape_inline(display)} — {escape_inline(humanize_meeting_key(key))}"
        for display, key in sorted(entries, key=lambda e: e[1], reverse=True)
    )


def render_transparency_page(content: TransparencyContent) -> str:
    """The combined transparency page in Markdown, mirroring the wiki's one.

    Meetings posted with no materials, then (in their own section) meetings posted
    with video but no usable audio. Each row carries its meeting type so same-date
    meetings of different bodies stay distinguishable.
    """
    title = "Meetings Without Published Materials"
    blocks: List[str] = [f"{_front_matter(title)}# {escape_inline(title)}\n"]
    if not content.entries and not content.no_audio_entries:
        blocks.append("_Every published meeting currently has materials available._\n")
        return "\n".join(blocks)
    if content.entries:
        blocks.append(
            "These meetings were posted by the city with no published materials.\n"
        )
        blocks.append(_transparency_rows(content.entries) + "\n")
    if content.no_audio_entries:
        blocks.append("## Recorded, No Usable Audio\n")
        blocks.append(
            "These meetings were recorded but had no usable spoken audio, so no "
            "transcript or AI summary is available.\n"
        )
        blocks.append(_transparency_rows(content.no_audio_entries) + "\n")
    return "\n".join(blocks)
