"""The backend-agnostic page model: canonical meeting data → neutral renderable
content, with no knowledge of MediaWiki, Markdown, or any publishing backend.

An emitter (``wikitext``, and the Markdown emitter in Slice 2) consumes this model
and decides the layout for its target. Keeping the model neutral is the whole point
of the seam: the asset ordering, the "show the event name" rule, the no-audio note,
and the AI-summary source are decided here *once* so both backends agree, and only
the surface syntax differs per emitter.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, List, Mapping, Tuple

from src.constants import (
    DATE_FORMAT,
    DATETIME_FORMAT,
    NATURAL_DATE_FORMAT,
    NATURAL_DATETIME_FORMAT,
)


@dataclass
class AssetLink:
    """One linked asset for a meeting (label + URL), already resolved to its durable
    destination where one exists. Order is significant and set by
    :func:`build_asset_links`; each emitter formats the link its own way
    (``[url label]`` for wikitext, ``[label](url)`` for Markdown)."""

    label: str
    url: str


@dataclass
class MeetingContent:
    """Everything an emitter needs to render one meeting, and nothing backend-specific.

    ``display_header`` is the humanized date/datetime heading (the caller resolves the
    same-day-disambiguation rule, which depends on the whole run's keys). ``summary_text``
    is the *raw* on-disk summary; ``summary_is_markdown`` says whether it came from a
    ``.md`` (convert per backend) or a legacy ``.txt`` (pass through). The AI-summary
    block is rendered only when ``transcript_link`` is set.
    """

    key: str
    display_header: str
    meeting_name: str = ""
    show_name: bool = False
    cancelled: bool = False
    no_audio: bool = False
    assets: List[AssetLink] = field(default_factory=list)
    summary_text: str | None = None
    summary_is_markdown: bool = False
    transcript_link: str | None = None
    keywords: List[str] = field(default_factory=list)


@dataclass
class TransparencyContent:
    """The combined transparency page: meetings posted with no materials, and meetings
    with video but no usable audio. Each entry is ``(meeting-type display name, key)``."""

    entries: List[Tuple[str, str]] = field(default_factory=list)
    no_audio_entries: List[Tuple[str, str]] = field(default_factory=list)


MAX_KEYWORD_TAGS = 8
MAX_KEYWORD_LENGTH = 40


def aggregate_keywords(sections: Any, limit: int = MAX_KEYWORD_TAGS) -> List[str]:
    """Per-meeting keyword set from section dicts (``{"keywords": [...]}``).

    Whitespace-normalized, case-folded for dedupe (first-seen display form kept),
    empties / non-strings / overlong junk dropped, ranked by how many sections use
    the keyword (ties keep first-seen order), capped at ``limit``. Never raises on
    malformed input."""
    if not isinstance(sections, list):
        return []
    counts: dict[str, int] = {}
    display: dict[str, str] = {}
    for section in sections:
        kws = section.get("keywords") if isinstance(section, dict) else None
        if not isinstance(kws, list):
            continue
        for kw in kws:
            if not isinstance(kw, str):
                continue
            text = " ".join(kw.split())
            if not text or len(text) > MAX_KEYWORD_LENGTH:
                continue
            folded = text.casefold()
            display.setdefault(folded, text)
            counts[folded] = counts.get(folded, 0) + 1
    ranked = sorted(counts, key=lambda k: -counts[k])  # stable: ties first-seen
    return [display[k] for k in ranked[:limit]]


def humanize_meeting_key(key: str) -> str:
    """Render a meeting key ('2026-06-03 07_00 PM' or '2026-06-03') for display."""
    for fmt, out in (
        (DATETIME_FORMAT, NATURAL_DATETIME_FORMAT),
        (DATE_FORMAT, NATURAL_DATE_FORMAT),
    ):
        try:
            return datetime.strptime(key, fmt).strftime(out)
        except ValueError:
            continue
    return key


def build_asset_links(
    meeting_details: Mapping[str, Any],
    video_backups: list[str],
    doc_links: Mapping[str, str] | None = None,
) -> List[AssetLink]:
    """The ordered asset links for a meeting, from whichever assets exist.

    Only present assets get a link, so a docs-only meeting renders cleanly with no
    empty Video/Transcript entries. When a durable archived link exists for a document
    (``doc_links`` keyed by label), it is used in place of the expiring CivicClerk
    source URL. Ordering — Agenda, Video, Agenda Packet, minutes/supplemental, Transcript,
    Video Backup(s) — is the row order both backends share.
    """
    links = dict(doc_links or {})
    out: List[AssetLink] = []
    agenda = meeting_details.get("agenda")
    agenda_packet = meeting_details.get("agenda_packet")
    durable_packet = links.get("Agenda Packet")
    if agenda:
        # Agenda and Agenda Packet are the same file in CivicClerk; prefer the
        # durable copy for the Agenda link too when they match.
        agenda_link = durable_packet if agenda == agenda_packet else None
        out.append(AssetLink("Agenda", agenda_link or agenda))
    video = meeting_details.get("video")
    if video:
        out.append(AssetLink("Video", video))
    if agenda_packet:
        out.append(AssetLink("Agenda Packet", durable_packet or agenda_packet))
    for name, url in (
        meeting_details.get("minutes_and_supplemental_materials") or {}
    ).items():
        durable = links.get(name) or url
        if durable:
            out.append(AssetLink(name, durable))
    transcript = meeting_details.get("transcript_link")
    if transcript:
        out.append(AssetLink("Transcript", transcript))
    for i, link in enumerate(video_backups, start=1):
        label = "Video Backup" if i == 1 else f"Video Backup part {i}"
        out.append(AssetLink(label, link))
    return out
