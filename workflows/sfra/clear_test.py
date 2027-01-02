"""Clear the current operator's SFRA extract in Banner TEST and verify a new lookup."""

from __future__ import annotations

import argparse
import re
from functools import partial

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from banner.trailhead import return_to_test_home, verify_test_form
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview
from workflows.sfra.reconcile import verify_membership


DELETE_QUESTION = "Do you really wish to delete all the records?"
DELETED = re.compile(r"^Number of Records has been deleted:\s*(\d+(?:,\d{3})*)\.?$", re.I)


def _request_clear(population: preview.Population, expected_count: int) -> None:
    frame = population.frame
    if population.count != expected_count:
        raise WorkflowUserError(
            f"Expected {expected_count:,} records but found {population.count:,}. Nothing cleared."
        )
    print(f"Verified {population.count:,} records in the TEST extract.", flush=True)
    verify_test_form(frame, "GLAEXTR")
    preview.verify_result_keys(frame, population.operator)
    if preview.read_count(frame) != expected_count:
        raise WorkflowUserError("The TEST record count changed. Nothing cleared.")

    # Start Over returns to this form's key block. Never use a generic keyboard fallback.
    frame.locator('button[data-member="KEY-CLRFRM_BTN"]:visible').click()
    frame.get_by_role("button", name="Go", exact=True).wait_for(state="visible")
    preview.prepare_keys(frame, population.operator)
    preview.delete_all_control(frame).click()


def _confirm_clear(frame: Frame, operator: str) -> None:
    # Trailhead owns this dialog. Banner's key block stays visible in the iframe.
    page = frame.page
    question = page.get_by_text(DELETE_QUESTION, exact=True).filter(visible=True)
    dialog = page.get_by_role("dialog").filter(has=question)
    try:
        dialog.wait_for(timeout=8_000)
    except PlaywrightTimeout:
        raise WorkflowUserError("Expected the TEST Delete All question. No deletion confirmed.") from None
    yes = dialog.get_by_role("button", name="Yes", exact=True)
    if (
        page.locator("[role=dialog]:visible, [role=alertdialog]:visible").count() != 1
        or question.count() != 1 or yes.count() != 1
        or dialog.get_by_role("button", name="No", exact=True).count() != 1
        or frame.locator(".notification-error:visible, [role=alertdialog]:visible").count()
    ):
        raise WorkflowUserError("Unexpected Banner confirmation. No deletion confirmed.")
    preview.verify_input_keys(frame, operator)
    if preview.delete_all_control(frame).get_attribute("aria-checked") != "true":
        raise WorkflowUserError("Delete All was not selected. No deletion confirmed.")
    print("Confirming the TEST extract clear once. Do not repeat if interrupted.", flush=True)
    try:
        yes.click(timeout=3_000)
    except PlaywrightError:
        raise WorkflowUserError(
            "The outcome of the confirmation is unknown. Check with the read-only preview. Do not repeat the clear."
        ) from None


def _deleted_count(frame: Frame) -> int | None:
    receipt = frame.get_by_text(DELETED).filter(visible=True)
    try:
        receipt.wait_for(timeout=10_000)
    except PlaywrightTimeout:
        return None
    match = DELETED.fullmatch(receipt.inner_text().strip())
    return int(match.group(1).replace(",", "")) if match else None


def verify_empty(page: Page, operator: str) -> int:
    """Reopen the form through Trailhead. Never repeat the clear on a failed check."""
    print("Reopening GLAEXTR from Trailhead TEST to verify the extract.", flush=True)
    return_to_test_home(page)
    after = preview.lookup_population(page, operator=operator)
    if after.count:
        raise WorkflowUserError(f"Fresh TEST lookup found {after.count:,} records. No deletion retried.")
    return after.count


def _clear_and_verify(before: preview.Population, expected_count: int) -> int:
    _request_clear(before, expected_count)
    _confirm_clear(before.frame, before.operator)
    try:
        deleted = _deleted_count(before.frame)
        if deleted is not None:
            print(f"Banner reported {deleted:,} records deleted.", flush=True)
        remaining = verify_empty(before.frame.page, before.operator)
    except WorkflowUserError as error:
        raise WorkflowUserError(f"Clear submitted. {error} Check the read-only preview.") from error
    except PlaywrightError:
        raise WorkflowUserError(
            "Clear submitted. Could not verify the result. Run the read-only preview before any further action."
        ) from None
    if deleted != expected_count:
        raise WorkflowUserError(
            "Fresh TEST lookup verified zero records, but the deletion count was missing or unexpected. "
            "Review before proceeding."
        )
    return remaining


def clear_verified(population: preview.Population, expected_ids: tuple[str, ...]) -> None:
    """Clear the prior TEST extract only after checking every expected member."""
    verify_membership(population, expected_ids)
    _clear_and_verify(population, len(expected_ids))


def clear_test_population(page: Page, *, expected_count: int) -> int:
    """Confirm once, then start a new read-only lookup with the same operator."""
    if expected_count < 1:
        raise WorkflowUserError("An expected record count greater than zero is required.")
    return _clear_and_verify(preview.lookup_population(page), expected_count)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--expected-count", required=True, type=int, help="Exact positive count approved for clearing.")
    args = parser.parse_args()
    if args.expected_count < 1:
        parser.error("--expected-count must be greater than zero")
    return preview.run_test_session(
        partial(clear_test_population, expected_count=args.expected_count),
        f"Clear {args.expected_count:,} SFRA extract records in TEST only.",
    )


if __name__ == "__main__":
    raise SystemExit(main())
