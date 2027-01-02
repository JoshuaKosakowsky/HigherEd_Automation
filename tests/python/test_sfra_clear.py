"""TEST-only extract clearing and independent GLAEXTR verification."""

import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import MagicMock, call, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from shared.workflow_errors import WorkflowUserError
from workflows.sfra import clear_test, preview, reconcile


class ConfirmationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        self.frame = MagicMock()
        page = self.frame.page
        self.question = page.get_by_text.return_value.filter.return_value
        self.question.count.return_value = 1
        self.dialog = page.get_by_role.return_value.filter.return_value
        self.yes, self.no = MagicMock(), MagicMock()
        self.yes.count.return_value = self.no.count.return_value = 1
        self.dialog.get_by_role.side_effect = lambda role, name, exact: {"Yes": self.yes, "No": self.no}[name]
        page.locator.return_value.count.return_value = 1
        self.frame.locator.return_value.count.return_value = 0
        self.keys = self.enterContext(patch.object(preview, "verify_input_keys"))
        self.delete = self.enterContext(patch.object(preview, "delete_all_control")).return_value
        self.delete.get_attribute.return_value = "true"

    def test_only_confirm_the_exact_trailhead_question(self):
        clear_test._confirm_clear(self.frame, "SYNTHETIC")
        self.frame.page.get_by_text.assert_called_once_with("Do you really wish to delete all the records?", exact=True)
        self.frame.page.get_by_role.assert_called_once_with("dialog")
        self.dialog.wait_for.assert_called_once()
        self.keys.assert_called_once_with(self.frame, "SYNTHETIC")
        self.yes.click.assert_called_once()
        self.no.click.assert_not_called()

    def test_no_confirmation_with_changed_operator_or_unchecked_control(self):
        self.delete.get_attribute.return_value = "false"
        with self.assertRaisesRegex(WorkflowUserError, "Delete All"):
            clear_test._confirm_clear(self.frame, "SYNTHETIC")
        self.delete.get_attribute.return_value = "true"
        self.keys.side_effect = WorkflowUserError("Operator changed")
        with self.assertRaisesRegex(WorkflowUserError, "Operator changed"):
            clear_test._confirm_clear(self.frame, "SYNTHETIC")
        self.yes.click.assert_not_called()

    def test_competing_dialog_or_unknown_question_is_never_accepted(self):
        self.frame.page.locator.return_value.count.return_value = 2
        with self.assertRaisesRegex(WorkflowUserError, "Unexpected"):
            clear_test._confirm_clear(self.frame, "SYNTHETIC")
        self.dialog.wait_for.side_effect = PlaywrightTimeout("unrecognized question")
        with self.assertRaisesRegex(WorkflowUserError, "No deletion confirmed"):
            clear_test._confirm_clear(self.frame, "SYNTHETIC")
        self.yes.click.assert_not_called()

    def test_uncertain_confirmation_is_never_retried(self):
        self.yes.click.side_effect = PlaywrightTimeout("private details")
        with self.assertRaisesRegex(WorkflowUserError, "unknown"):
            clear_test._confirm_clear(self.frame, "SYNTHETIC")
        self.yes.click.assert_called_once()

    def test_deletion_receipt_requires_explicit_count(self):
        receipt = self.frame.get_by_text.return_value.filter.return_value
        receipt.inner_text.return_value = "Number of Records has been deleted: 24"
        self.assertEqual(clear_test._deleted_count(self.frame), 24)
        receipt.inner_text.return_value = "Query caused no records to be retrieved."
        self.assertIsNone(clear_test._deleted_count(self.frame))


class ClearTestPopulationTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.page = MagicMock()
        self.frame = MagicMock()
        self.frame.page = self.page
        self.before = preview.Population(self.frame, "SYNTHETIC_OPERATOR", 24)
        self.after = preview.Population(MagicMock(), self.before.operator, 0)
        self.lookup = self.enterContext(patch.object(preview, "lookup_population"))
        self.lookup.side_effect = [self.before, self.after]
        self.home = self.enterContext(patch.object(clear_test, "return_to_test_home"))
        self.environment = self.enterContext(patch.object(clear_test, "verify_test_form"))
        self.keys = self.enterContext(patch.object(preview, "verify_result_keys"))
        self.count = self.enterContext(patch.object(preview, "read_count", return_value=24))
        self.prepare = self.enterContext(patch.object(preview, "prepare_keys"))
        self.delete = self.enterContext(patch.object(preview, "delete_all_control")).return_value
        self.confirm = self.enterContext(patch.object(clear_test, "_confirm_clear"))
        self.receipt = self.enterContext(patch.object(clear_test, "_deleted_count", return_value=24))

    def test_verified_clear_compares_all_prior_members_before_confirmation(self):
        population = preview.Population(self.frame, self.before.operator, 2)
        self.count.return_value = self.receipt.return_value = 2
        self.lookup.side_effect = [self.after]
        with (
            patch.object(reconcile, "verify_test_form"),
            patch.object(reconcile, "_read_ids", return_value=("TEST_B", "TEST_A")) as read,
        ):
            self.assertIsNone(clear_test.clear_verified(population, ("TEST_A", "TEST_B")))
        read.assert_called_once_with(population)
        self.confirm.assert_called_once_with(self.frame, self.before.operator)
        self.receipt.assert_called_once_with(self.frame)
        self.home.assert_called_once_with(self.page)
        self.lookup.assert_called_once_with(self.page, operator=self.before.operator)
        self.assertNotIn("TEST_A", self.output.getvalue())

    def test_verified_clear_rejects_empty_duplicate_or_substituted_members(self):
        population = preview.Population(self.frame, self.before.operator, 2)
        self.count.return_value = 2
        with (
            patch.object(reconcile, "verify_test_form"),
            patch.object(reconcile, "_read_ids", return_value=("TEST_A", "TEST_B")),
        ):
            for expected in ((), ("TEST_A", "TEST_A"), ("TEST_A", "TEST_C")):
                with self.subTest(expected=expected), self.assertRaises(WorkflowUserError):
                    clear_test.clear_verified(population, expected)
        self.delete.click.assert_not_called()
        self.confirm.assert_not_called()
        self.lookup.assert_not_called()

    def test_verified_clear_requires_receipt_even_when_the_result_is_empty(self):
        self.lookup.side_effect = [self.after]
        self.receipt.return_value = None
        with patch.object(clear_test, "verify_membership"), self.assertRaisesRegex(WorkflowUserError, "deletion count"):
            clear_test.clear_verified(self.before, tuple(f"TEST_{i}" for i in range(self.before.count)))
        self.confirm.assert_called_once_with(self.frame, self.before.operator)
        self.lookup.assert_called_once_with(self.page, operator=self.before.operator)

    def test_explicit_count_required_before_starting_chrome(self):
        for args in ([], ["--expected-count", "0"], ["--expected-count", "-2"]):
            with (
                self.subTest(args=args), patch("sys.argv", ["clear_test", *args]),
                patch.object(preview, "run_test_session") as session,
                redirect_stderr(StringIO()), self.assertRaises(SystemExit),
            ):
                clear_test.main()
            session.assert_not_called()

    def test_success_reopens_from_home_and_requires_the_same_operator(self):
        self.assertEqual(clear_test.clear_test_population(self.page, expected_count=24), 0)
        self.prepare.assert_called_once_with(self.frame, self.before.operator)
        self.delete.click.assert_called_once_with()
        self.confirm.assert_called_once_with(self.frame, self.before.operator)
        self.home.assert_called_once_with(self.page)
        self.assertEqual(self.lookup.call_args_list, [call(self.page), call(self.page, operator=self.before.operator)])
        self.assertNotIn(self.before.operator, self.output.getvalue())

    def test_mismatches_and_changed_results_never_select_delete_all(self):
        for actual in (0, 23, 25):
            self.lookup.side_effect = [preview.Population(self.frame, self.before.operator, actual)]
            with self.subTest(actual=actual), self.assertRaises(WorkflowUserError):
                clear_test.clear_test_population(self.page, expected_count=24)
        self.lookup.side_effect = [self.before]
        self.count.return_value = 25
        with self.assertRaisesRegex(WorkflowUserError, "changed"):
            clear_test.clear_test_population(self.page, expected_count=24)
        self.delete.click.assert_not_called()
        self.confirm.assert_not_called()

    def test_rejected_keys_before_clear_never_trigger_deletion(self):
        self.prepare.side_effect = WorkflowUserError("Changed operator")
        with self.assertRaisesRegex(WorkflowUserError, "operator"):
            clear_test.clear_test_population(self.page, expected_count=24)
        self.delete.click.assert_not_called()
        self.confirm.assert_not_called()

    def test_missing_or_different_receipt_still_runs_read_only_verification(self):
        for receipt in (None, 23):
            self.lookup.side_effect = [self.before, self.after]
            self.receipt.return_value = receipt
            with self.subTest(receipt=receipt), self.assertRaisesRegex(WorkflowUserError, "deletion count"):
                clear_test.clear_test_population(self.page, expected_count=24)
            self.lookup.assert_called_with(self.page, operator=self.before.operator)
        self.assertEqual(self.confirm.call_count, 2)

    def test_nonempty_or_unavailable_new_lookup_does_not_retry_the_clear(self):
        for result in (self.before, PlaywrightTimeout("private details")):
            self.lookup.side_effect = [self.before, result]
            with self.subTest(result=result), self.assertRaises(WorkflowUserError) as error:
                clear_test.clear_test_population(self.page, expected_count=24)
            self.assertNotIn("private details", str(error.exception))
            self.confirm.assert_called_once()
            self.confirm.reset_mock()
