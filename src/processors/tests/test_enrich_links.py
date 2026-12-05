import unittest

from src.processors.helpers.enrich_links import (
    assemble_enriched_markdown,
    format_hms,
    video_deep_link,
    youtube_at,
)
from src.processors.helpers.section_summary import NOT_TAKEN_UP

VIDEO = "https://www.youtube.com/watch?v=OomXeI9fpIU"
P1 = "https://www.youtube.com/watch?v=p1"
P2 = "https://www.youtube.com/watch?v=p2"
P3 = "https://www.youtube.com/watch?v=p3"


class TestVideoDeepLink(unittest.TestCase):
    def test_none_without_parts(self):
        self.assertIsNone(video_deep_link([], 100))

    def test_single_part_is_just_the_offset(self):
        self.assertEqual(video_deep_link([(VIDEO, None)], 64), f"{VIDEO}&t=64s")

    def test_multi_part_picks_part_and_local_offset(self):
        parts = [(P1, 100.0), (P2, 100.0), (P3, None)]
        self.assertEqual(video_deep_link(parts, 50), f"{P1}&t=50s")  # part 1
        self.assertEqual(video_deep_link(parts, 150), f"{P2}&t=50s")  # part 2
        self.assertEqual(video_deep_link(parts, 250), f"{P3}&t=50s")  # last part

    def test_boundary_belongs_to_the_next_part(self):
        # t exactly at the part-1 length starts part 2 at offset 0.
        self.assertEqual(video_deep_link([(P1, 100.0), (P2, None)], 100), f"{P2}&t=0s")

    def test_none_when_a_needed_earlier_duration_is_missing(self):
        # Can't locate an offset past a part whose length we don't know.
        self.assertIsNone(video_deep_link([(P1, None), (P2, None)], 150))

    def test_final_part_needs_no_duration(self):
        self.assertEqual(video_deep_link([(P1, 100.0), (P2, None)], 130), f"{P2}&t=30s")


class TestBuildItemVideoLinks(unittest.TestCase):
    def test_maps_taken_items_and_skips_not_taken_up_and_timestampless(self):
        from src.processors.helpers.enrich_links import build_item_video_links

        sections = [
            {"item_index": 1, "summary": "took place", "t_start": 50},
            {"item_index": 2, "summary": NOT_TAKEN_UP, "t_start": 130},  # skipped
            {"item_index": 3, "summary": "no timestamp"},  # skipped (no t_start)
        ]
        parts = [(P1, 100.0), (P2, None)]
        self.assertEqual(build_item_video_links(parts, sections), {1: f"{P1}&t=50s"})

    def test_empty_without_parts(self):
        from src.processors.helpers.enrich_links import build_item_video_links

        self.assertEqual(
            build_item_video_links(
                [], [{"item_index": 1, "summary": "x", "t_start": 1}]
            ),
            {},
        )


def _section(index, title, summary, t_start, keywords=None):
    return {
        "item_index": index,
        "agenda_item": title,
        "summary": summary,
        "t_start": t_start,
        "keywords": keywords or [],
    }


class TestFormatHms(unittest.TestCase):
    def test_sub_hour_has_no_hour_field(self):
        self.assertEqual(format_hms(19), "0:19")
        self.assertEqual(format_hms(64), "1:04")
        self.assertEqual(format_hms(2468), "41:08")

    def test_hour_and_over_shows_hours(self):
        self.assertEqual(format_hms(3600), "1:00:00")
        self.assertEqual(format_hms(3723), "1:02:03")


class TestYoutubeAt(unittest.TestCase):
    def test_appends_offset_with_ampersand_when_query_present(self):
        self.assertEqual(youtube_at(VIDEO, 64), f"{VIDEO}&t=64s")

    def test_uses_question_mark_when_no_query(self):
        self.assertEqual(
            youtube_at("https://youtu.be/OomXeI9fpIU", 64),
            "https://youtu.be/OomXeI9fpIU?t=64s",
        )


