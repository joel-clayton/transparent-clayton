import atexit
import os
import shutil
import sys
import tempfile
from typing import List

from celery_app import r
import pywikibot
from pywikibot.textlib import Section

from src.constants import (
    WIKI_UPDATED_KEY,
    WIKI_REFRESH_KEY,
)
from src.processors.constants import WIKI_NO_MATERIALS_PAGE
from src.processors.meeting_publisher import MeetingPublisher
from src.processors.rendering.page_model import (
    humanize_meeting_key,
)
from src.processors.rendering.wikitext import (
    insert_sections_in_date_order,
    markdown_to_mediawiki,
    remove_section_by_date,
    render_meeting_section,
    render_meeting_table_row,
    render_no_materials_page,
    render_transparency_page,
)
from src.types import JobType, SourceType, WikiMeeting
from src.util import (
    get_year_string_from_string,
    get_date_or_datetime_string_from_string,
    get_date_string_from_string,
    send_to_discord_bots,
)

# Backwards-compatible aliases: the rendering helpers moved to
# ``src.processors.rendering`` in TRA-161 M1 but are still imported from this module
# by tests and by summary_pdf_resolve. ``insert_sections_in_date_order`` and
# ``remove_section_by_date`` are used directly below; the rest are pure re-exports.
_humanize_meeting_key = humanize_meeting_key
_markdown_to_mediawiki = markdown_to_mediawiki

__all__ = [
    "WikiUpdater",
    "_humanize_meeting_key",
    "_markdown_to_mediawiki",
    "insert_sections_in_date_order",
    "remove_section_by_date",
    "render_meeting_table_row",
    "render_no_materials_page",
]


