"""Upload one timestamped GJRPSIM file on a new GJAJFLU row in TEST."""

from __future__ import annotations

import re

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page

from banner.trailhead import open_test_form, verify_test_form
from data_processing.sfra import GjrpsimCsv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra.gjrpsim import JOB

PICKER = '[data-member=FILE_NAME_SELECT] input[type=file]'
ORIGINAL = "GJRJFLU_FILE_NAME"
DESTINATION = "GJRJFLU_UPLOAD_FILE_NAME"


def _field(frame: Frame, member: str) -> Locator:
    return frame.locator(f'[data-member="{member}"] input:visible')


def _check_row(frame: Frame, operator: str) -> None:
    verify_test_form(frame, "GJAJFLU")
    if (
        not operator
        or frame.locator('[data-member=KEY_BLOCK_USERNAME] .ui-input-readonly:visible').inner_text().strip() != operator
        or frame.locator('[data-member=JOB] .ui-input-readonly:visible').inner_text().strip() != JOB
        or _field(frame, "GJRJFLU_JOB").input_value().strip() != JOB
        or _field(frame, "GJRJFLU_CREATE_USER_ID").input_value().strip() != operator
        or frame.locator(".notification-error:visible, .notification-warning:visible, [role=alertdialog]:visible").count()
        or frame.page.get_by_role("dialog").count()
    ):
        raise WorkflowUserError("Check the GJAJFLU job, operator and notifications. Stopped.")
    for member in ("GJRJFLU_MULTI_FILE_ZIP_IND", "GJRJFLU_IMPORT_PROD_FOLDER_IND"):
        if frame.locator(f"[data-member={member}] [role=checkbox]").get_attribute("aria-checked") != "false":
            raise WorkflowUserError("Unexpected GJAJFLU file options. Stopped.")


def _new_row(page: Page, operator: str, source: GjrpsimCsv) -> Frame:
    frame = open_test_form(page, "GJAJFLU")
    if not operator or _field(frame, "KEY_BLOCK_USERNAME").input_value().strip() != operator:
        raise WorkflowUserError("The GJAJFLU operator changed. No file uploaded.")
    job = _field(frame, "JOB")
    job.fill(JOB)
    job.press("Tab")
    frame.locator("[data-member=JOB_TITLE]").filter(
        has_text=re.compile("Import list of IDs or PIDMs", re.I)
    ).wait_for(state="visible")
    verify_test_form(frame, "GJAJFLU")
    if job.input_value().strip() != JOB or _field(frame, "KEY_BLOCK_USERNAME").input_value().strip() != operator:
        raise WorkflowUserError("Unexpected GJAJFLU key block. No file uploaded.")
    frame.get_by_role("button", name="Go", exact=True).click()
    _field(frame, ORIGINAL).wait_for(state="visible")
    _check_row(frame, operator)
    if _field(frame, ORIGINAL).input_value():
        if any(_field(frame, key).input_value().casefold() == source.banner_name.casefold()
               for key in (ORIGINAL, DESTINATION)):
            raise WorkflowUserError("This name is already visible in GJAJFLU. Check the previous upload.")
        frame.locator('a[data-action=CREATE_RECORD][title*="Insert"]:visible').click()
    frame.locator(PICKER + ":enabled").wait_for(state="attached")
    return frame


def select_file(frame: Frame, operator: str, source: GjrpsimCsv) -> None:
    _check_row(frame, operator)
    picker = frame.locator(PICKER)
    if (not picker.is_enabled() or not source.ids or not source.content
            or any(_field(frame, key).input_value() for key in (ORIGINAL, DESTINATION, "FILE_PATH"))):
        raise WorkflowUserError("Expected a new empty GJAJFLU row and a populated TEST file.")
    picker.set_input_files({"name": source.banner_name, "mimeType": "text/csv", "buffer": source.content})


def _verify_names(frame: Frame, operator: str, source: GjrpsimCsv) -> None:
    _check_row(frame, operator)
    for key in (ORIGINAL, DESTINATION):
        if _field(frame, key).input_value() != source.banner_name:
            raise WorkflowUserError("GJAJFLU did not retain the exact timestamped file name. Stopped.")


def save_file(frame: Frame, operator: str, source: GjrpsimCsv) -> None:
    # Banner clears the HTML file picker after transferring the selected bytes.
    frame.wait_for_function("""name => ['GJRJFLU_FILE_NAME', 'GJRJFLU_UPLOAD_FILE_NAME'].every(
        key => document.querySelector('[data-member=' + key + '] input')?.value === name
    )""", arg=source.banner_name, timeout=15_000)
    _verify_names(frame, operator, source)
    if not frame.locator(PICKER).is_enabled() or _field(frame, "FILE_PATH").input_value():
        raise WorkflowUserError("The GJAJFLU row is no longer new. Stopped before Save.")
    try:
        frame.locator('a[data-action=SAVE]:visible').click(timeout=5_000)
        frame.locator(".notification-success:visible").wait_for(timeout=15_000)
        frame.locator(PICKER + ":disabled").wait_for(state="attached", timeout=15_000)
        _verify_names(frame, operator, source)
        if not _field(frame, "FILE_PATH").input_value().strip():
            raise WorkflowUserError("No saved GJAJFLU file path was found. Review the upload before continuing.")
    except PlaywrightError:
        raise WorkflowUserError(
            "GJAJFLU save could not be confirmed. Check the upload before retrying. No job submitted."
        ) from None


def upload(page: Page, operator: str, source: GjrpsimCsv) -> Frame:
    frame = _new_row(page, operator, source)
    select_file(frame, operator, source)
    save_file(frame, operator, source)
    return frame
