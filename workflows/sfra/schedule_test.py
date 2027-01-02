"""Review an SFRA schedule in TEST or explicitly submit an operator-only self-test."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
import re
from time import monotonic

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Locator, Page

from banner.trailhead import return_to_test_home, verify_test_page
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import bpa_test, preview, soahold, workflow_runs
from workflows.sfra.reconcile import verify_membership


TIME_PREVIEW = re.compile(r"^Schedule is set to run on .+\(.*UTC\)\.?$")
START_DATE = re.compile(r"Start Date\s*:\s*(\d{2}/\d{2}/\d{4}, \d{1,2}:\d{2} [AP]M)")


@dataclass(frozen=True)
class CompletedTest:
    slot: datetime
    request: str = field(repr=False)
    operator: str = field(repr=False)


def _slot(text: str, now: datetime) -> datetime:
    """Use the UTC value supplied by Trailhead so workstation time zones cannot change the slot."""
    match = re.fullmatch(r"Schedule is set to run on (.+) (MST|MDT) \((.+) UTC\)\.?", text.strip())
    if not match:
        raise WorkflowUserError("Unrecognized TEST schedule time. Nothing submitted.")
    offset = timezone(timedelta(hours=-7 if match[2] == "MST" else -6))
    try:
        local = datetime.strptime(match[1], workflow_runs.SLOT_FORMAT).replace(tzinfo=offset)
        utc = datetime.strptime(match[3], workflow_runs.SLOT_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        raise WorkflowUserError("Invalid TEST schedule time. Nothing submitted.") from None
    if local != utc or utc.minute % 5 or not now < utc <= now + timedelta(minutes=5):
        raise WorkflowUserError("Stale or inconsistent Schedule Now time. Nothing submitted.")
    return local


def _filter_title(operator: str) -> str:
    if not operator or operator != operator.strip() or "-^" in operator:
        raise WorkflowUserError("A verified Banner TEST operator is required.")
    return "-^".join((preview.APPLICATION, preview.SELECTION, preview.CREATOR, operator))


def _schedule_rows(page: Page, title: str) -> Locator:
    # Scope the time, status and View Instances action to one operator's cards.
    return page.get_by_role("heading", name=title, exact=True).locator(
        "xpath=ancestor::*[.//button and contains(., 'Start Date')][1]"
    )


def _check_history(page: Page, title: str, url: str, *, completed_slot: datetime | None = None) -> None:
    history = page.get_by_role("list").filter(has=page.get_by_role("heading", level=4))
    history.wait_for(timeout=15_000)
    verify_test_page(page)
    if page.url != url:
        raise WorkflowUserError("The TEST workflow changed while loading schedule history.")
    rows = _schedule_rows(page, title)
    texts = rows.all_inner_texts()
    if (
        len(texts) != page.get_by_role("heading", name=title, exact=True).count()
        or len(texts) != page.get_by_text(title, exact=True).filter(visible=True).count()
    ):
        raise WorkflowUserError("Could not identify the operator's existing schedules.")
    today = datetime.now().date()
    if completed_slot is not None and (
        completed_slot.utcoffset() not in (timedelta(hours=-7), timedelta(hours=-6))
        or completed_slot.date() != today or completed_slot >= datetime.now(timezone.utc)
        or completed_slot.minute % 5 or completed_slot.second or completed_slot.microsecond
    ):
        raise WorkflowUserError("Use today's earlier TEST schedule time with its Mountain UTC offset.")
    matched = 0
    for text in texts:
        statuses = re.findall(r"\b(?:EXECUTED|CANCELED|UPCOMING|PROCESSING|FAILED|ERROR)\b", text)
        if statuses not in (["EXECUTED"], ["CANCELED"]):
            raise WorkflowUserError("An open or unverified TEST schedule exists. Check Workflow Runs first.")
        dates = START_DATE.findall(" ".join(text.split()))
        if len(dates) != 1 or text.count("Start Date") != 1:
            raise WorkflowUserError("Cannot verify the start date of a TEST schedule. Nothing submitted.")
        try:
            stamp = datetime.strptime(dates[0], workflow_runs.SLOT_FORMAT)
        except ValueError:
            raise WorkflowUserError("Invalid TEST schedule date. Nothing submitted.") from None
        if stamp.date() < today:
            continue
        if completed_slot is None or statuses != ["EXECUTED"] or stamp != completed_slot.replace(tzinfo=None):
            raise WorkflowUserError("An open or same-day TEST schedule exists. Check Workflow Runs first.")
        matched += 1
    if completed_slot is not None and matched != 1:
        raise WorkflowUserError("Expected exactly one matching earlier TEST schedule. Nothing submitted.")


def _check_request(page: Page, url: str) -> None:
    verify_test_page(page)
    if (
        page.url != url
        or not page.get_by_text("Schedule a Request", exact=True).is_visible()
        or not bpa_test.button(page, "Cancel").is_visible()
        or page.get_by_role("alertdialog").count()
    ):
        raise WorkflowUserError("Expected the open Bursar - SFRA request in TEST. Stopped.")


def _open_schedules(page: Page) -> str:
    bpa_test.open_designer(page)
    original = page.url
    workflow = page.get_by_role("heading", name=bpa_test.WORKFLOW, exact=True)
    if not bpa_test.button(page, "Save").is_disabled():
        raise WorkflowUserError("The TEST Designer has unsaved changes. Review the workflow first.")

    # Each individual block also has a More button. Use only the one by the workflow title.
    more = workflow.locator("xpath=following::button[1]").and_(
        bpa_test.button(page, "More")
    )
    more.click(timeout=5_000)
    schedules = page.get_by_text("Schedules", exact=True).filter(visible=True)
    schedules.wait_for(timeout=10_000)
    verify_test_page(page)
    if page.url != original or not workflow.is_visible():
        raise WorkflowUserError("The TEST workflow changed while opening Schedules.")
    schedules.click()

    url = original.rstrip("/") + "/requests"
    heading = page.get_by_role("heading", name="Schedules", exact=True)
    heading.wait_for(timeout=15_000)
    bpa_test.button(page, "Schedule").wait_for(timeout=5_000)
    verify_test_page(page)
    if (
        page.url != url or not workflow.is_visible() or not heading.is_visible()
        or not bpa_test.button(page, "Open in Workflow Runs").is_visible()
        or page.get_by_text("Schedule a Request", exact=True).is_visible()
        or bpa_test.button(page, "Cancel").is_visible()
        or page.get_by_role("dialog").count() or page.get_by_role("alertdialog").count()
    ):
        raise WorkflowUserError("Expected the TEST Bursar - SFRA schedules list without an open request.")
    return url


def _open_request(
    page: Page, *, new_for: str | None = None, completed_slot: datetime | None = None,
) -> str:
    url = _open_schedules(page)
    # Both screens say SCHEDULE. Pin the list button so Playwright cannot
    # retarget the click to the request's submit button.
    opener = bpa_test.button(page, "Schedule").element_handle(timeout=5_000)
    if new_for is not None:
        _check_history(page, new_for, url, completed_slot=completed_slot)
    verify_test_page(page)
    if page.url != url or page.get_by_text("Schedule a Request", exact=True).is_visible():
        raise WorkflowUserError("The TEST schedules list changed. No request opened.")
    opener.click(timeout=5_000)
    page.get_by_text("Schedule a Request", exact=True).wait_for(timeout=10_000)
    _check_request(page, url)
    return url


def _select_filter(page: Page, url: str, title: str) -> None:
    person = page.get_by_role("radio", name="Person Filter", exact=True)
    audience = page.get_by_role("radio", name="Audience", exact=True)
    once = page.get_by_role("radio", name="One time", exact=True)
    recurring = page.get_by_role("radio", name="Recurring", exact=True)
    now = page.get_by_role("radio", name="Schedule Now", exact=True)
    later = page.get_by_role("radio", name="Set a Start Date", exact=True)
    submit = bpa_test.button(page, "Schedule")
    if (
        not audience.is_checked() or person.is_checked() or not once.is_checked() or recurring.is_checked()
        or now.is_checked() or later.is_checked() or not submit.is_disabled()
    ):
        raise WorkflowUserError("Expected a blank one-time TEST schedule request.")
    person.check()
    search = page.get_by_label("Search Person Filters", exact=True)
    code = page.get_by_role("textbox", name="Person Filter Code", exact=True)
    name = page.get_by_role("textbox", name="Person Filter Title", exact=True)
    search.wait_for(timeout=10_000)
    _check_request(page, url)
    if search.input_value() or code.input_value() or name.input_value():
        raise WorkflowUserError("A person filter is already present. Review the TEST request.")
    search.fill(preview.SELECTION)
    # Results share the same code, and highlighted pieces can span several nested elements.
    label = re.compile(rf"^\s*{re.escape(preview.SELECTION)}\s*-\s*{re.escape(title)}\s*$")
    option = page.get_by_text(label).filter(visible=True)
    option.wait_for(timeout=15_000)
    _check_request(page, url)
    if option.count() != 1 or search.input_value() != preview.SELECTION:
        raise WorkflowUserError("Expected exactly one TEST person filter for the verified Banner operator.")
    option.click()
    option.wait_for(state="hidden", timeout=10_000)

    def check_filter() -> None:
        _check_request(page, url)
        if (
            not person.is_checked() or audience.is_checked()
            or not code.is_disabled() or not name.is_disabled()
            or code.input_value() != preview.SELECTION or name.input_value() != title
            or not once.is_checked() or recurring.is_checked() or later.is_checked()
        ):
            raise WorkflowUserError("The TEST person filter or recurrence differs from the verified selection.")

    check_filter()
    now.check()
    page.get_by_text(TIME_PREVIEW).wait_for(timeout=10_000)
    check_filter()
    if not now.is_checked() or not submit.is_visible() or not submit.is_enabled():
        raise WorkflowUserError("The TEST request is not ready for review.")


def prepare_review(page: Page, *, operator: str) -> None:
    """Use the operator from the reconciled TEST extract on Trailhead Home or the open Designer."""
    title = _filter_title(operator)
    try:
        url = _open_request(page)
        _select_filter(page, url, title)
    except PlaywrightError:
        # Locator errors can include the operator's identifier or private workflow URL.
        raise WorkflowUserError("Could not verify the TEST schedule controls. Review the current page.") from None
    print("TEST SFRA person filter verified. One time, Schedule Now. Left open for review. Nothing submitted.",
          flush=True)


def _new_row(page: Page, title: str, slot: datetime) -> Locator:
    # The toast can vanish before a slow response. The durable receipt is
    # the new row with the exact operator title and previewed local time.
    stamp = workflow_runs.display_time(slot)
    return _schedule_rows(page, title).filter(has_text=re.compile(rf"Start Date\s*:\s*{re.escape(stamp)}"))


def _submit_once(page: Page, url: str, title: str) -> datetime:
    _select_filter(page, url, title)
    submit = bpa_test.button(page, "Schedule").element_handle(timeout=5_000)
    _check_request(page, url)
    stamp = page.get_by_text(TIME_PREVIEW).inner_text()
    slot = _slot(stamp, datetime.now(timezone.utc))
    try:
        submit.click(timeout=5_000)
        page.get_by_text("Schedule a Request", exact=True).wait_for(state="hidden", timeout=20_000)
        row = _new_row(page, title, slot)
        row.wait_for(timeout=20_000)
        verify_test_page(page)
        if (
            page.url != url or row.count() != 1
            or not page.get_by_role("heading", name=bpa_test.WORKFLOW, exact=True).is_visible()
            or not row.get_by_text(re.compile(r"^(UPCOMING|PROCESSING|EXECUTED)$")).is_visible()
        ):
            raise WorkflowUserError("Unexpected schedule row.")
    except (PlaywrightError, WorkflowUserError):
        raise WorkflowUserError(
            "TEST submission outcome uncertain. Check Schedules and Workflow Runs. Do not resubmit."
        ) from None
    print(f"One TEST schedule confirmed for {slot.isoformat(timespec='minutes')}.", flush=True)
    return slot


def check_before_self_test(
    page: Page, *, operator: str, completed_slot: datetime | None = None,
) -> CompletedTest | None:
    """Protect a shared extract before replacement. Recheck history at submission."""
    if not re.fullmatch(r"M[0-9]{8}", operator):
        raise WorkflowUserError("Expected the signed-in TEST operator.")
    title = _filter_title(operator)
    url = _open_schedules(page)
    _check_history(page, title, url, completed_slot=completed_slot)
    prior = None
    if completed_slot is not None:
        _view_instances(page, url, title, completed_slot)
        request = workflow_runs.check_completed_instance(
            page, title=title, slot=completed_slot, cwid=operator[1:]
        )
        prior = CompletedTest(completed_slot, request, operator)
        print("Previous TEST agreement accepted and matching hold removal verified.", flush=True)
    return_to_test_home(page)
    return prior


def submit_self_test(
    page: Page, *, cwid: str, prior: CompletedTest | None = None,
) -> workflow_runs.RunCounts:
    """Submit once from TEST Home, only for the operator, after confirming TEST isolation."""
    if not re.fullmatch(r"[0-9]{8}", cwid) or (prior and prior.operator != "M" + cwid):
        raise WorkflowUserError("An eight-digit CWID is required for the TEST self-check.")
    try:
        verify_test_page(page)
        today = date.today()
        population = preview.lookup_population(page)
        if population.operator != "M" + cwid:
            raise WorkflowUserError("The TEST self-check requires the signed-in operator's own CWID.")
        verify_membership(population, (cwid,))
        page = population.frame.page
        return_to_test_home(page)
        holds = soahold.lookup_ab_holds(page, cwid=cwid, as_of=today)
        if holds.active_count or (prior and not holds.ended_count):
            raise WorkflowUserError("Review the TEST AB hold history. No new schedule submitted.")
        return_to_test_home(page)
        title = _filter_title(population.operator)
        url = _open_request(page, new_for=title, completed_slot=prior.slot if prior else None)
        if date.today() != today:
            raise WorkflowUserError("The date changed during the TEST checks. Nothing submitted.")
        slot = _submit_once(page, url, title)
    except PlaywrightError:
        raise WorkflowUserError("Unable to verify the TEST self-check. Inspect Schedules before proceeding.") from None
    try:
        return check_self_test(page, cwid=cwid, slot=slot, url=url, previous_request=prior.request if prior else None)
    except WorkflowUserError as error:
        raise WorkflowUserError(f"TEST schedule already confirmed. Do not resubmit. {error}") from error


def _view_instances(page: Page, url: str, title: str, slot: datetime) -> None:
    """Poll only the saved list. Never return to the new-request form on a timeout."""
    deadline = monotonic() + max(0, (slot - datetime.now(timezone.utc)).total_seconds()) + 300
    while True:
        verify_test_page(page)
        if page.url != url or not url.endswith("/requests"):
            raise WorkflowUserError("The TEST Schedules address changed. Do not resubmit.")
        # A new assignment can open the drawer over Schedules on reload.
        # A slash in a regex role name can break Playwright's combined selector.
        drawer = page.get_by_role(
            "button", exact=True,
            name="Tasks/Calendar drawer automatically opened to bring attention to your new tasks. "
                 "Close tasks/calendar to return to the main content.",
        )
        heading = page.get_by_role("heading", name="Schedules", exact=True)
        heading.or_(drawer).first.wait_for(timeout=30_000)
        verify_test_page(page)
        if drawer.is_visible() and page.url == url:
            drawer.click(timeout=5_000)
        row = _new_row(page, title, slot)
        row.wait_for(timeout=20_000)
        verify_test_page(page)
        if (
            page.url != url or row.count() != 1
            or not page.get_by_role("heading", name=bpa_test.WORKFLOW, exact=True).is_visible()
            or not page.get_by_role("heading", name="Schedules", exact=True).is_visible()
            or page.get_by_text("Schedule a Request", exact=True).is_visible()
        ):
            raise WorkflowUserError("Cannot isolate the confirmed TEST schedule. Do not resubmit.")
        if row.get_by_text("EXECUTED", exact=True).is_visible():
            bpa_test.button(row, "View Instances").click(timeout=5_000)
            return
        if not row.get_by_text(re.compile(r"^(UPCOMING|PROCESSING)$")).is_visible() or monotonic() >= deadline:
            raise WorkflowUserError("TEST schedule execution is unconfirmed. Check its status. Do not resubmit.")
        remaining = (slot - datetime.now(timezone.utc)).total_seconds()
        page.wait_for_timeout(max(10_000, remaining * 1000))
        verify_test_page(page)
        if page.url != url or page.get_by_text("Schedule a Request", exact=True).is_visible():
            raise WorkflowUserError("The TEST schedule changed while waiting. Do not resubmit.")
        page.reload(wait_until="domcontentloaded", timeout=30_000)


def check_self_test(
    page: Page, *, cwid: str, slot: datetime, url: str, previous_request: str | None = None,
) -> workflow_runs.RunCounts:
    """Resume verification from the confirmed TEST schedule without submitting another request."""
    if not re.fullmatch(r"[0-9]{8}", cwid) or slot.utcoffset() is None:
        raise WorkflowUserError("Expected the original TEST CWID and scheduled time with offset.")
    try:
        title = _filter_title("M" + cwid)
        _view_instances(page, url, title, slot)
        return workflow_runs.check_instances(
            page, title=title, slot=slot, cwid=cwid, previous_request=previous_request
        )
    except PlaywrightError:
        raise WorkflowUserError(
            "Cannot verify the confirmed TEST request. Inspect Workflow Runs. Do not resubmit."
        ) from None
