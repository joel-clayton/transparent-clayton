import unittest

from src.processors.helpers.section_summary import NOT_TAKEN_UP
from src.processors.helpers.transcript_doc import (
    build_structured_text,
    heading_text,
    parse_turns,
    structure_transcript_doc,
)

TRANSCRIPT = (
    "[Speaker A] (0:00:19 - 0:00:26)\n"
    "Call this meeting to order.\n"
    "\n"
    "[Speaker B] (0:00:30 - 0:00:35)\n"
    "Public comment begins.\n"
    "\n"
    "[Speaker C] (0:20:00 - 0:20:10)\n"
    "On the consent calendar.\n"
)


def _section(index, title, t_start, t_end, summary="x"):
    return {
        "item_index": index,
        "agenda_item": title,
        "summary": summary,
        "t_start": t_start,
        "t_end": t_end,
    }


SECTIONS = [
    _section(1, "Call to Order", 19, 30),
    _section(3, "Public Comment", 30, 1200),
    _section(7, "Public Hearings", 1200, 1200, summary=NOT_TAKEN_UP),
    _section(9, "Adjournment", 1200, 1200),
]


class TestParseTurns(unittest.TestCase):
    def test_parses_start_speaker_and_body(self):
        turns = parse_turns(TRANSCRIPT)
        self.assertEqual(turns[0], (19, "Speaker A", "Call this meeting to order."))
        self.assertEqual(turns[1][0], 30)
        self.assertEqual(len(turns), 3)

    def test_ignores_non_turn_lines(self):
        self.assertEqual(parse_turns("preamble with no header\n"), [])


class TestBuildStructuredText(unittest.TestCase):
    def test_heading_per_taken_up_item_only(self):
        _text, headings = build_structured_text(SECTIONS, parse_turns(TRANSCRIPT))
        items = [h[0] for h in headings]
        # item 7 (not taken up) is skipped; 1, 3, 9 get headings
        self.assertEqual(items, [1, 3, 9])

    def test_heading_offsets_land_exactly_on_the_heading_text(self):
        text, headings = build_structured_text(SECTIONS, parse_turns(TRANSCRIPT))
        enc = text.encode("utf-16-le")
        for item, start, end in headings:
            seg = enc[start * 2 : end * 2].decode("utf-16-le")
            sec = next(s for s in SECTIONS if s["item_index"] == item)
            self.assertEqual(seg, heading_text(sec))

    def test_missing_t_end_does_not_duplicate_turns(self):
        # Grouping uses the item active at each turn's timestamp, not t_end, so a
        # section with no t_end cannot swallow later items' turns.
        sections = [
            {"item_index": 1, "agenda_item": "A", "summary": "x", "t_start": 0},
            {"item_index": 2, "agenda_item": "B", "summary": "x", "t_start": 100},
        ]
        turns = [(50, "S", "early"), (150, "S", "late")]
        text, _h = build_structured_text(sections, turns)
        self.assertEqual(text.count("early"), 1)
        self.assertEqual(text.count("late"), 1)
        self.assertLess(text.index("A"), text.index("early"))
        self.assertLess(text.index("early"), text.index("B"))
        self.assertLess(text.index("B"), text.index("late"))

    def test_out_of_order_items_do_not_duplicate_turns(self):
        # Agenda order (item_index) != chronological order: item 9 was taken before
        # item 7. A turn must land under exactly one item (the one active then).
        sections = [
            {"item_index": 1, "agenda_item": "A", "summary": "x", "t_start": 0},
            {"item_index": 7, "agenda_item": "G", "summary": "x", "t_start": 200},
            {"item_index": 9, "agenda_item": "Z", "summary": "x", "t_start": 100},
        ]
        turns = [(150, "S", "midturn")]  # falls in item 9's active window (100..200)
        text, _h = build_structured_text(sections, turns)
        self.assertEqual(text.count("midturn"), 1)  # not duplicated across items
        # headings are in agenda order (1, 7, 9); the turn sits under item 9 (Z)
        self.assertLess(text.index("G"), text.index("Z"))
        self.assertLess(text.index("Z"), text.index("midturn"))

    def test_preamble_before_first_item_is_kept_under_the_first_item(self):
        sections = [
            {"item_index": 1, "agenda_item": "Call", "summary": "x", "t_start": 30},
            {"item_index": 2, "agenda_item": "Next", "summary": "x", "t_start": 100},
        ]
        turns = [(0, "S", "gavel"), (40, "S", "rollcall")]
        text, _h = build_structured_text(sections, turns)
        self.assertIn("gavel", text)  # not dropped
        self.assertLess(text.index("Call"), text.index("gavel"))
        self.assertLess(text.index("gavel"), text.index("Next"))

    def test_preamble_goes_to_chronologically_first_item(self):
        # Agenda item 1 is reached late (500s); item 5 opened the meeting (10s). A
        # pre-meeting turn belongs under item 5, not agenda item 1.
        sections = [
            {"item_index": 1, "agenda_item": "One", "summary": "x", "t_start": 500},
            {"item_index": 5, "agenda_item": "Five", "summary": "x", "t_start": 10},
        ]
        turns = [(5, "S", "gavel")]  # before any item's start
        text, _h = build_structured_text(sections, turns)
        self.assertEqual(text.count("gavel"), 1)
        self.assertLess(text.index("Five"), text.index("gavel"))  # under item 5

    def test_turns_grouped_under_their_item(self):
        text, _headings = build_structured_text(SECTIONS, parse_turns(TRANSCRIPT))
        call, comment = text.index("Call to Order"), text.index("Public Comment")
        self.assertLess(call, text.index("Call this meeting to order."))
        self.assertLess(comment, text.index("Public comment begins."))


