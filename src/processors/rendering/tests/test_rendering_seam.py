"""The backend-agnostic rendering seam (TRA-161 M1 Slice 1).

The MediaWiki behavior is pinned by ``test_update_wiki.py`` (which drives the same
builder + emitter through ``WikiUpdater``). These tests lock the seam directly: the
neutral asset-link ordering, and the AI-summary source contract (raw text + an
``is_markdown`` flag) that the emitter keys off — the path no existing test exercised
and the one Slice 2's Markdown emitter will reuse.
"""

import unittest

from src.processors.rendering.page_model import (
    AssetLink,
    MeetingContent,
    build_asset_links,
)
from src.processors.rendering.wikitext import render_meeting_section


class TestBuildAssetLinks(unittest.TestCase):
    def test_orders_present_assets_and_labels_backups(self):
        links = build_asset_links(
            {
                "agenda": "https://c/agenda",
                "video": "https://c/video",
                "agenda_packet": "https://c/packet",
                "transcript_link": "https://docs/t",
            },
            ["https://yt/1", "https://yt/2"],
        )
        self.assertEqual(
            links,
            [
                AssetLink("Agenda", "https://c/agenda"),
                AssetLink("Video", "https://c/video"),
                AssetLink("Agenda Packet", "https://c/packet"),
                AssetLink("Transcript", "https://docs/t"),
                AssetLink("Video Backup", "https://yt/1"),
                AssetLink("Video Backup part 2", "https://yt/2"),
            ],
        )

    def test_prefers_durable_doc_link_and_omits_absent_assets(self):
        links = build_asset_links(
            {"agenda_packet": "https://civicclerk/expiring"},
            [],
            {"Agenda Packet": "https://drive/durable"},
        )
        self.assertEqual(links, [AssetLink("Agenda Packet", "https://drive/durable")])


class TestAiSummarySource(unittest.TestCase):
    def _content(self, **kw) -> MeetingContent:
        base = dict(
            key="2026-05-08 07_00 PM",
            display_header="May 8, 2026",
            assets=[AssetLink("Video", "https://c/v")],
            transcript_link="https://docs/t",
        )
        base.update(kw)
        return MeetingContent(**base)

    def test_markdown_summary_is_converted_to_mediawiki(self):
        content = self._content(
            summary_text="## Item 1: Budget\n\nThe council **approved** it.",
            summary_is_markdown=True,
        )
        ai = render_meeting_section(content)[1].content
        self.assertIn("==== Item 1: Budget ====", ai)
        self.assertIn("'''approved'''", ai)
        self.assertNotIn("## Item", ai)

    def test_legacy_plaintext_summary_passes_through(self):
        content = self._content(
            summary_text="Plain **not-markdown** text", summary_is_markdown=False
        )
        ai = render_meeting_section(content)[1].content
        self.assertIn("Plain **not-markdown** text", ai)

    def test_missing_summary_falls_back_to_tbd(self):
        ai = render_meeting_section(self._content(summary_text=None))[1].content
        self.assertIn("TBD", ai)

    def test_no_transcript_means_no_ai_section(self):
        sections = render_meeting_section(self._content(transcript_link=None))
        self.assertEqual(len(sections), 1)


if __name__ == "__main__":
    unittest.main()
