import os
import unittest
from datetime import date, datetime
from unittest.mock import patch

from src.processors.process import Processor
from src.processors.tests._helpers import TempDirTestCase
from src.types import JobType, SourceType


class _StubProcessor(Processor):
    ledger_key = "stub"

    def __init__(self, job_type=JobType.DOWNLOAD):
        # job_type varies per test and names the logger, so set it before the base
        # constructor derives source_type/meeting_type/redis_key from the ledger key.
        self.job_type = job_type
        super().__init__(SourceType.CITY_COUNCIL_MEETING)


class TestExtractDateOrDatetime(unittest.TestCase):
    def setUp(self):
        self.processor = _StubProcessor()

    def test_returns_datetime_for_datetime_string(self):
        result = self.processor.extract_date_or_datetime("2026-05-08 07_00 PM")
        self.assertEqual(result, datetime(2026, 5, 8, 19, 0))
        self.assertIsInstance(result, datetime)

    def test_returns_date_for_date_string(self):
        result = self.processor.extract_date_or_datetime("2026-05-08")
        self.assertEqual(result, date(2026, 5, 8))
        self.assertNotIsInstance(result, datetime)

    def test_extracts_from_embedded_filename(self):
        result = self.processor.extract_date_or_datetime(
            "City Council Meeting 2026-05-08 07_00 PM - foo.mp4"
        )
        self.assertEqual(result, datetime(2026, 5, 8, 19, 0))

    def test_returns_none_when_no_match(self):
        self.assertIsNone(self.processor.extract_date_or_datetime("nothing useful"))


class TestExtractDatetimeObject(unittest.TestCase):
    def setUp(self):
        self.processor = _StubProcessor()

    def test_returns_datetime_for_datetime_string(self):
        result = self.processor.extract_datetime_object("2026-05-08 07_00 PM")
        self.assertEqual(result, datetime(2026, 5, 8, 19, 0))

    def test_promotes_date_to_midnight_datetime(self):
        result = self.processor.extract_datetime_object("2026-05-08")
        self.assertEqual(result, datetime(2026, 5, 8, 0, 0))
        self.assertIsInstance(result, datetime)

    def test_returns_none_when_no_match(self):
        self.assertIsNone(self.processor.extract_datetime_object("nothing"))


class TestConstructFilenameAndFilepath(unittest.TestCase):
    def setUp(self):
        self.processor = _StubProcessor(job_type=JobType.DOWNLOAD)

    def test_filename_for_date_uses_template(self):
        self.assertEqual(
            self.processor.construct_filename_for_date("2026-05-08"),
            "City Council Meeting 2026-05-08 - City of Clayton.mp4",
        )

    def test_filename_for_datetime_uses_template_verbatim(self):
        self.assertEqual(
            self.processor.construct_filename_for_date("2026-05-08 07_00 PM"),
            "City Council Meeting 2026-05-08 07_00 PM - City of Clayton.mp4",
        )

    def test_filename_for_other_job_type(self):
        self.assertEqual(
            self.processor.construct_filename_for_date(
                "2026-05-08", job_type=JobType.EXTRACT_AUDIO
            ),
            "City Council Meeting 2026-05-08 - City of Clayton.m4a",
        )

    def test_filepath_includes_job_dir(self):
        path = self.processor.construct_filepath_for_date("2026-05-08")
        self.assertTrue(
            path.endswith("City Council Meeting 2026-05-08 - City of Clayton.mp4")
        )


class TestProcessFloor(unittest.TestCase):
    def _proc(self, inputs):
        proc = _StubProcessor()
        proc.gather_input_dates = lambda: inputs  # type: ignore[method-assign]
        proc.gather_output_dates = lambda: []  # type: ignore[method-assign]
        self.processed: list[str] = []
        proc.process_for_date = self.processed.append  # type: ignore[method-assign]
        return proc

    def test_default_floor_skips_pre_earliest(self):
        proc = self._proc(["2010-01-01", "2026-06-01"])
        with patch("src.processors.process.r"):
            proc.process()  # default floor == EARLIEST (PIPELINE_START, 2025-06-01)
        self.assertEqual(self.processed, ["2026-06-01"])

    def test_lower_floor_reaches_history_and_sets_instance_floor(self):
        proc = self._proc(["2010-01-01", "2026-06-01"])
        with patch("src.processors.process.r"):
            proc.process(floor=datetime(2000, 1, 1))
        self.assertEqual(self.processed, ["2010-01-01", "2026-06-01"])
        self.assertEqual(proc._floor, datetime(2000, 1, 1))


