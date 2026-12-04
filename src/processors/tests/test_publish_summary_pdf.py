import json
import unittest
from unittest.mock import MagicMock, patch

from src import settings
from src.processors import publish_summary_pdf as mod
from src.publishers.registry import SummaryPdfPublisher
from src.types import SourceType

KEY = "2026-10-06 07_00 PM"
DOC = "https://docs.google.com/document/d/ABC/edit"
DRIVE_LINK = "https://drive.google.com/file/d/PDF123/view?usp=drivesdk"
VIDEO = "https://www.youtube.com/watch?v=OomXeI9fpIU"
SECTIONS = [
    {"item_index": 3, "agenda_item": "Public Comment", "summary": "y", "t_start": 64}
]


def _sharer():
    """A SummaryPdfSharer with Drive auth + folder lookup stubbed out."""
    with (
        patch.object(mod.SummaryPdfSharer, "_authenticate", return_value=MagicMock()),
        patch.object(mod, "find_or_create_type_folder", return_value="TYPEDIR"),
    ):
        return mod.SummaryPdfSharer(SourceType.CITY_COUNCIL_MEETING)


class TestEnablement(unittest.TestCase):
    def test_publisher_is_opt_in(self):
        pub = SummaryPdfPublisher()
        with patch.object(settings, "SUMMARY_PDF_ENABLED", False):
            self.assertFalse(pub.is_enabled())
        with (
            patch.object(settings, "SUMMARY_PDF_ENABLED", True),
            patch.object(settings, "DISABLED_PUBLISHERS", set()),
        ):
            self.assertTrue(pub.is_enabled())

    def test_disabled_publishers_still_wins_when_flag_on(self):
        pub = SummaryPdfPublisher()
        with (
            patch.object(settings, "SUMMARY_PDF_ENABLED", True),
            patch.object(settings, "DISABLED_PUBLISHERS", {"summary_pdf"}),
        ):
            self.assertFalse(pub.is_enabled())
        with (
            patch.object(settings, "SUMMARY_PDF_ENABLED", True),
            patch.object(settings, "DISABLED_PUBLISHERS", {"all"}),
        ):
            self.assertFalse(pub.is_enabled())


class TestWorklist(unittest.TestCase):
    def test_input_is_section_engine_summaries_only(self):
        e = _sharer()
        with patch.object(mod, "scan_summaries", return_value=({KEY}, {"legacy"})):
            self.assertEqual(e.gather_input_dates(), [KEY])

    def test_output_is_the_shared_ledger(self):
        e = _sharer()
        with patch.object(mod, "r") as r_mock:
            r_mock.hkeys.return_value = [KEY.encode("utf-8")]
            self.assertEqual(e.gather_output_dates(), [KEY])
            r_mock.hkeys.assert_called_once_with(e.redis_key)


class TestProcessForDate(unittest.TestCase):
    def _run(self, exists, r_mock):
        e = _sharer()
        payload = json.dumps({"sections": SECTIONS})
        with (
            patch.object(mod.os.path, "exists", return_value=exists),
            patch("builtins.open", unittest.mock.mock_open(read_data=payload)),
            patch.object(e, "_single_part_video_url", return_value=VIDEO),
            patch.object(e, "_write_pdf", return_value="/tmp/x.pdf"),
            patch.object(e, "_upload_and_share", return_value=DRIVE_LINK) as upload,
            patch.object(mod, "render_summary_pdf", return_value=b"%PDF-1.4"),
            patch.object(mod, "send_to_discord_bots") as discord,
            patch.object(mod, "r", r_mock),
        ):
            e.process_for_date(KEY)
        return upload, discord

    def test_renders_uploads_stores_link_and_posts_discord(self):
        r_mock = MagicMock()
        upload, discord = self._run(exists=True, r_mock=r_mock)
        upload.assert_called_once()
        # link stored under the per-meeting summary_pdf_link key
        set_key = r_mock.set.call_args.args[0]
        self.assertIn("summary_pdf_link.cc_mtg", set_key)
        self.assertEqual(r_mock.set.call_args.args[1], DRIVE_LINK)
        # Discord message carries the link
        msg = discord.call_args.args[0]
        self.assertIn(DRIVE_LINK, msg)

    def test_skips_when_no_sections_json(self):
        e = _sharer()
        with (
            patch.object(mod.os.path, "exists", return_value=False),
            patch.object(e, "_upload_and_share") as upload,
            patch.object(mod, "send_to_discord_bots") as discord,
            patch.object(mod, "r", MagicMock()),
        ):
            e.process_for_date(KEY)
        upload.assert_not_called()
        discord.assert_not_called()

    def test_raises_when_upload_returns_no_link(self):
        # A missing link must raise so the base Processor leaves the date unmarked.
        e = _sharer()
        payload = json.dumps({"sections": SECTIONS})
        with (
            patch.object(mod.os.path, "exists", return_value=True),
            patch("builtins.open", unittest.mock.mock_open(read_data=payload)),
            patch.object(e, "_single_part_video_url", return_value=None),
            patch.object(e, "_write_pdf", return_value="/tmp/x.pdf"),
            patch.object(e, "_upload_and_share", return_value=None),
            patch.object(mod, "render_summary_pdf", return_value=b"%PDF-1.4"),
            patch.object(mod, "send_to_discord_bots") as discord,
            patch.object(mod, "r", MagicMock()),
        ):
            with self.assertRaises(RuntimeError):
                e.process_for_date(KEY)
        discord.assert_not_called()


class TestUploadAndShare(unittest.TestCase):
    def test_updates_existing_file_in_place_and_makes_it_public(self):
        e = _sharer()
        svc = e.service
        svc.files.return_value.update.return_value.execute.return_value = {
            "id": "F1",
            "webViewLink": DRIVE_LINK,
        }
        with (
            patch.object(mod, "find_or_create_meeting_folder", return_value="MF"),
            patch.object(e, "_find_file_id", return_value="F1"),
            patch.object(mod, "MediaFileUpload", return_value=MagicMock()),
        ):
            link = e._upload_and_share(KEY, "/tmp/x.pdf")
        self.assertEqual(link, DRIVE_LINK)
        svc.files.return_value.update.assert_called_once()  # updated, not re-created
        svc.files.return_value.create.assert_not_called()
        # anyone-with-link reader granted
        perm_body = svc.permissions.return_value.create.call_args.kwargs["body"]
        self.assertEqual(perm_body, {"type": "anyone", "role": "reader"})

    def test_creates_new_file_when_absent(self):
        e = _sharer()
        svc = e.service
        svc.files.return_value.create.return_value.execute.return_value = {
            "id": "F2",
            "webViewLink": DRIVE_LINK,
        }
        with (
            patch.object(mod, "find_or_create_meeting_folder", return_value="MF"),
            patch.object(e, "_find_file_id", return_value=None),
            patch.object(mod, "MediaFileUpload", return_value=MagicMock()),
        ):
            link = e._upload_and_share(KEY, "/tmp/x.pdf")
        self.assertEqual(link, DRIVE_LINK)
        svc.files.return_value.create.assert_called_once()
        svc.files.return_value.update.assert_not_called()


if __name__ == "__main__":
    unittest.main()