class TestAssembleEnrichedMarkdown(unittest.TestCase):
    def test_adds_a_watch_link_per_reached_section(self):
        md = assemble_enriched_markdown(
            [_section(3, "Public Comment", "Residents spoke.", 64, ["comment"])],
            VIDEO,
        )
        self.assertIn("## Item 3: Public Comment", md)
        self.assertIn(f"[▶ Watch from 1:04]({VIDEO}&t=64s)", md)
        self.assertIn("Residents spoke.", md)
        self.assertIn("**Keywords:** comment", md)

    def test_no_link_for_a_not_taken_up_item(self):
        md = assemble_enriched_markdown(
            [_section(7, "Public Hearings", NOT_TAKEN_UP, 2681)], VIDEO
        )
        self.assertNotIn("Watch from", md)
        self.assertIn(NOT_TAKEN_UP, md)

    def test_no_link_when_section_has_no_timestamp(self):
        md = assemble_enriched_markdown(
            [_section(1, "Thing", "Happened.", None)], VIDEO
        )
        self.assertNotIn("Watch from", md)

    def test_without_video_is_identical_to_the_unlinked_assembly(self):
        # The enrichment is purely additive: with no video, the output must match the
        # summary stage's base .md exactly (heading + prose + keywords, link omitted),
        # so an un-enrichable meeting loses nothing.
        sections = [
            _section(1, "Call to Order", "Roll was called.", 19),
            _section(3, "Public Comment", "Residents spoke.", 64, ["comment"]),
        ]
        got = assemble_enriched_markdown(sections, None)
        expected = (
            "## Item 1: Call to Order\n\nRoll was called.\n\n"
            "## Item 3: Public Comment\n\nResidents spoke.\n\n"
            "**Keywords:** comment\n"
        )
        self.assertEqual(got, expected)

    def test_without_video_or_transcript_is_identical(self):
        # Transcript links default to none, so the no-enrichment path is unchanged.
        sections = [_section(1, "Call to Order", "Roll was called.", 19)]
        self.assertEqual(
            assemble_enriched_markdown(sections, None, None),
            assemble_enriched_markdown(sections, None),
        )


class TestTranscriptLinks(unittest.TestCase):
    DOC = "https://docs.google.com/document/d/ABC/edit"

    def test_stacks_transcript_under_the_watch_link(self):
        md = assemble_enriched_markdown(
            [_section(3, "Public Comment", "Residents spoke.", 64)],
            VIDEO,
            {3: f"{self.DOC}#heading=h.xyz"},
        )
        # the two links are on consecutive lines (Layout B), watch first
        self.assertIn(
            f"[▶ Watch from 1:04]({VIDEO}&t=64s)\n"
            f"[📄 Read transcript]({self.DOC}#heading=h.xyz)\n",
            md,
        )

    def test_transcript_link_without_a_video(self):
        md = assemble_enriched_markdown(
            [_section(3, "Public Comment", "Residents spoke.", 64)],
            None,
            {3: f"{self.DOC}#heading=h.xyz"},
        )
        self.assertNotIn("Watch from", md)
        self.assertIn(f"[📄 Read transcript]({self.DOC}#heading=h.xyz)", md)

    def test_no_transcript_link_for_a_not_taken_up_item(self):
        md = assemble_enriched_markdown(
            [_section(7, "Public Hearings", NOT_TAKEN_UP, 2681)],
            VIDEO,
            {7: f"{self.DOC}#heading=h.xyz"},
        )
        self.assertNotIn("Read transcript", md)

    def test_only_links_items_present_in_the_map(self):
        md = assemble_enriched_markdown(
            [
                _section(3, "Public Comment", "Residents spoke.", 64),
                _section(4, "Consent", "Approved.", 977),
            ],
            None,
            {3: f"{self.DOC}#heading=h.xyz"},  # item 4 has no anchor
        )
        self.assertEqual(md.count("Read transcript"), 1)


if __name__ == "__main__":
    unittest.main()
