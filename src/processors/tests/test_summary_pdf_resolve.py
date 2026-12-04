import unittest
from unittest.mock import patch

from src.processors.helpers import summary_pdf_resolve as mod
from src.processors.helpers.summary_pdf import render_summary_pdf
from src.types import MEETING_TYPE_BY_SOURCE, SourceType

CC = MEETING_TYPE_BY_SOURCE[SourceType.CITY_COUNCIL_MEETING]
KEY = "2026-10-06 07_00 PM"


class TestSummaryPublicUrl(unittest.TestCase):
    def test_anchor_is_date_only_and_both_halves_underscored(self):
        # The wiki heading for a single-meeting day is NATURAL_DATE_FORMAT (no time),
        # so the anchor must be date-only; spaces in the page title and the anchor are
        # underscored so a QR-encoded URL survives.
        with patch.object(mod, "WIKI_PUBLIC_BASE", "https://example.org/wiki"):
            url = mod.summary_public_url(CC, KEY)
        self.assertEqual(
            url,
            "https://example.org/wiki/List_of_2026_City_Council_Meetings"
            "#October_06,_2026",
        )
        # The time must NOT leak into the fragment (the original defect).
        self.assertNotIn("07:00", url)
        self.assertNotIn(" ", url)

    def test_none_when_no_public_base_configured(self):
        with patch.object(mod, "WIKI_PUBLIC_BASE", ""):
            self.assertIsNone(mod.summary_public_url(CC, KEY))

    def test_date_only_key_also_resolves(self):
        with patch.object(mod, "WIKI_PUBLIC_BASE", "https://example.org/wiki"):
            url = mod.summary_public_url(CC, "2026-10-06")
        self.assertTrue(url.endswith("#October_06,_2026"))


class TestRenderTolerance(unittest.TestCase):
    def test_section_missing_keys_does_not_crash(self):
        # A non-procedural section with no 'summary'/'agenda_item' passes _substantive;
        # the renderer must not KeyError on it (it would fail the whole PDF and retry).
        meeting = mod.build_pdf_meeting(
            CC,
            KEY,
            sections=[{"item_index": 2, "t_start": 10}],
            video_url=None,
        )
        data = render_summary_pdf(meeting)
        self.assertTrue(data.startswith(b"%PDF-"))


if __name__ == "__main__":
    unittest.main()
