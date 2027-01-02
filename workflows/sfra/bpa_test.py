"""Prepare Bursar - SFRA in TEST. Publish only on explicit request. Never schedule or run."""

from __future__ import annotations

import argparse
from datetime import date
from functools import partial
import re

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page, TimeoutError as PlaywrightTimeout

from banner.trailhead import return_to_test_home, verify_test_page
from data_processing.sfra import sfra_expiration_days
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview

WORKFLOW = "Bursar - SFRA"
APPLICATION = "Business Process Automation"
AGREEMENT = "Financial Responsibility Agreement"
ADD_HOLD = "Add SFRA Hold"
REMOVE_HOLD = "Remove Person Hold"
HOLD_TYPE = "Must Sign SFRA, Bursar x3158 (AB)"
DATE_BASED = "When the workflow reaches this step (date based)"
TERM_BASED = "For a specific academic term (term based)"
REMOVE_ON_EXPIRATION = "Remove hold on Workflow Expiration"
READY = "Ready to publish."
PUBLISHED = "Process published successfully."
FIELDS = (("Start", "Expiration Date"), (AGREEMENT, "Due In"))


def _heading(page: Page, name: str) -> Locator:
    return page.get_by_role("heading", name=name, exact=True)


def _check_designer(page: Page) -> None:
    verify_test_page(page)
    if (
        not _heading(page, APPLICATION + " / Designer").is_visible()
        or not _heading(page, WORKFLOW).is_visible()
        or not page.get_by_role("link", name="Trailhead Test home", exact=True).is_visible()
        or not _heading(page, "Start").is_visible()
        or not _heading(page, AGREEMENT).is_visible()
        or page.get_by_role("heading", name=re.compile(r"^Financial Responsibility Agreement\s*\(")).count()
        or page.get_by_role("dialog").count()
        or page.get_by_role("alertdialog").count()
    ):
        raise WorkflowUserError("Expected the two-field Bursar - SFRA Designer in Trailhead TEST.")


def open_designer(page: Page, *, require_published: bool = False) -> None:
    """Follow the TEST application menu and the exact workflow link."""
    home = page.get_by_role("link", name="Trailhead Test home", exact=True)
    home.wait_for(timeout=30_000)
    verify_test_page(page)
    if require_published and _heading(page, APPLICATION + " / Designer").is_visible():
        _check_designer(page)
        if not button(page, "Save").is_disabled():
            raise WorkflowUserError("The TEST Designer has unsaved changes. Review the workflow first.")
        # Publish can remain enabled after publication. Check the status on
        # the workflow list before reusing an existing version.
        return_to_test_home(page)
        home.wait_for(timeout=30_000)
        verify_test_page(page)
    if require_published or not _heading(page, APPLICATION + " / Designer").is_visible():
        if not _heading(page, APPLICATION).is_visible():
            page.get_by_role("button", name="Capabilities", exact=True).click()
            app = page.get_by_role("link", name=APPLICATION, exact=True)
            app.wait_for(timeout=10_000)
            verify_test_page(page)
            app.click()
        # TEST also renders the workflow name as a focusable anchor without
        # an href, which has no implicit link role in Chrome.
        link = page.locator("a:visible", has_text=re.compile(rf"^\s*{re.escape(WORKFLOW)}\s*$"))
        link.wait_for(timeout=30_000)
        verify_test_page(page)
        if require_published:
            row = page.get_by_role("row").filter(has=link)
            if row.count() != 1 or not row.get_by_text("PUBLISHED", exact=True).is_visible():
                raise WorkflowUserError("Expected a published Bursar - SFRA workflow in TEST. Review its status.")
        link.click()
    _heading(page, AGREEMENT).wait_for(timeout=30_000)
    _check_designer(page)


def _properties(page: Page, block: str, properties: str) -> Locator:
    _check_designer(page)
    _heading(page, block).click()
    _heading(page, properties).wait_for()
    verify_test_page(page)
    panel = page.get_by_role("group", name=block, exact=True)
    if panel.get_by_role("textbox", name="Block", exact=True).input_value().strip() != block:
        raise WorkflowUserError(f"Unexpected block in {properties}. Stopped.")
    return panel


def _duration(page: Page, block: str, label: str) -> Locator:
    start = block == "Start"
    panel = _properties(page, block, "Start Properties" if start else "Approval Task Properties")
    value = panel.get_by_role("spinbutton", name=label if start else "Value", exact=True)
    value.wait_for()
    if start:
        days = panel.get_by_text(re.compile(r"^Days(?: \(Up to 365\))?$"))
    else:
        panel.get_by_text(label, exact=True).filter(visible=True).wait_for()
        days = panel.get_by_role("combobox", name="Unit Days", exact=True)
    if not days.is_visible() or not value.is_editable():
        raise WorkflowUserError(f"Expected an editable {label} in Days. Stopped.")
    _check_designer(page)
    return value


