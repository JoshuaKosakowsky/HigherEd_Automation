"""Inspect the current operator's GLAEXTR population in Banner TEST only."""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from time import monotonic

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import BrowserContext, Frame, Locator, Page, sync_playwright
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from banner.browser import launch_banner_context
from banner.config import get_banner_profile
from banner.trailhead import open_test_form, open_test_home, verify_test_form, verify_test_page
from shared.browser_session import current_browser
from shared.insights.config import InsightsConfigurationError
from shared.workflow_errors import WorkflowUserError


APPLICATION = "AR_STU"
SELECTION = "AR_SFRA_ELIG_REG_NEW"
CREATOR = "JPHOU"
# Banner validates the selection under its creator.
KEY_FIELDS = (
    ("Application", "APPLICATION", APPLICATION),
    ("Creator ID", "CREATOR_ID", CREATOR),
    ("Selection ID", "SELECTION", SELECTION),
)
KEY_REMINDER = (
    "To modify a given population set, ensure the User ID and Creator ID values "
    "belong to the Population Selection you are intending to change."
)
NO_RECORDS = re.compile(r"Query caused no records to be retrieved\.?", re.I)
RECORD_COUNT = re.compile(r"^Record\s+(\d+(?:,\d{3})*)\s+of\s+(\d+(?:,\d{3})*)$", re.I)


@dataclass(frozen=True)
class Population:
    frame: Frame = field(repr=False)
    operator: str = field(repr=False)
    count: int


def _field(frame: Frame, label: str) -> Locator:
    return frame.get_by_role("textbox", name=re.compile(rf"^{label}\s*:?\s*$", re.I))


def delete_all_control(frame: Frame) -> Locator:
    return frame.get_by_role("checkbox", name=re.compile(r"^Delete All\s*:?\s*$", re.I))


def _check_lookup(frame: Frame, operator: str) -> None:
    verify_test_form(frame, "GLAEXTR")
    # Banner uses a button with role=checkbox. Missing or mixed is unsafe.
    delete = delete_all_control(frame)
    if delete.count() != 1 or delete.get_attribute("aria-checked") != "false":
        raise WorkflowUserError("Delete All must be present and unchecked. No lookup attempted.")
    if not operator or _field(frame, "User ID").input_value().strip() != operator:
        raise WorkflowUserError("The Banner User ID is missing or changed. No lookup attempted.")


def _check_validation(frame: Frame) -> None:
    messages = frame.locator(".notifications-item-text:visible")
    if messages.filter(has_text=re.compile("Population Selection does not exist", re.I)).count():
        raise WorkflowUserError(
            f"Banner TEST reports that the population selection does not exist for {APPLICATION}, "
            f"{SELECTION} and {CREATOR}. No lookup attempted."
        )
    # Banner reminds us to verify both IDs when they differ. We do that before Go.
    # The reminder can appear between two locator counts. Check every visible
    # message and its severity together, without pulling unrelated text into logs.
    allowed = messages.evaluate_all(r"""(items, reminder) => items.every(item =>
        item.closest('.notification-warning') &&
        item.innerText.trim().replace(/\s+/g, ' ') === reminder)""", KEY_REMINDER)
    if not allowed or frame.locator("[role=alertdialog]:visible").count():
        raise WorkflowUserError("Review the Banner validation message. No lookup attempted.")


def _enter_key(frame: Frame, label: str, member: str, expected: str) -> None:
    field = _field(frame, label)
    if field.input_value().strip() == expected:
        return
    if not field.evaluate("el => el === document.activeElement"):
        field.click()
    # DOM focus changes immediately, before Banner has finished switching fields.
    # Wait for its status line so a late refresh cannot discard part of the ID.
    status = frame.get_by_text(re.compile(rf"^KEY_BLOCK\.KEYBLCK_{member}\b")).filter(visible=True)
    status.wait_for(timeout=8_000)
    _check_validation(frame)
    if not field.evaluate("el => el === document.activeElement"):
        raise WorkflowUserError(f"Banner did not focus {label}. No lookup attempted.")
    field.fill(expected)
    if field.input_value().strip() != expected:
        raise WorkflowUserError(f"Banner did not accept {label}. No lookup attempted.")
    # Going back from Creator ID reaches Selection ID even if the reminder overlays it.
    field.press("Shift+Tab" if member == "CREATOR_ID" else "Tab")
    # Banner retains focus while it validates the key against the database.
    deadline = monotonic() + 10
    while monotonic() < deadline:
        _check_validation(frame)
        if not field.evaluate("el => el === document.activeElement"):
            return
        frame.page.wait_for_timeout(100)
    raise WorkflowUserError(f"Banner did not finish validating {label}. No lookup attempted.")


