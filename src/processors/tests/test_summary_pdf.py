import io
import unittest

import pdfplumber

from src.processors.helpers.section_summary import NOT_TAKEN_UP
from src.processors.helpers.summary_pdf import (
    PdfMeeting,
    _latin1,
    _substantive,
    render_summary_pdf,
)

VIDEO = "https://www.youtube.com/watch?v=OomXeI9fpIU"


def _sections():
    return [
        {
            "item_index": 1,
            "agenda_item": "Call to Order",
            "summary": "Roll called.",
            "t_start": 19,
            "procedural": True,
        },
        {
            "item_index": 6,
            "agenda_item": "Consent Calendar",
            "summary": NOT_TAKEN_UP,
            "t_start": 100,
            "procedural": False,
        },
        {
            "item_index": 9,
            "agenda_item": "Peacock Creek Appeal",
            "summary": "The Council did not vote; staff recommended more review.",
            "t_start": 2681,
            "procedural": False,
        },
    ]


def _text_and_uris(data: bytes):
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        text = "\n".join((p.extract_text() or "") for p in pdf.pages)
        uris = [
            a.get("uri") for p in pdf.pages for a in (p.annots or []) if a.get("uri")
        ]
    return text, uris


class TestLatin1(unittest.TestCase):
    def test_folds_typographic_characters(self):
        self.assertEqual(_latin1("“Hi” — it’s 3…4"), '"Hi" - it\'s 3...4')
        self.assertEqual(_latin1("▶ watch"), "> watch")

    def test_replaces_unrepresentable_characters_rather_than_raising(self):
        # A non-latin-1 glyph becomes "?" instead of crashing fpdf2.
        self.assertEqual(_latin1("name 東"), "name ?")


class TestSubstantive(unittest.TestCase):
    def test_drops_procedural_and_not_taken_up(self):
        kept = _substantive(_sections())
        self.assertEqual([s["item_index"] for s in kept], [9])


class TestRender(unittest.TestCase):
    def test_produces_a_valid_pdf_with_content_and_disclaimer(self):
        data = render_summary_pdf(
            PdfMeeting(
                title="Clayton City Council - October 6, 2026",
                sections=_sections(),
                generated_on="2026-11-27",
            )
        )
        self.assertTrue(data.startswith(b"%PDF-"))
        text, _ = _text_and_uris(data)
        self.assertIn("October 6, 2026", text)
        self.assertIn("Peacock Creek Appeal", text)
        self.assertIn("Unofficial", text)  # disclaimer on the page
        self.assertNotIn("Call to Order", text)  # procedural filtered out
        self.assertNotIn("not taken up", text.lower())  # not-taken-up filtered out

    def test_video_deep_links_present_when_video_and_omitted_without(self):
        with_video = render_summary_pdf(
            PdfMeeting(
                title="m",
                sections=_sections(),
                video_url=VIDEO,
                summary_url="https://example.org/s",
            )
        )
        text, uris = _text_and_uris(with_video)
        self.assertIn("Watch from", text)
        # a per-item deep link at the section's offset, plus both QR targets
        self.assertIn(f"{VIDEO}&t=2681s", uris)
        self.assertIn(VIDEO, uris)  # video QR
        self.assertIn("https://example.org/s", uris)  # summary QR

        without = render_summary_pdf(PdfMeeting(title="m", sections=_sections()))
        text2, uris2 = _text_and_uris(without)
        self.assertNotIn("Watch from", text2)
        self.assertFalse(any("&t=" in u for u in uris2))

    def test_transcript_deep_links_rendered_per_item_when_present(self):
        doc = "https://docs.google.com/document/d/ABC/edit"
        data = render_summary_pdf(
            PdfMeeting(
                title="m",
                sections=_sections(),
                transcript_links={9: f"{doc}#heading=h.xyz"},  # item 9 is substantive
            )
        )
        text, uris = _text_and_uris(data)
        self.assertIn("Read the transcript", text)
        self.assertIn(f"{doc}#heading=h.xyz", uris)

        # No mapping -> no transcript link line.
        without, uris2 = _text_and_uris(
            render_summary_pdf(PdfMeeting(title="m", sections=_sections()))
        )
        self.assertNotIn("Read the transcript", without)

    def test_multi_part_meeting_links_every_part_and_omits_item_deep_links(self):
        parts = [
            "https://www.youtube.com/watch?v=p1",
            "https://www.youtube.com/watch?v=p2",
            "https://www.youtube.com/watch?v=p3",
        ]
        data = render_summary_pdf(
            PdfMeeting(
                title="m",
                sections=_sections(),
                video_parts=parts,  # multi-part: video_url is None
                summary_url="https://example.org/s",
            )
        )
        text, uris = _text_and_uris(data)
        # No per-item "Watch from" deep links (can't map a global offset to a part)…
        self.assertNotIn("Watch from", text)
        self.assertFalse(any("&t=" in u for u in uris))
        # …but every part is reachable: part 1 via QR, parts 2/3 as tappable links.
        self.assertIn("recorded in 3 parts", text)
        for p in parts:
            self.assertIn(p, uris)

    def test_multi_part_per_item_deep_links_render_from_item_video_links(self):
        # A multi-part meeting now gets per-item "Watch from" links too, each pointing
        # into the right part at its local offset (resolved upstream via durations).
        deep = "https://www.youtube.com/watch?v=p2&t=30s"
        data = render_summary_pdf(
            PdfMeeting(
                title="m",
                sections=_sections(),
                video_parts=[
                    "https://www.youtube.com/watch?v=p1",
                    "https://www.youtube.com/watch?v=p2",
                ],
                item_video_links={9: deep},  # item 9 is the substantive one
            )
        )
        text, uris = _text_and_uris(data)
        self.assertIn("Watch from", text)
        self.assertIn(deep, uris)

    def test_tldr_block_rendered_when_present(self):
        data = render_summary_pdf(
            PdfMeeting(
                title="m",
                sections=_sections(),
                tldr="Council deferred the Peacock Creek appeal.",
            )
        )
        text, _ = _text_and_uris(data)
        self.assertIn("In brief", text)
        self.assertIn("deferred the Peacock Creek appeal", text)


if __name__ == "__main__":
    unittest.main()
