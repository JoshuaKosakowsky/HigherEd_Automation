"""Open TEST Banner forms from the Banner Search card on Trailhead Home."""

from __future__ import annotations

import re
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Frame, Locator, Page

from banner.config import BANNER_ADMIN_TEST_URL
from mymines.navigation import is_experience_page, is_mines_dashboard, is_portal_location
from shared.insights.config import InsightsDepartmentProfile, load_department_profiles
from shared.workflow_errors import WorkflowUserError


def _test_profile() -> InsightsDepartmentProfile:
    profile = load_department_profiles()["TEST"]
    if (
        profile is None or profile.settings.environment != "TEST"
        or urlsplit(profile.experience_url).hostname != "experience-test.elluciancloud.com"
        or urlsplit(profile.settings.sso_start_url or "").hostname != "my.mines.edu"
    ):
        raise WorkflowUserError("Trailhead TEST is unavailable. Check the department profile.")
    return profile


def open_test_home(page: Page) -> None:
    """Allow interactive MyMines MFA in the shared Chrome profile."""
    profile = _test_profile()
    page.goto(profile.settings.sso_start_url, wait_until="domcontentloaded", timeout=60_000)
    deadline = monotonic() + 300
    while monotonic() < deadline:
        if is_experience_page(page, profile.experience_url):
            return
        if is_mines_dashboard(page):
            page.goto(profile.experience_url, wait_until="domcontentloaded", timeout=60_000)
            return
        page.wait_for_timeout(300)
    raise WorkflowUserError("MyMines sign-in did not finish within five minutes.")


def verify_test_page(page: Page) -> None:
    """Require the configured TEST origin and tenant, including on Designer pages."""
    experience = _test_profile().experience_url
    if not is_experience_page(page, experience):
        raise WorkflowUserError("The active tab is outside Trailhead TEST.")


def return_to_test_home(page: Page) -> None:
    """Open a fresh search card within an established TEST session."""
    verify_test_page(page)
    page.goto(_test_profile().experience_url, wait_until="domcontentloaded", timeout=60_000)


def _search_box(page: Page, experience_url: str) -> tuple[Frame, Locator]:
    # Some cards render their content inside a frame, separate from the card title.
    deadline = monotonic() + 45
    while monotonic() < deadline:
        if is_experience_page(page, experience_url):
            for frame in page.frames:
                title = frame.get_by_text(re.compile(r"^Banner Search\b", re.I))
                prompt = frame.get_by_text("Search for Pages", exact=True)
                if not title.or_(prompt).filter(visible=True).count():
                    continue
                search = frame.get_by_placeholder("Search", exact=True).filter(visible=True)
                if search.count() == 1:
                    return frame, search
        page.wait_for_timeout(250)
    raise WorkflowUserError("Could not identify a unique Banner Search field on Trailhead TEST Home.")


def verify_test_form(frame: Frame, form: str) -> None:
    verify_test_page(frame.page)
    if not is_portal_location(frame.url, BANNER_ADMIN_TEST_URL):
        raise WorkflowUserError("The embedded Banner form is outside SaaSTest.")
    if not _has_test_heading(frame.page, form):
        raise WorkflowUserError(f"Expected a single {form} (SaaSTest) heading.")


def _has_test_heading(page: Page, form: str) -> bool:
    # Trailhead repeats the title in a navigation status outside BannerAdmin.
    # A modal hides the underlying heading from assistive technology while
    # it stays visible. Require the rendered title even during confirmation.
    heading = re.compile(rf"\b{re.escape(form)}\b.*\(SaaSTest\)\s*$", re.I)
    headings = page.get_by_role("heading", include_hidden=True).filter(visible=True)
    if headings.filter(has_text=re.compile(r"\(SaaSProd\)", re.I)).count():
        raise WorkflowUserError("Unexpected SaaSProd form. No lookup attempted.")
    return page.get_by_role("heading", name=heading, level=1, include_hidden=True).filter(visible=True).count() == 1


def open_test_form(page: Page, form: str, *, job: str | None = None) -> Frame:
    """Look up a form or a job that opens Process Submission Controls."""
    search_code = job if job is not None else form
    if job is not None and form != "GJAPCTL":
        raise ValueError("A Banner job must open GJAPCTL.")
    if not re.fullmatch(r"[A-Z0-9]{7}", search_code):
        raise ValueError("Expected a seven-character Banner form code.")
    experience = _test_profile().experience_url
    frame, search = _search_box(page, experience)
    search.fill(search_code)
    result = frame.get_by_text(
        re.compile(rf"^(?:{search_code}\b|.*\({search_code}\)$)", re.I)
    ).filter(visible=True)
    result.wait_for(timeout=15_000)
    if not is_experience_page(page, experience):
        raise WorkflowUserError("Left Trailhead TEST during the Banner search.")
    previous = set(page.context.pages) - {page}
    result.click(timeout=5_000)

    # The launching tab or a new Trailhead tab can host the Banner frame.
    deadline = monotonic() + 60
    while monotonic() < deadline:
        for candidate in page.context.pages:
            if candidate in previous or not is_experience_page(candidate, experience):
                continue
            if not _has_test_heading(candidate, form):
                continue
            container = candidate.locator("iframe#BannerAdmin:visible")
            if container.count() != 1:
                continue
            child = container.element_handle().content_frame()
            if child and child.url not in ("", "about:blank"):
                verify_test_form(child, form)
                candidate.bring_to_front()
                return child
        page.wait_for_timeout(250)
    raise WorkflowUserError(f"Could not verify {form} (SaaSTest) under Trailhead TEST.")
