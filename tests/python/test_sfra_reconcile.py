"""Synthetic TEST extract checks. No browser or Banner session required."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import MagicMock, call, patch

from playwright.sync_api import Error as PlaywrightError

from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview, reconcile


EXPECTED = ("TEST_A", "TEST_B", "0007")


class PageTests(unittest.TestCase):
    def test_requires_matching_page_numbers_and_page_sizes(self):
        frame = MagicMock()
        controls = frame.locator.return_value.evaluate_all
        controls.return_value = [["2", "20"], ["2", "20"]]
        self.assertEqual(reconcile._pager_state(frame), (2, 20))
        for invalid in ([], [None], [["1", "20"], ["2", "20"]], [["1", "20"], ["1", "10"]],
                        [["", "20"]], [["1", "0"]], [["1", "10"]] * 3):
            with self.subTest(controls=invalid):
                controls.return_value = invalid
                self.assertIsNone(reconcile._pager_state(frame))

    def test_old_or_partially_rendered_rows_are_never_counted_as_a_new_page(self):
        frame = MagicMock()
        prior = ("TEST_X", "TEST_Y", "TEST_Z")
        cells = frame.locator.return_value
        cells.evaluate_all.side_effect = [prior, (), EXPECTED[:2], (*EXPECTED[:2], ""), EXPECTED]
        with patch.object(reconcile, "_pager_state", side_effect=[(1, 10), None] + [(2, 10)] * 6):
            self.assertEqual(reconcile._read_page(frame, 2, 10, len(EXPECTED), prior), EXPECTED)
        self.assertEqual(cells.evaluate_all.call_count, 5)

    def test_incomplete_or_stale_pages_time_out_without_content_in_the_error(self):
        for values in (EXPECTED, EXPECTED[:2], ("TEST_A", "TEST_B", None), (*EXPECTED, "TEST_EXTRA")):
            frame = MagicMock()
            frame.locator.return_value.evaluate_all.return_value = values
            with (
                self.subTest(values=values),
                patch.object(reconcile, "_pager_state", return_value=(2, 10)),
                patch.object(reconcile, "monotonic", side_effect=[0, 1, 20]),
                self.assertRaises(WorkflowUserError) as error,
            ):
                reconcile._read_page(frame, 2, 10, len(EXPECTED), EXPECTED)
            self.assertNotIn("TEST_A", str(error.exception))

    def test_skipped_page_or_changed_size_cannot_contribute_rows(self):
        for current in ((3, 10), (2, 50), None):
            frame = MagicMock()
            with (
                self.subTest(state=current),
                patch.object(reconcile, "_pager_state", return_value=current),
                patch.object(reconcile, "monotonic", side_effect=[0, 1, 20]),
                self.assertRaises(WorkflowUserError),
            ):
                reconcile._read_page(frame, 2, 10, len(EXPECTED), ())
            frame.locator.return_value.evaluate_all.assert_not_called()


class PaginationTests(unittest.TestCase):
    def setUp(self):
        self.frame = MagicMock()
        self.expected = tuple(f"TEST_{i}" for i in range(23))
        self.population = preview.Population(self.frame, "SYNTHETIC", len(self.expected))
        self.environment = self.enterContext(patch.object(reconcile, "verify_test_form"))
        self.keys = self.enterContext(patch.object(preview, "verify_result_keys"))
        self.count = self.enterContext(patch.object(preview, "read_count", return_value=len(self.expected)))
        self.state = self.enterContext(patch.object(reconcile, "_pager_state"))
        self.state.side_effect = [(1, 10), (1, 10), (2, 10)]
        self.pagers = self.frame.locator.return_value
        self.pagers.evaluate_all.return_value = True
        self.advance = self.pagers.first.locator.return_value.click
        self.pages = self.enterContext(patch.object(reconcile, "_read_page"))
        self.pages.side_effect = [self.expected[:10], self.expected[10:20], self.expected[20:]]

    def test_three_pages_include_short_last_page_and_advance_only_twice(self):
        self.assertEqual(reconcile.verify_membership(self.population, tuple(reversed(self.expected))), 23)
        self.assertEqual(self.pages.call_args_list, [
            call(self.frame, 1, 10, 10, ()),
            call(self.frame, 2, 10, 10, self.expected[:10]),
            call(self.frame, 3, 10, 3, self.expected[10:20]),
        ])
        self.assertEqual(self.advance.call_count, 2)

    def test_duplicate_across_pages_fails_even_at_the_correct_total(self):
        self.pages.side_effect = [self.expected[:10], self.expected[10:20], self.expected[:3]]
        with self.assertRaisesRegex(WorkflowUserError, "Missing 3"):
            reconcile.verify_membership(self.population, self.expected)

    def test_ambiguous_paging_or_changed_credentials_prevents_navigation(self):
        for states in ([None], [(2, 10)], [(1, 10), (1, 20)]):
            self.state.side_effect = states
            with self.subTest(states=states), self.assertRaises(WorkflowUserError):
                reconcile.verify_membership(self.population, self.expected)
        self.state.side_effect = [(1, 10)]
        self.keys.side_effect = [None, WorkflowUserError("Operator changed")]
        with self.assertRaisesRegex(WorkflowUserError, "Operator"):
            reconcile.verify_membership(self.population, self.expected)
        self.advance.assert_not_called()

    def test_missing_or_disabled_next_page_never_clicks(self):
        self.pagers.evaluate_all.return_value = False
        with self.assertRaisesRegex(WorkflowUserError, "Next Page"):
            reconcile.verify_membership(self.population, self.expected)
        self.advance.assert_not_called()


class MembershipTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.frame = MagicMock()
        self.population = preview.Population(self.frame, "SYNTHETIC_OPERATOR", len(EXPECTED))
        self.environment = self.enterContext(patch.object(reconcile, "verify_test_form"))
        self.keys = self.enterContext(patch.object(preview, "verify_result_keys"))
        self.count = self.enterContext(patch.object(preview, "read_count", return_value=len(EXPECTED)))
        self.read = self.enterContext(patch.object(reconcile, "_read_ids", return_value=EXPECTED))

    def test_sort_order_does_not_matter_and_checks_surround_the_read(self):
        self.read.return_value = tuple(reversed(EXPECTED))
        self.assertEqual(reconcile.verify_membership(self.population, EXPECTED), len(EXPECTED))
        self.assertEqual(self.environment.call_args_list, [call(self.frame, "GLAEXTR")] * 2)
        self.assertEqual(self.keys.call_args_list, [call(self.frame, self.population.operator)] * 2)
        self.assertEqual(self.count.call_count, 2)
        self.assertEqual(self.output.getvalue(), "")

    def test_invalid_files_and_count_mismatches_never_read_ids(self):
        for values in ((), EXPECTED[:-1], EXPECTED + ("TEST_X",), ("TEST_A", "TEST_B", ""),
                       ("TEST_A", "TEST_B", "TEST_B"), ("TEST_A", "TEST_B", " bad")):
            with self.subTest(values=values), self.assertRaises(WorkflowUserError):
                reconcile.verify_membership(self.population, values)
        self.read.assert_not_called()

    def test_blank_operator_never_reads_ids(self):
        with self.assertRaisesRegex(WorkflowUserError, "operator"):
            reconcile.verify_membership(preview.Population(self.frame, "", len(EXPECTED)), EXPECTED)
        self.read.assert_not_called()

    def test_substitutions_duplicates_and_lost_leading_zeros_are_not_matches(self):
        for last in ("TEST_X", "TEST_A", "7", "0007 ", ""):
            self.read.return_value = EXPECTED[:2] + (last,)
            with self.subTest(last=last), self.assertRaisesRegex(WorkflowUserError, "Missing 1") as error:
                reconcile.verify_membership(self.population, EXPECTED)
            for secret in (*EXPECTED, "TEST_X", self.population.operator):
                self.assertNotIn(secret, str(error.exception))
        self.assertEqual(self.output.getvalue(), "")

    def test_changed_total_environment_or_keys_block_success(self):
        for target, outcomes in (
            (self.count, [len(EXPECTED), len(EXPECTED) + 1]),
            (self.environment, [None, WorkflowUserError("Environment changed")]),
            (self.keys, [None, WorkflowUserError("Operator changed")]),
        ):
            target.side_effect = outcomes
            with self.assertRaises(WorkflowUserError):
                reconcile.verify_membership(self.population, EXPECTED)
            target.side_effect = None

    def test_browser_failure_does_not_disclose_cell_contents(self):
        self.read.side_effect = PlaywrightError("Private browser details TEST_A")
        with self.assertRaises(WorkflowUserError) as error:
            reconcile.verify_membership(self.population, EXPECTED)
        self.assertNotIn("TEST_A", str(error.exception))
        self.assertEqual(self.output.getvalue(), "")