class WikiUpdater(MeetingPublisher):
    job_type = JobType.UPDATE_WIKI
    ledger_key = WIKI_UPDATED_KEY

    def __init__(self, source_type: SourceType) -> None:
        super().__init__(source_type)
        self.site = self.authenticate()

    def authenticate(self) -> "pywikibot.site.APISite":
        url = os.environ.get("WIKI_URL")
        user = os.environ.get("WIKI_USERNAME")
        password = os.environ.get("WIKI_PASSWORD")
        if not all([url, user, password]):
            sys.exit("Set WIKI_URL, WIKI_USERNAME, WIKI_PASSWORD environment variables")

        # pywikibot insists on reading user-config.py / user-password.py from disk
        # before it will log in. We write minimal versions into a temp dir and point
        # PYWIKIBOT_DIR at it. The dir is cleaned up on exit.
        config_dir = tempfile.mkdtemp(prefix="pwb_")
        atexit.register(shutil.rmtree, config_dir, ignore_errors=True)
        os.environ["PYWIKIBOT_DIR"] = config_dir

        with open(os.path.join(config_dir, "user-config.py"), "w") as f:
            f.write("password_file = 'user-password.py'\n")
        pw_path = os.path.join(config_dir, "user-password.py")
        with open(pw_path, "w") as f:
            f.write(f"({user!r}, {password!r})\n")
        os.chmod(pw_path, 0o600)

        import pywikibot  # noqa: E402  (must come after PYWIKIBOT_DIR is set)
        from pywikibot import config as pwb_config  # noqa: E402

        # First Site() resolves the auto-generated family name from the URL.
        site = pywikibot.Site(url=url)
        pwb_config.usernames[site.family.name] = {site.code: user}

        # Re-instantiate so the registered username is bound to this site.
        site = pywikibot.Site(url=url)
        site.login()
        self.logger.info(
            f"Logged in as {site.user()} on {site.family.name}:{site.code}"
        )
        return site

    def get_sections_from_wiki_page(self, page_name: str) -> list:
        from pywikibot import textlib

        page = pywikibot.Page(self.site, page_name)
        if page.exists():
            return textlib.extract_sections(page.text, self.site).sections

        return []

    def gather_output_dates(self) -> List:
        """
        Gather years for the last 6 months
        Read year pages if they exist
        Parse dates out of text from table headers
        if dates for calculated output dates, create a year page
        """
        input_dates = self.gather_input_dates()
        input_years = sorted(
            set([get_year_string_from_string(input_date) for input_date in input_dates])
        )
        pages_to_scrape = [
            self.meeting_type.wiki_year_template.format(year) for year in input_years
        ]

        dates = []
        for page in pages_to_scrape:
            sections = self.get_sections_from_wiki_page(page)
            for section in sections:
                key = get_date_or_datetime_string_from_string(section.title)
                if key:
                    dates.append(key)
        return sorted(dates)

    def get_most_recent_missing_dates(self) -> List[str]:
        """
        Deals in meeting keys, i.e. full datetimes, when available
        :return:
        """
        self.input_keys = sorted(self.gather_input_dates())
        self.output_keys = sorted(self.gather_output_dates())

        input_dates = [get_date_string_from_string(d) for d in self.input_keys]
        dates = []
        for key, date in zip(self.input_keys, input_dates):
            if key in self.output_keys or date in self.output_keys:
                continue
            dates.append(key)

        return dates

    def format_wiki_section(self, meeting_details: WikiMeeting) -> List[Section]:
        """Render one meeting to MediaWiki sections: gather its data into a
        backend-agnostic :class:`MeetingContent`, then emit via the wikitext emitter."""
        return render_meeting_section(self._build_meeting_content(meeting_details))

    def update_page_sections_for_page(
        self, page_name: str, sections: List[Section], date: str
    ) -> None:
        # Save whenever there are sections — including for a page that does not
        # exist yet, which creates it. The previous ``if page.exists()`` guard
        # silently skipped every new meeting type's year page (only pages that
        # already existed, e.g. City Council, were ever saved).
        if not sections:
            return
        page = pywikibot.Page(self.site, page_name)
        # Separate sections with a blank line so every heading starts on its own
        # line. A freshly rendered section's content does not end in a newline, so
        # a plain "".join glued the next "== date ==" onto the previous line —
        # which MediaWiki then does not parse as a heading, so the meeting is
        # never seen as present and gets re-appended every run (duplicating it).
        # strip()+join keeps this idempotent (re-saving yields identical text).
        page.text = (
            "\n\n".join(f"{s.title}{s.content}".strip("\n") for s in sections) + "\n"
        )
        page.save(summary=f"Added new meeting: {date}")

    def process_for_date(self, date: str) -> None:
        meeting_details = self.gather_meeting_details(date)
        new_section_group = self.format_wiki_section(meeting_details)
        new_section_title = self.derive_correct_date_header(date)
        # Compare in the same (internal) date format the existing section titles
        # normalize to; otherwise the natural-format header sorts above every ISO
        # date and the entry is always inserted at the top (see the helper).
        new_section_key = get_date_or_datetime_string_from_string(new_section_title)

        page = self.meeting_type.wiki_year_template.format(
            get_year_string_from_string(date)
        )
        current_sections = self.get_sections_from_wiki_page(page)
        new_page_sections = insert_sections_in_date_order(
            current_sections, new_section_group, new_section_key
        )

        if new_page_sections:
            self.update_page_sections_for_page(page, new_page_sections, date)
        self.logger.info(f"processed wiki update for {date}")
        send_to_discord_bots(f"{self.job_type.name} completed for {date}")

    def update_transparency_page(self) -> None:
        """Regenerate the single combined 'Meetings Without Published Materials'
        page from every configured type's no-asset set. Idempotent: only saves
        when the body changes, so meetings that later publish materials fall off
        automatically.
        """
        content = self.gather_transparency_content()
        body = render_transparency_page(content)
        page = pywikibot.Page(self.site, WIKI_NO_MATERIALS_PAGE)
        if page.text.strip() != body.strip():
            page.text = body
            page.save(summary="Updated meetings without published materials")
            self.logger.info(
                "Updated transparency page with %d meeting(s)", len(content.entries)
            )

    def _refresh_upgraded_meetings(self) -> None:
        """Remove the wiki entry for any meeting flagged for refresh (its assets
        grew, e.g. a video posted late, or its AI summary was (re)generated) so the
        normal pass re-adds it with current content. The wiki otherwise never
        re-renders an existing entry.

        Flagged meetings are grouped by year and each year page is fetched and saved
        once — a backfill can flag many meetings, and a page read per meeting would
        be O(N) wiki round-trips (mostly no-ops, since a freshly-rendered meeting is
        not on the page yet).
        """
        refresh_key = self.meeting_type.redis_key(WIKI_REFRESH_KEY)
        members = list(r.smembers(refresh_key) or set())
        # A single-meeting run (backfill --key) sets ``only_keys``: refresh just that
        # meeting and leave other flagged ones for their own pass — clearing them here
        # would strip their entries without re-adding them.
        only = getattr(self, "only_keys", None)
        if only is not None:
            members = [
                m
                for m in members
                if (m.decode("utf-8") if isinstance(m, bytes) else m) in only
            ]
        keys = [m.decode("utf-8") if isinstance(m, bytes) else m for m in members]
        by_year: dict[str, list[str]] = {}
        for key in keys:
            by_year.setdefault(get_year_string_from_string(key), []).append(key)

        for year, year_keys in by_year.items():
            page = pywikibot.Page(
                self.site, self.meeting_type.wiki_year_template.format(year)
            )
            if not page.exists():
                continue
            text = page.text
            cleared: list[str] = []
            for key in year_keys:
                text, removed = remove_section_by_date(text, key)
                if removed:
                    cleared.append(key)
            if cleared:
                page.text = text
                page.save(summary=f"Refreshing {len(cleared)} meeting(s) (updated)")
                self.logger.info("Cleared for refresh: %s", ", ".join(cleared))
        # Clear all flags regardless: the normal pass re-adds, and a stale flag must
        # not cause repeated churn on every run.
        if members:
            r.srem(refresh_key, *members)

    def before_run(self) -> None:
        self._refresh_upgraded_meetings()
        self.update_transparency_page()
