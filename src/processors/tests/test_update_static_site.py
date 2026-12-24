"""StaticSiteUpdater output side — TRA-161 M1 Slice 2.

The gathering (building ``MeetingContent``) is shared with the wiki and pinned by
``test_update_wiki.py`` + the rendering-seam tests; the Markdown surface is pinned
by ``test_markdown.py``. These tests cover what is specific to the static backend:
where files land, that a run re-renders every meeting, and that the generated index
+ transparency pages link to pages that exist.
"""

import logging
import os
import tempfile
import unittest
from unittest.mock import patch

from src.meeting_types import CITY_COUNCIL
from src.processors.rendering.page_model import AssetLink, MeetingContent
from src.processors.update_static_site import StaticSiteUpdater


class _Updater(StaticSiteUpdater):
    """A StaticSiteUpdater with ``__init__`` (Redis/MeetingType wiring) bypassed and
    the backend-agnostic gathering stubbed, so only the output side is exercised."""

    def __init__(self, docs_dir: str, keys: list[str], orphans: list[str] = []):
        self._orphans = orphans
        self.meeting_type = CITY_COUNCIL
        self.docs_dir = docs_dir
        self.type_slug = "city-council"
        self.input_keys = sorted(keys)
        self._keys = keys
        self.logger = logging.getLogger("test-static-site")
        self.written_paths: set[str] = set()

    def gather_input_dates(self):
        return list(self._keys) + list(self._orphans)

    def _detail_keys(self):
        return set(self._keys)

    def _build_meeting_content(self, meeting_details):  # type: ignore[override]
        key = meeting_details["key"]
        return MeetingContent(
            key=key,
            display_header=self.derive_correct_date_header(key),
            assets=[AssetLink("Video", f"https://c/{key}")],
        )

    def gather_meeting_details(self, date):  # type: ignore[override]
        return {"key": date}


class TestMeetingPath(unittest.TestCase):
    def test_path_is_under_type_and_year_with_slugged_key(self):
        u = _Updater("/docs", ["2026-05-08 07_00 PM"])
        self.assertEqual(
            u._meeting_path("2026-05-08 07_00 PM"),
            os.path.join(
                "/docs", "meetings", "city-council", "2026", "2026-05-08-07-00-pm.md"
            ),
        )


class TestRenderRun(unittest.TestCase):
    def test_process_writes_a_page_per_meeting_and_indexes_link_to_them(self):
        keys = ["2026-05-08 07_00 PM", "2026-06-10 07_00 PM"]
        with tempfile.TemporaryDirectory() as docs:
            u = _Updater(docs, keys)
            for key in u.get_most_recent_missing_dates():
                u.process_for_date(key)
            u.clean_up()

            # One file per meeting.
            for slug in ("2026-05-08-07-00-pm", "2026-06-10-07-00-pm"):
                page = os.path.join(
                    docs, "meetings", "city-council", "2026", f"{slug}.md"
                )
                self.assertTrue(os.path.exists(page), page)

            # Year index links to each meeting file (which exists → strict-clean).
            year_index = os.path.join(
                docs, "meetings", "city-council", "2026", "index.md"
            )
            text = open(year_index, encoding="utf-8").read()
            self.assertIn("(2026-05-08-07-00-pm.md)", text)
            self.assertIn("(2026-06-10-07-00-pm.md)", text)
            self.assertLess(text.index("June 10"), text.index("May 08"))  # newest first

            # Type landing links to the year index.
            type_index = os.path.join(docs, "meetings", "city-council", "index.md")
            self.assertIn("(2026/index.md)", open(type_index, encoding="utf-8").read())

            # Every written page is recorded (docs-relative, forward-slash) so the
            # publisher can build the content-repo stale-cleanup manifest.
            self.assertIn(
                "meetings/city-council/2026/2026-05-08-07-00-pm.md", u.written_paths
            )
            self.assertIn("meetings/city-council/2026/index.md", u.written_paths)
            self.assertIn("meetings/city-council/index.md", u.written_paths)

    def test_keys_without_meeting_details_are_neither_rendered_nor_indexed(self):
        # A date-only orphan used to crash clean_up; a datetime one got a dead link.
        orphans = ["2021-11-21", "2026-05-05 06_51 PM"]
        with tempfile.TemporaryDirectory() as docs:
            u = _Updater(docs, ["2026-05-05 07_00 PM"], orphans)
            with self.assertLogs("test-static-site", "WARNING"):
                self.assertEqual(
                    u.get_most_recent_missing_dates(), ["2026-05-05 07_00 PM"]
                )
            u.process_for_date("2026-05-05 07_00 PM")
            u.clean_up()

            type_dir = os.path.join(docs, "meetings", "city-council")
            self.assertFalse(os.path.exists(os.path.join(type_dir, "2021")))
            with open(os.path.join(type_dir, "2026", "index.md")) as handle:
                self.assertNotIn("06-51", handle.read())

    def test_write_site_pages_links_only_present_types(self):
        with tempfile.TemporaryDirectory() as docs:
            # Render one type so its landing page exists.
            u = _Updater(docs, ["2026-05-08 07_00 PM"])
            for key in u.get_most_recent_missing_dates():
                u.process_for_date(key)
            u.clean_up()

            # Stub the transparency gather so no Redis is needed.
            from src.processors.rendering.page_model import TransparencyContent

            u.gather_transparency_content = lambda: TransparencyContent()  # type: ignore[method-assign]
            u.write_site_pages()

            meetings_index = open(
                os.path.join(docs, "meetings", "index.md"), encoding="utf-8"
            ).read()
            self.assertIn("(city-council/index.md)", meetings_index)
            # A configured-but-unrendered type is not linked (no broken link).
            self.assertNotIn("planning-commission/index.md", meetings_index)
            self.assertTrue(os.path.exists(os.path.join(docs, "transparency.md")))


class TestKeywordsForKey(unittest.TestCase):
    """The publisher reads keywords from the ``.sections.json`` sidecar; missing or
    corrupt data degrades to ``[]``."""

    def _read(self, sidecar: str | None) -> list[str]:
        u = _Updater("/docs", [])
        with tempfile.TemporaryDirectory() as root:
            bucket = os.path.join(root, CITY_COUNCIL.disk_bucket)
            os.makedirs(bucket)
            if sidecar is not None:
                name = CITY_COUNCIL.file_template.format("2026-05-08", ".md")
                path = os.path.join(bucket, name[:-3] + ".sections.json")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(sidecar)
            with patch("src.processors.meeting_publisher.SUMMARIES_DIR", root):
                return u._keywords_for_key("2026-05-08")

    def test_reads_sidecar_and_degrades_when_missing_or_corrupt(self):
        good = '{"sections": [{"keywords": ["Zoning", "zoning"]}, {"keywords": ["Budget"]}]}'
        self.assertEqual(self._read(good), ["Zoning", "Budget"])
        self.assertEqual(self._read(None), [])
        self.assertEqual(self._read("{not json"), [])
        self.assertEqual(self._read('{"sections": 5}'), [])


if __name__ == "__main__":
    unittest.main()
