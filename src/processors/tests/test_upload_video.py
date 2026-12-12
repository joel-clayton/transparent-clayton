import os
import unittest
from unittest.mock import MagicMock, patch

from src.processors.tests._helpers import TempDirTestCase, make_uploader
from src.processors.upload_video import VideoUploader
from src.util import get_part_num_from_string


def _item(title, vid):
    return {"snippet": {"title": title, "resourceId": {"videoId": vid}}}


class TestGetRecentVideoTitlesPaginates(unittest.TestCase):
    """The idempotency check must see EVERY uploaded video (across all pages),
    or once the channel exceeds one page the pipeline re-uploads duplicates."""

    def test_follows_all_pages_and_filters_links_to_this_type(self):
        uploader = make_uploader(VideoUploader)  # defaults to City Council
        page1 = {
            "items": [
                _item("Clayton CA City Council Meeting 2026-06-16 07:00 PM", "cc1"),
                _item(
                    "Clayton CA Planning Commission Meeting 2026-05-26 07:00 PM", "pc"
                ),
            ]
        }
        page2 = {
            "items": [
                _item("Clayton CA City Council Meeting 2026-07-07 07:00 PM", "cc2"),
            ]
        }
        req1, req2 = MagicMock(), MagicMock()
        req1.execute.return_value = page1
        req2.execute.return_value = page2
        pi = MagicMock()
        pi.list.return_value = req1
        pi.list_next.side_effect = [req2, None]  # page2, then stop
        uploader.service = MagicMock()
        uploader.service.playlistItems.return_value = pi

        with patch.object(uploader, "update_video_links_in_redis") as upd:
            titles = uploader.get_recent_video_titles("UPLOADS")

        # Titles from BOTH pages are returned (nothing scrolls off).
        self.assertEqual(len(titles), 3)
        self.assertIn("Clayton CA City Council Meeting 2026-07-07 07:00 PM", titles)
        # Only this type's titles get their links recorded (no cross-type write).
        recorded = upd.call_args.args[0]  # {title: video_id} for this type only
        self.assertEqual(len(recorded), 2)
        self.assertIn("Clayton CA City Council Meeting 2026-06-16 07:00 PM", recorded)
        self.assertIn("Clayton CA City Council Meeting 2026-07-07 07:00 PM", recorded)
        self.assertNotIn(
            "Clayton CA Planning Commission Meeting 2026-05-26 07:00 PM", recorded
        )


class TestPlaylistsFetchedOnce(unittest.TestCase):
    """A type with no playlists yet must not re-list the whole channel on every
    resolve: _playlists_fetched guards that (TRA-163)."""

    def test_lists_at_most_once_per_run(self):
        uploader = make_uploader(VideoUploader)
        uploader.service = MagicMock()
        pl = uploader.service.playlists.return_value
        pl.list.return_value.execute.return_value = {"items": []}  # none for this type
        pl.list_next.return_value = None
        with patch.object(uploader, "create_playlist_for_year", return_value="new"):
            uploader.get_playlist_for_year("2026")  # fetches once
            uploader.get_playlist_for_year("2027")  # must not re-fetch
        pl.list.assert_called_once()

    def test_truncated_listing_blocks_create_but_not_a_found_year(self):
        # A capped listing must not abort a type whose playlist was found, but must
        # refuse to create one for a not-found year (it may exist on an unlisted page).
        uploader = make_uploader(VideoUploader)
        uploader.service = MagicMock()
        pl = uploader.service.playlists.return_value
        pl.list.return_value.execute.return_value = {
            "items": [
                {"id": "cc26", "snippet": {"title": "2026 City Council Meetings"}}
            ]
        }
        pl.list_next.return_value = MagicMock()  # more pages -> truncated
        with patch("src.processors.upload_video.MAX_UPLOADS_PAGES", 1):
            uploader.get_playlists()
        self.assertTrue(uploader._playlists_truncated)
        self.assertEqual(uploader.get_playlist_for_year("2026"), "cc26")  # found: ok
        with self.assertRaises(RuntimeError):
            uploader.get_playlist_for_year("2027")  # not found + truncated: refuse


