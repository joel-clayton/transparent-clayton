"""A common seam for the pipeline's output destinations (Phase 3, TRA-132).

The workflow used to call each publishing processor directly and in a fixed
order. ``Publisher`` wraps those processors behind one interface so the workflow
can dispatch destinations uniformly, skip disabled ones (TRA-133), and let the
reconciliation script query each destination the same way (TRA-137/138/143).

This module introduces the abstraction only — it does not change what runs. Every
destination defaults to enabled, so the pipeline behaves exactly as before until
a destination is explicitly turned off.
"""

from abc import ABC

from src import settings
from src.meeting_types import MeetingType
from src.processors.dispatch import ProcessorFactory, run_across_types


def is_destination_enabled(destination: str) -> bool:
    """Whether a publishing destination is turned on.

    Every destination defaults to enabled. A destination is off when it is named
    in ``DISABLED_PUBLISHERS`` (settings), or when that set contains the special
    token ``"all"`` — the disk-only install, where nothing is published remotely
    and every artifact simply lives on disk.
    """
    disabled = settings.DISABLED_PUBLISHERS
    return "all" not in disabled and destination not in disabled


class Publisher(ABC):
    """One publishing stage that sends processed meeting assets to a destination.

    Subclasses wrap an existing processor (or processors) so behavior is
    unchanged; they only add a uniform ``run``/``is_enabled`` surface and a place
    to hang reconciliation later.
    """

    #: Stage key used by the workflow and the registry (e.g. "upload_video").
    name: str
    #: Config grouping for enable/disable (e.g. "youtube", "google_docs", "wiki").
    #: Several stages may share a destination (transcripts + documents = Drive).
    destination: str
    #: The processor this stage wraps. ``run`` fans it out across every meeting
    #: type, so a publisher declares its processor instead of copying the loop.
    processor_class: ProcessorFactory

    def is_enabled(self) -> bool:
        return is_destination_enabled(self.destination)

    def run(self) -> None:
        """Execute this stage across all meeting types, idempotently."""
        run_across_types(self.processor_class)

    def reconcile_state(
        self, meeting_type: MeetingType, meeting_key: str
    ) -> object | None:
        """What this destination holds for a meeting, for the reconciliation
        script to query uniformly.

        Optional extension point: ``None`` means this publisher does not yet
        participate in reconciliation. Concrete publishers gain real
        implementations as reconcile grows to cover each destination
        (TRA-137/138/143).
        """
        return None
