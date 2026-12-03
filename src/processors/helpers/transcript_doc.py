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


def _assign_turns_to_items(
    taken: Sequence[Mapping], turns: Sequence[Turn]
) -> Dict[int, List[Turn]]:
    """Group turns under the agenda item *active at each turn's timestamp* — the
    taken-up item with the greatest ``t_start`` not after the turn. Independent of
    agenda order (so an item taken out of order can't make windows overlap and
    duplicate turns) and of ``t_end``. A turn before the first item's start (the
    meeting's preamble) is kept under the first item rather than dropped."""
    by_item: Dict[int, List[Turn]] = {int(s["item_index"]): [] for s in taken}
    if not taken:
        return by_item
    # Items sorted by when they were actually reached. Preamble (turns before any
    # item started) belongs with the item that opened the meeting — the
    # chronologically first — not agenda item 1, which may have been reached later.
    chrono = sorted(taken, key=lambda s: int(s["t_start"]))
    first_item = int(chrono[0]["item_index"])
    for turn in turns:
        start_s = turn[0]
        active = None
        for sec in chrono:
            if int(sec["t_start"]) <= start_s:
                active = sec
            else:
                break
        item = int(active["item_index"]) if active is not None else first_item
        if turn[2]:  # non-empty body
            by_item[item].append(turn)
    return by_item


def build_structured_text(
    sections: Sequence[Mapping], turns: Sequence[Turn]
) -> Tuple[str, List[Tuple[int, int, int]]]:
    """Build the Doc body text plus the heading ranges to style.

    Returns ``(full_text, heading_ranges)`` where each heading range is
    ``(item_index, start, end)`` with ``start``/``end`` as **UTF-16 offsets within**
    ``full_text`` (0-based). The caller maps an offset ``o`` to a Docs index with
    ``1 + o`` (document body starts at index 1). Headings are emitted in agenda
    (``item_index``) order.
    """
    parts: List[str] = []
    heading_ranges: List[Tuple[int, int, int]] = []
    offset = 0

    def emit(text: str, *, heading_item: int | None = None) -> None:
        nonlocal offset
        start = offset
        parts.append(text)
        offset += _utf16_len(text)
        if heading_item is not None:
            end = start + _utf16_len(text.rstrip("\n"))
            heading_ranges.append((heading_item, start, end))

    taken = _taken_sections(sections)
    turns_by_item = _assign_turns_to_items(taken, turns)
    for sec in taken:
        emit(heading_text(sec) + "\n", heading_item=int(sec["item_index"]))
        for start_s, speaker, body in turns_by_item[int(sec["item_index"])]:
            emit(f"[{speaker}] ({format_hms(start_s)}) {body}\n")
        emit("\n")  # blank spacer between items
    return "".join(parts), heading_ranges


def _body_end_index(doc: Mapping) -> int:
    """The index just past the Doc's body content (its final newline sits at
    ``end - 1``, which can't be deleted)."""
    content = doc.get("body", {}).get("content", [])
    return content[-1].get("endIndex", 1) if content else 1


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
    full_text, heading_ranges = build_structured_text(sections, turns)
    if not heading_ranges:
        return {}

    existing = docs_service.documents().get(documentId=document_id).execute()
    end = _body_end_index(existing)

    # A bounded request set regardless of transcript length: clear, insert, one
    # blanket spacing pass over the whole body, then one heading style per agenda
    # item (so the count scales with items, not the thousands of turns a long
    # meeting has — which would risk the Docs batchUpdate size/count limits).
    requests: List[dict] = []
    if end > 2:  # there is body content beyond the final newline to clear
        requests.append(
            {"deleteContentRange": {"range": {"startIndex": 1, "endIndex": end - 1}}}
        )
    requests.append({"insertText": {"location": {"index": 1}, "text": full_text}})
    requests.append(
        {
            "updateParagraphStyle": {
                "range": {"startIndex": 1, "endIndex": 1 + _utf16_len(full_text)},
                "paragraphStyle": {
                    "spaceBelow": {"magnitude": _BODY_SPACE_BELOW_PT, "unit": "PT"},
                    "lineSpacing": _LINE_SPACING_PCT,
                },
                "fields": "spaceBelow,lineSpacing",
            }
        }
    )
    for _item, start, stop in heading_ranges:
        # namedStyleType only, applied after the blanket spacing — the spacing is
        # direct formatting and survives, so headings keep it too (harmless).
        requests.append(
            {
                "updateParagraphStyle": {
                    "range": {"startIndex": 1 + start, "endIndex": 1 + stop},
                    "paragraphStyle": {"namedStyleType": "HEADING_2"},
                    "fields": "namedStyleType",
                }
            }
        )
    docs_service.documents().batchUpdate(
        documentId=document_id, body={"requests": requests}
    ).execute()

    # Read the generated heading ids back by POSITION: the doc was just cleared and
    # rebuilt, so its heading paragraphs are exactly the ones emitted here, in the
    # same order as ``heading_ranges`` (agenda order). Matching by position rather
    # than text is robust to two agenda items sharing an identical heading line.
    ordered_items = [item for item, _s, _e in heading_ranges]
    fetched = docs_service.documents().get(documentId=document_id).execute()
    heading_ids = [
        element["paragraph"]["paragraphStyle"]["headingId"]
        for element in fetched.get("body", {}).get("content", [])
        if element.get("paragraph", {}).get("paragraphStyle", {}).get("headingId")
    ]
    # Position-based pairing is only valid when the readback has exactly the
    # headings we just created. On any mismatch (a style that failed to apply, a
    # stray heading id) refuse rather than zip a wrong/truncated mapping — the
    # caller stores nothing and the meeting keeps its video-only summary.
    if len(heading_ids) != len(ordered_items):
        raise ValueError(
            f"transcript Doc heading readback mismatch: expected "
            f"{len(ordered_items)} headings, got {len(heading_ids)}"
        )
    return dict(zip(ordered_items, heading_ids))