def _hold_panel(page: Page) -> Locator:
    panel = _properties(page, ADD_HOLD, "Add Person Hold Properties")
    # These are existing workflow settings. Never replace the assignee or
    # cancellation policy to resolve a timing error.
    for name in ("Hold Expiration Expire Hold", "Assignee(s) Started For"):
        if not panel.get_by_role("combobox", name=name, exact=True).is_visible():
            raise WorkflowUserError("Review the hold cancellation and assignment settings in TEST.")
    _check_designer(page)
    return panel


def _select_hold(page: Page, panel: Locator) -> bool:
    if panel.get_by_role("radio", name=TERM_BASED, exact=True).is_checked():
        raise WorkflowUserError("The TEST hold is already term based. Review it before changing timing.")
    timing = panel.get_by_role("radio", name=DATE_BASED, exact=True)
    changed = not timing.is_checked()
    if changed:
        _check_designer(page)
        timing.check()

    search = panel.get_by_label("Search Hold Type", exact=True)
    previous = search.input_value().strip()
    if previous and previous != HOLD_TYPE:
        raise WorkflowUserError("A different hold type or search is present. Review the TEST draft.")
    if not previous:
        # Searching for AB also returns unrelated descriptions. Require the
        # exact SFRA result in the open list rather than accepting the first row.
        _check_designer(page)
        search.fill("SFRA")
        options = page.get_by_role("listbox")
        result = options.get_by_text(HOLD_TYPE, exact=True)
        result.wait_for()
        _check_designer(page)
        if options.count() != 1 or result.count() != 1 or search.input_value() != "SFRA":
            raise WorkflowUserError("Could not identify a unique AB hold in TEST.")
        result.click()
        options.wait_for(state="hidden")
    if not timing.is_checked() or search.input_value() != HOLD_TYPE:
        raise WorkflowUserError("Could not verify the date-based AB hold in TEST.")
    return changed or not previous


def _verify_removal_link(page: Page) -> None:
    # Opening the paired block lets Designer refresh the linked hold details.
    # Neither the block association nor the assignee is edited here.
    panel = _properties(page, REMOVE_HOLD, "Remove Person Hold Properties")
    link = panel.get_by_role("combobox", name="Select Hold Block Add SFRA Hold", exact=True)
    detail = panel.get_by_role("textbox", name=HOLD_TYPE, exact=True)
    if (
        not link.is_disabled() or not detail.is_disabled()
        or not panel.get_by_role("combobox", name="Assignee(s) Started For", exact=True).is_visible()
    ):
        raise WorkflowUserError("Remove Person Hold does not match the TEST SFRA hold. Review the draft.")


def inspect_fields(page: Page) -> None:
    """Require both day controls before editing either block."""
    for block, label in FIELDS:
        _duration(page, block, label)


def verify_fields(page: Page, days: int) -> None:
    """Reopen each properties panel so readback tests the Designer's draft state."""
    for block, label in FIELDS:
        if _duration(page, block, label).input_value() != str(days):
            raise WorkflowUserError(f"{block} did not retain {label}. Review the unsaved draft.")
        print(f"Verified {block} — {label} = {days} days.", flush=True)


def populate_fields(page: Page, days: int) -> bool:
    """Verify both durations and report whether either value was edited."""
    if type(days) is not int or not 1 <= days <= 365:
        raise WorkflowUserError("Start requires an expiration of 1 to 365 days.")
    inspect_fields(page)
    changed = False
    for block, label in FIELDS:
        value = _duration(page, block, label)
        if value.input_value() == str(days):
            continue
        verify_test_page(page)
        value.fill(str(days))
        changed = True
        value.blur()
        if value.input_value() != str(days):
            raise WorkflowUserError(f"Designer rejected {label}. Review the unsaved draft.")
    verify_fields(page, days)
    return changed


def _prepare_hold(page: Page) -> bool:
    panel = _hold_panel(page)
    changed = _select_hold(page, panel)
    # Expiration of an unsigned agreement is distinct from cancellation.
    expiration = panel.get_by_role("checkbox", name=REMOVE_ON_EXPIRATION, exact=True)
    if not expiration.is_checked():
        _check_designer(page)
        expiration.check()
        changed = True
    return changed


