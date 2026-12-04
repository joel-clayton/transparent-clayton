"""One-time migration: seed the ``summary_pdf_shared.<type>`` ledger before first
enabling the summary-PDF stage.

The summary-PDF stage (:class:`~src.processors.publish_summary_pdf.SummaryPdfSharer`)
is opt-in (``SUMMARY_PDF_ENABLED``). Its "already shared" ledger
(SUMMARY_PDF_SHARED_KEY) starts empty, so on its first enabled run it would treat
*every* meeting that already has a section summary on disk as needing a PDF — rendering,
uploading to Drive, and posting a Discord link for hundreds of historical meetings in a
single run.

This script records the current summarized meetings as already shared, so once the flag
is turned on only a genuinely new (or deliberately re-queued) summary produces a PDF +
Discord post — no full-history backfill. Run it once, with the worker stopped, right
before setting ``SUMMARY_PDF_ENABLED=true``. It is idempotent (a second run adds
nothing) and touches nothing but the ledger (no Drive, no Discord).

To (re-)share a specific meeting later, drop it from the ledger:
``HDEL summary_pdf_shared.<type> "<meeting key>"`` — the next run re-renders just that one
(updating the same Drive file in place) and re-posts its link.

Read-only audit by default; ``--execute`` applies.

    python scripts/seed_summary_pdf_ledger.py                 # audit all types
    python scripts/seed_summary_pdf_ledger.py --execute
    python scripts/seed_summary_pdf_ledger.py --type cc_mtg --execute
"""

from __future__ import annotations

import argparse

from src.constants import SUMMARY_PDF_SHARED_KEY
from src.meeting_types import MEETING_TYPES


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--type", dest="type_key", help="one type key (e.g. cc_mtg); default: all"
    )
    parser.add_argument(
        "--execute", action="store_true", help="apply (default: read-only audit)"
    )
    args = parser.parse_args()

    # Imported here so --help works without Redis available.
    from celery_app import r
    from src.processors.rag_index import scan_summaries

    types = [mt for mt in MEETING_TYPES if not args.type_key or mt.key == args.type_key]
    if args.type_key and not types:
        valid = ", ".join(mt.key for mt in MEETING_TYPES)
        raise SystemExit(f"Unknown --type {args.type_key!r}; choose one of: {valid}")

    mode = "EXECUTE (writes)" if args.execute else "AUDIT (read-only)"
    print(f"Seed summary-PDF ledger — mode: {mode}")
    for mt in types:
        # Only section-engine summaries (sections.json) — the exact worklist the stage
        # builds (SummaryPdfSharer.gather_input_dates); a legacy .md-only summary is
        # never in the stage's input, so it does not belong in the ledger.
        indexed, _legacy = scan_summaries(mt)
        summarized = sorted(indexed)
        ledger_key = mt.redis_key(SUMMARY_PDF_SHARED_KEY)
        already = {
            k.decode("utf-8") if isinstance(k, bytes) else k
            for k in (r.hkeys(ledger_key) or [])
        }
        to_add = [k for k in summarized if k not in already]
        print(
            f"  {mt.display_name}: {len(summarized)} summarized, "
            f"{len(already)} already in ledger, {len(to_add)} to seed"
        )
        if args.execute and to_add:
            r.hset(ledger_key, mapping={k: 1 for k in to_add})
    if not args.execute:
        print("Audit only — re-run with --execute to apply.")


if __name__ == "__main__":
    main()
