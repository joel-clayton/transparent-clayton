"""Render meetings to the Zensical static-site Markdown tree (TRA-161 M1 Slice 2).

The static backend is a *pure re-render* of the canonical on-disk store: every run
re-emits a standalone Markdown page per meeting plus the generated index and
transparency pages, into the publisher-owned ``meetings/`` subtree under the
MkDocs ``docs`` dir. Because each meeting is its own file, re-rendering is
idempotent and cheap — unlike the MediaWiki backend there is no shared year page
to mutate and so no refresh-flag lifecycle. The on-disk store stays canonical; the
site is a function of it.

This gathers the same data as :class:`WikiUpdater` (both subclass
:class:`MeetingPublisher`) and differs only in output: Markdown files written to
disk rather than wikitext pushed to pywikibot.
"""

import os
from typing import List, Tuple

from celery_app import r

from src.constants import DETAIL_KEY, STATIC_SITE_UPDATED_KEY
from src.processors.meeting_publisher import MeetingPublisher, _decode
from src.processors.rendering.markdown import (
    meeting_rel_path,
    render_meetings_index,
    render_meeting_page,
    render_transparency_page,
    render_type_index,
    render_year_index,
    slugify,
)
from src.settings import STATIC_SITE_DOCS_DIR
from src.types import JobType, MEETING_TYPE_BY_SOURCE, SourceType
from src.util import get_year_string_from_string

#: Everything the publisher generates lives under this subtree of the docs dir, so
#: authored pages (``docs/index.md``, future ``docs/articles/**``) are never
#: touched (M4 reserves them; M1 just never writes outside here + transparency.md).
MEETINGS_SUBDIR = "meetings"
TRANSPARENCY_FILE = "transparency.md"


def _write(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(text)


class StaticSiteUpdater(MeetingPublisher):
    job_type = JobType.UPDATE_STATIC_SITE
    ledger_key = STATIC_SITE_UPDATED_KEY
    # Pure re-render: ignore the pipeline floor and (re)emit every meeting on disk
    # each run, so a regenerated summary or a late-arriving asset is always picked
    # up and every indexed meeting is guaranteed to have a page (no broken links).
    applies_floor = False

    def __init__(self, source_type: SourceType) -> None:
        super().__init__(source_type)
        self.docs_dir = STATIC_SITE_DOCS_DIR
        self.type_slug = slugify(self.meeting_type.display_name)
        # Docs-relative (forward-slash) paths this instance has written this cycle;
        # the publisher unions these across types to drive the content-repo
        # stale-page manifest (M2). Harmless in M1 offline mode (just unused).
        self.written_paths: set[str] = set()

    def _emit(self, path: str, text: str) -> None:
        """Write a generated page and record its docs-relative path for the
        content-repo manifest (see :mod:`src.publishers.content_repo`)."""
        _write(path, text)
        self.written_paths.add(
            os.path.relpath(path, self.docs_dir).replace(os.sep, "/")
        )

    # --- paths ---------------------------------------------------------------

    def _meeting_path(self, key: str) -> str:
        year = get_year_string_from_string(key)
        return os.path.join(
            self.docs_dir, *meeting_rel_path(self.type_slug, year, key).split("/")
        )

    def _type_dir(self) -> str:
        return os.path.join(self.docs_dir, MEETINGS_SUBDIR, self.type_slug)

    # --- per-meeting output --------------------------------------------------

    def _detail_keys(self) -> set[str]:
        fields = r.hkeys(self.meeting_type.redis_key(DETAIL_KEY)) or []
        return {_decode(field) for field in fields}

    def get_most_recent_missing_dates(self) -> List[str]:
        """Every renderable meeting, not just unseen ones: the static site is a full
        re-render. Sets ``input_keys`` (the date-header disambiguation and the index
        pages both need the whole run's keys).

        With no floor, the disk also yields transcripts that never got a detail
        record (legacy date-only files, duplicates keyed by video start time).
        They cannot be rendered, so they are left out here: otherwise each fails
        every run, and the indexes would link to pages that don't exist."""
        keys = sorted(self.gather_input_dates())
        known = self._detail_keys()
        orphans = [key for key in keys if key not in known]
        if orphans:
            self.logger.warning(
                "Skipping %d key(s) with no meeting details: %s",
                len(orphans),
                ", ".join(orphans),
            )
        self.input_keys = [key for key in keys if key in known]
        return list(self.input_keys)

    def process_for_date(self, date: str) -> None:
        meeting_details = self.gather_meeting_details(date)
        content = self._build_meeting_content(meeting_details)
        page = render_meeting_page(content, type_display=self.meeting_type.display_name)
        self._emit(self._meeting_path(content.key), page)
        self.logger.info("Rendered static-site page for %s", content.key)

    def clean_up(self) -> None:
        """After every meeting page for this type is written, (re)generate this
        type's per-year index pages and its landing page, linking only to pages that
        exist — so ``mkdocs build --strict`` sees no broken links."""
        by_year: dict[str, List[Tuple[str, str]]] = {}
        for key in sorted(self.input_keys, reverse=True):
            year = get_year_string_from_string(key)
            display = self.derive_correct_date_header(key)
            # Link relative to the year index (same directory as the meeting page).
            by_year.setdefault(year, []).append((display, f"{slugify(key)}.md"))

        display_name = self.meeting_type.display_name
        for year, meetings in by_year.items():
            self._emit(
                os.path.join(self._type_dir(), year, "index.md"),
                render_year_index(display_name, year, meetings),
            )

        # The type landing page links to each year index (newest year first).
        years = [(year, f"{year}/index.md") for year in sorted(by_year, reverse=True)]
        self._emit(
            os.path.join(self._type_dir(), "index.md"),
            render_type_index(display_name, years),
        )

    # --- site-wide pages (written once per run, after all types) -------------

    def write_site_pages(self) -> None:
        """Generate the pages that span every meeting type: the meetings root index
        and the combined transparency page. Called once by the publisher after all
        types have rendered, so the root links only to type landing pages that were
        actually written this run.
        """
        meetings_root = os.path.join(self.docs_dir, MEETINGS_SUBDIR)
        present: List[Tuple[str, str]] = []
        for meeting_type in MEETING_TYPE_BY_SOURCE.values():
            type_slug = slugify(meeting_type.display_name)
            if os.path.exists(os.path.join(meetings_root, type_slug, "index.md")):
                present.append((meeting_type.display_name, f"{type_slug}/index.md"))
        self._emit(
            os.path.join(meetings_root, "index.md"),
            render_meetings_index(present),
        )
        self._emit(
            os.path.join(self.docs_dir, TRANSPARENCY_FILE),
            render_transparency_page(self.gather_transparency_content()),
        )
        self.logger.info("Wrote static-site index + transparency pages")
