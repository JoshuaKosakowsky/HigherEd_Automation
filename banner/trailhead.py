"""Open TEST Banner forms from the Banner Search card on Trailhead Home."""

from __future__ import annotations

import re
from time import monotonic
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Frame, Locator, Page

from banner.config import BANNER_ADMIN_TEST_URL
from mymines.navigation import is_experience_page, is_mines_dashboard, is_portal_location
from mymines.sign_in import MyMinesSignIn, select_keep_signed_in
from shared.insights.config import InsightsDepartmentProfile, load_department_profiles
from shared.workflow_errors import WorkflowUserError


_BANNER_TITLE = re.compile(r"^Banner Search\b", re.I)
_SEARCH_LABEL = re.compile(r"^(?:Search(?: for Pages| Banner)?|Banner Search)(?:…|\.\.\.)?$", re.I)
_OTHER_CARD = re.compile(r"^(?!(?:Banner Search\b|Search for Pages$))", re.I)


def _test_profile(
    profiles: dict[str, InsightsDepartmentProfile | None] | None = None,
) -> InsightsDepartmentProfile:
    profile = (load_department_profiles() if profiles is None else profiles)["TEST"]
    if (
        profile is None or profile.settings.environment != "TEST"
        or urlsplit(profile.experience_url).hostname != "experience-test.elluciancloud.com"
        or urlsplit(profile.settings.sso_start_url or "").hostname != "my.mines.edu"
    ):
        raise WorkflowUserError("Trailhead TEST is unavailable. Check the department profile.")
    return profile


def open_test_home(page: Page) -> None:
    """Wait for interactive sign-in and a rendered TEST portal in the launch tab."""
    profiles = load_department_profiles()
    profile = _test_profile(profiles)
    production = profiles["PROD"]
    deadline = monotonic() + 300
    page.goto(profile.settings.sso_start_url, wait_until="commit", timeout=60_000)
    opened_experience = False
    sign_in = None
    while (remaining := deadline - monotonic()) > 0:
        # The first document can be an SSO handoff, even at the TEST URL.
        # Never restart the handoff if MFA briefly returns to My Apps.
        if is_experience_page(page, profile.experience_url):
            if page.get_by_role("link", name="Trailhead Test home", exact=True).is_visible():
                return
        elif production is not None and is_experience_page(page, production.experience_url):
            raise WorkflowUserError("Sign-in opened Trailhead PROD. Stopped before opening Banner.")
        elif not opened_experience and is_mines_dashboard(page):
            opened_experience = True
            page.goto(profile.experience_url, wait_until="commit", timeout=min(60_000, remaining * 1000))
            continue
        else:
            if not opened_experience and sign_in is None:
                sign_in = MyMinesSignIn.for_prompt(page)
            if not opened_experience and sign_in is not None:
                sign_in.advance()
            else:
                # MFA can be the only prompt, including during the SSO handoff.
                select_keep_signed_in(page)
        page.wait_for_timeout(300)
    raise WorkflowUserError(
        "Trailhead TEST Home did not appear within five minutes. Complete MyMines sign-in and MFA "
        "in the automation window. No Banner form was opened."
    )


def verify_test_page(page: Page) -> None:
    """Require the configured TEST origin and tenant, including on Designer pages."""
    experience = _test_profile().experience_url
    if not is_experience_page(page, experience):
        raise WorkflowUserError("The active tab is outside Trailhead TEST.")


def return_to_test_home(page: Page) -> None:
    """Open a fresh search card within an established TEST session."""
    verify_test_page(page)
    page.goto(_test_profile().experience_url, wait_until="domcontentloaded", timeout=60_000)


def _search_fields(card: Frame | Locator) -> Locator:
    field = card.get_by_placeholder(_SEARCH_LABEL)
    for role in ("combobox", "searchbox", "textbox"):
        field = field.or_(card.get_by_role(role, name=_SEARCH_LABEL))
    return field.and_(card.locator("input:visible:enabled:not([readonly])"))


def _banner_cards(page: Page) -> dict[Frame, Frame | Locator]:
    """Scope search to the card, including content hosted in its own iframe."""
    cards: dict[Frame, Frame | Locator] = {}
    for frame in page.frames:
        if frame in cards or frame.is_detached():
            continue
        title = frame.get_by_text(_BANNER_TITLE)
        prompt = frame.get_by_text("Search for Pages", exact=True)
        marker = title.or_(prompt).filter(visible=True)
        if not marker.count():
            continue
        # Stop at a card boundary even if the input hasn't mounted yet.
        # Searching the entire dashboard can pick up a different card's input.
        card = marker.locator(
            "xpath=ancestor::*[self::article or self::section or @role='region' "
            "or .//input or .//iframe][1]"
        )
        if frame == page.main_frame:
            # A dashboard wrapper can also be the first ancestor containing
            # an input if a sibling card or the global search loads first.
            card = card.and_(frame.locator(":not(html, body, main)")).filter(
                has_not=frame.get_by_role("heading", level=2, name=_OTHER_CARD),
            ).filter(has_not=frame.locator("header input, nav input, [role=banner] input"))
        cards[frame] = card
        for container in card.locator("iframe:visible").element_handles():
            child = container.content_frame()
            if child is not None:
                cards[child] = child
    return cards


def _search_box(page: Page, experience_url: str, *, code: str) -> tuple[Frame, Locator]:
    deadline = monotonic() + 120
    selected_home = False
    reason = "The Banner Search card did not appear."
    while monotonic() < deadline:
        if not is_experience_page(page, experience_url):
            raise WorkflowUserError(f"Left Trailhead TEST before the {code} search.")
        # The portal's Home link is also present on Reporting and Designer.
        # A previous Insights visit can leave another dashboard tab selected.
        home = page.get_by_role("tab", name="Home", exact=True).filter(visible=True)
        if home.count() == 1 and home.get_attribute("aria-selected", timeout=1_000) == "false":
            if not selected_home and home.is_enabled():
                verify_test_page(page)
                home.click(timeout=5_000)
                selected_home = True
            reason = "The Home tab did not become active."
        else:
            try:
                cards = _banner_cards(page)
                count = 0
                match = None
                for frame, card in cards.items():
                    fields = _search_fields(card)
                    if size := fields.count():
                        count += size
                        match = frame, fields
                # Keep a strict locator so a late second match cannot be
                # resolved by position between discovery and fill.
                if count == 1 and match and match[1].is_editable(timeout=1_000):
                    return match
                if count > 1:
                    reason = "Multiple Banner Search fields matched."
                elif cards:
                    reason = "The Banner Search card appeared but its search field was not ready."
                else:
                    reason = "The Banner Search card did not appear."
            except PlaywrightError:
                # Experience can replace a loading card or detach its iframe.
                # Only repeat discovery, never a form search or submission.
                if page.is_closed():
                    raise WorkflowUserError(f"Trailhead TEST closed before the {code} search.") from None
                reason = "The Banner Search card could not be read."
        page.wait_for_timeout(300)
    raise WorkflowUserError(f"Could not search for {code} on Trailhead TEST Home. {reason}")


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
    frame, search = _search_box(page, experience, code=search_code)
    verify_test_page(page)
    search.fill(search_code, timeout=5_000)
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
