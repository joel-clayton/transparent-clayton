import json
import unittest
from datetime import datetime
from unittest import mock

import src.tasks as tasks
from src import settings
from src.meeting_types import BUDGET_AND_AUDIT, CITY_COUNCIL, PLANNING_COMMISSION

ALWAYS_ON = {
    "src.tasks.get_meeting_details_for_download",
    "src.tasks.download_meeting_video",
    "src.tasks.compress_meeting_video",
    "src.tasks.extract_meeting_audio",
    "src.tasks.transcribe_meeting_audio",
    "src.tasks.download_meeting_docs",
    "src.tasks.summarize_meeting",
    "src.tasks.enrich_meeting",
    "src.tasks.notify_success",
}
PUBLISHING = {
    "src.tasks.upload_meeting_video",
    "src.tasks.upload_meeting_transcript",
    "src.tasks.upload_meeting_docs",
    "src.tasks.update_meeting_wiki",
    "src.tasks.update_meeting_static_site",
}


def _stage_names(disabled, summary_pdf_enabled=False):
    # Pin SUMMARY_PDF_ENABLED so these workflow-shape assertions don't depend on the
    # ambient deployment config (a local .env enabling the opt-in PDF stage would
    # otherwise append it and break the default-shape test). Default off = the
    # opt-in stage's own default.
    with (
        mock.patch.object(settings, "DISABLED_PUBLISHERS", set(disabled)),
        mock.patch.object(settings, "SUMMARY_PDF_ENABLED", summary_pdf_enabled),
    ):
        return [sig.name for sig in tasks.build_workflow().tasks]


def _meetings():
    return [
        {"key": "2026-06-03 07_00 PM", "pipeline_class": "full"},
        {"key": "2026-06-10 07_00 PM", "pipeline_class": "docs_only"},
    ]


class TestScrapeTypeForDownload(unittest.TestCase):
    def test_publishes_only_full_dates_to_type_scoped_worklist(self):
        with (
            mock.patch.object(
                tasks, "get_latest_downloaded_date", return_value="2026-05-01"
            ),
            mock.patch.object(
                tasks, "parse_meetings_from_url", return_value=_meetings()
            ),
            mock.patch.object(tasks, "r") as r,
        ):
            result = tasks._scrape_type_for_download(CITY_COUNCIL)

        key, payload = r.set.call_args.args
        self.assertEqual(key, "scraped.cc_mtg")
        # Only the FULL (video) meeting drives the A/V worklist.
        self.assertEqual(json.loads(payload), ["2026-06-03 07_00 PM"])
        self.assertEqual(result, _meetings())

    def test_watermark_is_clamped_to_pipeline_start_but_not_past_it(self):
        # A watermark before PIPELINE_START (e.g. a committee that gained older
        # downloads from the TRA-168 rebucket) must not scrape earlier than it, which
        # would route to the retired Granicus (Selenium) path: it is clamped up to
        # NEW_TYPE_SCRAPE_START so the forward pipeline stays on OData (TRA-171). A
        # watermark AFTER PIPELINE_START is kept, so the scrape resumes from there.
        for watermark, expected in [
            ("2025-05-19 04_00 PM", tasks.NEW_TYPE_SCRAPE_START),
            ("2025-08-11 04_00 PM", datetime(2025, 8, 11, 16, 0)),
        ]:
            with (
                self.subTest(watermark=watermark),
                mock.patch.object(
                    tasks, "get_latest_downloaded_date", return_value=watermark
                ),
                mock.patch.object(
                    tasks, "parse_meetings_from_url", return_value=[]
                ) as parse,
                mock.patch.object(tasks, "r"),
            ):
                tasks._scrape_type_for_download(BUDGET_AND_AUDIT)
                self.assertEqual(parse.call_args.args[0], expected)

    def test_new_type_falls_back_to_scrape_start(self):
        with (
            mock.patch.object(tasks, "get_latest_downloaded_date", return_value=""),
            mock.patch.object(
                tasks, "parse_meetings_from_url", return_value=[]
            ) as parse,
            mock.patch.object(tasks, "r") as r,
        ):
            tasks._scrape_type_for_download(PLANNING_COMMISSION)

        # A type with no downloads scrapes from the fallback watermark for its
        # own type, rather than being skipped.
        self.assertEqual(parse.call_args.args[0], tasks.NEW_TYPE_SCRAPE_START)
        self.assertIs(parse.call_args.args[1], PLANNING_COMMISSION)
        self.assertEqual(r.set.call_args.args[0], "scraped.pc_mtg")


