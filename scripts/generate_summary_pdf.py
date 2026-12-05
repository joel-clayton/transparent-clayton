"""Generate a shareable summary PDF for one or more meetings (TRA-194).

Renders a meeting's canonical ``sections.json`` into a self-contained, mobile-legible
PDF a resident can post to Facebook groups, WhatsApp threads or Nextdoor. Each content
item carries a "watch from here" deep link into the backup video (single-part meetings
only for now — multi-part per-part mapping is a later increment), and the page carries
QR codes (video + online summary) and an "unofficial, AI-generated" disclaimer.

On-demand only: this does NOT publish anywhere (no Drive upload, no Discord post, no
wiki edit) — it reads the summary already on disk and writes a ``.pdf``. It does read
the backup video link from Redis (for the per-item "watch from here" deep links), so
Redis must be reachable; a meeting with no single-part video simply omits those links.
A meeting whose summary is legacy (no ``sections.json``) is skipped, since the PDF is
built from the section data.

    python scripts/generate_summary_pdf.py --type cc_mtg "2026-10-06 07_00 PM"
    python scripts/generate_summary_pdf.py --type cc_mtg "2026-10-06 07_00 PM" --out ~/pdfs
"""

from __future__ import annotations

import argparse
import os
import re
from datetime import date


def _safe_filename(name: str) -> str:
    return re.sub(r"[^\w .-]", "_", name).strip()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--type", dest="type_key", required=True, help="e.g. cc_mtg")
    parser.add_argument(
        "meeting_keys", nargs="+", help='meeting key(s), e.g. "2026-10-06 07_00 PM"'
    )
    parser.add_argument(
        "--out", default="generated_pdfs", help="output directory (created if absent)"
    )
    args = parser.parse_args()

    # Imported here so --help works without Redis/sqlite available.
    import json

    from src.processors.enrich import Enricher
    from src.processors.helpers.summary_pdf import render_summary_pdf
    from src.processors.helpers.summary_pdf_resolve import build_pdf_meeting
    from src.types import MEETING_TYPE_BY_SOURCE

    source_type = next(
        (s for s, mt in MEETING_TYPE_BY_SOURCE.items() if mt.key == args.type_key),
        None,
    )
    if source_type is None:
        valid = ", ".join(mt.key for mt in MEETING_TYPE_BY_SOURCE.values())
        raise SystemExit(f"Unknown --type {args.type_key!r}; choose one of: {valid}")

    enricher = Enricher(source_type)
    meeting_type = enricher.meeting_type
    os.makedirs(args.out, exist_ok=True)
    today = date.today().isoformat()

    print(f"Generate summary PDFs — type: {meeting_type.display_name}  out: {args.out}")
    for key in args.meeting_keys:
        sections_path = enricher._summary_path(key, ".sections.json")
        if not os.path.exists(sections_path):
            print(f"  {key}: no sections.json (legacy or not summarized) — skipped")
            continue
        with open(sections_path, encoding="utf-8") as fh:
            sections = json.load(fh).get("sections", [])
        if not sections:
            print(f"  {key}: empty sections.json — skipped")
            continue

        # build_pdf_meeting resolves the backup-video parts + transcript links itself.
        meeting = build_pdf_meeting(meeting_type, key, sections, generated_on=today)
        out_path = os.path.join(
            args.out, _safe_filename(f"Clayton {meeting_type.display_name} {key}.pdf")
        )
        with open(out_path, "wb") as fh:
            fh.write(render_summary_pdf(meeting))
        n = len(meeting.video_parts or [])
        if n == 0:
            note = "  (no backup video: watch links/QR omitted)"
        elif n == 1:
            note = ""
        elif meeting.item_video_links:
            note = f"  ({n}-part video: per-item watch links mapped)"
        else:
            note = f"  ({n}-part video: parts linked; per-item links need durations)"
        print(f"  {key}: wrote {out_path}{note}")


if __name__ == "__main__":
    main()
