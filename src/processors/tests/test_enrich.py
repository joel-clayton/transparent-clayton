import json
import unittest
from unittest.mock import mock_open, patch

from src.processors import enrich
from src.processors.enrich import Enricher
from src.types import SourceType

NEW = "2026-10-06 07_00 PM"
DONE = "2026-09-01 07_00 PM"
VIDEO = "https://www.youtube.com/watch?v=OomXeI9fpIU"


class TestEnricherWorklist(unittest.TestCase):
    def test_input_is_union_of_indexed_and_legacy_summaries(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with patch.object(enrich, "scan_summaries", return_value=({NEW}, {DONE})):
            self.assertEqual(e.gather_input_dates(), [DONE, NEW])

    def test_output_is_the_enriched_ledger(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with patch.object(enrich, "r") as r_mock:
            r_mock.hkeys.return_value = [NEW.encode("utf-8")]
            self.assertEqual(e.gather_output_dates(), [NEW])
            r_mock.hkeys.assert_called_once_with(e.redis_key)


P1 = "https://www.youtube.com/watch?v=p1"
P2 = "https://www.youtube.com/watch?v=p2"


class TestVideoLinks(unittest.TestCase):
    def test_single_part_links_each_item_at_its_offset(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        secs = [{"item_index": 3, "summary": "y", "t_start": 64}]
        with patch.object(enrich, "resolve_video_parts", return_value=[(VIDEO, None)]):
            self.assertEqual(e._video_links(NEW, secs), {3: f"{VIDEO}&t=64s"})

    def test_none_for_no_video(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        secs = [{"item_index": 1, "summary": "y", "t_start": 1}]
        with patch.object(enrich, "resolve_video_parts", return_value=[]):
            self.assertEqual(e._video_links(NEW, secs), {})

    def test_multi_part_maps_each_item_to_its_part_and_offset(self):
        # part 1 is 100s long; an item at t=130 lands in part 2 at local offset 30.
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        parts = [(P1, 100.0), (P2, None)]
        secs = [
            {"item_index": 1, "summary": "a", "t_start": 50},
            {"item_index": 2, "summary": "b", "t_start": 130},
        ]
        with patch.object(enrich, "resolve_video_parts", return_value=parts):
            self.assertEqual(
                e._video_links(NEW, secs),
                {1: f"{P1}&t=50s", 2: f"{P2}&t=30s"},
            )

    def test_skips_items_not_taken_up(self):
        from src.processors.helpers.section_summary import NOT_TAKEN_UP

        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        secs = [{"item_index": 7, "summary": NOT_TAKEN_UP, "t_start": 10}]
        with patch.object(enrich, "resolve_video_parts", return_value=[(VIDEO, None)]):
            self.assertEqual(e._video_links(NEW, secs), {})


class TestProcessForDate(unittest.TestCase):
    def test_pass_through_when_no_sections_json_only_flags_wiki(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with (
            patch.object(enrich.os.path, "exists", return_value=False),
            patch.object(e, "_atomic_write") as write,
            patch.object(enrich, "r") as r_mock,
        ):
            e.process_for_date(NEW)
        write.assert_not_called()  # legacy summary: base .md untouched
        r_mock.sadd.assert_called_once()
        self.assertIn("wiki_refresh", r_mock.sadd.call_args.args[0])
        self.assertEqual(r_mock.sadd.call_args.args[1], NEW)

    def test_writes_enriched_md_and_flags_wiki_when_sections_and_video(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        payload = json.dumps(
            {
                "sections": [
                    {
                        "item_index": 3,
                        "agenda_item": "Public Comment",
                        "summary": "Residents spoke.",
                        "t_start": 64,
                        "keywords": [],
                    }
                ]
            }
        )
        with (
            patch.object(enrich.os.path, "exists", return_value=True),
            patch("builtins.open", mock_open(read_data=payload)),
            patch.object(e, "_video_links", return_value={3: f"{VIDEO}&t=64s"}),
            patch.object(e, "_atomic_write") as write,
            patch.object(enrich, "r") as r_mock,
        ):
            e.process_for_date(NEW)
        # the enriched .md (with the deep link) is written out...
        write.assert_called_once()
        written_md = write.call_args.args[1]
        self.assertIn(f"[▶ Watch from 1:04]({VIDEO}&t=64s)", written_md)
        # ...and the wiki is flagged.
        r_mock.sadd.assert_called_once()
        self.assertEqual(r_mock.sadd.call_args.args[1], NEW)

    def test_still_flags_wiki_when_sections_json_read_raises(self):
        # Best-effort: a corrupt/unreadable sections.json must not abort the stage —
        # the base .md is already publishable, so the wiki is still flagged.
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with (
            patch.object(enrich.os.path, "exists", return_value=True),
            patch("builtins.open", side_effect=OSError("disk gone")),
            patch.object(e, "_atomic_write") as write,
            patch.object(enrich, "r") as r_mock,
        ):
            e.process_for_date(NEW)  # must not raise
        write.assert_not_called()
        r_mock.sadd.assert_called_once()
        self.assertEqual(r_mock.sadd.call_args.args[1], NEW)

    def test_pass_through_when_sections_but_no_video(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        payload = json.dumps(
            {
                "sections": [
                    {"item_index": 1, "agenda_item": "x", "summary": "y", "t_start": 1}
                ]
            }
        )
        with (
            patch.object(enrich.os.path, "exists", return_value=True),
            patch("builtins.open", mock_open(read_data=payload)),
            patch.object(e, "_video_links", return_value={}),
            patch.object(e, "_atomic_write") as write,
            patch.object(enrich, "r") as r_mock,
        ):
            e.process_for_date(NEW)
        write.assert_not_called()  # nothing to add: leave the base .md as-is
        r_mock.sadd.assert_called_once()


DOC = "https://docs.google.com/document/d/ABC/edit"
SECTIONS = [
    {"item_index": 3, "agenda_item": "Public Comment", "summary": "y", "t_start": 64}
]


class TestTranscriptLinks(unittest.TestCase):
    def test_no_links_without_a_transcript_doc(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with patch.object(enrich, "r") as r_mock:
            r_mock.get.return_value = None  # no transcript_link key
            self.assertEqual(e._transcript_links(NEW, SECTIONS), {})

    def test_builds_links_from_stored_anchors_without_restructuring(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with (
            patch.object(enrich, "r") as r_mock,
            patch.object(e, "_structure_transcript_doc") as struct,
        ):
            r_mock.get.return_value = DOC.encode("utf-8")  # transcript_link
            r_mock.hgetall.return_value = {b"3": b"h.xyz"}  # anchor hash
            links = e._transcript_links(NEW, SECTIONS)
        self.assertEqual(links, {3: f"{DOC}#heading=h.xyz"})
        struct.assert_not_called()  # anchors already stored: no Docs rewrite

    def test_structures_the_doc_once_when_no_anchors_are_stored(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with (
            patch.object(enrich, "r") as r_mock,
            patch.object(
                e, "_structure_transcript_doc", return_value={3: "h.new"}
            ) as struct,
        ):
            r_mock.get.return_value = DOC.encode("utf-8")  # transcript_link
            r_mock.hgetall.return_value = {}  # nothing stored yet
            links = e._transcript_links(NEW, SECTIONS)
        struct.assert_called_once()
        self.assertEqual(links, {3: f"{DOC}#heading=h.new"})

    def test_process_for_date_writes_transcript_link_without_a_video(self):
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        payload = json.dumps({"sections": SECTIONS})
        with (
            patch.object(enrich.os.path, "exists", return_value=True),
            patch("builtins.open", mock_open(read_data=payload)),
            patch.object(e, "_video_links", return_value={}),
            patch.object(
                e, "_transcript_links", return_value={3: f"{DOC}#heading=h.xyz"}
            ),
            patch.object(e, "_atomic_write") as write,
            patch.object(enrich, "r"),
        ):
            e.process_for_date(NEW)
        write.assert_called_once()
        written = write.call_args.args[1]
        self.assertIn(f"[📄 Read transcript]({DOC}#heading=h.xyz)", written)
        self.assertNotIn("Watch from", written)


class TestProcessLedger(unittest.TestCase):
    def test_process_enriches_only_the_unenriched_and_marks_done(self):
        """A summarized-but-not-yet-enriched meeting is flagged for the wiki and
        recorded done; an already-enriched one is left alone (no re-flag)."""
        e = Enricher(SourceType.CITY_COUNCIL_MEETING)
        with (
            patch.object(enrich, "scan_summaries", return_value=({NEW}, {DONE})),
            patch.object(enrich.os.path, "exists", return_value=False),  # pass-through
            patch.object(enrich, "r") as enrich_r,
            patch("src.processors.process.r") as proc_r,
        ):
            enrich_r.hkeys.return_value = [DONE.encode("utf-8")]  # already enriched
            e.process()
        # only NEW gets a wiki flag...
        enrich_r.sadd.assert_called_once()
        self.assertEqual(enrich_r.sadd.call_args.args[1], NEW)
        # ...and only NEW is marked done in the ledger (base Processor.process)
        proc_r.hset.assert_called_once()
        self.assertEqual(proc_r.hset.call_args.args[0], e.redis_key)
        self.assertEqual(proc_r.hset.call_args.args[1], NEW)


if __name__ == "__main__":
    unittest.main()