def _record_total(counters: list[str], *, populated: bool, empty: bool) -> int | None:
    # Banner repeats the grid pager above and below the records. Wait for agreement.
    totals = set()
    for text in counters:
        match = RECORD_COUNT.fullmatch(text.strip())
        if not match:
            return None
        current, total = (int(value.replace(",", "")) for value in match.groups())
        if not 1 <= current <= total:
            return None
        totals.add(total)
    if empty and not populated and totals.issubset({1}):
        return 0
    if not empty and populated and len(totals) == 1:
        return totals.pop()
    return None


def read_count(frame: Frame) -> int:
    # A blank manual row can show 'Record 1 of 1'. The key block also has its
    # own 'Record: 1/1' footer. Neither alone establishes a one-person list.
    # The no-records notice can appear before the grid has finished rendering.
    try:
        frame.locator("#grdGlbextr").wait_for(state="visible", timeout=10_000)
    except PlaywrightTimeout:
        raise WorkflowUserError("The GLAEXTR results grid did not appear.") from None
    empty = frame.get_by_text(NO_RECORDS).filter(visible=True)
    counters = frame.locator(".slick-pager-selected-record:visible")
    ids = frame.locator('#grdGlbextr [role="gridcell"]:first-child:visible')
    deadline = monotonic() + 30
    while monotonic() < deadline:
        if frame.locator(".notification-error:visible, [role=alertdialog]:visible").count():
            raise WorkflowUserError("Banner reported an error or requested confirmation. Review the browser.")
        # The first ID may be in an editor. Keep all cell contents in the browser.
        populated = ids.evaluate_all("""cells => cells.length === 0 ? null : cells.some(cell =>
            (cell.querySelector('input')?.value ?? cell.textContent).trim().length > 0)""")
        if populated is not None:
            total = _record_total(counters.all_inner_texts(), populated=populated, empty=bool(empty.count()))
            if total is not None:
                return total
        frame.page.wait_for_timeout(200)
    raise WorkflowUserError("Could not verify the GLAEXTR result count. Inspect the grid and notifications.")


def verify_result_keys(frame: Frame, operator: str) -> None:
    # After Go, Banner replaces each textbox with a read-only span.
    for label, member, expected in (*KEY_FIELDS, ("User ID", "USER_ID", operator)):
        displayed = frame.locator(f'[data-member="KEYBLCK_{member}"] .ui-input-readonly:visible')
        if displayed.inner_text().strip() != expected:
            raise WorkflowUserError(f"The displayed {label} changed. The count could not be verified.")


def verify_input_keys(frame: Frame, operator: str) -> None:
    verify_test_form(frame, "GLAEXTR")
    for label, _, expected in (*KEY_FIELDS, ("User ID", "USER_ID", operator)):
        if _field(frame, label).input_value().strip() != expected:
            raise WorkflowUserError(f"GLAEXTR did not retain the expected {label}.")


def prepare_keys(frame: Frame, operator: str) -> None:
    """Populate a fresh key block only while Delete All is off."""
    delete_all_control(frame).wait_for(state="visible")
    for label, member, expected in KEY_FIELDS:
        _check_lookup(frame, operator)
        _enter_key(frame, label, member, expected)
    frame.get_by_role("button", name="Go", exact=True).wait_for(state="visible")
    verify_input_keys(frame, operator)
    if frame.get_by_text(NO_RECORDS).or_(frame.get_by_text(RECORD_COUNT)).filter(visible=True).count():
        raise WorkflowUserError("Previous Banner results are still visible. Start with a fresh form.")
    _check_validation(frame)
    _check_lookup(frame, operator)


