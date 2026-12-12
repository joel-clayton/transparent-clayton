"""The single place a pipeline stage fans out across meeting types.

Every stage — scrape-fed processors in ``src/tasks.py`` and the publishers in
``src/publishers`` — runs the same processor once per configured meeting type.
That loop used to be hand-copied at each stage (and the publisher layer copied
the task layer wholesale). ``run_across_types`` is the one implementation they all
call, so adding or reordering meeting types touches exactly one line of logic.
"""

from typing import Callable, Protocol

from src.types import MEETING_TYPE_BY_SOURCE, SourceType


class SupportsProcess(Protocol):
    """A per-type stage worker: constructed from a ``SourceType``, run via
    ``process()``. Every ``Processor`` subclass and the standalone document
    classes satisfy it."""

    def process(self) -> None: ...


#: A class (or any callable) that builds a per-type worker from a ``SourceType``.
ProcessorFactory = Callable[[SourceType], SupportsProcess]


def run_across_types(processor_class: ProcessorFactory) -> None:
    """Run ``processor_class`` once for every configured meeting type.

    Processors are keyed on the ``SourceType`` enum and derive their
    ``MeetingType`` internally, so the one argument each stage needs is the
    source type — this loop supplies it for all of them.
    """
    for source_type in MEETING_TYPE_BY_SOURCE:
        processor_class(source_type).process()
