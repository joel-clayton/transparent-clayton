import unittest
from unittest.mock import patch

from src.processors.helpers import video_links as mod
from src.types import MEETING_TYPE_BY_SOURCE, SourceType

CC = MEETING_TYPE_BY_SOURCE[SourceType.CITY_COUNCIL_MEETING]
KEY = "2026-10-06 07_00 PM"


def _link(part: int) -> bytes:
    # scan_iter yields the link keys (as bytes), and r.get is called with them as-is.
    return f"video_link.cc_mtg.{KEY}.{part}".encode()


def _dur(part: int) -> str:
    # the duration key is built from the template (a str), so r.get sees a str here.
    return f"video_duration.cc_mtg.{KEY}.{part}"


class TestResolveVideoParts(unittest.TestCase):
    def test_orders_parts_and_pairs_durations(self):
        with patch.object(mod, "r") as r_mock:
            # scan_iter yields keys out of order; the result must be part-ordered.
            r_mock.scan_iter.return_value = [_link(2), _link(1), _link(3)]
            store = {
                _link(1): b"u1",
                _link(2): b"u2",
                _link(3): b"u3",
                _dur(1): b"100.5",
                _dur(2): b"200",
                # part 3 has no duration captured yet -> None
            }
            r_mock.get.side_effect = lambda k: store.get(k)
            self.assertEqual(
                mod.resolve_video_parts(CC, KEY),
                [("u1", 100.5), ("u2", 200.0), ("u3", None)],
            )

    def test_empty_when_no_parts(self):
        with patch.object(mod, "r") as r_mock:
            r_mock.scan_iter.return_value = []
            self.assertEqual(mod.resolve_video_parts(CC, KEY), [])

    def test_degrades_to_empty_on_redis_error(self):
        with patch.object(mod, "r") as r_mock:
            r_mock.scan_iter.side_effect = RuntimeError("redis down")
            self.assertEqual(mod.resolve_video_parts(CC, KEY), [])

    def test_bad_duration_value_falls_back_to_none(self):
        with patch.object(mod, "r") as r_mock:
            r_mock.scan_iter.return_value = [_link(1)]
            store = {_link(1): b"u1", _dur(1): b"not-a-number"}
            r_mock.get.side_effect = lambda k: store.get(k)
            self.assertEqual(mod.resolve_video_parts(CC, KEY), [("u1", None)])


if __name__ == "__main__":
    unittest.main()
