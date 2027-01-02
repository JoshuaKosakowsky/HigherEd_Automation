"""Desktop browser integration with synthetic tabs and no network or credential access."""

import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import current_thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from app.gui.models import WorkflowContext, WorkflowDefinition, WorkflowResult
from app.gui.services.execution import WorkflowExecutor
from browser_profiles import setup_trusted_session
from shared.browser_profile import get_automation_browser_profile
from shared.browser_session import browser_tabs
from shared.insights.browser_auth import capture_sso_jwt
from shared.insights.config import load_department_profiles
from workflows.sfra import preview


class DesktopBrowserTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(root), "USERPROFILE": str(root), "LOCALAPPDATA": str(root),
            "XDG_DATA_HOME": str(root), "DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": "",
        }))
        self.profile = get_automation_browser_profile()
        self.assertTrue(self.profile.profile_dir.is_relative_to(root))
        self.start = self.enterContext(patch("playwright.sync_api.sync_playwright"))
        self.enterContext(patch.object(preview, "sync_playwright", self.start, create=True))
        self.enterContext(patch("builtins.print"))
        home = load_department_profiles()["TEST"].experience_url
        self.enterContext(patch.object(preview, "open_test_home", side_effect=lambda page: setattr(page, "url", home)))
        self.driver = self.start.return_value.__enter__.return_value
        self.launch = self.driver.chromium.launch_persistent_context
        self.launch.side_effect = self.launch_browser
        self.browsers = []
        self.previous = []
        self.startup_tabs = []
        self.threads = []
        logger = logging.Logger("desktop-test")
        logger.addHandler(logging.NullHandler())
        self.executor = WorkflowExecutor(logger, root / "gui.log")
        self.addCleanup(self.executor.close)

    def launch_browser(self, **kwargs):
        self.threads.append(current_thread())
        context = MagicMock(pages=[])
        self.browsers.append(context)

        def new_page():
            self.threads.append(current_thread())
            page = MagicMock(context=context, url="about:blank")
            page.close.side_effect = lambda: context.pages.remove(page)
            context.pages.append(page)
            return page

        self.startup_tabs.append(new_page())
        context.pages.extend(self.previous)

        def close():
            self.threads.append(current_thread())
            context.pages.clear()

        context.new_page.side_effect = new_page
        context.close.side_effect = close
        return context

    def execute(self, operation, *, success=True):
        def run(_):
            operation()
            return WorkflowResult(True, "done")

        definition = WorkflowDefinition("offline", "Offline", "", "Test", run)
        result = self.executor.run_async(definition, WorkflowContext("offline", {})).get(timeout=5)
        self.assertEqual(result.success, success, result.message)

    def open_tabs(self):
        with browser_tabs(self.profile) as tabs:
            self.assertEqual(tabs.pages, [tabs.page])
            tabs.context.new_page()  # Popup owned by this operation.

    def test_finished_jobs_close_chrome_and_reopen_same_profile_without_a_placeholder(self):
        self.execute(lambda: None)
        self.start.assert_not_called()
        self.execute(self.open_tabs)
        self.execute(self.open_tabs)
        self.assertEqual(self.launch.call_count, 2)
        for call, context, startup in zip(self.launch.call_args_list, self.browsers, self.startup_tabs):
            self.assertEqual(call.kwargs["user_data_dir"], str(self.profile.profile_dir))
            self.assertEqual(call.kwargs["channel"], self.profile.channel)
            startup.set_content.assert_not_called()
            context.new_page.assert_called_once_with()  # Popup only
            context.close.assert_called_once()
            self.assertEqual(context.pages, [])
        self.executor.close()
        self.assertEqual(self.start.return_value.__exit__.call_count, 2)
        self.assertEqual(len(set(self.threads)), 1)
        self.assertNotIn(current_thread(), self.threads)

    def test_manual_trusted_session_uses_startup_tab_and_same_sign_in_preference(self):
        args = SimpleNamespace(system="Mines", browser="chrome")
        with (
            patch.object(setup_trusted_session, "parse_args", return_value=args),
            patch.object(setup_trusted_session, "sync_playwright", self.start),
            patch.object(setup_trusted_session, "select_keep_signed_in") as select,
            patch.object(setup_trusted_session.threading, "Thread"),
        ):
            self.assertEqual(setup_trusted_session.main(), 0)
        context, = self.browsers
        page, = self.startup_tabs
        self.assertEqual(self.launch.call_args.kwargs["user_data_dir"], str(self.profile.profile_dir))
        context.new_page.assert_not_called()
        page.goto.assert_called_once()
        select.assert_called_once_with(page)
        context.close.assert_called_once()

    def test_connections_and_sfra_share_chrome_but_ignore_previous_tabs(self):
        unrelated = MagicMock(url="https://my.mines.edu/app/UserHome")
        self.previous.append(unrelated)
        self.execute(self.open_tabs)
        context, = self.browsers
        self.assertEqual(context.pages, [unrelated])
        tokens = []
        for environment in ("test", "prod"):
            base = f"https://{environment}.example.edu"

            def handoff(*args, **kwargs):
                callback = context.on.call_args.args[1]
                for page, value in ((unrelated, "stale"), (context.pages[-1], environment)):
                    callback(SimpleNamespace(url=f"{base}/auth/sso?jwt={value}", method="GET",
                                             frame=SimpleNamespace(page=page)))

            context.wait_for_event.side_effect = handoff
            self.execute(lambda: tokens.append(capture_sso_jwt(
                base, sso_start_url="https://my.mines.edu/app/UserHome", timeout_seconds=1,
            )))
            context.remove_listener.assert_called_with("request", context.on.call_args.args[1])
            self.assertEqual(context.pages, [unrelated])

        def review():
            with preview.test_session() as page:
                self.assertIs(page.context, context)
                self.assertIsNot(page, unrelated)
                schedule = context.new_page()
                schedule.is_closed.return_value = False
                preview.wait_for_close(schedule)
                schedule.wait_for_event.assert_called_once_with("close", timeout=0)
                page.wait_for_event.assert_not_called()

        self.execute(review)
        self.assertEqual(tokens, ["test", "prod"])
        self.assertEqual(context.pages, [unrelated])
        unrelated.get_by_role.assert_not_called()
        unrelated.goto.assert_not_called()
        self.launch.assert_called_once()
        self.executor.close()
        context.close.assert_called_once()

    def test_interruption_cleans_up_without_retrying_the_job(self):
        def interrupted(**kwargs):
            context = self.launch_browser(**kwargs)
            context.wait_for_event.side_effect = PlaywrightError("simulated interruption")
            return context

        self.launch.side_effect = interrupted
        self.execute(lambda: capture_sso_jwt("https://test.example.edu", timeout_seconds=1),
                     success=False)
        context, = self.browsers
        context.wait_for_event.assert_called_once()
        context.remove_listener.assert_called_once_with("request", context.on.call_args.args[1])
        context.close.assert_called_once()
        self.assertFalse(context.pages)
        self.launch.assert_called_once()

    def test_manual_browser_close_reopens_only_at_the_next_operation(self):
        self.previous.append(MagicMock(url="https://example.invalid/"))
        self.execute(self.open_tabs)
        original, = self.browsers
        self.previous.clear()

        def deliver_close_event():
            original.pages.clear()
            raise PlaywrightError("Chrome closed while idle")

        original.new_page.side_effect = deliver_close_event
        self.execute(self.open_tabs)
        self.assertEqual(self.launch.call_count, 2)
        self.assertEqual(self.launch.call_args_list[0], self.launch.call_args_list[1])
        self.assertFalse(self.browsers[-1].pages)
