"""Run the registered SFRA adapter without Chrome, Banner or student records."""

from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import traceback
import unittest
from unittest.mock import patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from app.gui.models import SfraAction, WorkflowContext, WorkflowMode
from app.gui.services.sfra import review_days
from app.gui.workflow_registry import get_workflow
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview, review_test
from workflows.sfra.review_test import Review, RunCounts


class SfraGuiServiceTests(unittest.TestCase):
    def setUp(self):
        self.definition = get_workflow("sfra")
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.csv = self.root / "GJRPSIM_TEST_20990101_123000_abcde123.csv"
        self.csv.write_bytes(b"ID,Last Name\r\n00000007,\r\n")
        self.last_add = date.today() + timedelta(days=15)
        service = "app.gui.services.sfra"
        self.enterContext(patch(f"{service}.get_shared_gui_access_path", return_value=self.root / "access.json"))
        self.enterContext(patch(f"{service}.get_current_login", return_value="TEST_ADMIN"))
        self.policy = self.enterContext(patch(f"{service}.load_access_configuration")).return_value
        self.policy.is_administrator.return_value = True
        self.session = self.enterContext(patch.object(preview, "test_session"))
        self.page = self.session.return_value.__enter__.return_value
        self.wait = self.enterContext(patch.object(preview, "wait_for_close"))
        self.workflow = self.enterContext(patch.object(review_test, "run", autospec=True))
        self.workflow.return_value = Review(1, (), None, self.csv, 1)

    def launch(self, action, *, mode=WorkflowMode.TEST, **options):
        self.context = WorkflowContext("sfra", {
            "action": action.value, "directory": self.root, "last_add_date": self.last_add.isoformat(),
            **options,
        }, mode)
        return self.definition.runner(self.context)

    def test_only_test_administrators_can_open_the_browser(self):
        self.assertEqual(self.definition.supported_modes, (WorkflowMode.TEST,))
        self.assertTrue(self.definition.administrator_only)
        for mode in (None, WorkflowMode.PRODUCTION):
            with self.subTest(mode=mode), self.assertRaises((ValueError, WorkflowUserError)):
                self.launch(SfraAction.SCHEDULE, mode=mode)
        self.policy.is_administrator.return_value = False
        with self.assertRaises((ValueError, WorkflowUserError)):
            self.launch(SfraAction.REVIEW)
        self.policy.is_administrator.assert_called_with("TEST_ADMIN")
        self.session.assert_not_called()

    def test_invalid_or_mixed_inputs_cannot_reach_the_workflow(self):
        for action, options in (
            (SfraAction.REVIEW, {"last_add_date": "invalid"}),
            (SfraAction.SCHEDULE, {"terms": "209910", "hold_cutoff": "2098-11-04"}),
            (SfraAction.SCHEDULE, {"after_completed": "invalid"}),
            (SfraAction.SCHEDULE, {"after_completed": "2099-01-01T13:15:00+00:00"}),
            (SfraAction.RESUME, {"prepared_csv": None}),
            (SfraAction.INSIGHTS, {"terms": "209910", "hold_cutoff": "2098-11-04", "submit_self_test": True}),
        ):
            with self.subTest(action=action, fields=list(options)), self.assertRaises((ValueError, WorkflowUserError)):
                self.launch(action, **options)
        self.session.assert_not_called()

    def test_review_confirms_inclusive_duration_before_launch(self):
        parameters = {"action": SfraAction.REVIEW.value, "directory": self.root}
        today = date(2099, 1, 1)
        with patch("app.gui.services.sfra.date", wraps=date) as calendar:
            calendar.today.return_value = today
            for offset in (0, 364):
                parameters["last_add_date"] = (today + timedelta(days=offset)).isoformat()
                self.assertEqual(review_days(parameters), offset + 1)
            for offset in (-1, 365):
                parameters["last_add_date"] = (today + timedelta(days=offset)).isoformat()
                with self.assertRaises((ValueError, WorkflowUserError)):
                    review_days(parameters)
        self.session.assert_not_called()

    def test_self_review_holds_the_session_open_for_inspection(self):
        result = self.launch(SfraAction.REVIEW)
        self.assertTrue(result.success)
        self.workflow.assert_called_once()
        self.assertEqual(self.workflow.call_args.args, (self.page,))
        inputs = self.workflow.call_args.kwargs
        self.assertTrue(inputs["operator_only"])
        self.assertFalse(inputs.get("submit_self_test", False))
        self.assertEqual(inputs["last_add_date"], self.last_add)
        self.assertEqual(inputs["directory"], self.root)
        self.assertEqual(inputs["report"], self.context.progress.report)
        self.wait.assert_called_once_with(self.page)

    def test_insights_population_can_only_be_prepared_and_exclusions_stay_private(self):
        log = self.root / "SFRA_TEST_exclusions_example.csv"
        self.workflow.return_value = Review(2, ("TEST_EXCLUDED",), log, self.csv, 1)
        query = {"terms": "209910, 209955", "hold_cutoff": "2098-11-04", "previous_csv": self.csv}
        result = self.launch(SfraAction.INSIGHTS, **query)
        self.assertTrue(result.success)
        inputs = self.workflow.call_args.kwargs
        for key, expected in query.items():
            self.assertEqual(inputs[key], expected)
        self.assertFalse(inputs.get("operator_only", False))
        self.assertFalse(inputs.get("submit_self_test", False))
        self.wait.assert_called_once_with(self.page)
        self.assertNotIn("TEST_EXCLUDED", repr(result) + repr(self.context.progress.snapshot))
        self.assertIn(log.name, result.message)

    def test_fresh_schedule_finishes_on_verified_pending_signature(self):
        self.workflow.return_value = Review(1, (), None, self.csv, 1, RunCounts(1, 0))
        result = self.launch(SfraAction.SCHEDULE, after_completed="")
        self.assertTrue(result.success)
        self.assertIn("signature", result.message.lower())
        self.workflow.assert_called_once()
        inputs = self.workflow.call_args.kwargs
        self.assertTrue(inputs["operator_only"])
        self.assertTrue(inputs["submit_self_test"])
        self.assertIsNone(inputs.get("prepared_csv"))
        self.assertIsNone(inputs.get("after_completed"))
        self.wait.assert_not_called()

    def test_reviewed_schedule_forwards_original_csv_and_finishes_on_acceptance(self):
        self.workflow.return_value = Review(1, (), None, self.csv, 1, RunCounts(0, 1))
        prior = "2099-01-01T13:15:00-07:00"
        result = self.launch(SfraAction.RESUME, prepared_csv=self.csv, after_completed=prior)
        self.assertTrue(result.success)
        inputs = self.workflow.call_args.kwargs
        self.assertTrue(inputs["operator_only"])
        self.assertTrue(inputs["submit_self_test"])
        self.assertEqual(inputs["prepared_csv"], self.csv)
        self.assertEqual(inputs["after_completed"], datetime.fromisoformat(prior))
        self.wait.assert_not_called()

    def test_empty_population_has_no_browser_review(self):
        self.workflow.return_value = Review(0, (), None, None, 0)
        result = self.launch(SfraAction.INSIGHTS, terms="209910", hold_cutoff="2098-11-04")
        self.assertIn("no eligible", result.message.lower())
        self.wait.assert_not_called()

    def test_excluded_operator_gets_the_restricted_log_in_place_of_a_schedule(self):
        log = self.root / "SFRA_TEST_exclusions_example.csv"
        self.workflow.return_value = Review(1, ("TEST_EXCLUDED",), log, None, 0)
        result = self.launch(SfraAction.SCHEDULE)
        self.assertEqual(result.output_path, log)
        self.assertNotIn("TEST_EXCLUDED", repr(result))
        self.assertIn("no eligible", result.message.lower())
        self.wait.assert_not_called()

    def test_interruption_during_scheduling_is_redacted_and_never_retried(self):
        self.workflow.side_effect = PlaywrightTimeout("private browser details")
        with self.assertRaises(WorkflowUserError) as caught:
            self.launch(SfraAction.SCHEDULE)
        self.assertNotIn("private browser details", "".join(traceback.format_exception(caught.exception)))
        self.workflow.assert_called_once()
        self.wait.assert_not_called()

    def test_banner_search_failure_logs_the_stage_without_browser_details_or_replay(self):
        def stop(page, *, report, **options):
            report("Rechecking GLAEXTR and preparing the TEST schedule for review")
            raise WorkflowUserError("Could not search for GLAEXTR on Trailhead TEST Home.") from (
                PlaywrightTimeout("private browser details")
            )

        self.workflow.side_effect = stop
        with self.assertLogs("highered_automation.gui", "INFO") as log, self.assertRaises(WorkflowUserError) as error:
            self.launch(SfraAction.REVIEW)
        self.assertIn("Rechecking GLAEXTR", log.output[0])
        self.assertNotIn("private browser details", "".join(log.output + traceback.format_exception(error.exception)))
        self.workflow.assert_called_once()
        self.wait.assert_not_called()
