"""The pipeline's per-item processing contract, in one place (TRA-207).

Every stage does the same thing to a batch of independent artifacts: process
them one at a time, let a single artifact's failure neither abort the batch nor
mark that artifact done, collect the failures, and raise exactly one batched
ACTIONABLE alert at the end. That discipline used to be copy-pasted into each
processor's ``process`` loop (and, in one case, silently dropped — a stage that
only logged failures and never alerted). ``run_batch`` is the single
implementation they all call now.

The item granularity is deliberately left to the caller: a stage keyed on
meeting dates passes date strings, the document stages pass ``(meeting, label,
url)`` tuples. What is shared is the *isolation + mark-on-success + batched
alert* contract, not the shape of an item.
"""

import logging
from typing import Callable, Iterable, TypeVar

from src.scrapers.alerting import AlertLevel, alert

T = TypeVar("T")


def run_batch(
    items: Iterable[T],
    handle: Callable[[T], None],
    *,
    label: str,
    logger: logging.Logger,
    describe: Callable[[T], str] = str,
    on_success: Callable[[T], None] | None = None,
) -> list[str]:
    """Process ``items`` with ``handle``, isolating each item's failure.

    - ``handle(item)`` does the work and raises on failure.
    - ``on_success(item)`` runs only after ``handle`` returns without raising
      (e.g. writing the idempotency ledger entry), so a failed item stays
      unmarked and is retried on the next run.
    - ``describe(item)`` names the item in logs and the alert; defaults to
      ``str``.
    - ``label`` names the batch in the alert, e.g. ``"DOWNLOAD meeting(s)"``.

    Returns the list of failure descriptions (``"<item>: <error>"``); callers
    usually ignore it. A non-empty list triggers one ACTIONABLE alert.
    """
    failures: list[str] = []
    for item in items:
        try:
            handle(item)
        except Exception as exc:
            # One item's failure must not abort the rest of the batch. Log it,
            # collect it, and carry on; the item is left unmarked (on_success is
            # skipped) so the next run retries it.
            logger.error("Failed %s for %s: %s", label, describe(item), exc)
            failures.append(f"{describe(item)}: {exc}")
            continue
        if on_success is not None:
            on_success(item)

    if failures:
        alert(
            AlertLevel.ACTIONABLE,
            f"{len(failures)} {label} failed this run:\n- " + "\n- ".join(failures),
        )
    return failures
