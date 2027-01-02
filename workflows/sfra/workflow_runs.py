"""Verify a TEST schedule and recheck its existing request after the operator signs."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import re
from time import monotonic

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

from banner.trailhead import verify_test_page
from data_processing.shared.cwid_upload import CWID
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import bpa_test, soahold


SLOT_FORMAT = "%m/%d/%Y, %I:%M %p"


def display_time(slot: datetime) -> str:
    return slot.strftime(SLOT_FORMAT).replace(", 0", ", ")


@dataclass(frozen=True)
class WorkflowRun:
    request_id: str = field(repr=False)
    started_for: str = field(repr=False)
    workflow: str
    step: str
    status: str


@dataclass(frozen=True)
class RunCounts:
    awaiting_signature: int
    completed_accepted: int


@dataclass(frozen=True)
class ReleaseCheck:
    runs: RunCounts
    holds: soahold.ABHoldStatus

    @property
    def released(self) -> bool:
        return self.runs == RunCounts(0, 1) and self.holds.active_count == 0


def verify_runs(runs: Sequence[WorkflowRun], expected: tuple[str, ...]) -> RunCounts:
    """Require one request per expected CWID. The caller scopes rows to the new schedule."""
    if not expected or not all(isinstance(value, str) and CWID.fullmatch(value) for value in expected):
        raise WorkflowUserError("Expected a nonempty TEST population with valid CWIDs.")
    wanted = Counter(expected)
    if len(wanted) != len(expected):
        raise WorkflowUserError("The expected TEST population contains duplicate CWIDs.")

    requests = set()
    found = Counter()
    waiting = accepted = 0
    for run in runs:
        if run.workflow != bpa_test.WORKFLOW:
            raise WorkflowUserError("Workflow Runs includes a different TEST workflow.")
        request = run.request_id.strip() if isinstance(run.request_id, str) else ""
        if not request or request in requests:
            raise WorkflowUserError("Workflow Runs has a missing or duplicate TEST request ID.")
        requests.add(request)
        if not isinstance(run.started_for, str) or not CWID.fullmatch(run.started_for):
            raise WorkflowUserError("Could not verify a TEST Workflow Runs student identifier.")
        found[run.started_for] += 1
        # A request can remain STARTED while the student considers the agreement.
        if run.status == "STARTED" and run.step == bpa_test.AGREEMENT:
            waiting += 1
        elif run.status == "COMPLETED" and run.step == "End - Accepted":
            accepted += 1

    if found != wanted:
        raise WorkflowUserError(
            f"TEST Workflow Runs differs from the selection. Missing {(wanted - found).total():,}, "
            f"unexpected or duplicate {(found - wanted).total():,}."
        )
    unresolved = len(expected) - waiting - accepted
    if unresolved:
        label = "request" if unresolved == 1 else "requests"
        raise WorkflowUserError(
            f"Review {unresolved:,} TEST {label} with failed or unverified outcomes. Do not resubmit."
        )
    return RunCounts(awaiting_signature=waiting, completed_accepted=accepted)


def _instance(cells: list[str], slot: datetime) -> tuple[str, RunCounts]:
    # One row in Schedule Details, including the start-date header and trailing View Runs link.
    if len(cells) != 9 or cells[0] != display_time(slot) or cells[7] != "EXECUTED":
        raise WorkflowUserError("Unexpected TEST schedule instance or time. Do not resubmit.")
    version = re.fullmatch(r"V\.?([0-9]+(?:\.[0-9]+){2})", cells[1])
    if not version or cells[2] != "1" or cells[5:7] != ["0", "0"]:
        raise WorkflowUserError("Check the TEST version, member count, errors and canceled or expired requests.")
    # TEST displays a dash for Pending after the sole member completes.
    # Require the explicit completed count and confirm acceptance in Workflow Data.
    if cells[3:5] in (["0", "1"], ["-", "1"]):
        return "V" + version[1], RunCounts(0, 1)
    if cells[3:5] == ["1", "0"]:
        return "V" + version[1], RunCounts(1, 0)
    raise WorkflowUserError("TEST pending and completed counts do not account for exactly one request.")


def _runs_page(page: Page, previous: set[Page]) -> Page:
    """View Runs can open a new tab. Ignore every unrelated, already open tab."""
    deadline = monotonic() + 30
    while monotonic() < deadline:
        candidates = [tab for tab in page.context.pages if tab not in previous]
        if len(candidates) > 2:
            raise WorkflowUserError("Multiple tabs opened while checking TEST Workflow Runs.")
        for tab in candidates:
            if tab.url in ("", "about:blank"):
                continue
            verify_test_page(tab)
            if tab.get_by_text("All Workflow Runs", exact=True).filter(visible=True).count() == 1:
                tab.bring_to_front()
                return tab
        page.wait_for_timeout(250)
    raise WorkflowUserError("Could not find the TEST Workflow Runs list. Check the existing schedule.")


def _open_runs(page: Page, title: str, slot: datetime) -> tuple[Page, str, RunCounts]:
    page.get_by_text("Schedule Details", exact=True).wait_for(timeout=15_000)
    # Some TEST anchors are focusable without an href (no implicit link role).
    view = page.get_by_role("link", name="View Runs", exact=True).or_(
        page.locator("a:visible", has_text=re.compile(r"^\s*View Runs\s*$"))
    )
    view.wait_for(timeout=20_000)
    verify_test_page(page)
    table = page.get_by_role("table").filter(has=view)
    rows = table.get_by_role("row")
    if (
        not page.get_by_text(re.compile(rf"Scheduled For:\s*{re.escape(title)}(?:\s|$)")).is_visible()
        or not page.get_by_text(re.compile(r"Repeat:\s*None")).is_visible()
        or rows.count() != 2
        or rows.first.get_by_role("columnheader").all_inner_texts() != [
            "Start Date", "Workflow Version", "No. of Members", "Pending", "Completed",
            "Canceled/Expired", "Error", "Status", "View Runs",
        ]
    ):
        raise WorkflowUserError("Expected one matching one-time TEST instance. Review Schedule Details.")
    result = _instance(rows.last.locator("th, td").all_inner_texts(), slot)
    previous = set(page.context.pages) - {page}
    view.click(timeout=5_000)
    return _runs_page(page, previous), *result


def _data(table: Locator, label: str) -> str:
    row = table.get_by_role("row").filter(has=table.page.get_by_text(label, exact=True))
    if row.count() != 1:
        raise WorkflowUserError(f"Missing or ambiguous {label} in TEST Workflow Data.")
    return row.get_by_role("cell").last.inner_text(timeout=5_000).strip()


def _verify_request(page: Page, request_id: str, version: str) -> None:
    page.get_by_role("heading", name="Workflow Data", exact=True).wait_for(timeout=30_000)
    verify_test_page(page)
    if (
        not page.get_by_role("heading", name="Business Process Automation / Workflow Runs", exact=True).is_visible()
        or not page.get_by_role("heading", name=bpa_test.WORKFLOW, exact=True).is_visible()
        or not page.get_by_text(request_id, exact=True).is_visible()
        or not page.get_by_text(f"{bpa_test.WORKFLOW} - {version}", exact=True).is_visible()
    ):
        raise WorkflowUserError("The TEST request or workflow version changed.")


def _block(page: Page, label: str) -> Locator:
    # The diagram includes both branches even before the agreement is answered.
    history = page.get_by_role("heading", name="Workflow Data", exact=True)
    heading = page.get_by_role("heading", name=label, exact=True).and_(history.locator("xpath=following::*"))
    table = heading.locator("xpath=following::*[self::table or self::h5 or @role='heading'][1][self::table]")
    if heading.count() != 1 or not table.is_visible():
        raise WorkflowUserError(f"Cannot confirm the executed {label} step in TEST Workflow Data.")
    return table


def _timestamp(table: Locator, slot: datetime, label: str = "Completion Date") -> datetime:
    try:
        return datetime.strptime(_data(table, label), SLOT_FORMAT).replace(tzinfo=slot.tzinfo)
    except ValueError:
        raise WorkflowUserError(f"Missing or invalid {label} in TEST Workflow Data.") from None


def _verify_detail(page: Page, *, request_id: str, version: str, cwid: str, slot: datetime) -> RunCounts:
    _verify_request(page, request_id, version)
    pending = page.get_by_text("STARTED", exact=True).is_visible()
    completed = page.get_by_text("COMPLETED", exact=True).is_visible()
    if pending == completed:
        raise WorkflowUserError("Unexpected TEST workflow status. Inspect the existing request.")
    start, hold = _block(page, "Start"), _block(page, bpa_test.ADD_HOLD)
    started, added = _timestamp(start, slot, "Started On"), _timestamp(hold, slot)
    hold_id = _data(hold, "Integration Management Hold ID")
    agreement = _block(page, bpa_test.AGREEMENT)
    if (
        not slot <= started < slot + timedelta(minutes=5) or added < started
        or _data(start, "Started For ERP ID") != cwid
        or _data(hold, "Assignee ERP ID") != cwid or _data(agreement, "Assignee ERP ID") != cwid
        or hold_id.lower() in ("", "-", "—", "null")
    ):
        raise WorkflowUserError("Cannot verify the TEST request time, assignee or completed hold. Do not resubmit.")
    if pending:
        if _data(agreement, "Task Status") != "Pending":
            raise WorkflowUserError("The TEST agreement is not confirmed pending. Review Workflow Runs.")
        return RunCounts(1, 0)

    removal = _block(page, bpa_test.REMOVE_HOLD)
    end = _block(page, "End - Accepted")
    if (
        _data(agreement, "Task Status") != "Completed" or _data(agreement, "Outcome") != "i agree"
        or _data(removal, "Assignee ERP ID") != cwid
        or _data(removal, "Integration Management Hold ID") != hold_id
        or not added <= _timestamp(agreement, slot) <= _timestamp(removal, slot) <= _timestamp(end, slot)
    ):
        raise WorkflowUserError("Cannot verify TEST acceptance and removal of the same hold. Do not resubmit.")
    return RunCounts(0, 1)


def _verified_instance(
    page: Page, *, title: str, slot: datetime, cwid: str, previous_request: str | None = None,
) -> tuple[str, RunCounts]:
    verify_test_page(page)
    page, version, totals = _open_runs(page, title, slot)
    # View Runs filters by workflow, not by schedule. Never trust the first row
    # or a relative time such as "1 minute ago" as evidence of this request.
    workflow = page.get_by_role("combobox", name="Search Workflow Name", exact=True)
    workflow.wait_for(timeout=15_000)
    if not workflow.is_disabled() or workflow.input_value() != bpa_test.WORKFLOW:
        raise WorkflowUserError("Expected Workflow Runs for the TEST SFRA definition.")
    row = page.get_by_role("row").filter(has=page.get_by_text(re.compile(rf"\({re.escape(cwid)}\)$")))
    if previous_request is not None:
        # Exclude only the request verified as accepted before this repeat test.
        # Wait for a new row even if the old one is already visible.
        row = row.filter(has_not=page.get_by_text(previous_request, exact=True))
    row.first.wait_for(timeout=20_000)
    verify_test_page(page)
    if row.count() != 1:
        raise WorkflowUserError("Cannot isolate one TEST request for the operator. Do not resubmit.")
    cells = row.get_by_role("cell").all_inner_texts()
    if len(cells) < 7 or not cells[-4].endswith(f"({cwid})"):
        raise WorkflowUserError("Unexpected TEST Workflow Runs columns or recipient.")
    request = row.locator("a:visible")
    run = WorkflowRun(request.inner_text().strip(), cwid, cells[-5], cells[-3], cells[-1])
    if run.request_id == previous_request:
        raise WorkflowUserError("Workflow Runs still shows the prior TEST request. Do not resubmit.")
    counts = verify_runs([run], (cwid,))
    if counts != totals:
        raise WorkflowUserError("Schedule Details and Workflow Runs disagree. Recheck the existing request.")
    request.click(timeout=5_000)
    if _verify_detail(page, request_id=run.request_id, version=version, cwid=cwid, slot=slot) != counts:
        raise WorkflowUserError("The TEST request status changed. Recheck the existing request.")
    return run.request_id, counts


def check_completed_instance(page: Page, *, title: str, slot: datetime, cwid: str) -> str:
    """Return the prior request ID only after verifying acceptance and hold removal."""
    request_id, counts = _verified_instance(page, title=title, slot=slot, cwid=cwid)
    if counts != RunCounts(0, 1):
        raise WorkflowUserError("The previous TEST request is not confirmed accepted. Do not resubmit.")
    return request_id


def check_instances(
    page: Page, *, title: str, slot: datetime, cwid: str, previous_request: str | None = None,
) -> RunCounts:
    """Check Schedule Details, Workflow Runs and the hold step for exactly one new request."""
    _, counts = _verified_instance(page, title=title, slot=slot, cwid=cwid, previous_request=previous_request)
    return counts


def check_release(
    page: Page, hold_page: Page, *, request_id: str, version: str, cwid: str, slot: datetime,
) -> ReleaseCheck:
    """Refresh the original TEST request and query the operator's existing SOAHOLD tab."""
    if (
        page is hold_page or page.context is not hold_page.context
        or not re.fullmatch(r"[0-9]{8}", cwid) or not request_id.strip()
        or not re.fullmatch(r"V[0-9]+\.[0-9]+\.[0-9]+", version) or slot.utcoffset() is None
    ):
        raise WorkflowUserError("Expected the original TEST tabs, CWID, request, version and scheduled time.")
    try:
        verify_test_page(page)
        verify_test_page(hold_page)
        _verify_request(page, request_id, version)
        original = page.url
        page.reload(wait_until="domcontentloaded", timeout=30_000)
        runs = _verify_detail(page, request_id=request_id, version=version, cwid=cwid, slot=slot)
        if page.url != original:
            raise WorkflowUserError("The TEST Workflow Runs address changed. Check the original request.")
        holds = soahold.read_ab_holds(hold_page, cwid=cwid, as_of=date.today())
        return ReleaseCheck(runs, holds)
    except PlaywrightError:
        raise WorkflowUserError("Cannot verify TEST Workflow Runs and SOAHOLD. Inspect both tabs. Do not resubmit.") from None
