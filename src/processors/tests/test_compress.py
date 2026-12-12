import unittest
from unittest.mock import MagicMock, patch

from src.processors.compress import Compressor
from src.processors.constants import VIDEO_LARGE_SEGMENT_TIME
from src.processors.tests._helpers import TempDirTestCase
from src.types import SourceType


class TestCompressorGatherDates(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.compressor = Compressor(SourceType.CITY_COUNCIL_MEETING)
        self.input_tmp = self.tmpdir
        self.output_tmp = self.make_tmpdir()

    def test_gather_input_reads_from_downloaded_dir(self):
        self.touch(
            "City Council Meeting 2026-05-08 - City of Clayton.mp4", self.input_tmp
        )
        with patch("src.processors.compress.DOWNLOADED_DIR", self.input_tmp):
            self.assertEqual(self.compressor.gather_input_dates(), ["2026-05-08"])

    def test_gather_output_reads_from_compressed_dir(self):
        self.touch(
            "City Council Meeting 2026-05-08 - City of Clayton.mp4", self.output_tmp
        )
        with patch("src.processors.compress.COMPRESSED_DIR", self.output_tmp):
            self.assertEqual(self.compressor.gather_output_dates(), ["2026-05-08"])

    def test_handles_mixed_date_and_datetime_filenames(self):
        self.touch(
            "City Council Meeting 2026-05-08 - City of Clayton.mp4", self.input_tmp
        )
        self.touch(
            "City Council Meeting 2026-06-01 07_00 PM - City of Clayton.mp4",
            self.input_tmp,
        )
        with patch("src.processors.compress.DOWNLOADED_DIR", self.input_tmp):
            self.assertEqual(
                self.compressor.gather_input_dates(),
                ["2026-05-08", "2026-06-01 07_00 PM"],
            )


class TestCompressAlwaysSingleSegment(TempDirTestCase):
    def test_uses_large_segment_time_so_every_meeting_is_one_file(self):
        # TRA-203: no size-based split — the segment length is always long enough that
        # a meeting compresses to a single "… - 000" part (one video, one link).
        c = Compressor(SourceType.CITY_COUNCIL_MEETING)
        captured: dict = {}

        def fake_output(_stream, _path, **kwargs):
            captured.update(kwargs)
            return "OUT"

        with (
            patch.object(
                c,
                "construct_filepath_for_date",
                side_effect=["/in.mp4", "/out - %03d.mp4"],
            ),
            patch("src.processors.compress.ffmpeg.input", return_value="IN"),
            patch("src.processors.compress.ffmpeg.output", side_effect=fake_output),
            patch("src.processors.compress.ffmpeg.compile", return_value=["ffmpeg"]),
            patch(
                "src.processors.compress.subprocess.run",
                return_value=MagicMock(stderr="", stdout="", returncode=0),
            ),
            patch.object(c, "log_complete_for_date"),
        ):
            c.process_for_date("2026-05-08")

        self.assertEqual(captured["f"], "segment")
        self.assertEqual(captured["segment_time"], VIDEO_LARGE_SEGMENT_TIME)


if __name__ == "__main__":
    unittest.main()
