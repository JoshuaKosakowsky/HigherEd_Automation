"""Keep a desktop automation browser on its owning Playwright thread."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager, ExitStack, suppress
from contextvars import ContextVar
from dataclasses import dataclass
import os
from typing import TYPE_CHECKING

from shared.browser_profile import AutomationBrowserProfile

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext, Page


@dataclass(frozen=True)
class BrowserTabs:
    context: BrowserContext
    page: Page
    previous: frozenset[Page]

    @classmethod
    def start(cls, context: BrowserContext) -> BrowserTabs:
        # Creating the tab pumps events queued while Playwright was idle. Take
        # the snapshot afterwards so tabs opened between jobs stay untouched.
        page = context.new_page()
        return cls(context, page, frozenset(context.pages) - {page})

    @property
    def pages(self) -> list[Page]:
        """Include tabs opened during this job, never the idle or previous tabs."""
        return [page for page in self.context.pages if page not in self.previous]


class DesktopBrowser:
    """One lazy browser per app. Only the serial workflow worker uses Playwright."""

    def __init__(self) -> None:
        self._stack = ExitStack()
        self._context: BrowserContext | None = None
        self._profile: AutomationBrowserProfile | None = None

    @contextmanager
    def activate(self) -> Iterator[None]:
        token = current_browser.set(self)
        try:
            yield
        finally:
            current_browser.reset(token)

    def close(self) -> None:
        if self._context is not None:
            from playwright.sync_api import Error as PlaywrightError

            with suppress(PlaywrightError):
                self._context.close()
        self._context = None
        self._profile = None
        self._stack.close()

    def _launch(self, profile: AutomationBrowserProfile) -> BrowserContext:
        from playwright.sync_api import sync_playwright

        profile.profile_dir.mkdir(parents=True, exist_ok=True)
        with ExitStack() as startup:
            driver = startup.enter_context(sync_playwright())
            context = driver.chromium.launch_persistent_context(
                user_data_dir=str(profile.profile_dir), channel=profile.channel,
                headless=False, accept_downloads=False, service_workers="block",
                viewport={"width": 1600, "height": 720},
                env={k: v for k, v in os.environ.items()
                     if k not in {"DEBUG", "PWDEBUG", "SSLKEYLOGFILE"}},
            )
            self._stack = startup.pop_all()
        self._profile = profile
        self._context = context
        return context

    def _start(self, profile: AutomationBrowserProfile) -> BrowserTabs:
        from playwright.sync_api import Error as PlaywrightError

        context = self._context
        if context is not None and profile == self._profile and context.pages:
            try:
                return BrowserTabs.start(context)
            except PlaywrightError:
                if context.pages:
                    raise
        # Reopen only at the start of a new operation, never replay a running job.
        self.close()
        context = self._launch(profile)
        idle = context.pages[0] if context.pages else context.new_page()
        if idle.url == "about:blank":
            idle.set_content(
                "<title>Mines Bursar Automation</title>"
                "<main style='font:16px system-ui;color:#21314d;max-width:34em;margin:12vh auto'>"
                "<h2>Mines Bursar Automation</h2>"
                "<p>Keep this tab open to reuse Chrome. Return to the desktop app to start a workflow.</p>"
                "<p>Close the desktop app to end this browser session.</p></main>"
            )
        return BrowserTabs.start(context)

    @contextmanager
    def tabs(self, profile: AutomationBrowserProfile) -> Iterator[BrowserTabs]:
        from playwright.sync_api import Error as PlaywrightError

        tabs = self._start(profile)
        try:
            yield tabs
        finally:
            for page in reversed(tabs.pages):
                with suppress(PlaywrightError):
                    page.close()


current_browser: ContextVar[DesktopBrowser | None] = ContextVar("desktop_browser", default=None)


@contextmanager
def browser_tabs(profile: AutomationBrowserProfile) -> Iterator[BrowserTabs]:
    """Desktop workflows share the owner. A standalone Insights command owns its lifetime."""
    owner = current_browser.get()
    if owner is not None:
        with owner.tabs(profile) as tabs:
            yield tabs
        return
    standalone = DesktopBrowser()
    try:
        context = standalone._launch(profile)
        yield BrowserTabs(context, context.new_page(), frozenset())
    finally:
        standalone.close()
