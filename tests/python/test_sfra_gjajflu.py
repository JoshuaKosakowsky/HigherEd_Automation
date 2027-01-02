"""Exercise TEST GJAJFLU row selection and upload receipts without a browser."""

from dataclasses import replace
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from data_processing.sfra import GjrpsimCsv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import gjajflu


OPERATOR = "TEST_OPERATOR"
SOURCE = GjrpsimCsv(
    "GJRPSIM_TEST_20990102_030405_abcdef12.csv",
    'ID,Last Name\r\nTEST_A,"García, Example"\r\n0007,\r\n'.encode(),
    ("TEST_A", "0007"),
)
BANNER_NAME = "GJRPSIM_990102030405_abcde.csv"


class UploadTests(unittest.TestCase):
    def setUp(self):
        self.frame = MagicMock()
        self.open_form = self.enterContext(patch.object(gjajflu, "open_test_form", return_value=self.frame))
        self.verify = self.enterContext(patch.object(gjajflu, "verify_test_form"))
        self.go = self.frame.get_by_role.return_value
        self.dialogs = self.frame.page.get_by_role.return_value
        self.dialogs.count.return_value = 0
        self.header_user, self.header_job = MagicMock(), MagicMock()
        self.header_user.inner_text.return_value = OPERATOR
        self.header_job.inner_text.return_value = "GJRPSIM"
        self.multiple, self.product = MagicMock(), MagicMock()
        self.multiple.get_attribute.return_value = self.product.get_attribute.return_value = "false"
        self.picker, self.enabled, self.disabled = MagicMock(), MagicMock(), MagicMock()
        self.picker.is_enabled.return_value = True
        self.insert, self.save = MagicMock(), MagicMock()
        self.errors, self.success = MagicMock(), MagicMock()
        self.errors.count.return_value = 0
        controls = {
            "[data-member=JOB_TITLE]": MagicMock(),
            "[data-member=KEY_BLOCK_USERNAME] .ui-input-readonly:visible": self.header_user,
            "[data-member=JOB] .ui-input-readonly:visible": self.header_job,
            "[data-member=GJRJFLU_MULTI_FILE_ZIP_IND] [role=checkbox]": self.multiple,
            "[data-member=GJRJFLU_IMPORT_PROD_FOLDER_IND] [role=checkbox]": self.product,
            ".notification-error:visible, .notification-warning:visible, [role=alertdialog]:visible": self.errors,
            ".notification-success:visible": self.success,
            'a[data-action=CREATE_RECORD][title*="Insert"]:visible': self.insert,
            "a[data-action=SAVE]:visible": self.save,
            gjajflu.PICKER: self.picker,
            gjajflu.PICKER + ":enabled": self.enabled,
            gjajflu.PICKER + ":disabled": self.disabled,
        }
        self.fields = {}
        for member, value in (
            ("KEY_BLOCK_USERNAME", OPERATOR), ("JOB", "GJRPSIM"),
            ("GJRJFLU_JOB", "GJRPSIM"), ("GJRJFLU_CREATE_USER_ID", OPERATOR),
            (gjajflu.ORIGINAL, ""), (gjajflu.DESTINATION, ""), ("FILE_PATH", ""),
        ):
            control = self.fields[member] = MagicMock()
            control.input_value.return_value = value
            controls[f'[data-member="{member}"] input:visible'] = control
        self.frame.locator.side_effect = controls.__getitem__
        self.picker.set_input_files.side_effect = self.select

    def select(self, payload):
        for key in (gjajflu.ORIGINAL, gjajflu.DESTINATION):
            self.fields[key].input_value.return_value = payload["name"]

    def upload(self):
        return gjajflu.upload(self.frame.page, OPERATOR, SOURCE)

    def test_existing_upload_gets_a_new_row_and_exact_bytes_are_saved_once(self):
        self.fields[gjajflu.ORIGINAL].input_value.return_value = "prior.csv"
        self.fields["FILE_PATH"].input_value.return_value = "prior/path"

        def new_row():
            self.fields[gjajflu.ORIGINAL].input_value.return_value = ""
            self.fields["FILE_PATH"].input_value.return_value = ""

        def confirm_save(**kwargs):
            self.fields["FILE_PATH"].input_value.return_value = "test/path"
            self.picker.is_enabled.return_value = False

        self.insert.click.side_effect = new_row
        self.save.click.side_effect = confirm_save
        self.assertIs(self.upload(), self.frame)
        self.open_form.assert_called_once_with(self.frame.page, "GJAJFLU")
        self.fields["JOB"].fill.assert_called_once_with("GJRPSIM")
        self.go.click.assert_called_once()
        self.insert.click.assert_called_once()
        self.picker.set_input_files.assert_called_once_with({
            "name": BANNER_NAME, "mimeType": "text/csv", "buffer": SOURCE.content,
        })
        self.save.click.assert_called_once()
        self.success.wait_for.assert_called_once()
        self.disabled.wait_for.assert_called_once()
        self.verify.assert_called_with(self.frame, "GJAJFLU")

    def test_wrong_operator_or_job_in_key_block_stops_before_go(self):
        for member in ("KEY_BLOCK_USERNAME", "JOB"):
            with self.subTest(member=member), patch.object(self.fields[member], "input_value", return_value="OTHER"):
                with self.assertRaises(WorkflowUserError):
                    self.upload()
        self.go.click.assert_not_called()
        self.picker.set_input_files.assert_not_called()

    def test_unexpected_operator_job_or_notification_blocks_file_selection(self):
        for check, value in (
            (self.header_user.inner_text, "OTHER"), (self.header_job.inner_text, "OTHER"),
            (self.fields["GJRJFLU_CREATE_USER_ID"].input_value, "OTHER"),
            (self.fields["GJRJFLU_JOB"].input_value, "OTHER"),
            (self.errors.count, 1), (self.dialogs.count, 1), (self.picker.is_enabled, False),
        ):
            original = check.return_value
            check.return_value = value
            with self.subTest(check=check), self.assertRaises(WorkflowUserError):
                gjajflu.select_file(self.frame, OPERATOR, SOURCE)
            check.return_value = original
        self.picker.set_input_files.assert_not_called()

    def test_existing_name_in_either_column_stops_before_insert(self):
        for key in (gjajflu.ORIGINAL, gjajflu.DESTINATION):
            self.fields[gjajflu.ORIGINAL].input_value.return_value = "prior.csv"
            self.fields[key].input_value.return_value = BANNER_NAME.upper()
            with self.subTest(key=key), self.assertRaisesRegex(WorkflowUserError, "already visible"):
                self.upload()
        self.insert.click.assert_not_called()
        self.picker.set_input_files.assert_not_called()
        self.save.click.assert_not_called()

    def test_nonempty_fields_are_never_overwritten_even_after_insert(self):
        for key in (gjajflu.ORIGINAL, gjajflu.DESTINATION, "FILE_PATH"):
            with self.subTest(key=key), patch.object(self.fields[key], "input_value", return_value="old.csv"):
                with self.assertRaises(WorkflowUserError):
                    self.upload()
        self.picker.set_input_files.assert_not_called()
        self.save.click.assert_not_called()

    def test_empty_payload_or_ids_never_reach_picker(self):
        for source in (replace(SOURCE, content=b""), replace(SOURCE, ids=())):
            with self.subTest(source=source), self.assertRaises(WorkflowUserError):
                gjajflu.select_file(self.frame, OPERATOR, source)
        self.picker.set_input_files.assert_not_called()

    def test_file_options_must_remain_explicitly_unchecked(self):
        for option in (self.multiple, self.product):
            for value in ("true", "mixed", None):
                option.get_attribute.return_value = value
                with self.subTest(value=value), self.assertRaises(WorkflowUserError):
                    gjajflu.select_file(self.frame, OPERATOR, SOURCE)
                option.get_attribute.return_value = "false"
        self.picker.set_input_files.assert_not_called()
        self.select({"name": BANNER_NAME})
        self.product.get_attribute.return_value = "true"
        with self.assertRaises(WorkflowUserError):
            gjajflu.save_file(self.frame, OPERATOR, SOURCE)
        self.save.click.assert_not_called()

    def test_both_names_must_match_exactly_before_save(self):
        self.select({"name": BANNER_NAME})
        for key in (gjajflu.ORIGINAL, gjajflu.DESTINATION):
            with self.subTest(key=key), patch.object(self.fields[key], "input_value", return_value=BANNER_NAME.upper()):
                with self.assertRaisesRegex(WorkflowUserError, "exact"):
                    gjajflu.save_file(self.frame, OPERATOR, SOURCE)
        self.save.click.assert_not_called()

    def test_existing_path_or_disabled_picker_before_save_stops_submission(self):
        self.select({"name": BANNER_NAME})
        self.fields["FILE_PATH"].input_value.return_value = "prior/path"
        with self.assertRaises(WorkflowUserError):
            gjajflu.save_file(self.frame, OPERATOR, SOURCE)
        self.fields["FILE_PATH"].input_value.return_value = ""
        self.picker.is_enabled.return_value = False
        with self.assertRaises(WorkflowUserError):
            gjajflu.save_file(self.frame, OPERATOR, SOURCE)
        self.save.click.assert_not_called()

    def test_missing_path_after_save_is_not_success(self):
        with self.assertRaisesRegex(WorkflowUserError, "file path"):
            self.upload()
        self.save.click.assert_called_once()

    def test_changed_saved_filename_stops_even_after_success_notice(self):
        def change_name(**kwargs):
            self.fields[gjajflu.DESTINATION].input_value.return_value = "different.csv"
            self.fields["FILE_PATH"].input_value.return_value = "test/path"

        self.save.click.side_effect = change_name
        with self.assertRaisesRegex(WorkflowUserError, "exact"):
            self.upload()
        self.save.click.assert_called_once()

    def test_uncertain_save_is_never_retried_or_logged_verbatim(self):
        self.select({"name": BANNER_NAME})
        for action in (self.save.click, self.success.wait_for, self.disabled.wait_for):
            action.side_effect = PlaywrightTimeout("private details")
            with self.subTest(action=action), self.assertRaisesRegex(WorkflowUserError, "confirmed") as error:
                gjajflu.save_file(self.frame, OPERATOR, SOURCE)
            self.assertNotIn("private details", str(error.exception))
            self.save.click.assert_called_once()
            action.side_effect = None
            self.save.click.reset_mock()
