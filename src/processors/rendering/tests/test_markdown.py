"""The Markdown (Zensical) emitter — TRA-161 M1 Slice 2.

Pins the second backend's surface against the same neutral page model the wikitext
emitter uses: the URL/slug scheme, the per-meeting page (cancelled / no-audio /
summary-source branches that mirror the wiki), the transparency page, and the index
pages' internal links.
"""

import unittest

from src.processors.rendering.markdown import (
    meeting_rel_path,
    render_meetings_index,
    render_meeting_page,
    render_transparency_page,
    render_type_index,
    render_year_index,
    shift_headings,
    slugify,
)
from src.processors.rendering.page_model import (
    AssetLink,
    MeetingContent,
    TransparencyContent,
    aggregate_keywords,
)


class TestSlugAndPaths(unittest.TestCase):
    def test_slugify_is_deterministic_and_safe(self):
        self.assertEqual(slugify("2026-05-08 07_00 PM"), "2026-05-08-07-00-pm")
        self.assertEqual(slugify("City Council"), "city-council")
        self.assertEqual(slugify("GHAD"), "ghad")
        # Date-only keys keep their shape; distinct keys stay distinct.
        self.assertEqual(slugify("2026-05-08"), "2026-05-08")
        self.assertNotEqual(
            slugify("2026-05-08 07_00 PM"), slugify("2026-05-08 06_00 PM")
        )

    def test_meeting_rel_path(self):
        self.assertEqual(
            meeting_rel_path("city-council", "2026", "2026-05-08 07_00 PM"),
            "meetings/city-council/2026/2026-05-08-07-00-pm.md",
        )


class TestShiftHeadings(unittest.TestCase):
    def test_demotes_atx_headings_capping_at_six(self):
        out = shift_headings("## Item\ntext\n###### Deep\nmore", by=1)
        self.assertEqual(out, "### Item\ntext\n###### Deep\nmore")

    def test_leaves_non_headings_and_hashes_mid_line_alone(self):
        self.assertEqual(
            shift_headings("a #tag here\n- #1 list"), "a #tag here\n- #1 list"
        )


class TestRenderMeetingPage(unittest.TestCase):
    def _content(self, **kw) -> MeetingContent:
        base = dict(
            key="2026-05-08 07_00 PM",
            display_header="May 8, 2026",
            assets=[
                AssetLink("Video", "https://c/v"),
                AssetLink("Agenda Packet", "https://drive/p"),
            ],
            transcript_link="https://docs/t",
        )
        base.update(kw)
        return MeetingContent(**base)

    def test_full_meeting_has_title_materials_and_ai_summary(self):
        page = render_meeting_page(
            self._content(
                summary_text="## Item 1: Budget\n\nApproved.", summary_is_markdown=True
            ),
            type_display="City Council",
        )
        self.assertIn('title: "City Council — May 8, 2026"', page)
        self.assertIn("# City Council — May 8, 2026", page)
        self.assertIn("## Materials", page)
        self.assertIn("- [Video](https://c/v)", page)
        self.assertIn("- [Agenda Packet](https://drive/p)", page)
        self.assertIn("## AI Summary", page)
        # The summary's own ## item headings are demoted one level so they nest
        # under the page's "## AI Summary" heading (not as sibling h2 sections).
        lines = page.splitlines()
        self.assertIn("### Item 1: Budget", lines)
        self.assertNotIn("## Item 1: Budget", lines)
        self.assertIn("[View the full transcript](https://docs/t)", page)

    def test_legacy_plaintext_summary_passes_through(self):
        page = render_meeting_page(
            self._content(
                summary_text="Plain prose summary.", summary_is_markdown=False
            ),
            type_display="City Council",
        )
        self.assertIn("Plain prose summary.", page)

    def test_missing_summary_is_tbd(self):
        page = render_meeting_page(
            self._content(summary_text=None), type_display="City Council"
        )
        self.assertIn("## AI Summary", page)
        self.assertIn("TBD", page)

    def test_no_transcript_means_no_ai_summary(self):
        page = render_meeting_page(
            self._content(transcript_link=None), type_display="City Council"
        )
        self.assertNotIn("## AI Summary", page)

    def test_cancelled_meeting_shows_notice_not_materials_or_summary(self):
        page = render_meeting_page(
            MeetingContent(
                key="2026-08-11 07_00 PM",
                display_header="August 11, 2026",
                cancelled=True,
                assets=[AssetLink("Notice of Cancelation", "https://c/n.pdf")],
                transcript_link="https://docs/t",
            ),
            type_display="City Council",
        )
        self.assertIn("**Cancelled**", page)
        self.assertIn("- [Notice of Cancelation](https://c/n.pdf)", page)
        self.assertNotIn("## Materials", page)
        self.assertNotIn("## AI Summary", page)

    def test_no_audio_keeps_materials_adds_note_no_summary(self):
        page = render_meeting_page(
            MeetingContent(
                key="2026-08-26 06_00 PM",
                display_header="August 26, 2026",
                no_audio=True,
                assets=[AssetLink("Video", "https://c/v")],
            ),
            type_display="City Council",
        )
        self.assertIn("## Materials", page)
        self.assertIn("- [Video](https://c/v)", page)
        self.assertIn("no usable spoken audio", page)
        self.assertNotIn("## AI Summary", page)

    def test_event_name_shown_when_flagged(self):
        page = render_meeting_page(
            MeetingContent(
                key="2026-08-26 06_00 PM",
                display_header="August 26, 2026",
                meeting_name="Town Hall",
                show_name=True,
                assets=[AssetLink("Video", "https://c/v")],
            ),
            type_display="General",
        )
        self.assertIn("**Town Hall**", page)

    def test_meeting_page_is_tagged_with_type_and_year(self):
        page = render_meeting_page(self._content(), type_display="City Council")
        self.assertIn("tags:", page)
        self.assertIn('  - "City Council"', page)
        self.assertIn('  - "2026"', page)

    def test_meeting_date_front_matter_valid_yaml_or_omitted(self):
        import yaml

        page = render_meeting_page(self._content(), type_display="City Council")
        meta = yaml.safe_load(page.split("---\n")[1])
        self.assertEqual(str(meta["date"]), "2026-05-08")
        self.assertIn("date: 2026-05-08\n", page)
        self.assertEqual(meta["tags"], ["City Council", "2026"])
        for key in ["legacy", "2026-13-45 01_00 PM", "", "2026-5-8"]:
            page = render_meeting_page(self._content(key=key), type_display="General")
            self.assertNotIn("date:", page, key)
            yaml.safe_load(page.split("---\n")[1])
        self.assertNotIn("date:", render_meetings_index([]))

    def test_cancelled_meeting_still_tagged(self):
        page = render_meeting_page(
            MeetingContent(
                key="2026-08-11 07_00 PM",
                display_header="August 11, 2026",
                cancelled=True,
                assets=[AssetLink("Notice of Cancelation", "https://c/n.pdf")],
            ),
            type_display="Planning Commission",
        )
        self.assertIn('  - "Planning Commission"', page)
        self.assertIn('  - "2026"', page)

    def test_index_pages_have_no_tags(self):
        self.assertNotIn(
            "tags:", render_year_index("City Council", "2026", [("May 8", "x.md")])
        )
        self.assertNotIn("tags:", render_type_index("City Council", []))
        self.assertNotIn("tags:", render_meetings_index([]))