def _verify_draft(page: Page, days: int) -> None:
    """Read back the linked hold and both durations without rewriting the draft."""
    _verify_removal_link(page)
    verify_fields(page, days)
    panel = _hold_panel(page)
    if (
        not panel.get_by_role("radio", name=DATE_BASED, exact=True).is_checked()
        or panel.get_by_role("radio", name=TERM_BASED, exact=True).is_checked()
        or panel.get_by_label("Search Hold Type", exact=True).input_value() != HOLD_TYPE
        or not panel.get_by_role("checkbox", name=REMOVE_ON_EXPIRATION, exact=True).is_checked()
    ):
        raise WorkflowUserError("The TEST draft did not retain the date-based AB hold and removal on expiration.")
    # The error control disappears when validation clears. Publish can remain
    # disabled on an unsaved draft and is not an indicator of success.
    errors = page.get_by_role("button", name="Modeler Error Panel and Upgrade", exact=True)
    try:
        errors.wait_for(state="hidden", timeout=8_000)
    except PlaywrightTimeout:
        raise WorkflowUserError("The TEST Designer still shows a validation indicator. Review the draft.") from None
    _check_designer(page)
    print("Verified date-based AB hold, removal on expiration and linked removal. No Designer error indicator.",
          flush=True)


def configure_hold(page: Page, days: int) -> None:
    """Configure the TEST draft without applying a hold or editing the removal block."""
    _prepare_hold(page)
    _verify_draft(page, days)


def _same_workflow(page: Page, original_url: str) -> None:
    verify_test_page(page)
    if page.url != original_url:
        raise WorkflowUserError("The TEST workflow address changed. Stop and check its status.")


def button(scope: Page | Locator, label: str) -> Locator:
    """Match an entire Designer button label regardless of visual capitalization."""
    return scope.get_by_role("button", name=re.compile(rf"^{re.escape(label)}$", re.I))


def _publication_confirmation(page: Page, original_url: str) -> Locator:
    # The shell can render before the actions. Wait for the exact action, but
    # never click this page-wide locator. Only a verified panel can supply it.
    action = button(page, "OK TO PUBLISH")
    try:
        action.wait_for(state="visible", timeout=30_000)
    except PlaywrightTimeout:
        raise WorkflowUserError(
            "Saved the TEST draft but OK TO PUBLISH did not appear in time. No confirmation attempted."
        ) from None
    _same_workflow(page, original_url)
    panel = page.locator(
        '[role="dialog"]:visible, [aria-modal="true"]:visible, [role="alertdialog"]:visible, dialog[open]:visible'
    )
    if not panel.count():
        # TEST can expose just a container with an h2 and a Close button.
        # Restrict the fallback to the enclosing panel.
        panel = action.locator(
            "xpath=ancestor::*[.//h2[starts-with(normalize-space(.), 'Ready to Publish')]]"
            "[1][not(self::html or self::body or self::main)]"
        )
        if panel.count() != 1 or not button(panel, "Close").is_visible():
            raise WorkflowUserError("Unrecognized TEST publication dialog. No confirmation attempted.")
    if panel.count() != 1:
        raise WorkflowUserError("Multiple TEST dialogs are open. No confirmation attempted.")
    confirm = button(panel, "OK TO PUBLISH")
    summary = " ".join(panel.inner_text(timeout=3_000).split())
    title = panel.get_by_text("Ready to Publish", exact=True)
    heading = panel.get_by_role("heading", level=2, name=re.compile(r"^Ready to Publish(?: Close)?$"))
    if (
        not (title.is_visible() or heading.is_visible())
        or not re.search(rf"\bName:\s*{re.escape(WORKFLOW)}\s*Description:", summary)
        or not panel.get_by_text(WORKFLOW, exact=True).is_visible()
        or not button(panel, "Cancel").is_visible()
        or not confirm.is_visible()
        or panel.get_by_text(re.compile(r"\b(?:schedule|run|execute|launch)\b", re.I)).count()
        or panel.locator("input:visible, select:visible, textarea:visible, [role=checkbox]:visible").count()
    ):
        raise WorkflowUserError("Unexpected TEST publication dialog. Publication was not confirmed.")
    return confirm


