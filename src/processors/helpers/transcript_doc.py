"""Structure a meeting's transcript Google Doc so each agenda item is anchorable.

A flat transcript Doc (the raw timestamped turns, as ``upload_transcript`` first
creates it) can't be deep-linked to a point in the text — a Google Doc only
exposes **heading anchors** (``#heading=h.<id>``). This rewrites the Doc into one
``HEADING_2`` per agenda item that was taken up, with that item's speaker turns
beneath it, and reports each heading's generated anchor id. The enrich stage then
links each summary section to its heading, mirroring the video "watch from here"
deep link.

The module is split so the index math is unit-testable without Google:

* :func:`parse_turns` and :func:`build_structured_text` are pure.
* :func:`structure_transcript_doc` is the only part that touches the Docs API.

Rewriting is idempotent-by-replacement: the body is cleared and rebuilt each
call. The enrich stage calls it once per meeting (gated on the stored anchors in
Redis) so a heading's id — and therefore any already-published link — stays
stable for the life of that Redis state; losing the anchors (e.g. a Redis flush)
and re-enriching rebuilds the Doc with fresh ids, which the wiki then re-renders
to match (external copies of the old link would need refreshing).
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Sequence, Tuple

from src.processors.helpers.enrich_links import format_hms
from src.processors.helpers.section_summary import NOT_TAKEN_UP

# A transcript turn header line, e.g. "[Speaker A] (0:00:19 - 0:00:26)".
_TURN_RE = re.compile(r"^\[([^\]]+)\]\s*\((\d+:\d+:\d+)\s*-\s*\d+:\d+:\d+\)\s*$")

# Reading comfort for the rebuilt transcript: a little air below each turn and
# slightly open line spacing. Headings keep the named style's own spacing.
_BODY_SPACE_BELOW_PT = 8.0
_LINE_SPACING_PCT = 115

Turn = Tuple[int, str, str]  # (start_seconds, speaker, text)


def _to_seconds(clock: str) -> int:
    h, m, s = (int(x) for x in clock.split(":"))
    return h * 3600 + m * 60 + s


def _utf16_len(text: str) -> int:
    """Length in UTF-16 code units — the unit the Docs API counts indices in, so
    a non-BMP character (emoji) advances an index by 2, not 1."""
    return len(text.encode("utf-16-le")) // 2


def parse_turns(text: str) -> List[Turn]:
    """Parse the raw transcript into ``(start_seconds, speaker, text)`` turns, in
    document order. Lines that aren't a turn header start/continue the current
    turn's body; blank lines are dropped."""
    turns: List[Turn] = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        match = _TURN_RE.match(lines[i].strip())
        if not match:
            i += 1
            continue
        speaker, start = match.group(1), match.group(2)
        body: List[str] = []
        i += 1
        while i < len(lines) and not _TURN_RE.match(lines[i].strip()):
            if lines[i].strip():
                body.append(lines[i].strip())
            i += 1
        turns.append((_to_seconds(start), speaker, " ".join(body)))
    return turns


def _taken_sections(sections: Sequence[Mapping]) -> List[Mapping]:
    """Agenda items that were taken up and carry a start timestamp — the only ones
    that get a heading (a not-reached item has no transcript to anchor to)."""
    return [
        s
        for s in sections
        if s.get("t_start") is not None and s.get("summary") != NOT_TAKEN_UP
    ]


def heading_text(section: Mapping) -> str:
    """The exact heading line for a section, e.g. ``Item 3: Public Comment (1:04)``.
    Shared by the builder and the anchor read-back so they agree on the text."""
    return (
        f"Item {section['item_index']}: {section['agenda_item']} "
        f"({format_hms(int(section['t_start']))})"
    )