class TestGatherDates(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.processor = _StubProcessor()

    def test_extracts_dates_from_filenames(self):
        self.touch("City Council Meeting 2026-05-08 - City of Clayton.mp4")
        self.touch("City Council Meeting 2026-06-01 - City of Clayton.mp4")
        self.assertEqual(
            self.processor.gather_dates(self.tmpdir),
            ["2026-05-08", "2026-06-01"],
        )

    def test_extracts_datetimes_from_filenames(self):
        self.touch("City Council Meeting 2026-05-08 07_00 PM - City of Clayton.mp4")
        self.assertEqual(
            self.processor.gather_dates(self.tmpdir),
            ["2026-05-08 07_00 PM"],
        )

    def test_handles_mixed_date_and_datetime_filenames(self):
        self.touch("City Council Meeting 2026-05-08 - City of Clayton.mp4")
        self.touch("City Council Meeting 2026-06-01 07_00 PM - City of Clayton.mp4")
        self.assertEqual(
            self.processor.gather_dates(self.tmpdir),
            ["2026-05-08", "2026-06-01 07_00 PM"],
        )

    def test_skips_files_without_stub(self):
        self.touch("Other File 2026-05-08.mp4")
        self.assertEqual(self.processor.gather_dates(self.tmpdir), [])


class TestPerTypeLayout(TempDirTestCase):
    """TRA-135: writes go to <stage>/<bucket>/; reads see the bucket and, during
    the transition, the legacy flat layout too."""

    FNAME = "City Council Meeting 2026-05-08 - City of Clayton.mp4"
    BUCKET = "City Council"  # == CITY_COUNCIL.disk_bucket

    def setUp(self):
        super().setUp()
        self.processor = _StubProcessor(job_type=JobType.DOWNLOAD)
        patcher = patch.dict(
            "src.processors.process.job_paths",
            {JobType.DOWNLOAD: self.tmpdir + os.sep},
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # Treat the temp tree as the mounted storage volume so writes bootstrap.
        root_patcher = patch("src.storage_layout.STORAGE_ROOT", self.tmpdir)
        root_patcher.start()
        self.addCleanup(root_patcher.stop)
        self.bucket_dir = os.path.join(self.tmpdir, self.BUCKET)

    def test_write_path_defaults_to_bucket_and_creates_it(self):
        path = self.processor.construct_filepath_for_date("2026-05-08")
        self.assertEqual(path, os.path.join(self.tmpdir, self.BUCKET, self.FNAME))
        self.assertTrue(os.path.isdir(self.bucket_dir))

    def test_prefers_existing_bucket_file_over_new_default(self):
        os.makedirs(self.bucket_dir)
        self.touch(self.FNAME, self.bucket_dir)
        path = self.processor.construct_filepath_for_date("2026-05-08")
        self.assertEqual(path, os.path.join(self.bucket_dir, self.FNAME))

    def test_falls_back_to_legacy_flat_file_when_present(self):
        self.touch(self.FNAME)  # legacy flat location
        path = self.processor.construct_filepath_for_date("2026-05-08")
        self.assertEqual(path, os.path.join(self.tmpdir, self.FNAME))
        # Resolving to an existing input must not create an empty bucket dir.
        self.assertFalse(os.path.isdir(self.bucket_dir))

    def test_gather_dates_reads_the_bucket(self):
        os.makedirs(self.bucket_dir)
        self.touch(self.FNAME, self.bucket_dir)
        self.assertEqual(self.processor.gather_dates(self.tmpdir), ["2026-05-08"])

    def test_gather_dates_unions_bucket_and_legacy_flat(self):
        os.makedirs(self.bucket_dir)
        self.touch(self.FNAME, self.bucket_dir)
        self.touch("City Council Meeting 2026-06-01 - City of Clayton.mp4")  # flat
        self.assertEqual(
            self.processor.gather_dates(self.tmpdir), ["2026-05-08", "2026-06-01"]
        )


class TestGetMostRecentMissingDates(unittest.TestCase):
    def test_returns_inputs_minus_outputs(self):
        processor = _StubProcessor()
        with (
            patch.object(
                processor,
                "gather_input_dates",
                return_value=["2026-05-08", "2026-06-01"],
            ),
            patch.object(processor, "gather_output_dates", return_value=["2026-05-08"]),
        ):
            self.assertEqual(processor.get_most_recent_missing_dates(), ["2026-06-01"])

    def test_treats_date_and_datetime_as_distinct(self):
        processor = _StubProcessor()
        with (
            patch.object(
                processor,
                "gather_input_dates",
                return_value=["2026-05-08", "2026-05-08 07_00 PM"],
            ),
            patch.object(processor, "gather_output_dates", return_value=["2026-05-08"]),
        ):
            self.assertEqual(
                processor.get_most_recent_missing_dates(), ["2026-05-08 07_00 PM"]
            )

    def test_empty_when_all_processed(self):
        processor = _StubProcessor()
        with (
            patch.object(processor, "gather_input_dates", return_value=["2026-05-08"]),
            patch.object(processor, "gather_output_dates", return_value=["2026-05-08"]),
        ):
            self.assertEqual(processor.get_most_recent_missing_dates(), [])

    def test_picks_up_gaps_in_the_middle_of_the_range(self):
        processor = _StubProcessor()
        inputs = [
            "2026-05-08",
            "2026-05-15",
            "2026-05-22",
            "2026-05-29",
            "2026-06-05",
        ]
        outputs = ["2026-05-08", "2026-05-15", "2026-05-29", "2026-06-05"]
        with (
            patch.object(processor, "gather_input_dates", return_value=inputs),
            patch.object(processor, "gather_output_dates", return_value=outputs),
        ):
            self.assertEqual(processor.get_most_recent_missing_dates(), ["2026-05-22"])

    def test_picks_up_multiple_gaps_in_the_middle(self):
        processor = _StubProcessor()
        inputs = [
            "2026-05-08",
            "2026-05-15",
            "2026-05-22",
            "2026-05-29",
            "2026-06-05",
        ]
        outputs = ["2026-05-08", "2026-05-22", "2026-06-05"]
        with (
            patch.object(processor, "gather_input_dates", return_value=inputs),
            patch.object(processor, "gather_output_dates", return_value=outputs),
        ):
            self.assertEqual(
                processor.get_most_recent_missing_dates(),
                ["2026-05-15", "2026-05-29"],
            )


class TestProcessContinuesOnError(unittest.TestCase):
    DATES = ["2026-05-08", "2026-05-15", "2026-05-22"]

    def _run(self, failing):
        processor = _StubProcessor()
        processed: list[str] = []

        def process_for_date(d):
            processed.append(d)
            if d in failing:
                raise RuntimeError(f"boom {d}")

        with (
            patch.object(
                processor, "get_most_recent_missing_dates", return_value=self.DATES
            ),
            patch.object(processor, "process_for_date", side_effect=process_for_date),
            patch("src.processors.process.r") as mock_r,
            patch("src.processors.batch.alert") as mock_alert,
        ):
            processor.process()
        marked = [call.args[1] for call in mock_r.hset.call_args_list]
        return processed, marked, mock_alert

    def test_one_failure_does_not_block_the_rest(self):
        processed, marked, mock_alert = self._run(failing={"2026-05-15"})
        # every meeting was attempted even though the middle one raised
        self.assertEqual(processed, self.DATES)
        # only the successful dates were marked done (failure retried next run)
        self.assertEqual(marked, ["2026-05-08", "2026-05-22"])
        # exactly one batched alert names the failure
        mock_alert.assert_called_once()
        self.assertIn("2026-05-15", mock_alert.call_args.args[1])

    def test_no_alert_when_all_succeed(self):
        processed, marked, mock_alert = self._run(failing=set())
        self.assertEqual(marked, self.DATES)
        mock_alert.assert_not_called()


class TestProcessHooks(unittest.TestCase):
    """The template-method seams subclasses use instead of re-owning the loop."""

    def test_before_run_runs_once_before_any_date(self):
        processor = _StubProcessor()
        order: list[str] = []

        with (
            patch.object(
                processor, "before_run", side_effect=lambda: order.append("before")
            ),
            patch.object(
                processor, "get_most_recent_missing_dates", return_value=["2026-05-08"]
            ),
            patch.object(
                processor,
                "process_for_date",
                side_effect=lambda d: order.append(f"process:{d}"),
            ),
            patch("src.processors.process.r"),
            patch("src.processors.batch.alert"),
        ):
            processor.process()

        # before_run fires first, then the per-date work.
        self.assertEqual(order, ["before", "process:2026-05-08"])

    def test_applies_floor_false_keeps_dates_below_the_floor(self):
        processor = _StubProcessor()
        processor.applies_floor = False
        processed: list[str] = []

        with (
            patch.object(
                processor, "get_most_recent_missing_dates", return_value=["2020-01-01"]
            ),
            patch.object(processor, "process_for_date", side_effect=processed.append),
            patch("src.processors.process.r"),
            patch("src.processors.batch.alert"),
        ):
            # A high floor would normally drop this 2020 date; applies_floor=False
            # (the downloader's setting) means the worklist is trusted as-is.
            processor.process(floor=datetime(2026, 1, 1))

        self.assertEqual(processed, ["2020-01-01"])

    def test_applies_floor_true_drops_dates_below_the_floor(self):
        processor = _StubProcessor()  # applies_floor defaults True
        processed: list[str] = []

        with (
            patch.object(
                processor,
                "get_most_recent_missing_dates",
                return_value=["2020-01-01", "2026-06-01"],
            ),
            patch.object(processor, "process_for_date", side_effect=processed.append),
            patch("src.processors.process.r"),
            patch("src.processors.batch.alert"),
        ):
            processor.process(floor=datetime(2026, 1, 1))

        # Only the date on/after the floor is processed.
        self.assertEqual(processed, ["2026-06-01"])


if __name__ == "__main__":
    unittest.main()