class _FakeDocsRequests:
    def __init__(self, store):
        self._store = store

    def get(self, documentId):  # noqa: N803 (Google API kwarg name)
        store = self._store

        class _Exec:
            def execute(self_inner):
                return store["doc"]

        return _Exec()

    def batchUpdate(self, documentId, body):  # noqa: N802,N803
        self._store["requests"] = body["requests"]
        # Simulate Docs assigning a heading id to each HEADING_2 paragraph by
        # rebuilding the fetched doc from the batch's heading style ranges + text.
        store = self._store

        class _Exec:
            def execute(self_inner):
                store["doc"] = store["after"]
                return {}

        return _Exec()


class _FakeDocs:
    def __init__(self, store):
        self._store = store

    def documents(self):
        return _FakeDocsRequests(self._store)


class TestStructureTranscriptDoc(unittest.TestCase):
    def _fake_after_doc(self, sections):
        # a fetched doc whose heading paragraphs carry a headingId we can assert on
        content = [{"startIndex": 1, "endIndex": 2}]  # leading filler
        for sec in SECTIONS:
            if sec["summary"] == NOT_TAKEN_UP or sec["t_start"] is None:
                continue
            content.append(
                {
                    "paragraph": {
                        "paragraphStyle": {
                            "namedStyleType": "HEADING_2",
                            "headingId": f"h.item{sec['item_index']}",
                        },
                        "elements": [
                            {"textRun": {"content": heading_text(sec) + "\n"}}
                        ],
                    }
                }
            )
        return {"body": {"content": content}}

    def test_clears_inserts_styles_and_returns_anchors(self):
        store = {
            "doc": {"body": {"content": [{"startIndex": 1, "endIndex": 400}]}},
            "after": self._fake_after_doc(SECTIONS),
        }
        docs = _FakeDocs(store)
        anchors = structure_transcript_doc(docs, "DOC1", SECTIONS, TRANSCRIPT)

        self.assertEqual(anchors, {1: "h.item1", 3: "h.item3", 9: "h.item9"})
        kinds = [next(iter(r)) for r in store["requests"]]
        # existing body (end 400 > 2) is cleared, then text inserted, then styled
        self.assertEqual(kinds[0], "deleteContentRange")
        self.assertEqual(kinds[1], "insertText")
        self.assertIn("updateParagraphStyle", kinds)
        headings = [
            r
            for r in store["requests"]
            if r.get("updateParagraphStyle", {})
            .get("paragraphStyle", {})
            .get("namedStyleType")
            == "HEADING_2"
        ]
        self.assertEqual(len(headings), 3)

    def test_no_delete_when_doc_is_effectively_empty(self):
        store = {
            "doc": {"body": {"content": [{"startIndex": 1, "endIndex": 2}]}},
            "after": self._fake_after_doc(SECTIONS),
        }
        structure_transcript_doc(_FakeDocs(store), "DOC1", SECTIONS, TRANSCRIPT)
        self.assertNotIn(
            "deleteContentRange", [next(iter(r)) for r in store["requests"]]
        )

    def test_raises_on_heading_readback_mismatch(self):
        # The readback returns fewer headings than were emitted: refuse to persist a
        # misaligned mapping (the caller then stores nothing and retries).
        after = self._fake_after_doc(SECTIONS)
        after["body"]["content"] = after["body"]["content"][:2]  # only one heading
        store = {
            "doc": {"body": {"content": [{"startIndex": 1, "endIndex": 400}]}},
            "after": after,
        }
        with self.assertRaises(ValueError):
            structure_transcript_doc(_FakeDocs(store), "DOC1", SECTIONS, TRANSCRIPT)

    def test_returns_empty_when_no_taken_up_items(self):
        only_not_taken = [_section(7, "Public Hearings", 10, 10, summary=NOT_TAKEN_UP)]
        store = {"doc": {}, "after": {}}
        self.assertEqual(
            structure_transcript_doc(
                _FakeDocs(store), "DOC1", only_not_taken, TRANSCRIPT
            ),
            {},
        )


if __name__ == "__main__":
    unittest.main()
