"""Synthetic checks for the read-only TEST SOAHOLD lookup."""

from datetime import date
from unittest import TestCase
from unittest.mock import MagicMock, patch

from shared.workflow_errors import WorkflowUserError
from workflows.sfra import soahold


TODAY = date(2032, 2, 29)
CWID = "00000001"


class TestSOAHOLD(TestCase):
    def setUp(self):
        self.page = MagicMock()
        container = self.page.locator.return_value
        container.count.return_value = 1
        self.frame = container.element_handle.return_value.content_frame.return_value
        self.start, self.go, self.filter, self.key, self.id = (MagicMock() for _ in range(5))
        self.key.count.return_value = self.filter.count.return_value = 1
        self.key.inner_text.return_value = self.id.input_value.return_value = CWID
        self.filter.get_attribute.return_value = None
        self.controls = MagicMock()
        self.controls.count.return_value = 0
        self.controls.all_inner_texts.return_value = ["Record 1 of 1"]
        self.cells = MagicMock()
        self.cells.evaluate_all.side_effect = lambda script: self.rows
        self.frame.locator.side_effect = self._locator
        self.frame.get_by_role.side_effect = self._role
        self.empty = self.frame.get_by_text.return_value.filter.return_value
        self.empty.count.return_value = 0
        self.rows = [["AB", "02/29/2032"]]
        self.verify_page = self.enterContext(patch.object(soahold, "verify_test_page"))
        self.verify_form = self.enterContext(patch.object(soahold, "verify_test_form"))
        self.open_form = self.enterContext(patch.object(soahold, "open_test_form", return_value=self.frame))
        self.pager = self.enterContext(patch.object(soahold.reconcile, "_pager_state", return_value=(1, 10)))
        self.enterContext(patch.object(soahold, "monotonic", side_effect=[0, 1, 11]))

    def _locator(self, selector):
        if selector == '#grdSprhold [role="gridcell"]:visible':
            return self.cells
        if "KEY-CLRFRM" in selector:
            return self.start
        return self.key if "readonly" in selector else self.controls

    def _role(self, role, *, name, **kwargs):
        if role == "textbox":
            return self.id
        if role == "gridcell":
            self.fail("SOAHOLD cells require the referenced column header.")
        if name == "Go":
            return self.go
        return self.filter if name.match("Filter") else self.controls

    def read(self):
        return soahold.read_ab_holds(self.page, cwid=CWID, as_of=TODAY)

    def test_initial_lookup_fills_only_a_blank_id_and_checks_the_returned_account(self):
        self.id.input_value.side_effect = ["", "", CWID]
        self.rows = [["AB", "03/01/2032"]]
        result = soahold.lookup_ab_holds(self.page, cwid=CWID, as_of=TODAY)
        self.assertEqual(result, soahold.ABHoldStatus(1, 0, (date(2032, 3, 1),)))
        self.verify_page.assert_called_once_with(self.page)
        self.open_form.assert_called_once_with(self.page, "SOAHOLD")
        self.start.click.assert_not_called()
        self.id.fill.assert_called_once_with(CWID, timeout=3_500)
        self.go.click.assert_called_once()
        self.assertEqual(self.key.inner_text.call_count, 2)

    def test_initial_lookup_reuses_correct_existing_id(self):
        result = soahold.lookup_ab_holds(self.page, cwid=CWID, as_of=TODAY)
        self.assertEqual(result.active_count, 0)
        self.id.fill.assert_not_called()
        self.go.click.assert_called_once()

    def test_initial_lookup_never_overwrites_another_id_including_late_default(self):
        for values in (["00000002", "00000002"], ["", "00000002", "00000002"]):
            self.id.input_value.side_effect = values
            with self.subTest(values=values), self.assertRaisesRegex(WorkflowUserError, "expected ID"):
                soahold.lookup_ab_holds(self.page, cwid=CWID, as_of=TODAY)
        self.id.fill.assert_not_called()
        self.go.click.assert_not_called()

    def test_initial_lookup_rejects_invalid_input_or_wrong_environment_before_opening(self):
        with self.assertRaises(WorkflowUserError):
            soahold.lookup_ab_holds(self.page, cwid="invalid", as_of=TODAY)
        self.verify_page.assert_not_called()
        self.verify_page.side_effect = WorkflowUserError("Outside TEST")
        with self.assertRaisesRegex(WorkflowUserError, "Outside TEST"):
            soahold.lookup_ab_holds(self.page, cwid=CWID, as_of=TODAY)
        self.open_form.assert_not_called()

    def test_initial_lookup_stops_on_validation_message_before_go(self):
        self.controls.count.return_value = 1
        with self.assertRaisesRegex(WorkflowUserError, "validation"):
            soahold.lookup_ab_holds(self.page, cwid=CWID, as_of=TODAY)
        self.go.click.assert_not_called()

    def test_refresh_never_refills_a_missing_id(self):
        self.id.input_value.return_value = ""
        with self.assertRaisesRegex(WorkflowUserError, "retain"):
            self.read()
        self.id.fill.assert_not_called()
        self.go.click.assert_not_called()

    def test_reads_the_hold_grid_in_one_snapshot_for_same_day_release(self):
        self.assertEqual(self.read(), soahold.ABHoldStatus(0, 1, (TODAY,)))
        self.cells.evaluate_all.assert_called_once()

    def test_missing_header_on_one_row_cannot_confirm_release(self):
        self.controls.all_inner_texts.return_value = ["Record 1 of 2"]
        self.rows = [["AB", "02/29/2032"], []]
        with self.assertRaisesRegex(WorkflowUserError, "complete single page"):
            self.read()

    def test_refresh_once_without_editing_or_exposing_other_holds(self):
        self.rows = [["XY", "12/31/2099"], ["AB", "02/28/2032"], ["AB", "02/29/2032"], ["AB", "03/01/2032"]]
        self.controls.all_inner_texts.return_value = ["Record 1 of 4"] * 2
        result = self.read()
        self.assertEqual((result.active_count, result.ended_count), (1, 2))
        self.assertEqual(result.to_dates, (date(2032, 2, 28), TODAY, date(2032, 3, 1)))
        self.start.click.assert_called_once()
        self.go.click.assert_called_once()
        self.id.fill.assert_not_called()
        self.verify_page.assert_called_once_with(self.page)
        self.verify_form.assert_called_with(self.frame, "SOAHOLD")

    def test_explicit_empty_result_requires_blank_placeholder(self):
        self.rows = [["", ""]]
        self.empty.count.return_value = 1
        self.assertEqual(self.read(), soahold.ABHoldStatus(0, 0, ()))

    def test_blank_row_alone_is_inconclusive(self):
        self.rows = [["", ""]]
        with self.assertRaises(WorkflowUserError):
            self.read()

    def test_unknown_ab_date_cannot_confirm_removal(self):
        self.rows = [["AB", "02/30/2032"]]
        with self.assertRaisesRegex(WorkflowUserError, "To Date"):
            self.read()

    def test_date_and_type_from_different_rows_cannot_confirm_release(self):
        self.rows = [["AB"], ["02/29/2032"]]
        with self.assertRaisesRegex(WorkflowUserError, "complete single page"):
            self.read()

    def test_partial_or_paged_result_cannot_confirm_removal(self):
        self.controls.all_inner_texts.return_value = ["Record 1 of 11"]
        with self.assertRaisesRegex(WorkflowUserError, "complete single page"):
            self.read()

    def test_wrong_account_after_refresh_fails(self):
        self.key.inner_text.side_effect = [CWID, "00000002"]
        with self.assertRaisesRegex(WorkflowUserError, "displayed"):
            self.read()

    def test_wrong_retained_id_stops_before_go(self):
        self.id.input_value.return_value = "00000002"
        with self.assertRaisesRegex(WorkflowUserError, "retain"):
            self.read()
        self.go.click.assert_not_called()

    def test_filtered_result_stops_before_refresh(self):
        self.filter.get_attribute.return_value = "true"
        with self.assertRaisesRegex(WorkflowUserError, "filters"):
            self.read()
        self.start.click.assert_not_called()

    def test_wrong_environment_stops_before_refresh(self):
        self.verify_form.side_effect = WorkflowUserError("Outside TEST")
        with self.assertRaisesRegex(WorkflowUserError, "Outside TEST"):
            self.read()
        self.start.click.assert_not_called()
