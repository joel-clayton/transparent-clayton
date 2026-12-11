import logging
import unittest
from unittest.mock import patch

from src.processors.batch import run_batch

_LOG = logging.getLogger("test_batch")


class TestRunBatch(unittest.TestCase):
    ITEMS = ["a", "b", "c"]

    def _run(self, failing):
        handled: list[str] = []
        marked: list[str] = []

        def handle(item):
            handled.append(item)
            if item in failing:
                raise RuntimeError(f"boom {item}")

        with patch("src.processors.batch.alert") as mock_alert:
            failures = run_batch(
                self.ITEMS,
                handle,
                label="WIDGET(s)",
                logger=_LOG,
                on_success=marked.append,
            )
        return handled, marked, failures, mock_alert

    def test_all_succeed_marks_each_and_does_not_alert(self):
        handled, marked, failures, mock_alert = self._run(failing=set())
        self.assertEqual(handled, self.ITEMS)
        self.assertEqual(marked, self.ITEMS)  # on_success ran for every item
        self.assertEqual(failures, [])
        mock_alert.assert_not_called()

    def test_one_failure_isolated_unmarked_and_one_alert(self):
        handled, marked, failures, mock_alert = self._run(failing={"b"})
        # Every item attempted even though the middle one raised,
        self.assertEqual(handled, self.ITEMS)
        # the failed item was NOT marked (on_success skipped) so it retries,
        self.assertEqual(marked, ["a", "c"])
        self.assertEqual(failures, ["b: boom b"])
        # and exactly one batched alert names the batch and the failure.
        mock_alert.assert_called_once()
        body = mock_alert.call_args.args[1]
        self.assertIn("1 WIDGET(s) failed this run", body)
        self.assertIn("b: boom b", body)

    def test_describe_names_items_in_the_alert(self):
        with patch("src.processors.batch.alert") as mock_alert:
            run_batch(
                [("2026-06-02", "Agenda")],
                lambda item: (_ for _ in ()).throw(RuntimeError("nope")),
                label="doc(s)",
                logger=_LOG,
                describe=lambda item: f"{item[0]} / {item[1]}",
            )
        self.assertIn("2026-06-02 / Agenda: nope", mock_alert.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
