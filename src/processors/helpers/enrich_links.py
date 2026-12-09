"""Deep-link assembly for the enrich stage.

Pure, model-free helpers that turn a meeting's canonical ``sections.json`` into the
publishable wiki ``.md`` with a per-section "watch from here" deep link into the
backup video. Kept separate from the Enricher processor so the link formatting is
unit-testable without Redis or disk.

The links are additive and best-effort: a section with no usable timestamp, or a
meeting with no (single-part) video, simply renders without a link — the summary
prose is never withheld. Markdown link syntax (``[label](url)``) is used because the
wiki already converts it to MediaWiki external-link markup (see
``update_wiki._markdown_to_mediawiki``); the ``.md`` also stays readable on its own.
"""

from __future__ import annotations

from typing import List, Mapping, Optional, Sequence, Tuple

from src.processors.helpers.section_summary import NOT_TAKEN_UP

# One uploaded backup-video part: its URL and playback length in seconds (``None`` when
# the duration hasn't been captured yet). Ordered lists of these drive multi-part links.
VideoPart = Tuple[str, Optional[float]]

# Labels for the per-section deep links; also human cues in the raw .md.
_WATCH = "▶ Watch from"
_READ = "📄 Read transcript"


def format_hms(seconds: int) -> str:
    """Seconds → compact clock label: ``0:19``, ``41:08``, ``1:02:03`` (hours only
    when present). Used for the link label, not the URL offset."""
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def youtube_at(video_url: str, t_start: int) -> str:
    """A YouTube watch URL with a start offset. The backup links already carry a
    ``?v=`` query, so the offset is appended with ``&t=<n>s`` (the form YouTube
    honours for a deep link into a single video)."""
    sep = "&" if "?" in video_url else "?"
    return f"{video_url}{sep}t={int(t_start)}s"


def video_deep_link(parts: Sequence[VideoPart], t_start: int) -> Optional[str]:
    """A YouTube deep link to meeting-global second ``t_start`` across a possibly
    multi-part recording.

    ``parts`` is the ordered ``(url, duration_seconds | None)`` per uploaded part. A
    single-part meeting is just ``youtube_at(url, t_start)``; a multi-part one walks the
    cumulative part durations to find the containing part and the local offset within
    it (the transcript ``t_start`` is one meeting-wide timeline — audio is extracted
    from the whole recording — and the parts are contiguous segments of it). Returns
    ``None`` when there are no parts, or when a part *before* the target has no captured
    duration (so the offset can't be located) — the caller then omits the per-item link.
    The final part needs no duration: any offset at or past the last boundary lands in
    it."""
    if not parts or t_start is None or t_start < 0:
        return None
    if len(parts) == 1:
        return youtube_at(parts[0][0], int(t_start))
    cumulative = 0.0
    for index, (url, duration) in enumerate(parts):
        if index == len(parts) - 1:
            return youtube_at(url, int(t_start - cumulative))
        if duration is None:
            return None
        if t_start < cumulative + duration:
            return youtube_at(url, int(t_start - cumulative))
        cumulative += duration
    return None


def build_item_video_links(
    parts: Sequence[VideoPart], sections: List[Mapping]
) -> Mapping[int, str]:
    """``{item_index: video deep link}`` for each *taken* section with a timestamp, via
    :func:`video_deep_link`. The one place this section→link mapping lives, so the wiki
    summary (enrich) and the PDF can't drift: both skip items never taken up and omit any
    item :func:`video_deep_link` can't place (e.g. a multi-part meeting missing a
    duration)."""
    links: dict[int, str] = {}
    for section in sections:
        item = section.get("item_index")
        t_start = section.get("t_start")
        if item is None or t_start is None:
            continue
        if section.get("summary") == NOT_TAKEN_UP:
            continue
        link = video_deep_link(parts, int(t_start))
        if link:
            links[int(item)] = link
    return links


def _section_block(
    section: Mapping,
    video_url: str | None = None,
    transcript_links: Mapping[int, str] | None = None,
    video_links: Mapping[int, str] | None = None,
) -> str:
    """One section's ``.md`` block: the same ``## Item N: Title`` heading the summary
    stage emits, up to two stacked deep-link lines (watch-the-video, read-the-
    transcript), the summary prose, and keywords. Mirrors
    ``RagIndexer._assemble_markdown`` so the wiki parses it identically."""
    number = section["item_index"]
    title = section["agenda_item"]
    summary = section["summary"]
    lines = [f"## Item {number}: {title}", ""]

    # No link for an item that was never reached: its timestamp is just where the
    # meeting moved past it, and there is no transcript span to anchor to —
    # pointing a viewer/reader there is misleading.
    taken = summary != NOT_TAKEN_UP
    t_start = section.get("t_start")
    link_lines = []
    # Prefer an explicit per-item video deep link (multi-part aware, already carries its
    # own offset); fall back to the single whole-meeting ``video_url`` + offset for a
    # single-part meeting constructed the old way.
    watch_url = (video_links or {}).get(number)
    if watch_url is None and video_url and t_start is not None:
        watch_url = youtube_at(video_url, t_start)
    if taken and watch_url and t_start is not None:
        label = f"{_WATCH} {format_hms(t_start)}"
        link_lines.append(f"[{label}]({watch_url})")
    transcript_url = (transcript_links or {}).get(number)
    if taken and transcript_url:
        link_lines.append(f"[{_READ}]({transcript_url})")
    if link_lines:
        # Stacked (one link per line), then a blank line before the prose.
        lines += link_lines + [""]

    lines.append(summary)
    keywords = section.get("keywords") or []
    if keywords:
        lines += ["", f"**Keywords:** {', '.join(keywords)}"]
    return "\n".join(lines)


def assemble_enriched_markdown(
    sections: List[Mapping],
    video_url: str | None = None,
    transcript_links: Mapping[int, str] | None = None,
    video_links: Mapping[int, str] | None = None,
) -> str:
    """Stitch ``sections.json`` sections into the enriched wiki ``.md``. With no video
    and no ``transcript_links`` this is byte-identical to the summary stage's base
    ``.md`` (the enrichment is purely additive), so an un-enrichable meeting loses
    nothing. ``transcript_links`` maps an ``item_index`` to that section's transcript-Doc
    deep link; ``video_links`` maps an ``item_index`` to that section's video deep link
    (used for multi-part meetings, where each item resolves to a different part+offset).
    ``video_url`` remains for the single-part case where one whole-meeting URL + the
    section offset suffice."""
    return (
        "\n\n".join(
            _section_block(s, video_url, transcript_links, video_links)
            for s in sections
        )
        + "\n"
    )
