import unittest
from datetime import datetime
from unittest import mock

import src.util as util
from src.util import (
    get_date_or_datetime_string_from_string,
    get_date_string_from_string,
    get_datetime_from_string,
    get_datetime_string_from_string,
    get_year_string_from_string,
)


class TestGetDateStringFromString(unittest.TestCase):
    def test_extracts_iso_date(self):
        self.assertEqual(get_date_string_from_string("2026-05-08"), "2026-05-08")

    def test_extracts_date_embedded_in_filename(self):
        self.assertEqual(
            get_date_string_from_string("City Council Meeting 2026-05-08 - foo.mp4"),
            "2026-05-08",
        )

    def test_returns_first_date_when_multiple(self):
        self.assertEqual(
            get_date_string_from_string("2026-05-08 then 2026-06-01"),
            "2026-05-08",
        )

    def test_returns_empty_when_no_date(self):
        self.assertEqual(get_date_string_from_string("no date here"), "")

    def test_does_not_match_partial_date(self):
        self.assertEqual(get_date_string_from_string("2026-5-8"), "")


class TestGetDatetimeStringFromString(unittest.TestCase):
    def test_extracts_underscore_form(self):
        self.assertEqual(
            get_datetime_string_from_string("2026-05-08 07_00 PM"),
            "2026-05-08 07_00 PM",
        )

    def test_normalizes_colon_form_to_underscore(self):
        self.assertEqual(
            get_datetime_string_from_string("2026-05-08 07:00 PM"),
            "2026-05-08 07_00 PM",
        )

    def test_extracts_from_filename(self):
        self.assertEqual(
            get_datetime_string_from_string(
                "City Council Meeting 2026-05-08 07_00 PM - foo.mp4"
            ),
            "2026-05-08 07_00 PM",
        )

    def test_returns_empty_when_no_time_component(self):
        self.assertEqual(get_datetime_string_from_string("2026-05-08"), "")

    def test_returns_empty_for_no_match(self):
        self.assertEqual(get_datetime_string_from_string("nothing"), "")


class TestGetDateOrDatetimeStringFromString(unittest.TestCase):
    def test_prefers_datetime_when_present(self):
        self.assertEqual(
            get_date_or_datetime_string_from_string("2026-05-08 07_00 PM"),
            "2026-05-08 07_00 PM",
        )

    def test_falls_back_to_date(self):
        self.assertEqual(
            get_date_or_datetime_string_from_string("2026-05-08"),
            "2026-05-08",
        )

    def test_normalizes_colon_form(self):
        self.assertEqual(
            get_date_or_datetime_string_from_string("2026-05-08 07:00 PM"),
            "2026-05-08 07_00 PM",
        )

    def test_returns_empty_when_neither_matches(self):
        self.assertEqual(get_date_or_datetime_string_from_string("nothing"), "")


class TestGetDatetimeFromString(unittest.TestCase):
    """The single datetime-object parser the pipeline uses everywhere a meeting key
    (or an embedded filename) must become a ``datetime`` (TRA-212 folded the former
    ``Processor.extract_date_or_datetime`` / ``extract_datetime_object`` into this)."""

    def test_parses_datetime_string(self):
        self.assertEqual(
            get_datetime_from_string("2026-05-08 07_00 PM"),
            datetime(2026, 5, 8, 19, 0),
        )

    def test_extracts_datetime_from_embedded_filename(self):
        self.assertEqual(
            get_datetime_from_string(
                "City Council Meeting 2026-05-08 07_00 PM - foo.mp4"
            ),
            datetime(2026, 5, 8, 19, 0),
        )

    def test_promotes_bare_date_to_midnight(self):
        result = get_datetime_from_string("2026-05-08")
        self.assertEqual(result, datetime(2026, 5, 8, 0, 0))
        self.assertIsInstance(result, datetime)

    def test_parses_natural_datetime(self):
        self.assertEqual(
            get_datetime_from_string("May 8, 2026 7:00 PM"),
            datetime(2026, 5, 8, 19, 0),
        )

    def test_parses_natural_date(self):
        self.assertEqual(
            get_datetime_from_string("May 8, 2026"),
            datetime(2026, 5, 8, 0, 0),
        )

    def test_returns_none_when_no_match(self):
        self.assertIsNone(get_datetime_from_string("nothing useful"))


class TestGetYearStringFromString(unittest.TestCase):
    def test_extracts_four_digit_year(self):
        self.assertEqual(get_year_string_from_string("foo 2026 bar"), "2026")

    def test_does_not_match_three_digits(self):
        self.assertEqual(get_year_string_from_string("foo 999 bar"), "")

    def test_does_not_match_when_part_of_longer_run(self):
        self.assertEqual(get_year_string_from_string("foo20260bar"), "")

    def test_returns_empty_when_absent(self):
        self.assertEqual(get_year_string_from_string("no year"), "")


class TestSendToDiscordBots(unittest.TestCase):
    _WEBHOOK = "https://discord.com/api/webhooks/1/token"

    def test_swallows_webhook_errors(self):
        webhook = mock.Mock()
        webhook.send.side_effect = RuntimeError("Unreachable code in HTTP handling.")
        cls = mock.Mock()
        cls.from_url.return_value = webhook
        with (
            mock.patch("discord.SyncWebhook", cls),
            mock.patch.object(util, "DISCORD_WEBHOOK_BOTS", self._WEBHOOK),
        ):
            with self.assertLogs("src.util", level="WARNING"):
                util.send_to_discord_bots("boom")  # must not raise
        webhook.send.assert_called_once()

    def test_drops_when_webhook_unconfigured(self):
        cls = mock.Mock()
        with (
            mock.patch("discord.SyncWebhook", cls),
            mock.patch.object(util, "DISCORD_WEBHOOK_BOTS", ""),
        ):
            with self.assertLogs("src.util", level="WARNING"):
                util.send_to_discord_bots("nope")
        cls.from_url.assert_not_called()

    def test_truncates_long_messages(self):
        webhook = mock.Mock()
        cls = mock.Mock()
        cls.from_url.return_value = webhook
        with (
            mock.patch("discord.SyncWebhook", cls),
            mock.patch.object(util, "DISCORD_WEBHOOK_BOTS", self._WEBHOOK),
        ):
            util.send_to_discord_bots("x" * 5000)
        sent = webhook.send.call_args.args[0]
        self.assertLessEqual(len(sent), util.DISCORD_MESSAGE_LIMIT)

    def test_sends_short_message_unchanged(self):
        webhook = mock.Mock()
        cls = mock.Mock()
        cls.from_url.return_value = webhook
        with (
            mock.patch("discord.SyncWebhook", cls),
            mock.patch.object(util, "DISCORD_WEBHOOK_BOTS", self._WEBHOOK),
        ):
            util.send_to_discord_bots("hello")
        webhook.send.assert_called_once_with("hello")


if __name__ == "__main__":
    unittest.main()