class TestRenderIndexPages(unittest.TestCase):
    def test_year_index_links_meetings_newest_first(self):
        page = render_year_index(
            "City Council",
            "2026",
            [("May 8, 2026", "2026-05-08-07-00-pm.md")],
        )
        self.assertIn("# City Council Meetings — 2026", page)
        self.assertIn("- [May 8, 2026](2026-05-08-07-00-pm.md)", page)

    def test_type_index_links_years(self):
        page = render_type_index("City Council", [("2026", "2026/index.md")])
        self.assertIn("- [2026](2026/index.md)", page)

    def test_meetings_index_links_types(self):
        page = render_meetings_index([("City Council", "city-council/index.md")])
        self.assertIn("- [City Council](city-council/index.md)", page)

    def test_empty_indexes_render_placeholder(self):
        self.assertIn("No meetings", render_meetings_index([]))
        self.assertIn("No meetings", render_type_index("City Council", []))


class TestRenderTransparencyPage(unittest.TestCase):
    def test_lists_both_sections_newest_first_with_type_label(self):
        page = render_transparency_page(
            TransparencyContent(
                entries=[
                    ("City Council", "2026-05-08 07_00 PM"),
                    ("Planning Commission", "2026-06-10 07_00 PM"),
                ],
                no_audio_entries=[("GHAD", "2026-07-01 06_00 PM")],
            )
        )
        # Newest first within a section.
        self.assertLess(page.index("June 10, 2026"), page.index("May 08, 2026"))
        self.assertIn("City Council — May 08, 2026 07:00 PM", page)
        self.assertIn("## Recorded, No Usable Audio", page)
        self.assertIn("GHAD — July 01, 2026 06:00 PM", page)

    def test_empty_shows_all_good_message(self):
        page = render_transparency_page(TransparencyContent())
        self.assertIn("currently has materials", page)


class TestKeywordTags(unittest.TestCase):
    def test_aggregate_dedupes_ranks_caps_and_drops_junk(self):
        sections = [
            {"keywords": ["Zoning", " zoning ", "Budget", "", None, "x" * 200]},
            {"keywords": ["budget", "Parks", "Zoning"]},
            {"keywords": "not-a-list"},
            "not-a-dict",
        ]
        self.assertEqual(aggregate_keywords(sections), ["Zoning", "Budget", "Parks"])
        many = [{"keywords": [f"k{i}" for i in range(20)]}]
        self.assertEqual(len(aggregate_keywords(many)), 8)
        self.assertEqual(len(aggregate_keywords(many, limit=3)), 3)
        self.assertEqual(aggregate_keywords(None), [])
        self.assertEqual(aggregate_keywords({"a": 1}), [])

    def test_keywords_follow_type_and_year_with_yaml_quoting(self):
        page = render_meeting_page(
            MeetingContent(
                key="2026-05-08 07_00 PM",
                display_header="May 8, 2026",
                keywords=["Zoning", 'The "Grove": a\\b', "2026", "city council"],
            ),
            type_display="City Council",
        )
        tags = [ln for ln in page.splitlines() if ln.startswith("  - ")]
        self.assertEqual(
            tags,
            [
                '  - "City Council"',
                '  - "2026"',
                '  - "Zoning"',
                '  - "The \\"Grove\\": a\\\\b"',
            ],
        )

    def test_no_keywords_degrades_to_type_and_year(self):
        page = render_meeting_page(
            MeetingContent(key="2026-05-08", display_header="May 8, 2026"),
            type_display="City Council",
        )
        tags = [ln for ln in page.splitlines() if ln.startswith("  - ")]
        self.assertEqual(tags, ['  - "City Council"', '  - "2026"'])


if __name__ == "__main__":
    unittest.main()