class TestVideoUploaderGatherDedup(TempDirTestCase):
    """During the flat->bucket transition a compressed file can exist in both the
    per-type bucket and the legacy flat dir; gather_dates must return it once (the
    bucket copy) so it doesn't consume two upload slots."""

    FNAME = "Clayton CA City Council Meeting 2026-05-26 - 000.mp4"

    def test_same_file_in_bucket_and_flat_counts_once(self):
        uploader = make_uploader(VideoUploader)  # City Council
        bucket_dir = os.path.join(self.tmpdir, "City Council")
        os.makedirs(bucket_dir)
        self.touch(self.FNAME, bucket_dir)
        self.touch(self.FNAME)  # legacy flat copy of the same meeting
        result = uploader.gather_dates(self.tmpdir)
        self.assertEqual(result, [os.path.join(bucket_dir, self.FNAME)])


class TestGetPartNumFromString(unittest.TestCase):
    def setUp(self):
        self.uploader = make_uploader(VideoUploader)

    def test_extracts_explicit_part_number(self):
        self.assertEqual(get_part_num_from_string("foo part 5 bar"), 5)

    def test_extracts_three_digit_segment_number_offset_by_one(self):
        self.assertEqual(
            get_part_num_from_string(
                "Clayton CA City Council Meeting 2026-05-08 - 002.mp4"
            ),
            3,
        )

    def test_returns_one_when_no_part_info(self):
        self.assertEqual(get_part_num_from_string("nothing relevant here"), 1)

    def test_three_digit_segment_zero_returns_one(self):
        self.assertEqual(
            get_part_num_from_string(
                "Clayton CA City Council Meeting 2026-05-08 - 000.mp4"
            ),
            1,
        )


class TestGetOutputTitleFromInput(unittest.TestCase):
    def setUp(self):
        self.uploader = make_uploader(VideoUploader)

    def test_datetime_input_produces_datetime_title(self):
        title = self.uploader.get_output_title_from_input(
            "/path/Clayton CA City Council Meeting 2026-05-08 07_00 PM - 000.mp4"
        )
        self.assertEqual(title, "Clayton CA City Council Meeting 2026-05-08 07:00 PM")

    def test_date_input_produces_date_title(self):
        title = self.uploader.get_output_title_from_input(
            "/path/Clayton CA City Council Meeting 2026-05-08 - 000.mp4"
        )
        self.assertEqual(title, "Clayton CA City Council Meeting 2026-05-08")

    def test_appends_part_suffix_for_segment_after_first(self):
        title = self.uploader.get_output_title_from_input(
            "/path/Clayton CA City Council Meeting 2026-05-08 - 002.mp4"
        )
        self.assertEqual(title, "Clayton CA City Council Meeting 2026-05-08 part 3")

    def test_single_file_without_part_marker_has_no_suffix(self):
        # A single-file video (no ``NNN.`` segment marker) must not raise; it
        # previously left part_str unbound and failed the upload for the meeting.
        title = self.uploader.get_output_title_from_input(
            "/path/Clayton CA City Council Meeting 2025-06-03 07_00 PM.mp4"
        )
        self.assertEqual(title, "Clayton CA City Council Meeting 2025-06-03 07:00 PM")


