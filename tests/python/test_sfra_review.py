"""Exercise the TEST review workflow with real CSVs and synthetic service responses."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from io import StringIO
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, call, patch

import pandas as pd
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from data_processing.sfra import read_test_csv, write_gjrpsim_csv
from shared.insights.config import load_department_profiles
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import reconcile, review_test as review


TODAY = date(2099, 1, 1)
OPERATOR = "M00000007"
SELF = "00000007"
QUERY = {"terms": "209910", "hold_cutoff": "2098-11-04"}


class TestReview(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.page = MagicMock()
        self.page.url = load_department_profiles()["TEST"].experience_url
        self.calendar = self.enterContext(patch.object(review, "date"))
        self.calendar.today.return_value = TODAY
        self.calendar.fromisoformat.side_effect = date.fromisoformat

        def mock(module, name):
            return self.enterContext(patch.object(module, name))

        self.query = mock(review.candidates, "load_candidates")
        self.query.return_value = pd.DataFrame([{"id": "TEST_A", "last_name": "One", "active_ab": False}])
        self.holds = mock(review.soahold, "lookup_ab_holds")
        self.holds.return_value = review.soahold.ABHoldStatus(0, 1, (TODAY,))
        self.lookup = mock(review.preview, "lookup_population")
        mock(reconcile, "_verify_result")
        mock(reconcile, "_read_ids").side_effect = lambda population: population.frame.fixture_ids
        self.clear = mock(review.clear_test, "_clear_and_verify")
        self.upload = mock(review.import_test.gjajflu, "upload")
        self.job = mock(review.import_test.gjrpsim, "prepare_job")
        self.upload.return_value.page = self.job.return_value.page = self.page
        self.submit_job = mock(review.import_test.gjrpsim, "submit_job")
        self.designer = mock(review.bpa_test, "prepare_for_review")
        self.schedule = mock(review.schedule_test, "prepare_review")
        self.history = mock(review.schedule_test, "check_before_self_test")
        self.history.return_value = None
        self.submit = mock(review.schedule_test, "submit_self_test")
        self.submit.return_value = review.RunCounts(1, 0)
        self.expected_submissions = 0
        self.confirm = mock(review.schedule_test, "_submit_once")

    def tearDown(self):
        self.assertEqual(self.submit.call_count, self.expected_submissions)
        self.confirm.assert_not_called()
        self.page.context.new_page.assert_not_called()

    def population(self, *ids, operator=OPERATOR):
        frame = MagicMock(page=self.page, fixture_ids=ids)
        return review.preview.Population(frame, operator, len(ids))

    def prepare(self, **options):
        return review.run(self.page, directory=self.directory, last_add_date=date(2099, 3, 16), **options)

    def assert_no_changes(self):
        for service in (self.clear, self.upload, self.job, self.submit_job, self.designer, self.schedule):
            service.assert_not_called()

    def test_operator_only_rechecks_identity_before_clear_and_imports_once(self):
        owner, empty = self.population(SELF), self.population()
        self.lookup.side_effect = [owner, owner, empty, empty, owner, owner]
        result = self.prepare(operator_only=True)
        self.query.assert_not_called()
        self.holds.assert_called_once_with(self.page, cwid=SELF, as_of=TODAY)
        self.clear.assert_called_once_with(owner, 1)
        source = read_test_csv(result.upload)
        self.assertEqual(source.content, b"ID,Last Name\r\n00000007,\r\n")
        self.upload.assert_called_once_with(self.page, OPERATOR, source)
        self.submit_job.assert_called_once_with(self.job.return_value, source)
        self.assertEqual(self.lookup.call_args_list, [call(self.page)] + [call(self.page, operator=OPERATOR)] * 5)
        self.designer.assert_called_once_with(self.page, days=75)
        self.schedule.assert_called_once_with(self.page, operator=OPERATOR)
        self.assertEqual(result.prepared, 1)
        self.assertIsNone(result.exclusion_log)
        self.assertNotIn(SELF, self.output.getvalue() + repr(result))

    def test_wrong_operator_or_replaced_member_before_clear_stops(self):
        owner, other = self.population(SELF), self.population("TEST_B")
        for results in ([self.population(operator="OTHER")], [other], [owner, other]):
            self.lookup.side_effect = results
            with self.assertRaises(WorkflowUserError):
                self.prepare(operator_only=True)
        self.assert_no_changes()

    def test_active_operator_hold_stops_before_clear(self):
        self.lookup.return_value = self.population(SELF)
        self.holds.return_value = review.soahold.ABHoldStatus(1, 0, (date(2099, 1, 2),))
        result = self.prepare(operator_only=True)
        self.assertEqual(result.excluded, (SELF,))
        self.assertTrue(result.exclusion_log.is_file())
        self.assertIsNone(result.upload)
        self.assertEqual(result.prepared, 0)
        self.assert_no_changes()

    def test_mixed_query_keeps_only_eligible_ids_and_logs_exclusions_privately(self):
        self.query.return_value = pd.DataFrame([
            ("TEST_A", "One", False), ("TEST_B", "Excluded", True), ("TEST_C", "Three", False),
        ], columns=["id", "last_name", "active_ab"])
        empty, after = self.population(), self.population("TEST_C", "TEST_A")
        self.lookup.side_effect = [empty, empty, empty, after, after]
        progress = []
        result = self.prepare(**QUERY, report=progress.append)
        self.assertIn("TEST Insights", progress[0])
        self.assertIn("for review", progress[-1])
        self.query.assert_called_once_with(**QUERY)
        self.holds.assert_not_called()
        self.clear.assert_not_called()
        self.assertEqual((result.candidates, result.prepared, result.excluded), (3, 2, ("TEST_B",)))
        self.assertEqual(read_test_csv(result.upload).ids, ("TEST_A", "TEST_C"))
        self.assertEqual(result.exclusion_log.parent, self.directory)
        self.assertEqual(result.exclusion_log.read_text().splitlines(), [
            "ID,Reason", "TEST_B,AB To Date later than today",
        ])
        if os.name == "posix":
            self.assertEqual(result.exclusion_log.stat().st_mode & 0o077, 0)
        for private in ("TEST_A", "TEST_B", "TEST_C", "Excluded", str(self.directory)):
            self.assertNotIn(private, self.output.getvalue() + repr(result) + repr(progress))
        self.schedule.assert_called_once_with(self.page, operator=OPERATOR)

    def test_empty_query_leaves_existing_extract_and_workflow_alone(self):
        self.query.return_value = self.query.return_value.iloc[:0]
        result = self.prepare(**QUERY)
        self.assertEqual(result, review.Review(0, (), None, None, 0))
        self.assertFalse(list(self.directory.iterdir()))
        self.lookup.assert_not_called()
        self.assert_no_changes()

    def test_nonempty_extract_needs_prior_csv_with_same_members(self):
        self.lookup.return_value = self.population("TEST_B")
        clock = self.enterContext(patch("data_processing.sfra.datetime", wraps=datetime))
        clock.now.side_effect = [datetime(2099, 1, 1, 9, 0, second) for second in range(3)]
        prior = write_gjrpsim_csv(self.query.return_value, self.directory, "TEST")
        with self.assertRaisesRegex(WorkflowUserError, "prior TEST CSV"):
            self.prepare(**QUERY)
        with self.assertRaisesRegex(WorkflowUserError, "Missing 1"):
            self.prepare(**QUERY, previous_csv=prior)
        self.assert_no_changes()

    def test_same_second_export_stops_before_any_banner_changes(self):
        with patch("data_processing.sfra.datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2099, 1, 1, 9)
            write_gjrpsim_csv(self.query.return_value, self.directory, "TEST")
            with self.assertRaisesRegex(WorkflowUserError, "No file was replaced"):
                self.prepare(**QUERY)
        self.lookup.assert_not_called()
        self.assert_no_changes()

    def test_same_count_substitution_after_publication_blocks_review(self):
        empty = self.population()
        self.lookup.side_effect = [empty, empty, empty, self.population("TEST_A"), self.population("TEST_B")]
        with self.assertRaisesRegex(WorkflowUserError, "Missing 1"):
            self.prepare(**QUERY)
        self.submit_job.assert_called_once()
        self.designer.assert_called_once_with(self.page, days=75)
        self.schedule.assert_not_called()

    def test_timeout_during_job_is_redacted_and_never_retried(self):
        self.lookup.return_value = self.population()
        self.submit_job.side_effect = PlaywrightTimeout("private browser context")
        with self.assertRaisesRegex(WorkflowUserError, "No schedule submitted") as error:
            review._review(self.page, directory=self.directory, last_add_date=TODAY, **QUERY)
        self.assertNotIn("private browser context", str(error.exception) + self.output.getvalue())
        self.submit_job.assert_called_once()
        self.designer.assert_not_called()
        self.schedule.assert_not_called()

    def test_short_import_stops_before_publication_or_review(self):
        self.lookup.return_value = self.population()
        with patch.object(review.import_test, "run", return_value=0) as run_import:
            with self.assertRaisesRegex(WorkflowUserError, "Do not repeat"):
                self.prepare(**QUERY)
            run_import.assert_called_once()
        self.designer.assert_not_called()
        self.schedule.assert_not_called()

    def test_midnight_after_import_stops_before_publication(self):
        self.lookup.return_value = self.population()
        self.calendar.today.side_effect = [TODAY, date(2099, 1, 2)]
        with patch.object(review.import_test, "run", return_value=1):
            with self.assertRaisesRegex(WorkflowUserError, "date changed"):
                self.prepare(**QUERY)
        self.designer.assert_not_called()
        self.schedule.assert_not_called()

    def test_no_generic_submission_option_on_review_command(self):
        argv = ["review_test", "--directory", str(self.directory), "--last-add-date", TODAY.isoformat(),
                "--operator-only", "--submit"]
        with patch.object(review.preview, "run_test_session") as session, patch("sys.argv", argv):
            with redirect_stderr(StringIO()), self.assertRaises(SystemExit) as error:
                review.main()
            self.assertEqual(error.exception.code, 2)
            session.assert_not_called()

    def test_command_rejects_batch_submission_and_unpaired_submission_options_before_login(self):
        for options in (
            ["--terms", "209910", "--hold-cutoff", "2098-11-04", "--submit-self-test"],
            ["--operator-only", "--prepared-csv", "file.csv"],
            ["--operator-only", "--after-completed", "2099-01-01T09:05-07:00"],
        ):
            argv = ["review_test", "--directory", str(self.directory), "--last-add-date", TODAY.isoformat()]
            with self.subTest(options=options), patch.object(review.preview, "run_test_session") as session, \
                    patch("sys.argv", argv + options), redirect_stderr(StringIO()):
                with self.assertRaises(SystemExit):
                    review.main()
                session.assert_not_called()

    def test_submit_requires_operator_and_clear_schedule_history_before_import(self):
        with self.assertRaisesRegex(WorkflowUserError, "operator-only"):
            self.prepare(**QUERY, submit_self_test=True)
        self.query.assert_not_called()
        self.lookup.return_value = self.population(SELF)
        self.history.side_effect = WorkflowUserError("open schedule")
        with self.assertRaisesRegex(WorkflowUserError, "open schedule"):
            self.prepare(operator_only=True, submit_self_test=True)
        self.assert_no_changes()

    def test_fresh_self_test_imports_once_and_reports_pending_without_claiming_acceptance(self):
        owner, empty = self.population(SELF), self.population()
        self.lookup.side_effect = [owner, owner, empty, empty, owner]
        progress = []
        result = self.prepare(operator_only=True, submit_self_test=True, report=progress.append)
        self.assertIn("SOAHOLD", progress[0])
        self.assertIn("GJRPSIM", " ".join(progress))
        self.assertIn("verifying execution", progress[-1])
        self.history.assert_called_once_with(self.page, operator=OPERATOR, completed_slot=None)
        self.clear.assert_called_once_with(owner, 1)
        self.submit_job.assert_called_once()
        self.designer.assert_called_once_with(self.page, days=75)
        self.schedule.assert_not_called()
        self.submit.assert_called_once_with(self.page, cwid=SELF, prior=None)
        self.expected_submissions = 1
        self.assertEqual(result.runs, review.RunCounts(1, 0))
        self.assertIn("1 awaiting signature, 0 accepted", self.output.getvalue())
        self.assertNotIn(SELF, self.output.getvalue() + repr(result) + repr(progress))

    def test_legacy_prepared_csv_skips_import_and_passes_verified_prior_run(self):
        source = self.directory / "GJRPSIM_TEST_20990101_123000_abcdef12.csv"
        source.write_bytes(f"ID,Last Name\r\n{SELF},\r\n".encode())
        self.lookup.return_value = self.population(SELF)
        slot = datetime.fromisoformat("2099-01-01T09:05-07:00")
        prior = self.history.return_value = review.schedule_test.CompletedTest(slot, "PREVIOUS", OPERATOR)
        argv = ["review_test", "--directory", str(self.directory), "--last-add-date", "2099-03-16",
                "--operator-only", "--submit-self-test", "--prepared-csv", str(source),
                "--after-completed", slot.isoformat()]
        with patch.object(review.preview, "run_test_session") as session, patch("sys.argv", argv):
            session.side_effect = lambda action, description: action(self.page)
            review.main()
        self.history.assert_called_once_with(self.page, operator=OPERATOR, completed_slot=slot)
        self.designer.assert_called_once_with(self.page, days=75, verify_only=True)
        self.submit.assert_called_once_with(self.page, cwid=SELF, prior=prior)
        self.expected_submissions = 1
        self.assertEqual(list(self.directory.iterdir()), [source])
        for service in (self.query, self.clear, self.upload, self.job, self.submit_job, self.schedule):
            service.assert_not_called()

    def test_prepared_csv_and_actual_extract_must_both_match_the_operator(self):
        source = write_gjrpsim_csv(self.query.return_value, self.directory, "TEST")
        for ids in ((), (SELF,), ("TEST_A",), (SELF, "TEST_A")):
            self.lookup.return_value = self.population(*ids)
            with self.subTest(count=len(ids)), self.assertRaises(WorkflowUserError):
                self.prepare(operator_only=True, submit_self_test=True, prepared_csv=source)
        self.history.assert_not_called()
        self.assert_no_changes()

    def test_unconfirmed_submission_is_never_repeated_or_reported_as_unsent(self):
        source = write_gjrpsim_csv(pd.DataFrame([{"id": SELF, "last_name": ""}]), self.directory, "TEST")
        self.lookup.return_value = self.population(SELF)
        self.submit.side_effect = PlaywrightTimeout("private")
        with self.assertRaisesRegex(WorkflowUserError, "Workflow Runs") as result:
            review._review(self.page, directory=self.directory, last_add_date=TODAY, operator_only=True,
                           submit_self_test=True, prepared_csv=source)
        self.assertNotIn("No schedule submitted", str(result.exception))
        self.assertNotIn("private", str(result.exception))
        self.submit.assert_called_once()
        self.expected_submissions = 1
        self.submit_job.assert_not_called()

    def test_wrong_environment_or_conflicting_source_stops_before_lookup(self):
        with self.assertRaises(WorkflowUserError):
            self.prepare(operator_only=True, **QUERY)
        self.page.url = load_department_profiles()["PROD"].experience_url
        with self.assertRaisesRegex(WorkflowUserError, "outside Trailhead TEST"):
            self.prepare(**QUERY)
        self.lookup.assert_not_called()
        self.query.assert_not_called()
        self.assert_no_changes()
