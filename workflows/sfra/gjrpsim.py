"""GJRPSIM parameter editing and submission through Trailhead TEST."""

from __future__ import annotations

import re

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page

from banner.trailhead import open_test_form, verify_test_form
from data_processing.sfra import GjrpsimCsv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview

JOB = "GJRPSIM"
CONTROLS = "GJAPCTL"
SEQUENCE = re.compile(r"^Sequence number is:\s*([1-9][0-9]*)\.?$", re.I)


def parameters(source: GjrpsimCsv) -> tuple[tuple[str, str], ...]:
    """Load manual current IDs into the deliberately empty SFRA extract."""
    return (
        ("Application ID", preview.APPLICATION),
        ("Selection ID", preview.SELECTION),
        ("Creator ID", preview.CREATOR),
        ("System Indicator (S or M)", "M"),
        ("Import Type (I or P)", "I"),
        ("File path or file name", source.banner_name),
        ("Purge all records (Y or N)", "N"),
        ("Check ID as Previous (Y or N)", "N"),
        ("Check ID on Last Name (Y or N)", "N"),
    )


def _input(frame: Frame, member: str) -> Locator:
    return frame.locator(f'[data-member="{member}"] input:visible')


def _verify_controls(frame: Frame) -> None:
    verify_test_form(frame, CONTROLS)
    if (
        frame.locator('[data-member=KEYBLCK_JOB] .ui-input-readonly:visible').inner_text().strip() != JOB
        or frame.locator('[data-member=JPRM_CODE] .ui-input-readonly:visible').inner_text().strip()
        or _input(frame, "DISPLAY_PRNT_CODE").input_value().strip() != "DATABASE"
        or _input(frame, "DISPLAY_SUBMIT_TIME").input_value().strip()
        or frame.locator('[data-member=DISPLAY_SAVE_DEFAULTS] [role=checkbox]').get_attribute("aria-checked") != "false"
        or frame.get_by_role("radio", name="Submit", exact=True).get_attribute("aria-checked") != "true"
        or frame.locator(".notification-error:visible, [role=alertdialog]:visible").count()
        or frame.page.get_by_role("dialog").count()
    ):
        raise WorkflowUserError("Unexpected GJRPSIM job, printer, submission settings or notification. Stopped.")


def _read_row(frame: Frame, index: int, label: str) -> str:
    cells = frame.locator(f'#grdGjbprun [role=gridcell][id$="_{index}_row"]')
    row = cells.evaluate_all("""cells => cells.map(c =>
        (c.querySelector('input')?.value ?? c.innerText).trim())""")
    if len(row) != 3 or row[:2] != [f"{index + 1:02}", label]:
        raise WorkflowUserError(f"Unexpected GJRPSIM parameter at row {index + 1}. Stopped.")
    return row[2]


def verify_parameters(frame: Frame, source: GjrpsimCsv) -> None:
    _verify_controls(frame)
    expected = parameters(source)
    if frame.locator('#grdGjbprun .slick-row:visible').count() != len(expected):
        raise WorkflowUserError("Expected exactly nine GJRPSIM parameters.")
    for index, (label, value) in enumerate(expected):
        if _read_row(frame, index, label) != value:
            raise WorkflowUserError(f"GJRPSIM did not retain {label}. No job submitted.")


def prepare_job(page: Page, source: GjrpsimCsv) -> Frame:
    frame = open_test_form(page, CONTROLS, job=JOB)
    job = _input(frame, "KEYBLCK_JOB")
    job.wait_for(state="visible")
    verify_test_form(frame, CONTROLS)
    if job.input_value().strip() != JOB:
        job.fill(JOB)
    # A job search can prefill the code without validating its description.
    job.click()
    job.press("Tab")
    frame.locator("[data-member=JOB_TITLE]").filter(
        has_text=re.compile("Import list of IDs or PIDMs", re.I)
    ).wait_for(state="visible")
    if job.input_value().strip() != JOB or _input(frame, "JPRM_CODE").input_value().strip():
        raise WorkflowUserError("Expected GJRPSIM without a saved parameter set.")
    frame.get_by_role("button", name="Go", exact=True).click()
    frame.locator("#grdGjbprun_col2_8_row").wait_for(state="visible")
    _verify_controls(frame)
    next_section = frame.locator('a[data-action=NEXT_BLOCK]:visible')
    next_section.click()
    frame.get_by_text(re.compile(r"^GJBPRUN\.GJBPRUN_NUMBER\s+\[1\]$")).filter(visible=True).wait_for()
    _enter_parameters(frame, source)
    next_section.click()
    frame.get_by_text(re.compile(r"^SUBMIT_BLK\.")).filter(visible=True).wait_for()
    verify_parameters(frame, source)
    return frame


def _enter_parameters(frame: Frame, source: GjrpsimCsv) -> None:
    for index, (label, value) in enumerate(parameters(source)):
        if _read_row(frame, index, label) == value:
            continue
        verify_test_form(frame, CONTROLS)
        cell = frame.locator(f"#grdGjbprun_col2_{index}_row")
        cell.click()
        editor = cell.locator("input:visible")
        editor.wait_for(state="visible")
        frame.get_by_text(f"GJBPRUN.GJBPRUN_VALUE [{index + 1}]", exact=True).filter(visible=True).wait_for()
        editor.fill(value)
        editor.press("Tab")
        editor.wait_for(state="detached")
        # The editor disappears before Banner finishes refreshing the row.
        frame.get_by_text(f"GJBPRUN.GJBPRUN_NUMBER [{index + 1}]", exact=True).filter(visible=True).wait_for()
        if _read_row(frame, index, label) != value:
            raise WorkflowUserError(f"GJRPSIM rejected {label}. No job submitted.")
    verify_parameters(frame, source)


def submit_job(frame: Frame, source: GjrpsimCsv) -> None:
    verify_parameters(frame, source)
    if (not frame.get_by_text(re.compile(r"^SUBMIT_BLK\.")).filter(visible=True).count()
            or frame.locator(".notifications-item-text:visible").count()):
        raise WorkflowUserError("Expected a clean TEST submission block. No job submitted.")
    print("Submitting GJRPSIM once in TEST. Do not resubmit if interrupted.", flush=True)
    try:
        frame.locator('a[data-action=SAVE]:visible').click(timeout=5_000)
        receipt = frame.locator(".notification-success .notifications-item-text:visible").filter(
            has_text=SEQUENCE
        )
        receipt.wait_for(timeout=20_000)
        verify_test_form(frame, CONTROLS)
        match = SEQUENCE.fullmatch(receipt.inner_text().strip())
        if not match or frame.locator(".notification-error:visible, [role=alertdialog]:visible").count():
            raise WorkflowUserError("Conflicting TEST submission result. Check GJRPSIM. Do not resubmit.")
        print(f"Banner accepted GJRPSIM sequence {match[1]}. Checking GLAEXTR.", flush=True)
    except PlaywrightError:
        raise WorkflowUserError(
            "Could not confirm the TEST job receipt. Check GJRPSIM and compare read-only. Do not resubmit."
        ) from None
