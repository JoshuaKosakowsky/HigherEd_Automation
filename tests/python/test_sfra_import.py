"""Exercise SFRA TEST import orchestration without starting a browser."""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import unittest
from unittest.mock import MagicMock, call, patch

from data_processing.sfra import GjrpsimCsv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import gjajflu, gjrpsim, import_test, preview, reconcile


class SfraImportTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.source = GjrpsimCsv(
            "GJRPSIM_TEST_20990101_120000_abcdef12.csv",
            b"ID,Last Name\r\nTEST_A,Example\r\n0007,\r\n", ("TEST_A", "0007"),
        )
        self.operator = "SYNTHETIC_OPERATOR"
        self.page = MagicMock()
        self.before = self.population(0)
        self.current = self.population(0)
        self.after = self.population(2)
        self.session = self.enterContext(patch.object(preview, "run_test_session", side_effect=self.fake_session))
        self.read = self.enterContext(patch.object(import_test, "read_test_csv", return_value=self.source))
        self.home = self.enterContext(patch.object(import_test, "return_to_test_home"))
        self.lookup = self.enterContext(patch.object(preview, "lookup_population"))
        self.upload = self.enterContext(patch.object(gjajflu, "upload"))
        self.prepare = self.enterContext(patch.object(gjrpsim, "prepare_job"))
        self.submit = self.enterContext(patch.object(gjrpsim, "submit_job"))
        self.review = self.enterContext(patch.object(import_test.schedule_test, "prepare_review"))
        self.clock = self.enterContext(patch.object(import_test, "monotonic", return_value=0))
        # Exercise the actual membership comparison with synthetic grid contents.
        self.enterContext(patch.object(reconcile, "_verify_result"))
        self.rows = self.enterContext(patch.object(reconcile, "_read_ids", return_value=("0007", "TEST_A")))

    def population(self, count):
        frame = MagicMock()
        frame.page.context = self.page.context
        return preview.Population(frame, self.operator, count)

    def fake_session(self, action, description):
        self.assertEqual(action(self.page), len(self.source.ids))
        return 0

    def test_cli_defaults_to_one_read_only_comparison(self):
        self.lookup.return_value = self.after
        with patch("sys.argv", ["import_test", self.source.name]):
            self.assertEqual(import_test.main(), 0)
        self.read.assert_called_once_with(Path(self.source.name))
        self.session.assert_called_once()
        self.lookup.assert_called_once_with(self.page)
        self.rows.assert_called_once_with(self.after)
        self.review.assert_not_called()
        self.upload.assert_not_called()
        self.prepare.assert_not_called()
        self.submit.assert_not_called()

    def test_review_schedule_uses_verified_operator_and_active_page_without_import(self):
        self.lookup.return_value = self.after
        with patch("sys.argv", ["import_test", self.source.name, "--review-schedule"]):
            self.assertEqual(import_test.main(), 0)
        self.lookup.assert_called_once_with(self.page)
        self.rows.assert_called_once_with(self.after)
        self.home.assert_called_once_with(self.after.frame.page)
        self.review.assert_called_once_with(self.after.frame.page, operator=self.operator)
        self.upload.assert_not_called()
        self.prepare.assert_not_called()
        self.submit.assert_not_called()

    def test_wrong_membership_with_matching_count_blocks_schedule_review(self):
        self.lookup.return_value = self.after
        self.rows.return_value = ("TEST_A", "TEST_X")
        with self.assertRaisesRegex(WorkflowUserError, "Missing 1"):
            import_test.run(self.page, source=self.source, submit=False, review_schedule=True)
        self.home.assert_not_called()
        self.review.assert_not_called()

    def test_submit_and_review_schedule_are_mutually_exclusive_before_lookup(self):
        with (
            patch("sys.argv", ["import_test", self.source.name, "--submit", "--review-schedule"]),
            redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error,
        ):
            import_test.main()
        self.assertEqual(error.exception.code, 2)
        self.session.assert_not_called()
        with self.assertRaises(WorkflowUserError):
            import_test.run(self.page, source=self.source, submit=True, review_schedule=True)
        self.lookup.assert_not_called()
        self.review.assert_not_called()

    def test_invalid_csv_or_abbreviated_submit_never_starts_session(self):
        self.read.side_effect = WorkflowUserError("Invalid TEST file")
        with patch("sys.argv", ["import_test", self.source.name, "--submit"]):
            self.assertEqual(import_test.main(), 1)
        with (
            patch("sys.argv", ["import_test", self.source.name, "--sub"]),
            redirect_stderr(StringIO()), self.assertRaises(SystemExit),
        ):
            import_test.main()
        self.session.assert_not_called()

    def test_existing_population_stops_before_upload_even_if_count_matches(self):
        self.lookup.return_value = self.after
        with self.assertRaisesRegex(WorkflowUserError, "existing"):
            import_test.run(self.page, source=self.source, submit=True)
        self.upload.assert_not_called()
        self.prepare.assert_not_called()
        self.submit.assert_not_called()

    def test_new_records_or_changed_operator_after_upload_prevent_submission(self):
        for result in (self.population(1), WorkflowUserError("Operator changed")):
            self.lookup.side_effect = [self.before, result]
            with self.subTest(result=result), self.assertRaises(WorkflowUserError):
                import_test.run(self.page, source=self.source, submit=True)
            self.upload.assert_called_once_with(self.before.frame.page, self.operator, self.source)
            self.lookup.assert_called_with(self.upload.return_value.page, operator=self.operator)
            self.upload.reset_mock()
        self.prepare.assert_not_called()
        self.submit.assert_not_called()

    def test_submit_once_and_follow_active_tabs_for_operator_until_exact_match(self):
        partial = self.population(1)
        self.lookup.side_effect = [self.before, self.current, partial, self.after]
        uploaded = self.upload.return_value
        job = self.prepare.return_value
        uploaded.page.context = job.page.context = self.page.context
        with patch("sys.argv", ["import_test", self.source.name, "--submit"]):
            self.assertEqual(import_test.main(), 0)
        self.read.assert_called_once_with(Path(self.source.name))
        self.session.assert_called_once()
        self.upload.assert_called_once_with(self.before.frame.page, self.operator, self.source)
        self.prepare.assert_called_once_with(self.current.frame.page, self.source)
        self.submit.assert_called_once_with(job, self.source)
        self.review.assert_not_called()
        self.assertEqual(self.home.call_args_list, [
            call(self.before.frame.page), call(uploaded.page), call(self.current.frame.page),
            call(job.page), call(partial.frame.page),
        ])
        self.assertEqual(self.lookup.call_args_list, [
            call(self.page), call(uploaded.page, operator=self.operator),
            call(job.page, operator=self.operator), call(partial.frame.page, operator=self.operator),
        ])
        partial.frame.page.wait_for_timeout.assert_called_once()
        self.rows.assert_called_once_with(self.after)
        for private in (*self.source.ids, self.operator, "Example"):
            self.assertNotIn(private, self.output.getvalue())

    def test_uncertain_upload_does_not_retry_or_start_a_job(self):
        self.lookup.side_effect = [self.before]
        self.upload.side_effect = WorkflowUserError("Upload outcome unknown")
        with self.assertRaisesRegex(WorkflowUserError, "unknown"):
            import_test.run(self.page, source=self.source, submit=True)
        self.upload.assert_called_once()
        self.prepare.assert_not_called()
        self.submit.assert_not_called()

    def test_uncertain_submission_is_never_repeated(self):
        self.lookup.side_effect = [self.before, self.current]
        self.submit.side_effect = WorkflowUserError("Submission outcome unknown")
        with self.assertRaisesRegex(WorkflowUserError, "unknown"):
            import_test.run(self.page, source=self.source, submit=True)
        self.upload.assert_called_once()
        self.submit.assert_called_once()
        self.rows.assert_not_called()

    def test_partial_population_at_deadline_fails_without_resubmitting(self):
        self.lookup.side_effect = [self.before, self.current, self.population(0), self.population(1)]
        self.clock.side_effect = [0, 1, 121]
        with self.assertRaisesRegex(WorkflowUserError, "for 2 TEST file rows"):
            import_test.run(self.page, source=self.source, submit=True)
        self.upload.assert_called_once()
        self.submit.assert_called_once()
        self.rows.assert_not_called()

    def test_excess_records_stop_polling_without_resubmitting(self):
        oversized = self.population(3)
        self.lookup.side_effect = [self.before, self.current, oversized]
        with self.assertRaisesRegex(WorkflowUserError, "for 2 TEST file rows"):
            import_test.run(self.page, source=self.source, submit=True)
        oversized.frame.page.wait_for_timeout.assert_not_called()
        self.upload.assert_called_once()
        self.submit.assert_called_once()
        self.rows.assert_not_called()

    def test_equal_size_substitution_fails_without_retry_or_success_message(self):
        self.lookup.side_effect = [self.before, self.current, self.after]
        self.rows.return_value = ("TEST_A", "TEST_X")
        with self.assertRaisesRegex(WorkflowUserError, "Missing 1"):
            import_test.run(self.page, source=self.source, submit=True)
        self.upload.assert_called_once()
        self.submit.assert_called_once()
        self.rows.assert_called_once_with(self.after)
        self.assertNotIn("Exact CWID match", self.output.getvalue())
