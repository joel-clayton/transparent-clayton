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
        _text, headings, _body = build_structured_text(
            SECTIONS, parse_turns(TRANSCRIPT)
        )
        items = [h[0] for h in headings]
        # item 7 (not taken up) is skipped; 1, 3, 9 get headings
        self.assertEqual(items, [1, 3, 9])

    def test_heading_offsets_land_exactly_on_the_heading_text(self):
        text, headings, _body = build_structured_text(SECTIONS, parse_turns(TRANSCRIPT))
        enc = text.encode("utf-16-le")
        for item, start, end in headings:
            seg = enc[start * 2 : end * 2].decode("utf-16-le")
            sec = next(s for s in SECTIONS if s["item_index"] == item)
            self.assertEqual(seg, heading_text(sec))

    def test_body_offsets_land_on_turn_lines(self):
        text, _headings, body = build_structured_text(SECTIONS, parse_turns(TRANSCRIPT))
        enc = text.encode("utf-16-le")
        rendered = [enc[s * 2 : e * 2].decode("utf-16-le") for s, e in body]
        self.assertTrue(any("Call this meeting to order." in r for r in rendered))
        # every body range is a single line (no embedded newline)
        self.assertTrue(all("\n" not in r for r in rendered))

    def test_missing_t_end_does_not_duplicate_turns(self):
        # Grouping uses the next item's start, not t_end, so an item with no t_end
        # does not become open-ended and swallow later items' turns.
        sections = [
            {"item_index": 1, "agenda_item": "A", "summary": "x", "t_start": 0},
            {"item_index": 2, "agenda_item": "B", "summary": "x", "t_start": 100},
        ]
        turns = [(50, "S", "early"), (150, "S", "late")]
        text, _h, _b = build_structured_text(sections, turns)
        self.assertEqual(text.count("early"), 1)
        self.assertEqual(text.count("late"), 1)
        # early (50) under item 1 [0,100); late (150) under the open-ended item 2
        self.assertLess(text.index("A"), text.index("early"))
        self.assertLess(text.index("early"), text.index("B"))
        self.assertLess(text.index("B"), text.index("late"))

    def test_turns_grouped_under_their_item(self):
        text, _headings, _body = build_structured_text(
            SECTIONS, parse_turns(TRANSCRIPT)
        )
        # each turn appears after its item's heading: 0:19 under item 1, 0:30 under
        # item 3 (its [30, 1200) span).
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
