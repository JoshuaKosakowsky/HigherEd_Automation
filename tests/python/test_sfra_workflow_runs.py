"""Synthetic outcomes for a single TEST schedule. No browser or student records."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
import unittest
from unittest.mock import MagicMock, patch

from shared.insights.config import load_department_profiles
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import soahold, workflow_runs
from workflows.sfra.workflow_runs import RunCounts, WorkflowRun, verify_runs


EXPECTED = ("TEST_A", "0007")
WAITING = WorkflowRun("REQUEST_A", "TEST_A", "Bursar - SFRA", "Financial Responsibility Agreement", "STARTED")
ACCEPTED = WorkflowRun("REQUEST_B", "0007", "Bursar - SFRA", "End - Accepted", "COMPLETED")


class WorkflowRunTests(unittest.TestCase):
    def test_distinguishes_waiting_from_accepted_regardless_of_order(self):
        self.assertEqual(verify_runs([ACCEPTED, WAITING], EXPECTED), RunCounts(1, 1))
        self.assertEqual(verify_runs([WAITING], EXPECTED[:1]), RunCounts(1, 0))
        self.assertEqual(verify_runs([ACCEPTED], EXPECTED[1:]), RunCounts(0, 1))

    def test_invalid_or_duplicate_expected_population_cannot_pass(self):
        for expected in ((), ("",), ("bad id",)):
            with self.subTest(expected=expected), self.assertRaisesRegex(WorkflowUserError, "valid CWIDs"):
                verify_runs([], expected)
        with self.assertRaisesRegex(WorkflowUserError, "duplicate CWIDs"):
            verify_runs([WAITING, replace(WAITING, request_id="REQUEST_B")], ("TEST_A", "TEST_A"))

    def test_missing_extra_duplicate_and_substituted_students_are_rejected(self):
        for runs in (
            [], [WAITING], [WAITING, ACCEPTED, replace(WAITING, request_id="REQUEST_C")],
            [WAITING, replace(ACCEPTED, started_for="TEST_A")],
            [WAITING, replace(ACCEPTED, started_for="7")],
            [WAITING, replace(ACCEPTED, started_for="TEST_C")],
        ):
            with self.subTest(runs=runs), self.assertRaisesRegex(WorkflowUserError, "Missing"):
                verify_runs(runs, EXPECTED)

    def test_request_ids_must_be_present_and_distinct(self):
        for identifier in ("", "  ", "REQUEST_A", " REQUEST_A "):
            with self.subTest(identifier=identifier), self.assertRaisesRegex(WorkflowUserError, "request ID"):
                verify_runs([WAITING, replace(ACCEPTED, request_id=identifier)], EXPECTED)

    def test_workflow_and_student_are_required_on_every_row(self):
        for row in (replace(ACCEPTED, workflow="Other"), replace(ACCEPTED, started_for="")):
            with self.subTest(row=row), self.assertRaises(WorkflowUserError):
                verify_runs([WAITING, row], EXPECTED)

    def test_failed_pending_unknown_declined_or_mismatched_steps_are_unverified(self):
        for row in (
            replace(WAITING, status="CANCELED"), replace(WAITING, status="ERROR"),
            replace(WAITING, status="FAILURE"), replace(WAITING, status="EXPIRED"),
            replace(WAITING, status="UNKNOWN"), replace(WAITING, status="COMPLETED"),
            replace(WAITING, step="Add SFRA Hold"), replace(WAITING, step="End - Accepted"),
            replace(WAITING, status="COMPLETED", step="End - Declined"),
        ):
            with self.subTest(row=row), self.assertRaisesRegex(WorkflowUserError, "Review 1"):
                verify_runs([row, ACCEPTED], EXPECTED)

    def test_identifiers_are_absent_from_representations_and_errors(self):
        with self.assertRaises(WorkflowUserError) as error:
            verify_runs([replace(WAITING, status="PRIVATE_VALUE"), ACCEPTED], EXPECTED)
        for private in (*EXPECTED, "REQUEST_A", "REQUEST_B"):
            self.assertNotIn(private, repr([WAITING, ACCEPTED]))
            self.assertNotIn(private, str(error.exception))
        self.assertNotIn("PRIVATE_VALUE", str(error.exception))


class InstanceTests(unittest.TestCase):
    slot = datetime(2099, 1, 1, 13, 15, tzinfo=timezone(timedelta(hours=-7)))
    cells = ["01/01/2099, 1:15 PM", "V.13.0.0", "1", "1", "0", "0", "0", "EXECUTED", ""]

    def test_view_runs_ignores_older_tabs_and_waits_for_the_new_test_list(self):
        original, earlier, current = (MagicMock() for _ in range(3))
        base = load_department_profiles()["TEST"].experience_url
        original.url = base + "/workflow/requests"
        earlier.url = base + "/workflow/runs"
        current.url = "about:blank"
        original.context.pages = [original, earlier, current]
        original.get_by_text.return_value.filter.return_value.count.return_value = 0
        current.get_by_text.return_value.filter.return_value.count.return_value = 1
        original.wait_for_timeout.side_effect = lambda ms: setattr(current, "url", earlier.url)
        self.assertIs(workflow_runs._runs_page(original, {earlier}), current)
        earlier.get_by_text.assert_not_called()
        current.bring_to_front.assert_called_once()

    def test_view_runs_allows_same_tab_but_rejects_wrong_tenant_and_multiple_popups(self):
        original, popup = MagicMock(), MagicMock()
        original.url = load_department_profiles()["TEST"].experience_url + "/workflow/runs"
        original.context.pages = [original]
        original.get_by_text.return_value.filter.return_value.count.return_value = 1
        self.assertIs(workflow_runs._runs_page(original, set()), original)
        original.get_by_text.return_value.filter.return_value.count.return_value = 0
        popup.url = load_department_profiles()["PROD"].experience_url
        original.context.pages = [original, popup]
        with self.assertRaisesRegex(WorkflowUserError, "outside"):
            workflow_runs._runs_page(original, set())
        popup.get_by_text.assert_not_called()
        original.context.pages.append(MagicMock())
        with self.assertRaisesRegex(WorkflowUserError, "Multiple tabs"):
            workflow_runs._runs_page(original, set())

    def test_exact_schedule_version_and_one_accounted_member(self):
        self.assertEqual(workflow_runs._instance(self.cells, self.slot), ("V13.0.0", RunCounts(1, 0)))
        complete = self.cells.copy()
        complete[3:5] = ["0", "1"]
        self.assertEqual(workflow_runs._instance(complete, self.slot), ("V13.0.0", RunCounts(0, 1)))

    def test_pending_dash_requires_a_single_completed_member_and_zero_errors(self):
        cells = self.cells.copy()
        cells[3:5] = ["-", "1"]
        self.assertEqual(workflow_runs._instance(cells, self.slot), ("V13.0.0", RunCounts(0, 1)))
        for index, value in [(2, "2"), (3, ""), (4, "0"), (4, "-"), (5, "-"), (6, "1")]:
            invalid = cells.copy()
            invalid[index] = value
            with self.subTest(index=index, value=value), self.assertRaises(WorkflowUserError):
                workflow_runs._instance(invalid, self.slot)

    def test_stale_slot_unaccounted_member_or_error_cannot_pass(self):
        for index, value in enumerate(("01/01/2099, 1:10 PM", "-", "2", "0", "1", "1", "1", "PROCESSING")):
            cells = self.cells.copy()
            cells[index] = value
            with self.subTest(index=index), self.assertRaises(WorkflowUserError):
                workflow_runs._instance(cells, self.slot)

    def setUp(self):
        self.page = MagicMock()
        self.page.url = load_department_profiles()["TEST"].experience_url + "/app/workflowRuns"
        self.status = "STARTED"
        self.page.get_by_text.side_effect = self._text
        self.options = dict(request_id=WAITING.request_id, version="V13.0.0", slot=self.slot, cwid=WAITING.started_for)
        self.data = {
            "Started For ERP ID": WAITING.started_for, "Assignee ERP ID": WAITING.started_for,
            "Started On": "01/01/2099, 1:16 PM", "Completion Date": "01/01/2099, 1:16 PM",
            "Integration Management Hold ID": "synthetic-hold", "Task Status": "Pending",
        }
        self.blocks = self.enterContext(patch.object(workflow_runs, "_block", side_effect=lambda page, name: name))
        self.overrides = {}
        self.enterContext(patch.object(workflow_runs, "_data", side_effect=self._value))

    def _value(self, block, label):
        return self.overrides.get((block, label), self.data[label])

    def _text(self, text, **kwargs):
        locator = MagicMock()
        locator.is_visible.return_value = text in (self.status, WAITING.request_id, "Bursar - SFRA - V13.0.0")
        return locator

    def test_workflow_history_requires_exact_request_version_and_completed_hold(self):
        self.assertEqual(workflow_runs._verify_detail(self.page, **self.options), RunCounts(1, 0))
        self.page.get_by_text.assert_any_call(WAITING.request_id, exact=True)
        self.page.get_by_text.assert_any_call("Bursar - SFRA - V13.0.0", exact=True)
        for label, invalid in (
            ("Started For ERP ID", "ANOTHER"), ("Assignee ERP ID", "ANOTHER"),
            ("Started On", "01/01/2099, 1:14 PM"), ("Started On", "01/01/2099, 1:20 PM"),
            ("Completion Date", "-"), ("Completion Date", "01/01/2099, 1:13 PM"),
            ("Integration Management Hold ID", ""), ("Integration Management Hold ID", "null"),
            ("Task Status", "Completed"),
        ):
            with self.subTest(label=label), patch.dict(self.data, {label: invalid}), self.assertRaises(WorkflowUserError):
                workflow_runs._verify_detail(self.page, **self.options)

    def test_accepted_requires_agreement_and_same_recipient_hold_and_ordered_dates(self):
        self.status = "COMPLETED"
        self.data.update({"Task Status": "Completed", "Outcome": "i agree"})
        self.assertEqual(workflow_runs._verify_detail(self.page, **self.options), RunCounts(0, 1))
        for block, label, invalid in (
            (WAITING.step, "Outcome", "null"), (WAITING.step, "Outcome", "i decline"),
            (WAITING.step, "Assignee ERP ID", "OTHER"), (WAITING.step, "Task Status", "Pending"),
            (WAITING.step, "Completion Date", "null"), ("Remove Person Hold", "Assignee ERP ID", "OTHER"),
            ("Remove Person Hold", "Integration Management Hold ID", "different-hold"),
            ("Remove Person Hold", "Completion Date", "01/01/2099, 1:15 PM"),
            ("End - Accepted", "Completion Date", "-"),
        ):
            with self.subTest(block=block, label=label), patch.dict(self.overrides, {(block, label): invalid}):
                with self.assertRaises(WorkflowUserError):
                    workflow_runs._verify_detail(self.page, **self.options)

    def test_error_cannot_be_counted_as_pending_or_completed(self):
        self.status = "ERROR"
        with self.assertRaisesRegex(WorkflowUserError, "status"):
            workflow_runs._verify_detail(self.page, **self.options)

    def _operator_row(self, run, *, previous=None):
        row = MagicMock()
        matched = self.page.get_by_role.return_value.filter
        if previous is None:
            matched.return_value = row
        else:
            old = MagicMock()
            self.page.get_by_text.side_effect = lambda text, **kw: (
                old if text == previous and kw == {"exact": True} else self._text(text, **kw)
            )
            matched.return_value.filter.side_effect = lambda *, has_not: row if has_not is old else self.fail()
        row.count.return_value = 1
        self.page.get_by_role.return_value.input_value.return_value = WAITING.workflow
        request = row.locator.return_value
        request.inner_text.return_value = run.request_id
        row.get_by_role.return_value.all_inner_texts.return_value = [
            run.request_id, "1 minute ago", run.workflow, f"Example ({run.started_for})",
            run.step, "1 minute ago", run.status,
        ]
        return row, request

    def test_check_binds_active_step_and_instance_totals_before_opening_request(self):
        _, request = self._operator_row(WAITING)
        with patch.object(workflow_runs, "_open_runs", return_value=(self.page, "V13.0.0", RunCounts(1, 0))) as opened:
            result = workflow_runs.check_instances(self.page, title="synthetic", slot=self.slot, cwid="TEST_A")
            self.assertEqual(result, RunCounts(1, 0))
            request.click.assert_called_once()
            opened.return_value = (self.page, "V13.0.0", RunCounts(0, 1))
            with self.assertRaisesRegex(WorkflowUserError, "disagree"):
                workflow_runs.check_instances(self.page, title="synthetic", slot=self.slot, cwid="TEST_A")
            request.click.assert_called_once()

    def test_only_accepted_and_released_prior_run_supplies_a_request_id(self):
        run = replace(WAITING, status="COMPLETED", step="End - Accepted")
        self.status = run.status
        self.data.update({"Task Status": "Completed", "Outcome": "i agree"})
        _, request = self._operator_row(run)
        with patch.object(workflow_runs, "_open_runs", return_value=(self.page, "V13.0.0", RunCounts(0, 1))):
            prior = workflow_runs.check_completed_instance(
                self.page, title="synthetic", slot=self.slot, cwid=run.started_for
            )
            self.assertEqual(prior, run.request_id)
            request.click.assert_called_once()
            self.overrides["Remove Person Hold", "Integration Management Hold ID"] = "OTHER"
            with self.assertRaisesRegex(WorkflowUserError, "removal"):
                workflow_runs.check_completed_instance(
                    self.page, title="synthetic", slot=self.slot, cwid=run.started_for
                )

    def test_pending_prior_request_cannot_be_used_for_a_repeat(self):
        self._operator_row(WAITING)
        with patch.object(workflow_runs, "_open_runs", return_value=(self.page, "V13.0.0", RunCounts(1, 0))):
            with self.assertRaisesRegex(WorkflowUserError, "not confirmed accepted"):
                workflow_runs.check_completed_instance(
                    self.page, title="synthetic", slot=self.slot, cwid=WAITING.started_for
                )

    def test_repeat_excludes_only_verified_request_and_still_checks_new_time(self):
        prior = "PRIOR"
        _, request = self._operator_row(WAITING, previous=prior)
        options = dict(title="synthetic", slot=self.slot, cwid=WAITING.started_for, previous_request=prior)
        with patch.object(workflow_runs, "_open_runs", return_value=(self.page, "V13.0.0", RunCounts(1, 0))):
            self.assertEqual(workflow_runs.check_instances(self.page, **options), RunCounts(1, 0))
            request.click.assert_called_once()
            self.data["Started On"] = "01/01/2099, 12:55 PM"
            with self.assertRaisesRegex(WorkflowUserError, "time"):
                workflow_runs.check_instances(self.page, **options)

    def test_repeat_missing_extra_or_stale_request_cannot_pass(self):
        prior = "PRIOR"
        row, request = self._operator_row(WAITING, previous=prior)
        options = dict(title="synthetic", slot=self.slot, cwid=WAITING.started_for, previous_request=prior)
        with patch.object(workflow_runs, "_open_runs", return_value=(self.page, "V13.0.0", RunCounts(1, 0))):
            for count, identifier in ((0, WAITING.request_id), (2, WAITING.request_id), (1, prior)):
                row.count.return_value = count
                request.inner_text.return_value = identifier
                with self.subTest(count=count), self.assertRaisesRegex(WorkflowUserError, "Do not resubmit"):
                    workflow_runs.check_instances(self.page, **options)
                request.click.assert_not_called()


class ReleaseCheckTests(unittest.TestCase):
    def setUp(self):
        self.page, self.banner = MagicMock(), MagicMock()
        self.banner.context = self.page.context
        base = load_department_profiles()["TEST"].experience_url
        self.page.url, self.banner.url = base + "/app/workflowRuns", base + "/app/banner"
        self.options = dict(cwid="00000007", request_id="REQUEST_A", version="V13.0.0", slot=InstanceTests.slot)
        self.detail = self.enterContext(patch.object(workflow_runs, "_verify_detail", return_value=RunCounts(0, 1)))
        self.holds = self.enterContext(patch.object(soahold, "read_ab_holds"))
        self.holds.return_value = soahold.ABHoldStatus(0, 1, (date(2099, 1, 1),))

    def test_reuses_tabs_and_requires_both_confirmations(self):
        result = workflow_runs.check_release(self.page, self.banner, **self.options)
        self.assertTrue(result.released)
        self.assertEqual(result.holds.ended_count, 1)
        self.page.reload.assert_called_once()
        self.page.context.new_page.assert_not_called()
        self.detail.assert_called_once_with(self.page, **self.options)
        self.holds.assert_called_once_with(self.banner, cwid=self.options["cwid"], as_of=date.today())
        self.holds.return_value = soahold.ABHoldStatus(1, 1, (date(2099, 1, 1), date(2099, 2, 1)))
        self.assertFalse(workflow_runs.check_release(self.page, self.banner, **self.options).released)
        self.detail.return_value = RunCounts(1, 0)
        self.holds.return_value = soahold.ABHoldStatus(0, 0, ())
        self.assertFalse(workflow_runs.check_release(self.page, self.banner, **self.options).released)
        self.assertEqual(self.holds.call_count, 3)

    def test_mismatched_context_environment_and_request_stop_before_refresh(self):
        for attribute, invalid in (("context", MagicMock()), ("url", "https://example.org/")):
            with patch.object(self.banner, attribute, invalid), self.assertRaises(WorkflowUserError):
                workflow_runs.check_release(self.page, self.banner, **self.options)
        self.page.get_by_text.return_value.is_visible.return_value = False
        with self.assertRaisesRegex(WorkflowUserError, "request or workflow version"):
            workflow_runs.check_release(self.page, self.banner, **self.options)
        self.page.reload.assert_not_called()
        self.holds.assert_not_called()

    def test_rejects_diagram_only_or_duplicate_step(self):
        heading = self.page.get_by_role.return_value.and_.return_value
        for count in (0, 2):
            heading.count.return_value = count
            with self.assertRaisesRegex(WorkflowUserError, "executed Remove Person Hold"):
                workflow_runs._block(self.page, "Remove Person Hold")

    def test_redirect_after_refresh_stops_before_banner(self):
        self.page.reload.side_effect = lambda **kwargs: setattr(self.page, "url", self.page.url + "/other")
        with self.assertRaisesRegex(WorkflowUserError, "address changed"):
            workflow_runs.check_release(self.page, self.banner, **self.options)
        self.holds.assert_not_called()