def save_and_publish(page: Page, days: int) -> None:
    """Verify and publish the current TEST draft once. Do not navigate away or start a run."""
    _check_designer(page)
    original_url = page.url
    save, publish = button(page, "Save"), button(page, "Publish")
    ready = page.get_by_text(READY, exact=True).filter(visible=True)
    published = page.get_by_text(PUBLISHED, exact=True).filter(visible=True)

    def require_pending_draft() -> None:
        _same_workflow(page, original_url)
        if (
            not save.is_enabled() or not publish.is_disabled() or ready.count() or published.count()
            or button(page, "OK TO PUBLISH").count()
        ):
            raise WorkflowUserError("Expected a pending TEST draft without earlier receipts. Nothing saved.")

    require_pending_draft()
    _verify_draft(page, days)
    require_pending_draft()
    try:
        save.click(timeout=5_000)
        ready.wait_for(timeout=20_000)
        _heading(page, WORKFLOW).wait_for()
    except PlaywrightError:
        raise WorkflowUserError(
            "Save outcome uncertain. Check the TEST workflow before retrying. No publication attempted."
        ) from None
    # Visiting properties after Save can mark a draft dirty again.
    _same_workflow(page, original_url)
    _check_designer(page)
    if (
        not save.is_disabled() or not publish.is_enabled() or published.count()
        or button(page, "Modeler Error Panel and Upgrade").count()
        or button(page, "OK TO PUBLISH").count()
    ):
        raise WorkflowUserError("The saved TEST draft is not ready to publish. Review the Designer.")
    print("TEST save confirmed. Checking the publication dialog.", flush=True)
    try:
        publish.click(timeout=20_000)
    except PlaywrightError:
        raise WorkflowUserError(
            "Saved the TEST draft but could not verify the Publish button click. No confirmation attempted."
        ) from None
    try:
        confirm = _publication_confirmation(page, original_url)
    except PlaywrightError:
        raise WorkflowUserError(
            "Saved the TEST draft but could not verify the publication dialog. No confirmation attempted."
        ) from None
    _same_workflow(page, original_url)
    if published.count():
        raise WorkflowUserError("Unexpected prior publication message. No confirmation attempted.")
    try:
        confirm.click(timeout=5_000)
        published.wait_for(timeout=20_000)
        _heading(page, WORKFLOW).wait_for()
        _same_workflow(page, original_url)
        _check_designer(page)
        if not save.is_disabled():
            raise WorkflowUserError("The TEST Designer has pending changes after publication.")
    except (PlaywrightError, WorkflowUserError):
        raise WorkflowUserError(
            "TEST publication outcome uncertain. Check workflow status before any retry. Do not republish."
        ) from None
    print(f"{WORKFLOW} published successfully in TEST. No scheduling or execution requested.", flush=True)


def prepare_for_review(page: Page, *, days: int, verify_only: bool = False) -> None:
    """Update a clean TEST workflow if needed and leave the Designer ready for review."""
    open_designer(page, require_published=True)
    original_url = page.url
    save = button(page, "Save")
    if not save.is_disabled():
        raise WorkflowUserError("The TEST Designer has unsaved changes. Review the workflow first.")
    if not verify_only:
        durations_changed = populate_fields(page, days)
        hold_changed = _prepare_hold(page)
        _same_workflow(page, original_url)
        if durations_changed or hold_changed:
            save_and_publish(page, days)
            return

    _verify_draft(page, days)
    _same_workflow(page, original_url)
    # Merely visiting properties can enable Save. Only reset the view when
    # it started clean and we verified all settings without writing anything.
    if save.is_enabled():
        page.reload(wait_until="domcontentloaded", timeout=30_000)
        _heading(page, AGREEMENT).wait_for(timeout=30_000)
        _same_workflow(page, original_url)
        _check_designer(page)
        if not save.is_disabled():
            raise WorkflowUserError("The TEST Designer still shows unsaved changes. Review the workflow.")
    print("The published TEST workflow already matches. No changes saved or published.", flush=True)


def run(page: Page, *, last_add_date: date, add_sfra_hold: bool = False, publish: bool = False) -> None:
    """Use the current automation page and one inclusive duration for both blocks."""
    if publish and not add_sfra_hold:
        raise WorkflowUserError("TEST publication requires the full SFRA hold configuration.")
    days = sfra_expiration_days(date.today(), last_add_date)
    open_designer(page)
    populate_fields(page, days)
    if publish:
        _prepare_hold(page)
        save_and_publish(page, days)
        return
    if add_sfra_hold:
        configure_hold(page, days)
    print("TEST draft ready for inspection. Nothing saved, published or run.", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--last-add-date", type=date.fromisoformat, required=True,
                        help="Registrar's last add date for the applicable session (YYYY-MM-DD)")
    parser.add_argument("--add-sfra-hold", action="store_true",
                        help="Also configure Add SFRA Hold in the TEST draft.")
    parser.add_argument("--publish", action="store_true",
                        help="Save and publish once in TEST. Requires --add-sfra-hold. No scheduling or execution.")
    args = parser.parse_args()
    if args.publish and not args.add_sfra_hold:
        parser.error("--publish requires --add-sfra-hold")
    return preview.run_test_session(
        partial(run, last_add_date=args.last_add_date, add_sfra_hold=args.add_sfra_hold, publish=args.publish),
        "Bursar - SFRA TEST save and publish." if args.publish else "Bursar - SFRA TEST draft only.",
    )


if __name__ == "__main__":
    raise SystemExit(main())
