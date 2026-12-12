import unittest
from unittest.mock import patch

from src.processors.dispatch import run_across_types
from src.types import MEETING_TYPE_BY_SOURCE, SourceType


class TestRunAcrossTypes(unittest.TestCase):
    def test_constructs_and_runs_once_per_configured_meeting_type(self):
        constructed: list[SourceType] = []
        processed: list[SourceType] = []

        class _Spy:
            def __init__(self, source_type: SourceType) -> None:
                self.source_type = source_type
                constructed.append(source_type)

            def process(self) -> None:
                processed.append(self.source_type)

        run_across_types(_Spy)

        expected = list(MEETING_TYPE_BY_SOURCE)
        # Every configured type is constructed once and processed once, in order.
        self.assertEqual(constructed, expected)
        self.assertEqual(processed, expected)

    def test_passes_the_source_type_through_to_the_processor(self):
        with patch.dict(
            "src.processors.dispatch.MEETING_TYPE_BY_SOURCE",
            {SourceType.CITY_COUNCIL_MEETING: object()},
            clear=True,
        ):
            seen: list[SourceType] = []
            run_across_types(
                lambda st: type("P", (), {"process": lambda self: seen.append(st)})()
            )
        self.assertEqual(seen, [SourceType.CITY_COUNCIL_MEETING])


if __name__ == "__main__":
    unittest.main()
