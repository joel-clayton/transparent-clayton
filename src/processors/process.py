import logging
import os
import re
from datetime import date, datetime
from typing import List

from celery_app import r
from src.constants import DATETIME_PATTERN, DATETIME_FORMAT, DATE_PATTERN, DATE_FORMAT
from src.meeting_types import MeetingType
from src.processors.constants import EARLIEST
from src.types import (
    JobType,
    SourceType,
    MEETING_TYPE_BY_SOURCE,
    job_file_formats,
    job_paths,
    type_stubs,
    source_job_file_templates,
)
from src.storage_layout import (
    iter_stage_files,
    resolve_existing_file,
    write_dir_for_bucket,
)
from src.processors.batch import run_batch
from src.util import get_datetime_string_from_string, get_date_string_from_string


class Processor:
    #: The stage this processor performs; set as a class attribute by each
    #: subclass. Names the Redis ledger segment and this processor's logger.
    job_type: JobType
    #: The ledger constant (e.g. ``COMPRESSED_KEY``) this stage marks completion
    #: in; ``__init__`` scopes it to the meeting type to build ``redis_key``.
    ledger_key: str
    source_type: SourceType
    meeting_type: MeetingType
    redis_key: str
    # Earliest meeting date this run will process; process() overwrites it per run.
    # Subclasses whose process_for_date floors (e.g. the transcript uploader) read
    # this so a backfill's lower floor reaches them too.
    _floor: datetime = EARLIEST
    # Whether the shared loop drops dates before ``process()``'s floor. True for
    # every stage keyed on meeting dates; the downloader sets it False because its
    # worklist (SCRAPED_KEY) is already bounded and is not date-floored.
    applies_floor: bool = True

    def __init__(self, source_type: SourceType) -> None:
        # One constructor contract for every stage: take the SourceType, derive the
        # MeetingType and the per-type ledger key. Subclasses declare job_type and
        # ledger_key as class attributes and only override __init__ to set up extra
        # per-run state (e.g. an authenticated service client).
        self.source_type = source_type
        self.meeting_type = MEETING_TYPE_BY_SOURCE[source_type]
        self.redis_key = self.meeting_type.redis_key(self.ledger_key)
        self.logger = logging.getLogger(f"{__name__}::{self.job_type.name}")

    def construct_filename_for_date(
        self, date: str, job_type: JobType | None = None
    ) -> str:
        if not job_type:
            job_type = self.job_type
        file_name_template = source_job_file_templates[self.source_type][job_type]
        file_format = job_file_formats[job_type]
        return file_name_template.format(date, file_format)

    def construct_filepath_for_date(
        self, date: str, job_type: JobType | None = None
    ) -> str:
        if not job_type:
            job_type = self.job_type
        file_name = self.construct_filename_for_date(date, job_type)
        base_dir = job_paths[job_type]
        bucket = MEETING_TYPE_BY_SOURCE[self.source_type].disk_bucket
        # Resolve against existing files (per-type bucket, then legacy flat during
        # the transition); when neither exists this is an imminent write, so ensure
        # the bucket dir. write_dir_for_bucket no-ops on an unmounted volume, so the
        # write still fails loudly rather than landing on the boot disk.
        resolved = resolve_existing_file(base_dir, bucket, file_name)
        if not os.path.exists(resolved):
            write_dir_for_bucket(base_dir, bucket)
        return str(resolved)

    def gather_dates(self, dir_path: str) -> list:
        """
        Get all dates from file names in a stage directory, filtered to this
        meeting type. Reads this type's per-type bucket plus the legacy flat
        layout (transition). Deduped with a set because the same date can appear in
        both layouts mid-transition; callers treat the result as a date set.
        """
        file_name_stub = type_stubs.get(self.source_type, "")
        bucket = MEETING_TYPE_BY_SOURCE[self.source_type].disk_bucket
        dates = []
        for full in iter_stage_files(dir_path, bucket):
            name = os.path.basename(full)
            if file_name_stub not in name:
                continue
            datetime_match = re.search(DATETIME_PATTERN, name)
            if datetime_match:
                dates.append(datetime_match.group(0))
            else:
                date_match = re.search(DATE_PATTERN, name)
                if date_match:
                    dates.append(date_match.group(0))
        return sorted(set(dates))

    def gather_input_dates(self) -> List:
        raise NotImplementedError

    def gather_output_dates(self) -> List:
        raise NotImplementedError

    def extract_date_or_datetime(self, text: str) -> datetime | date | None:
        datetime_str = get_datetime_string_from_string(text)
        if datetime_str:
            try:
                return datetime.strptime(datetime_str, DATETIME_FORMAT)
            except ValueError as e:
                self.logger.debug(f"Could not parse datetime from {text}: {e}")

        date_str = get_date_string_from_string(text)
        if date_str:
            try:
                return datetime.strptime(date_str, DATE_FORMAT).date()
            except ValueError as e:
                self.logger.debug(f"Could not parse date from {text}: {e}")
        return None

    def extract_datetime_object(self, text: str) -> datetime | None:
        parsed = self.extract_date_or_datetime(text)
        if parsed is None:
            return None
        if isinstance(parsed, datetime):
            return parsed
        return datetime.combine(parsed, datetime.min.time())

    def get_most_recent_missing_dates(self) -> List[str]:
        input_dates = sorted(self.gather_input_dates())
        output_dates = sorted(self.gather_output_dates())
        return sorted(list(set(input_dates) - set(output_dates)))

    def clean_up(self) -> None:
        self.logger.debug("No clean up needed")

    def log_complete_for_date(self, date: str) -> None:
        self.logger.info(f"{self.job_type} is complete for {date}")

    def process_for_date(self, date: str) -> None:
        raise NotImplementedError

    def before_run(self) -> None:
        """Hook run once before the batch, for setup that must precede any
        per-date work — e.g. recording pre-existing ("legacy") summaries, or
        stripping wiki entries flagged for refresh so the normal pass re-adds
        them. Default: nothing. Subclasses override this instead of re-wrapping
        ``process`` so the batch contract below stays in one place (TRA-207)."""

    def _after_floor(self, date_str: str, floor: datetime) -> bool:
        """Whether ``date_str`` is on or after ``floor``. An unparseable date is
        kept (returns True) so it reaches ``process_for_date`` and surfaces as a
        real failure rather than being silently dropped."""
        dt = self.extract_datetime_object(date_str)
        return dt is None or dt >= floor

    def _mark_processed(self, date_str: str) -> None:
        # Mark done only after process_for_date succeeds (run_batch calls this as
        # its on_success), so a failed date stays unmarked and is retried next run.
        r.hset(self.redis_key, date_str, 1)
        self.log_complete_for_date(date_str)

    def process(self, floor: datetime = EARLIEST) -> None:
        # ``floor`` is the earliest meeting date this run will process. It defaults
        # to EARLIEST (the live pipeline is post-floor only); the history backfill
        # passes a lower floor to reach the pre-floor archive, without changing the
        # floor for the hourly worker.
        self._floor = floor
        self.before_run()
        missing_dates: List[str] = self.get_most_recent_missing_dates()
        self.logger.debug(f"Missing dates for job {self.job_type}: {missing_dates}")
        if self.applies_floor:
            missing_dates = [d for d in missing_dates if self._after_floor(d, floor)]
        # The shared batch contract: process each date, isolate failures, mark
        # only on success, and raise one batched alert (see batch.run_batch).
        run_batch(
            missing_dates,
            self.process_for_date,
            label=f"{self.job_type.name} meeting(s)",
            logger=self.logger,
            on_success=self._mark_processed,
        )
        self.clean_up()
        self.logger.info(f"{self.job_type} is Done")