def build_structured_text(
    sections: Sequence[Mapping], turns: Sequence[Turn]
) -> Tuple[str, List[Tuple[int, int, int]], List[Tuple[int, int]]]:
    """Build the Doc body text plus the ranges to style.

    Returns ``(full_text, heading_ranges, body_ranges)`` where each range is a
    ``(start, end)`` pair of **UTF-16 offsets within** ``full_text`` (0-based); a
    heading range additionally carries its ``item_index`` first:
    ``(item_index, start, end)``. The caller maps an offset ``o`` to a Docs index
    with ``1 + o`` (document body starts at index 1).
    """
    parts: List[str] = []
    heading_ranges: List[Tuple[int, int, int]] = []
    body_ranges: List[Tuple[int, int]] = []
    offset = 0

    def emit(text: str, *, body: bool = False, heading_item: int | None = None) -> None:
        nonlocal offset
        start = offset
        parts.append(text)
        offset += _utf16_len(text)
        # record the line itself (exclude its trailing newline) for styling
        line = text.rstrip("\n")
        end = start + _utf16_len(line)
        if heading_item is not None:
            heading_ranges.append((heading_item, start, end))
        elif body and line:
            body_ranges.append((start, end))

    # Partition turns by consecutive agenda-item starts: an item owns every turn
    # from its own start up to the next taken-up item's start (the last item is
    # open-ended). This never relies on t_end, so a missing/zero t_end can't make
    # an item "open-ended" and duplicate its turns across later items.
    taken = _taken_sections(sections)
    starts = [int(s["t_start"]) for s in taken]
    for i, sec in enumerate(taken):
        t0 = starts[i]
        next_start = starts[i + 1] if i + 1 < len(taken) else None
        emit(heading_text(sec) + "\n", heading_item=int(sec["item_index"]))
        for start_s, speaker, body in turns:
            if start_s >= t0 and (next_start is None or start_s < next_start):
                if body:
                    emit(f"[{speaker}] ({format_hms(start_s)}) {body}\n", body=True)
        emit("\n")  # blank spacer between items
    return "".join(parts), heading_ranges, body_ranges


def _body_end_index(doc: Mapping) -> int:
    """The index just past the Doc's body content (its final newline sits at
    ``end - 1``, which can't be deleted)."""
    content = doc.get("body", {}).get("content", [])
    return content[-1].get("endIndex", 1) if content else 1


def _paragraph_text(paragraph: Mapping) -> str:
    return "".join(
        el.get("textRun", {}).get("content", "") for el in paragraph.get("elements", [])
    )


def structure_transcript_doc(
    docs_service: Any,
    document_id: str,
    sections: Sequence[Mapping],
    transcript_text: str,
) -> Dict[int, str]:
    """Rewrite ``document_id`` into one heading per taken-up agenda item + turns,
    and return ``{item_index: heading_id}`` for the headings Docs generated.

    Everything is sent as a single ``batchUpdate`` (clear, insert, style), which
    the Docs API applies atomically — a failure leaves the Doc unchanged.
    """
    turns = parse_turns(transcript_text)
    full_text, heading_ranges, body_ranges = build_structured_text(sections, turns)
    if not heading_ranges:
        return {}

    existing = docs_service.documents().get(documentId=document_id).execute()
    end = _body_end_index(existing)

    requests: List[dict] = []
    if end > 2:  # there is body content beyond the final newline to clear
        requests.append(
            {"deleteContentRange": {"range": {"startIndex": 1, "endIndex": end - 1}}}
        )
    requests.append({"insertText": {"location": {"index": 1}, "text": full_text}})
    for _item, start, stop in heading_ranges:
        requests.append(
            {
                "updateParagraphStyle": {
                    "range": {"startIndex": 1 + start, "endIndex": 1 + stop},
                    "paragraphStyle": {"namedStyleType": "HEADING_2"},
                    "fields": "namedStyleType",
                }
            }
        )
    for start, stop in body_ranges:
        requests.append(
            {
                "updateParagraphStyle": {
                    "range": {"startIndex": 1 + start, "endIndex": 1 + stop},
                    "paragraphStyle": {
                        "spaceBelow": {"magnitude": _BODY_SPACE_BELOW_PT, "unit": "PT"},
                        "lineSpacing": _LINE_SPACING_PCT,
                    },
                    "fields": "spaceBelow,lineSpacing",
                }
            }
        )
    docs_service.documents().batchUpdate(
        documentId=document_id, body={"requests": requests}
    ).execute()

    # Read the generated heading ids back, matching each heading paragraph by its
    # exact text to the agenda item that produced it.
    text_to_item = {
        heading_text(s): int(s["item_index"]) for s in _taken_sections(sections)
    }
    fetched = docs_service.documents().get(documentId=document_id).execute()
    anchors: Dict[int, str] = {}
    for element in fetched.get("body", {}).get("content", []):
        paragraph = element.get("paragraph")
        if not paragraph:
            continue
        heading_id = paragraph.get("paragraphStyle", {}).get("headingId")
        if not heading_id:
            continue
        item = text_to_item.get(_paragraph_text(paragraph).strip())
        if item is not None:
            anchors[item] = heading_id
    return anchors