class TestVideoUploaderGatherDates(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.uploader = make_uploader(VideoUploader)

    def test_returns_absolute_paths_matching_compressed_pattern(self):
        self.touch("Clayton CA City Council Meeting 2026-05-08 - 000.mp4")
        self.touch("Clayton CA City Council Meeting 2026-06-01 - 000.mp4")
        result = self.uploader.gather_dates(self.tmpdir)
        self.assertEqual(len(result), 2)
        self.assertTrue(all(os.path.isabs(p) for p in result))
        self.assertTrue(any("2026-05-08" in p for p in result))
        self.assertTrue(any("2026-06-01" in p for p in result))

    def test_skips_files_not_matching_compressed_pattern(self):
        self.touch("Random Other File.mp4")
        self.assertEqual(self.uploader.gather_dates(self.tmpdir), [])


class TestGetMostRecentMissingDates(unittest.TestCase):
    def setUp(self):
        self.uploader = make_uploader(VideoUploader)

    def _patch_gather(self, inputs, outputs):
        return (
            patch.object(self.uploader, "gather_input_dates", return_value=inputs),
            patch.object(self.uploader, "gather_output_dates", return_value=outputs),
        )

    def test_date_only_inputs_dont_collapse_to_same_key(self):
        inputs = [
            "/x/Clayton CA City Council Meeting 2026-05-08 - 000.mp4",
            "/x/Clayton CA City Council Meeting 2026-06-01 - 000.mp4",
        ]
        p_in, p_out = self._patch_gather(inputs, [])
        with p_in, p_out:
            missing = self.uploader.get_most_recent_missing_dates()
        self.assertEqual(len(missing), 2)

    def test_excludes_already_uploaded(self):
        inputs = [
            "/x/Clayton CA City Council Meeting 2026-05-08 - 000.mp4",
            "/x/Clayton CA City Council Meeting 2026-06-01 - 000.mp4",
        ]
        outputs = ["Clayton CA City Council Meeting 2026-05-08"]
        p_in, p_out = self._patch_gather(inputs, outputs)
        with p_in, p_out:
            missing = self.uploader.get_most_recent_missing_dates()
        self.assertEqual(len(missing), 1)
        self.assertIn("2026-06-01", missing[0])

    def test_datetime_inputs_keyed_separately(self):
        inputs = [
            "/x/Clayton CA City Council Meeting 2026-05-08 07_00 PM - 000.mp4",
            "/x/Clayton CA City Council Meeting 2026-05-08 - 000.mp4",
        ]
        p_in, p_out = self._patch_gather(inputs, [])
        with p_in, p_out:
            missing = self.uploader.get_most_recent_missing_dates()
        self.assertEqual(len(missing), 2)


class TestProcessForDateFailsLoudly(unittest.TestCase):
    """A failed upload must NOT be reported as completed (TRA-123): it used to
    swallow the HttpError and fall through to log_complete + a 'completed'
    Discord message, so a date that hit YouTube's daily limit was marked done
    and silently skipped."""

    def test_http_error_raises_and_does_not_report_completed(self):
        from googleapiclient.errors import HttpError

        uploader = make_uploader(VideoUploader)
        uploader.service = MagicMock()  # truthy: skip re-auth
        uploader.playlists_by_year = {"2026": "cc26"}
        uploader._playlists_fetched = True  # skip get_playlists()
        date = "/vol/Clayton CA City Council Meeting 2026-05-08 07_00 PM - 000.mp4"
        err = HttpError(MagicMock(status=403), b"dailyLimitExceeded")

        with (
            patch("src.processors.upload_video.get_file_size_in_mb", return_value=999),
            patch("src.processors.upload_video.send_to_discord_bots") as discord,
            patch.object(uploader, "get_publish_datetime", return_value=""),
            patch.object(uploader, "initialize_upload", side_effect=err),
        ):
            with self.assertRaises(Exception):
                uploader.process_for_date(date)
            discord.assert_not_called()  # never falsely reports "completed"


class TestProcessForDatePersistsLinkImmediately(unittest.TestCase):
    """A successful upload must persist video_link in the SAME run (TRA-206).

    video_link was previously written only by the start-of-stage resync
    (get_recent_video_titles), which lists videos already on the channel when the
    stage began — so a freshly-uploaded video's link didn't land until the next
    cycle. A meeting whose enrich/wiki/PDF finished in the same cycle as its upload
    then published with no video links. process_for_date now writes the link right
    after the upload, keyed by title like the resync (so the two never diverge)."""

    def test_writes_title_keyed_video_link_right_after_upload(self):
        uploader = make_uploader(VideoUploader)  # City Council
        uploader.service = MagicMock()  # truthy: skip re-auth
        uploader.playlists_by_year = {"2026": "cc26"}
        uploader._playlists_fetched = True  # skip get_playlists()
        # Datetime key -> single-video "000" segment, part 1.
        date = "/vol/Clayton CA City Council Meeting 2026-05-08 07_00 PM - 000.mp4"

        with (
            patch("src.processors.upload_video.get_file_size_in_mb", return_value=999),
            patch("src.processors.upload_video.send_to_discord_bots"),
            patch("src.processors.upload_video.r") as r_mock,
            patch.object(uploader, "get_publish_datetime", return_value=""),
            patch.object(uploader, "initialize_upload", return_value="VID123"),
            patch.object(uploader, "add_video_to_playlist"),
            patch.object(uploader, "_record_video_duration"),
            patch.object(uploader, "log_complete_for_date"),
        ):
            uploader.process_for_date(date)

        # The single-segment "000" title resolves to meeting_key + part 1.
        r_mock.set.assert_any_call(
            "video_link.cc_mtg.2026-05-08 07_00 PM.1",
            "https://www.youtube.com/watch?v=VID123",
        )

    def test_no_link_written_when_upload_returns_no_id(self):
        uploader = make_uploader(VideoUploader)
        uploader.service = MagicMock()
        uploader.playlists_by_year = {"2026": "cc26"}
        uploader._playlists_fetched = True
        date = "/vol/Clayton CA City Council Meeting 2026-05-08 07_00 PM - 000.mp4"

        with (
            patch("src.processors.upload_video.get_file_size_in_mb", return_value=999),
            patch("src.processors.upload_video.send_to_discord_bots"),
            patch("src.processors.upload_video.r") as r_mock,
            patch.object(uploader, "get_publish_datetime", return_value=""),
            patch.object(uploader, "initialize_upload", return_value=""),
        ):
            with self.assertRaises(Exception):
                uploader.process_for_date(date)
        r_mock.set.assert_not_called()


class TestPlaylistBucketing(unittest.TestCase):
    """Videos must only resolve to THIS meeting type's playlist (TRA-155): the old
    get_playlists mapped every year-titled playlist to this type's key, so a
    non-City-Council upload landed in a City Council playlist."""

    def _uploader_with_playlists(self, items):
        uploader = make_uploader(VideoUploader)  # City Council
        uploader.service = MagicMock()
        playlists = uploader.service.playlists.return_value
        playlists.list.return_value.execute.return_value = {"items": items}
        playlists.list_next.return_value = None  # single page
        return uploader

    def test_get_playlists_records_only_this_types_playlists(self):
        items = [
            {"id": "cc26", "snippet": {"title": "2026 City Council Meetings"}},
            {"id": "pc26", "snippet": {"title": "2026 Planning Commission Meetings"}},
            {"id": "misc", "snippet": {"title": "Watch later"}},  # no year
        ]
        uploader = self._uploader_with_playlists(items)
        uploader.get_playlists()
        # Only the City Council playlist is recorded — never the PC one.
        self.assertEqual(uploader.playlists_by_year, {"2026": "cc26"})

    def test_get_playlist_for_year_resolves_from_type_list_else_creates(self):
        uploader = make_uploader(VideoUploader)
        uploader.playlists_by_year = {"2026": "cc26", "2025": "cc25"}
        uploader._playlists_fetched = True  # already listed; don't re-fetch
        # A year present in this type's list resolves without creating.
        with patch.object(uploader, "create_playlist_for_year") as create:
            self.assertEqual(uploader.get_playlist_for_year("2026"), "cc26")
        create.assert_not_called()
        # A year not in the list creates the type's own playlist (a stale pointer
        # for another type is never consulted — the resolver doesn't read Redis).
        with patch.object(
            uploader, "create_playlist_for_year", return_value="new24"
        ) as create:
            self.assertEqual(uploader.get_playlist_for_year("2024"), "new24")
        create.assert_called_once_with("2024")


class TestUploadChunkSize(unittest.TestCase):
    def test_chunksize_is_a_valid_resumable_multiple_of_256kb(self):
        # YouTube's resumable upload requires the chunk size to be a multiple of 256 KB;
        # a finite value (not -1) is what enables chunk-level resume for large uploads.
        from src.processors.upload_video import UPLOAD_CHUNKSIZE

        self.assertGreater(UPLOAD_CHUNKSIZE, 0)
        self.assertEqual(UPLOAD_CHUNKSIZE % (256 * 1024), 0)


class TestResumableUploadErrorReset(unittest.TestCase):
    def test_stale_error_does_not_re_trigger_on_later_good_chunks(self):
        # One transient error, then many good chunks: `error` must be cleared per chunk
        # so the good chunks don't keep re-entering the retry branch and exit().
        from src.processors.upload_video import MAX_RETRIES

        uploader = make_uploader(VideoUploader)
        request = MagicMock()
        request.next_chunk.side_effect = (
            [IOError("transient blip")]
            + [(MagicMock(), None)] * (MAX_RETRIES + 5)
            + [(MagicMock(), {"id": "vid123"})]
        )
        with (
            patch("src.processors.upload_video.time.sleep"),
            patch("src.processors.upload_video.random.random", return_value=0),
        ):
            self.assertEqual(uploader.resumable_upload(request), "vid123")

    def test_non_consecutive_blips_do_not_exhaust_the_retry_budget(self):
        # Many transient errors, EACH followed by a successful chunk, across a large
        # upload. retry must reset on success so MAX_RETRIES caps consecutive failures,
        # not total blips over a steadily-progressing multi-chunk upload.
        from src.processors.upload_video import MAX_RETRIES

        uploader = make_uploader(VideoUploader)
        request = MagicMock()
        # (MAX_RETRIES + 3) errors total, none back-to-back -> would exit() without reset.
        interleaved: list = []
        for _ in range(MAX_RETRIES + 3):
            interleaved.append(IOError("transient blip"))
            interleaved.append((MagicMock(), None))
        request.next_chunk.side_effect = interleaved + [(MagicMock(), {"id": "vid123"})]
        with (
            patch("src.processors.upload_video.time.sleep"),
            patch("src.processors.upload_video.random.random", return_value=0),
        ):
            self.assertEqual(uploader.resumable_upload(request), "vid123")

    def test_retry_exhaustion_raises_catchable_error_not_systemexit(self):
        # Exhausting retries must raise a normal Exception (catchable by callers'
        # `except Exception`), not exit()/SystemExit which would escape it.
        from src.processors.upload_video import MAX_RETRIES

        uploader = make_uploader(VideoUploader)
        request = MagicMock()
        request.next_chunk.side_effect = [IOError("down")] * (MAX_RETRIES + 1)
        with (
            patch("src.processors.upload_video.time.sleep"),
            patch("src.processors.upload_video.random.random", return_value=0),
        ):
            with self.assertRaises(Exception) as ctx:
                uploader.resumable_upload(request)
        self.assertNotIsInstance(ctx.exception, SystemExit)


class TestRecordVideoDuration(unittest.TestCase):
    def test_probes_local_file_and_stores_duration_keyed_like_the_link(self):
        uploader = make_uploader(VideoUploader)  # City Council
        # part-2 title -> same meeting_key + part_num that update_video_links_in_redis
        # derives, so the duration key lines up with the video_link key.
        title = "Clayton CA City Council Meeting 2026-06-16 07:00 PM part 2"
        with (
            patch("ffmpeg.probe", return_value={"format": {"duration": "3601.5"}}),
            patch("src.processors.upload_video.r") as r_mock,
        ):
            uploader._record_video_duration(title, "/videos/clip.mp4")
        key, val = r_mock.set.call_args.args
        self.assertEqual(key, "video_duration.cc_mtg.2026-06-16 07_00 PM.2")
        self.assertEqual(val, 3601.5)

    def test_never_raises_on_probe_failure(self):
        uploader = make_uploader(VideoUploader)
        with (
            patch("ffmpeg.probe", side_effect=RuntimeError("bad file")),
            patch("src.processors.upload_video.r") as r_mock,
        ):
            uploader._record_video_duration("t", "/x")  # must not raise
        r_mock.set.assert_not_called()


if __name__ == "__main__":
    unittest.main()