class TestBuildWorkflow(unittest.TestCase):
    def test_default_includes_every_stage_in_order(self):
        names = _stage_names(disabled=set())
        self.assertEqual(
            names,
            [
                "src.tasks.get_meeting_details_for_download",
                "src.tasks.download_meeting_video",
                "src.tasks.compress_meeting_video",
                "src.tasks.upload_meeting_video",
                "src.tasks.extract_meeting_audio",
                "src.tasks.transcribe_meeting_audio",
                "src.tasks.download_meeting_docs",
                "src.tasks.upload_meeting_transcript",
                "src.tasks.upload_meeting_docs",
                "src.tasks.summarize_meeting",
                "src.tasks.enrich_meeting",
                "src.tasks.update_meeting_wiki",
                "src.tasks.update_meeting_static_site",
                "src.tasks.notify_success",
            ],
        )

    def test_enabling_summary_pdf_appends_the_stage_after_the_wiki(self):
        # The opt-in PDF publisher renders after the wiki page is live (its "read
        # online" link/QR resolves), before notify_success.
        names = _stage_names(disabled=set(), summary_pdf_enabled=True)
        self.assertEqual(
            names[-4:],
            [
                "src.tasks.update_meeting_wiki",
                "src.tasks.update_meeting_static_site",
                "src.tasks.publish_meeting_summary_pdf",
                "src.tasks.notify_success",
            ],
        )

    def test_disabling_youtube_drops_only_the_video_upload(self):
        names = set(_stage_names(disabled={"youtube"}))
        self.assertNotIn("src.tasks.upload_meeting_video", names)
        self.assertIn("src.tasks.upload_meeting_transcript", names)
        self.assertIn("src.tasks.update_meeting_wiki", names)

    def test_disabling_google_docs_drops_transcript_and_documents(self):
        names = set(_stage_names(disabled={"google_docs"}))
        self.assertNotIn("src.tasks.upload_meeting_transcript", names)
        self.assertNotIn("src.tasks.upload_meeting_docs", names)
        self.assertIn("src.tasks.upload_meeting_video", names)

    def test_disk_only_drops_all_publishing_stages(self):
        names = set(_stage_names(disabled={"all"}))
        self.assertEqual(names & PUBLISHING, set())
        self.assertEqual(names, ALWAYS_ON)


class TestLogError(unittest.TestCase):
    def test_real_failure_sends_exception_and_traceback(self):
        exc = RuntimeError("database is on fire")
        with mock.patch("src.tasks.send_to_discord_bots") as send:
            tasks.log_error("REQ", exc, "Traceback (most recent call last): ...")
        # The whole point of the handler: the diagnostics actually go out, as one
        # message that includes the exception AND the traceback (not just REQUEST).
        send.assert_called_once()
        body = send.call_args.args[0]
        self.assertIn("database is on fire", body)
        self.assertIn("Traceback (most recent call last): ...", body)
        self.assertIn("REQ", body)

    def test_exited_early_sends_nothing_and_stays_quiet(self):
        # The normal empty run: the scrape stage raised Ignore(EXITED_EARLY).
        exc = Exception(tasks.EXITED_EARLY)
        with mock.patch("src.tasks.send_to_discord_bots") as send:
            tasks.log_error("REQ", exc, "tb")
        send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
