"""Look up or refresh an operator's SOAHOLD account in Banner TEST without editing holds."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from time import monotonic

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Page

from banner.trailhead import open_test_form, verify_test_form, verify_test_page
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview, reconcile


@dataclass(frozen=True)
class ABHoldStatus:
    active_count: int
    ended_count: int
    to_dates: tuple[date, ...] = field(repr=False)


def _status(rows: list[list[str]], as_of: date) -> ABHoldStatus:
    ends = []
    for code, value in rows:
        if not re.fullmatch(r"[A-Z0-9]{1,2}", code):
            raise WorkflowUserError("Unreadable TEST SOAHOLD hold type.")
        if code == "AB":
            try:
                ends.append(datetime.strptime(value, "%m/%d/%Y").date())
            except ValueError:
                raise WorkflowUserError("Unreadable TEST AB hold To Date.") from None
    # The SFRA duplicate check treats a hold ending today as ended.
    active = sum(end > as_of for end in ends)
    return ABHoldStatus(active, len(ends) - active, tuple(ends))


def _check_result(frame: Frame, cwid: str) -> None:
    verify_test_form(frame, "SOAHOLD")
    key = frame.locator('[data-member="ID"] .ui-input-readonly:visible')
    if key.count() != 1 or key.inner_text().strip() != cwid:
        raise WorkflowUserError("Cannot verify the displayed TEST SOAHOLD account.")
    control = frame.get_by_role("button", name=re.compile(r"^Filter(?: \(F7\))?$", re.I))
    if (
        control.count() != 1
        or control.get_attribute("aria-pressed") not in (None, "false")
        or frame.get_by_role("button", name=re.compile(r"^(Clear|Remove) Filter", re.I)).count()
        or frame.locator(".notification-error:visible, [role=alertdialog]:visible, [role=dialog]:visible").count()
    ):
        raise WorkflowUserError("Review TEST SOAHOLD filters or validation messages before checking holds.")


def _hold_rows(frame: Frame) -> list[list[str]]:
    # SlickGrid links each cell to a generated header ID. Playwright's role
    # name lookup misses these labels. Resolve both fields in one snapshot.
    cells = frame.locator('#grdSprhold [role="gridcell"]:visible')
    return cells.evaluate_all("""cells => {
        const rows = new Map();
        for (const cell of cells) {
            const row = cell.closest('[role=row], .slick-row, tr');
            if (!row) return [];
            if (!rows.has(row)) rows.set(row, new Map());
            const label = cell.ownerDocument.getElementById(cell.getAttribute('aria-labelledby'));
            const name = label?.textContent.trim();
            if (name !== 'Hold Type' && name !== 'To') continue;
            const fields = rows.get(row);
            const inputs = cell.querySelectorAll('input:not([type=hidden])');
            if (fields.has(name) || inputs.length > 1) return [];
            fields.set(name, (inputs.length ? inputs[0].value : cell.innerText).trim());
        }
        return Array.from(rows.values(), fields =>
            fields.size === 2 ? [fields.get('Hold Type'), fields.get('To')] : []);
    }""")


def _read_result(frame: Frame, as_of: date) -> ABHoldStatus:
    counters = frame.locator(".slick-pager-selected-record:visible")
    empty = frame.get_by_text(preview.NO_RECORDS).filter(visible=True)
    deadline = monotonic() + 10
    while monotonic() < deadline:
        rows = _hold_rows(frame)
        if rows and all(len(row) == 2 for row in rows):
            total = preview._record_total(
                counters.all_inner_texts(), populated=any(row[0] for row in rows), empty=bool(empty.count())
            )
            if total == 0 and rows == [["", ""]]:
                return ABHoldStatus(0, 0, ())
            pager = reconcile._pager_state(frame)
            if total == len(rows) and pager and pager[0] == 1 and total <= pager[1]:
                return _status(rows, as_of)
        frame.page.wait_for_timeout(150)
    raise WorkflowUserError("Cannot verify a complete single page of TEST SOAHOLD results.")


def _validate_lookup(cwid: str, as_of: date) -> None:
    if not isinstance(cwid, str) or not re.fullmatch(r"[0-9]{8}", cwid) or type(as_of) is not date:
        raise WorkflowUserError("Expected the original TEST CWID and a calendar date.")


def _query(frame: Frame, cwid: str, as_of: date, *, allow_blank_id: bool) -> ABHoldStatus:
    go = frame.get_by_role("button", name="Go", exact=True)
    go.wait_for(timeout=8_000)
    verify_test_form(frame, "SOAHOLD")
    key = preview._field(frame, "ID")
    if allow_blank_id and not key.input_value(timeout=3_000).strip():
        key.click(timeout=3_500)
        # Banner can restore its previous key on focus. Never replace a different account.
        verify_test_form(frame, "SOAHOLD")
        if not key.input_value(timeout=3_000).strip():
            key.fill(cwid, timeout=3_500)
    verify_test_form(frame, "SOAHOLD")
    if key.input_value(timeout=3_000).strip() != cwid:
        raise WorkflowUserError("TEST SOAHOLD did not retain the expected ID. No lookup attempted.")
    if frame.locator(".notification-error:visible, [role=alertdialog]:visible, [role=dialog]:visible").count():
        raise WorkflowUserError("Review the TEST SOAHOLD validation message. No lookup attempted.")
    go.click(timeout=5_000)
    go.wait_for(state="hidden", timeout=8_000)
    frame.locator(".slick-pager-selected-record:visible").first.wait_for(timeout=10_000)
    _check_result(frame, cwid)
    result = _read_result(frame, as_of)
    _check_result(frame, cwid)
    return result


def lookup_ab_holds(page: Page, *, cwid: str, as_of: date) -> ABHoldStatus:
    """Open SOAHOLD from signed-in TEST Home and enter the operator's ID only if blank."""
    _validate_lookup(cwid, as_of)
    try:
        verify_test_page(page)
        frame = open_test_form(page, "SOAHOLD")
        return _query(frame, cwid, as_of, allow_blank_id=True)
    except PlaywrightError:
        raise WorkflowUserError("Cannot verify the initial TEST SOAHOLD lookup. Inspect the open form.") from None


def read_ab_holds(page: Page, *, cwid: str, as_of: date) -> ABHoldStatus:
    """Refresh the existing TEST account and report AB holds only. Never change the ID."""
    _validate_lookup(cwid, as_of)
    try:
        verify_test_page(page)
        container = page.locator("iframe#BannerAdmin:visible")
        frame = container.element_handle().content_frame() if container.count() == 1 else None
        if not frame:
            raise WorkflowUserError("Expected an open TEST SOAHOLD form.")
        _check_result(frame, cwid)
        frame.locator('button[data-member="KEY-CLRFRM_BTN"]:visible').click(timeout=5_000)
        return _query(frame, cwid, as_of, allow_blank_id=False)
    except PlaywrightError:
        raise WorkflowUserError("Cannot refresh TEST SOAHOLD. Inspect the open form.") from None
