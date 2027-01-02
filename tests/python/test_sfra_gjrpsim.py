"""Synthetic GJRPSIM control and parameter checks. No Banner session."""

from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from data_processing.sfra import GjrpsimCsv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import gjrpsim


SOURCE = GjrpsimCsv(
    "GJRPSIM_TEST_20960229_030405_c0ffee01.csv",
    b"ID,Last Name\r\nTEST_A,Example\r\n",
    ("TEST_A",),
)
EXPECTED = (
    ("Application ID", "AR_STU"),
    ("Selection ID", "AR_SFRA_ELIG_REG_NEW"),
    ("Creator ID", "JPHOU"),
    ("System Indicator (S or M)", "M"),
    ("Import Type (I or P)", "I"),
    ("File path or file name", "GJRPSIM_960229030405_c0ffe.csv"),
    ("Purge all records (Y or N)", "N"),
    ("Check ID as Previous (Y or N)", "N"),
    ("Check ID on Last Name (Y or N)", "N"),
)


class ParameterTests(unittest.TestCase):
    def test_nine_manual_import_parameters_use_the_uploaded_name(self):
        self.assertEqual(gjrpsim.parameters(SOURCE), EXPECTED)
        other = replace(SOURCE, name=SOURCE.name.replace("c0ffee01", "abcde123"))
        self.assertEqual(gjrpsim.parameters(other)[5][1], "GJRPSIM_960229030405_abcde.csv")

    def test_generic_and_production_filenames_rejected(self):
        for name in ("GJRPSIM.csv", SOURCE.name.replace("_TEST_", "_PROD_")):
            with self.subTest(name=name), self.assertRaises(WorkflowUserError):
                gjrpsim.parameters(replace(SOURCE, name=name))

    def test_read_row_checks_number_label_and_cell_count_before_returning_value(self):
        frame = MagicMock()
        cells = frame.locator.return_value
        label, filename = EXPECTED[5]
        cells.evaluate_all.return_value = ["06", label, filename]
        self.assertEqual(gjrpsim._read_row(frame, 5, label), filename)
        frame.locator.assert_called_once_with('#grdGjbprun [role=gridcell][id$="_5_row"]')
        for row in ([], ["06", label], ["06", label, "TEST_A", "extra"], ["05", label, "TEST_A"],
                    ["6", label, "TEST_A"], ["06", "Unexpected", "TEST_A"]):
            cells.evaluate_all.return_value = row
            with self.subTest(row=row), self.assertRaisesRegex(WorkflowUserError, "row 6") as error:
                gjrpsim._read_row(frame, 5, label)
            self.assertNotIn("TEST_A", str(error.exception))


class VerifyParametersTests(unittest.TestCase):
    def setUp(self):
        self.frame = MagicMock()
        self.controls = self.enterContext(patch.object(gjrpsim, "_verify_controls"))
        self.rows = self.frame.locator.return_value
        self.rows.count.return_value = 9
        self.read = self.enterContext(patch.object(gjrpsim, "_read_row"))

    def test_all_nine_rows_are_checked_in_order(self):
        self.read.side_effect = [value for _, value in EXPECTED]
        gjrpsim.verify_parameters(self.frame, SOURCE)
        self.controls.assert_called_once_with(self.frame)
        self.frame.locator.assert_called_once_with("#grdGjbprun .slick-row:visible")
        self.assertEqual([call.args for call in self.read.call_args_list],
                         [(self.frame, index, label) for index, (label, _) in enumerate(EXPECTED)])

    def test_invalid_controls_or_row_count_block_readback(self):
        for count in (0, 8, 10):
            self.rows.count.return_value = count
            with self.subTest(count=count), self.assertRaisesRegex(WorkflowUserError, "nine"):
                gjrpsim.verify_parameters(self.frame, SOURCE)
        self.rows.count.return_value = 9
        self.controls.side_effect = WorkflowUserError("Unexpected job")
        with self.assertRaisesRegex(WorkflowUserError, "Unexpected job"):
            gjrpsim.verify_parameters(self.frame, SOURCE)
        self.read.assert_not_called()

    def test_any_value_changed_stops_at_that_row_without_echoing_it(self):
        for index, (label, _) in enumerate(EXPECTED):
            self.read.reset_mock()
            self.read.side_effect = [value for _, value in EXPECTED[:index]] + ["TEST_A"]
            with self.subTest(row=index + 1), self.assertRaises(WorkflowUserError) as error:
                gjrpsim.verify_parameters(self.frame, SOURCE)
            self.assertIn(label, str(error.exception))
            self.assertNotIn("TEST_A", str(error.exception))
            self.assertEqual(self.read.call_count, index + 1)


