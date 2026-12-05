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


class TestResolveTranscriptLinks(unittest.TestCase):
    def test_builds_doc_heading_links_from_stored_anchors(self):
        doc = "https://docs.google.com/document/d/ABC/edit"
        with patch.object(mod, "r") as r_mock:
            r_mock.get.return_value = doc.encode("utf-8")
            r_mock.hgetall.return_value = {b"3": b"h.aaa", b"9": b"h.bbb"}
            links = mod.resolve_transcript_links(CC, KEY)
        self.assertEqual(links, {3: f"{doc}#heading=h.aaa", 9: f"{doc}#heading=h.bbb"})

    def test_empty_when_no_transcript_doc(self):
        with patch.object(mod, "r") as r_mock:
            r_mock.get.return_value = None
            self.assertEqual(mod.resolve_transcript_links(CC, KEY), {})

    def test_redis_error_degrades_to_empty(self):
        with patch.object(mod, "r") as r_mock:
            r_mock.get.side_effect = RuntimeError("redis down")
            self.assertEqual(mod.resolve_transcript_links(CC, KEY), {})


class TestVideoPartUrls(unittest.TestCase):
    def test_returns_urls_ordered_by_part_number(self):
        with patch.object(mod, "r") as r_mock:
            # scan_iter yields keys out of order; the result must be part-ordered.
            r_mock.scan_iter.return_value = [
                b"video_link.cc_mtg.K.2",
                b"video_link.cc_mtg.K.1",
                b"video_link.cc_mtg.K.3",
            ]
            r_mock.get.side_effect = lambda k: {
                b"video_link.cc_mtg.K.1": b"u1",
                b"video_link.cc_mtg.K.2": b"u2",
                b"video_link.cc_mtg.K.3": b"u3",
            }[k]
            self.assertEqual(mod.video_part_urls(CC, "K"), ["u1", "u2", "u3"])

    def test_empty_when_no_parts_or_on_error(self):
        with patch.object(mod, "r") as r_mock:
            r_mock.scan_iter.return_value = []
            self.assertEqual(mod.video_part_urls(CC, "K"), [])
        with patch.object(mod, "r") as r_mock:
            r_mock.scan_iter.side_effect = RuntimeError("redis down")
            self.assertEqual(mod.video_part_urls(CC, "K"), [])


class TestBuildPdfMeetingVideo(unittest.TestCase):
    def test_single_part_sets_video_url_for_item_links(self):
        m = mod.build_pdf_meeting(
            CC, KEY, sections=[], video_parts=["only"], transcript_links={}
        )
        self.assertEqual(m.video_url, "only")  # drives per-item "Watch from"
        self.assertEqual(m.video_parts, ["only"])

    def test_multi_part_leaves_video_url_none_but_keeps_parts(self):
        m = mod.build_pdf_meeting(
            CC, KEY, sections=[], video_parts=["p1", "p2"], transcript_links={}
        )
        self.assertIsNone(m.video_url)  # can't map a global offset to a part
        self.assertEqual(m.video_parts, ["p1", "p2"])

    def test_auto_resolves_video_parts_and_transcript_links(self):
        with (
            patch.object(mod, "video_part_urls", return_value=["v"]) as vp,
            patch.object(mod, "resolve_transcript_links", return_value={3: "u"}) as tl,
        ):
            m = mod.build_pdf_meeting(CC, KEY, sections=[])
        vp.assert_called_once_with(CC, KEY)
        tl.assert_called_once_with(CC, KEY)
        self.assertEqual(m.video_url, "v")
        self.assertEqual(m.transcript_links, {3: "u"})


class TestRenderTolerance(unittest.TestCase):
    def test_section_missing_keys_does_not_crash(self):
        # A non-procedural section with no 'summary'/'agenda_item' passes _substantive;
        # the renderer must not KeyError on it (it would fail the whole PDF and retry).
        # Explicit parts/links keep this hermetic (no Redis read in build_pdf_meeting).
        meeting = mod.build_pdf_meeting(
            CC,
            KEY,
            sections=[{"item_index": 2, "t_start": 10}],
            video_parts=[],
            transcript_links={},
        )
        data = render_summary_pdf(meeting)
        self.assertTrue(data.startswith(b"%PDF-"))


if __name__ == "__main__":
    unittest.main()