def lookup_population(page: Page, *, operator: str | None = None) -> Population:
    """Open GLAEXTR through the card and query the signed-in operator's list."""
    print("Looking for GLAEXTR through the Trailhead TEST Banner Search card.", flush=True)
    frame = open_test_form(page, "GLAEXTR")
    print("Found GLAEXTR (SaaSTest). Checking the selection and operator.", flush=True)
    if operator is None:
        operator = _field(frame, "User ID").input_value().strip()
    prepare_keys(frame, operator)
    # The creator reminder can cover Go. Moving focus off the key fields
    # dismisses it and may trigger another round of Banner validation.
    go = frame.get_by_role("button", name="Go", exact=True)
    go.focus()
    verify_input_keys(frame, operator)
    _check_validation(frame)
    _check_lookup(frame, operator)
    print("Querying the current TEST population. Delete All is unchecked.", flush=True)
    go.click()
    total = read_count(frame)
    verify_test_form(frame, "GLAEXTR")
    verify_result_keys(frame, operator)
    return Population(frame, operator, total)


def inspect_population(page: Page) -> int:
    return lookup_population(page).count


def _check_browser_environment() -> None:
    if any(os.environ.get(key) for key in ("DEBUG", "PWDEBUG", "SSLKEYLOGFILE")):
        raise WorkflowUserError("Disable DEBUG, PWDEBUG and SSLKEYLOGFILE before opening Chrome.")


@contextmanager
def _test_browser() -> Iterator[BrowserContext]:
    _check_browser_environment()
    with sync_playwright() as playwright:
        context = launch_banner_context(playwright, accept_downloads=False)
        try:
            context.set_default_timeout(10_000)
            yield context
        finally:
            # Chrome may already have closed during review. A cleanup error
            # must not turn a confirmed schedule into an apparent failure.
            with suppress(PlaywrightError):
                context.close()


def _test_home(context: BrowserContext, page: Page | None = None) -> Page:
    if page is None:
        page = context.pages[0] if context.pages else context.new_page()
    page.bring_to_front()
    open_test_home(page)
    verify_test_page(page)
    return page


@contextmanager
def test_session() -> Iterator[Page]:
    """Use a fresh, verified TEST tab in the desktop browser or a standalone session."""
    owner = current_browser.get()
    if owner is not None:
        _check_browser_environment()
        with owner.tabs(get_banner_profile()) as tabs:
            tabs.page.set_default_timeout(10_000)
            yield _test_home(tabs.context, tabs.page)
        return
    with _test_browser() as context:
        yield _test_home(context)


def wait_for_close(page: Page) -> None:
    """The GUI keeps its browser open between jobs. Standalone runs own the window."""
    if current_browser.get() is not None:
        if not page.is_closed():
            page.wait_for_event("close", timeout=0)
    elif page.context.pages:
        page.context.wait_for_event("close", timeout=0)


def run_test_session(action: Callable[[Page], int | None], description: str) -> int:
    """Use the shared visible profile and leave the result open for CLI inspection."""
    try:
        with _test_browser() as context:
            print(f"{description} Complete MyMines sign-in and MFA in Chrome if prompted.", flush=True)
            status = 1
            try:
                total = action(_test_home(context))
                if total is not None:
                    print(f"GLAEXTR (SaaSTest) — {SELECTION}: {total:,} records.", flush=True)
                status = 0
            except (WorkflowUserError, InsightsConfigurationError) as error:
                print(f"Stopped. {error}", flush=True)
            except PlaywrightError:
                # Browser exceptions can contain authentication URLs and student data.
                print("Stopped. Could not verify the expected TEST page or control.", flush=True)
            if context.pages:
                print("Close the automation Chrome window after inspection.", flush=True)
                wait_for_close(context.pages[0])
            return status
    except WorkflowUserError as error:
        print(error)
        return 1
    except KeyboardInterrupt:
        print("TEST session interrupted.")
        return 130
    except (PlaywrightError, OSError):
        print("Chrome unavailable or closed. Check that the shared automation profile is free.")
        return 1


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    return run_test_session(inspect_population, "Read-only TEST preview.")


if __name__ == "__main__":
    raise SystemExit(main())