class SubmissionControlTests(unittest.TestCase):
    def setUp(self):
        self.environment = self.enterContext(patch.object(gjrpsim, "verify_test_form"))
        self.frame = MagicMock()
        self.job, self.parameter_set, self.printer, self.time = (MagicMock() for _ in range(4))
        self.defaults, self.errors = MagicMock(), MagicMock()
        self.frame.locator.side_effect = {
            "[data-member=KEYBLCK_JOB] .ui-input-readonly:visible": self.job,
            "[data-member=JPRM_CODE] .ui-input-readonly:visible": self.parameter_set,
            '[data-member="DISPLAY_PRNT_CODE"] input:visible': self.printer,
            '[data-member="DISPLAY_SUBMIT_TIME"] input:visible': self.time,
            "[data-member=DISPLAY_SAVE_DEFAULTS] [role=checkbox]": self.defaults,
            ".notification-error:visible, [role=alertdialog]:visible": self.errors,
        }.__getitem__
        self.submit = self.frame.get_by_role.return_value
        self.dialogs = self.frame.page.get_by_role.return_value
        self.job.inner_text.return_value = "GJRPSIM"
        self.parameter_set.inner_text.return_value = ""
        self.printer.input_value.return_value = "DATABASE"
        self.time.input_value.return_value = ""
        self.defaults.get_attribute.return_value = "false"
        self.submit.get_attribute.return_value = "true"
        self.errors.count.return_value = self.dialogs.count.return_value = 0

    def test_verified_test_job_immediate_database_output_with_no_saved_defaults(self):
        gjrpsim._verify_controls(self.frame)
        self.environment.assert_called_once_with(self.frame, "GJAPCTL")
        self.frame.get_by_role.assert_called_once_with("radio", name="Submit", exact=True)
        self.frame.page.get_by_role.assert_called_once_with("dialog")
        for control in (self.defaults, self.submit):
            control.get_attribute.assert_called_once_with("aria-checked")
            control.click.assert_not_called()

    def test_wrong_environment_stops_before_reading_job(self):
        self.environment.side_effect = WorkflowUserError("Wrong environment")
        with self.assertRaisesRegex(WorkflowUserError, "Wrong environment"):
            gjrpsim._verify_controls(self.frame)
        self.frame.locator.assert_not_called()

    def test_changed_controls_missing_checkbox_state_or_open_dialog_block_submission(self):
        for check, value in (
            (self.job.inner_text, "OTHER_JOB"),
            (self.parameter_set.inner_text, "SAVED_SET"),
            (self.printer.input_value, "OTHER_PRINTER"),
            (self.time.input_value, "23:59"),
            (self.defaults.get_attribute, "true"),
            (self.defaults.get_attribute, None),
            (self.submit.get_attribute, "false"),
            (self.submit.get_attribute, None),
            (self.errors.count, 1),
            (self.dialogs.count, 1),
        ):
            original = check.return_value
            check.return_value = value
            with self.subTest(check=check, value=value), self.assertRaises(WorkflowUserError):
                gjrpsim._verify_controls(self.frame)
            check.return_value = original


class JobSubmissionTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.parameters = self.enterContext(patch.object(gjrpsim, "verify_parameters"))
        self.verify = self.enterContext(patch.object(gjrpsim, "verify_test_form"))
        self.frame = MagicMock()
        self.block = self.frame.get_by_text.return_value.filter.return_value
        self.block.count.return_value = 1
        self.messages, self.save, self.success, self.errors = (MagicMock() for _ in range(4))
        self.messages.count.return_value = self.errors.count.return_value = 0
        self.frame.locator.side_effect = {
            ".notifications-item-text:visible": self.messages,
            "a[data-action=SAVE]:visible": self.save,
            ".notification-success .notifications-item-text:visible": self.success,
            ".notification-error:visible, [role=alertdialog]:visible": self.errors,
        }.__getitem__
        self.receipt = self.success.filter.return_value
        self.receipt.inner_text.return_value = "Sequence number is: 12345"

    def test_only_specific_sequence_receipt_confirms_submission(self):
        gjrpsim.submit_job(self.frame, SOURCE)
        self.parameters.assert_called_once_with(self.frame, SOURCE)
        self.save.click.assert_called_once()
        self.success.filter.assert_called_once_with(has_text=gjrpsim.SEQUENCE)
        self.verify.assert_called_once_with(self.frame, "GJAPCTL")
        self.assertIn("12345", self.output.getvalue())

    def test_stale_message_changed_parameter_or_wrong_block_prevents_click(self):
        self.messages.count.return_value = 1
        with self.assertRaises(WorkflowUserError):
            gjrpsim.submit_job(self.frame, SOURCE)
        self.messages.count.return_value = 0
        self.block.count.return_value = 0
        with self.assertRaises(WorkflowUserError):
            gjrpsim.submit_job(self.frame, SOURCE)
        self.block.count.return_value = 1
        self.parameters.side_effect = WorkflowUserError("Wrong file")
        with self.assertRaises(WorkflowUserError):
            gjrpsim.submit_job(self.frame, SOURCE)
        self.save.click.assert_not_called()

    def test_unconfirmed_receipt_never_retries_or_prints_browser_details(self):
        for action in (self.save.click, self.receipt.wait_for):
            action.side_effect = PlaywrightTimeout("private information")
            with self.subTest(action=action), self.assertRaisesRegex(WorkflowUserError, "Do not resubmit") as exc:
                gjrpsim.submit_job(self.frame, SOURCE)
            self.save.click.assert_called_once()
            self.save.click.reset_mock()
            action.side_effect = None
            self.assertNotIn("private", str(exc.exception))

    def test_ambiguous_or_contradictory_receipt_stops_after_one_click(self):
        for text, errors in (("Saved", 0), ("Sequence number is: 0", 0), ("Sequence number is: 12345", 1)):
            self.receipt.inner_text.return_value = text
            self.errors.count.return_value = errors
            with self.subTest(text=text), self.assertRaisesRegex(WorkflowUserError, "Do not resubmit"):
                gjrpsim.submit_job(self.frame, SOURCE)
            self.save.click.assert_called_once()
            self.save.click.reset_mock()
