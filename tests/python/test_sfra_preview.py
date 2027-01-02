"""Synthetic safeguards for the GLAEXTR diagnostic. No browser or sign-in."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from banner import trailhead
from banner.config import BANNER_ADMIN_TEST_URL
from mymines.credentials import MyMinesCredential, MyMinesCredentialStore
from shared.insights.config import load_department_profiles
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview


class BannerSearchTests(unittest.TestCase):
    def setUp(self):
        self.experience = load_department_profiles()["TEST"].experience_url
        self.page = MagicMock(url=self.experience + "/")
        self.page.is_closed.return_value = False
        self.home = self.page.get_by_role.return_value.filter.return_value
        self.home.count.return_value = 1
        self.home.get_attribute.return_value = "true"
        self.clock = self.enterContext(patch.object(trailhead, "monotonic", side_effect=[0, 1, 121]))
        self.frame, self.card, self.field = MagicMock(), MagicMock(), MagicMock()
        self.field.count.return_value = 1
        self.field.is_editable.return_value = True
        self.fields = self.enterContext(patch.object(trailhead, "_search_fields", return_value=self.field))

    def find(self):
        return trailhead._search_box(self.page, self.experience, code="GLAEXTR")

    def test_returns_from_reporting_once_and_waits_for_slow_card(self):
        self.clock.side_effect = [0, 1, 2, 3, 55, 70, 100]
        self.home.get_attribute.side_effect = ["false", "false", "true", "true", "true", "true"]
        self.field.is_editable.side_effect = [False, True]
        cards = {self.frame: self.card}
        with patch.object(trailhead, "_banner_cards", side_effect=[
            {}, PlaywrightError("detached frame"), cards, cards,
        ]):
            self.assertEqual(self.find(), (self.frame, self.field))
        self.page.get_by_role.assert_called_with("tab", name="Home", exact=True)
        self.home.click.assert_called_once()
        self.fields.assert_called_with(self.card)
        self.field.fill.assert_not_called()

    def test_parent_card_can_host_search_inside_a_separate_frame(self):
        self.page.main_frame = self.frame
        child = MagicMock()
        self.page.frames = [self.frame, child]
        self.frame.is_detached.return_value = False
        marker = self.frame.get_by_text.return_value.or_.return_value.filter.return_value
        marker.count.return_value = 1
        marker.locator.return_value.and_.return_value.filter.return_value.filter.return_value = self.card
        iframe = MagicMock()
        iframe.content_frame.return_value = child
        self.card.locator.return_value.element_handles.return_value = [iframe]
        empty = MagicMock()
        empty.count.return_value = 0
        self.fields.side_effect = lambda scope: self.field if scope is child else empty
        self.assertEqual(self.find(), (child, self.field))
        self.home.click.assert_not_called()

    def test_missing_card_unready_input_and_ambiguous_search_stop_before_typing(self):
        for cards, count, reason in (
            ({}, 0, "did not appear"),
            ({self.frame: self.card}, 0, "not ready"),
            ({self.frame: self.card}, 2, "Multiple"),
            ({self.frame: self.card, MagicMock(): MagicMock()}, 1, "Multiple"),
        ):
            with self.subTest(reason=reason, count=count), patch.object(trailhead, "_banner_cards", return_value=cards):
                self.clock.side_effect = [0, 1, 121]
                self.field.count.return_value = count
                with self.assertRaisesRegex(WorkflowUserError, f"GJRPSIM.*{reason}"):
                    trailhead.open_test_form(self.page, "GJAPCTL", job="GJRPSIM")
                self.field.fill.assert_not_called()

    def test_never_searches_a_production_tab_or_fills_after_a_redirect(self):
        prod = load_department_profiles()["PROD"].experience_url
        self.page.url = prod
        with self.assertRaisesRegex(WorkflowUserError, "Trailhead TEST"):
            self.find()
        self.page.get_by_role.assert_not_called()
        with patch.object(trailhead, "_search_box", return_value=(self.frame, self.field)):
            with self.assertRaisesRegex(WorkflowUserError, "outside Trailhead TEST"):
                trailhead.open_test_form(self.page, "SOAHOLD")
        self.field.fill.assert_not_called()


class TrailheadTests(unittest.TestCase):
    def setUp(self):
        self.saved_login = self.enterContext(patch.object(MyMinesCredentialStore, "load", return_value=None))

    def test_return_to_home_reuses_test_page_without_new_sign_in(self):
        profiles = load_department_profiles()
        page = MagicMock()
        page.url = profiles["TEST"].experience_url + "/banner"
        trailhead.return_to_test_home(page)
        page.goto.assert_called_once_with(profiles["TEST"].experience_url,
                                          wait_until="domcontentloaded", timeout=60_000)
        page.url = profiles["PROD"].experience_url
        with self.assertRaises(WorkflowUserError):
            trailhead.return_to_test_home(page)
        page.goto.assert_called_once()
        page.context.new_page.assert_not_called()

    def test_job_search_requires_submission_controls_and_valid_job_code(self):
        for form, job in (("GLAEXTR", "GJRPSIM"), ("GJAPCTL", "GJRPSIM.*")):
            with self.subTest(form=form), self.assertRaises(ValueError):
                trailhead.open_test_form(MagicMock(), form, job=job)

    def test_sign_in_opens_only_configured_test_experience(self):
        profile = load_department_profiles()["TEST"]
        page = MagicMock()
        page.goto.side_effect = lambda url, **kwargs: setattr(page, "url", url)
        page.get_by_role.return_value.is_visible.return_value = True
        trailhead.open_test_home(page)
        self.assertEqual([call.args[0] for call in page.goto.call_args_list],
                         [profile.settings.sso_start_url, profile.experience_url])
        self.assertEqual(page.url, profile.experience_url)
        self.saved_login.assert_not_called()

    def test_launch_uses_saved_login_once_and_waits_for_manual_mfa(self):
        profile = load_department_profiles()["TEST"]
        login = MyMinesCredential("synthetic.user", "synthetic-password")
        self.saved_login.return_value = login
        page = MagicMock()
        identifier, password, next_button, verify, prompt = (MagicMock() for _ in range(5))
        keep_signed_in = MagicMock()
        keep_signed_in.count.return_value = 1
        keep_signed_in.is_checked.side_effect = lambda **_: keep_signed_in.check.called
        checked_before_submit = []
        verify.click.side_effect = lambda **_: checked_before_submit.append(keep_signed_in.check.called)
        for field in (identifier, password, next_button, verify, prompt):
            field.count.return_value = 1
            field.is_visible.return_value = True
        page.locator.side_effect = {
            'input[name="identifier"]:visible, input[type="password"]:visible': identifier,
            'input[name="identifier"]': identifier, 'input[type="password"]': password,
            "label:visible": MagicMock(),
        }.__getitem__
        visible_link = MagicMock()
        visible_link.is_visible.return_value = True
        controls = {
            "Next": next_button, "Verify": verify, "Verify with your password": prompt,
            "My Apps": visible_link, "Trailhead Test home": visible_link,
        }
        page.get_by_role.side_effect = lambda role, *, name, **_: (
            keep_signed_in if role == "checkbox" else controls[name]
        )
        redirects = iter(["https://my.mines.edu/signin/mfa", profile.settings.sso_start_url])

        def navigate(url, **kwargs):
            page.url = "https://my.mines.edu/login" if url == profile.settings.sso_start_url else url

        page.goto.side_effect = navigate
        page.wait_for_timeout.side_effect = lambda _: setattr(page, "url", next(redirects))
        trailhead.open_test_home(page)
        self.saved_login.assert_called_once_with()
        identifier.fill.assert_called_once_with(login.username)
        next_button.click.assert_called_once()
        password.fill.assert_called_once_with(login.password)
        verify.click.assert_called_once()
        keep_signed_in.check.assert_called_once()
        self.assertEqual(checked_before_submit, [True])
        self.assertEqual(page.url, profile.experience_url)

    def test_startup_waits_through_mfa_and_transient_test_url_without_relaunch(self):
        profile = load_department_profiles()["TEST"]
        page = MagicMock()
        page.context.pages = [page]
        # A fresh profile can still be authenticating when the first document loads.
        dashboard = profile.settings.sso_start_url
        handoff = "https://my.mines.edu/signin/verify?private=example"
        home = profile.experience_url
        redirects = iter([dashboard, home, handoff, home + "/home"])

        def navigate(url, **kwargs):
            page.url = handoff if url == home else url

        def tick(_):
            page.url = next(redirects)

        checkbox = MagicMock()
        checkbox.count.return_value = 1
        checkbox.is_checked.side_effect = lambda **_: checkbox.check.called

        def link(role, *, name, **options):
            if role == "checkbox":
                checkbox.count.return_value = int(page.url == handoff)
                return checkbox
            exact = options["exact"]
            self.assertEqual((role, exact), ("link", True))
            result = MagicMock()
            result.is_visible.return_value = (
                (name == "My Apps" and page.url == dashboard)
                or (name == "Trailhead Test home" and page.url == home + "/home")
            )
            return result

        page.goto.side_effect = navigate
        page.wait_for_timeout.side_effect = tick
        page.get_by_role.side_effect = link
        self.assertIs(preview._test_home(page.context), page)
        self.assertEqual(page.url, home + "/home")
        self.assertEqual([call.args[0] for call in page.goto.call_args_list], [dashboard, home])
        checkbox.check.assert_called_once()
        self.saved_login.assert_not_called()
        page.context.new_page.assert_not_called()

    def test_stalled_handoff_times_out_without_exposing_the_redirect(self):
        profile = load_department_profiles()["TEST"]
        page = MagicMock()
        page.url = profile.settings.sso_start_url
        page.get_by_role.return_value.count.return_value = 0
        page.get_by_role.return_value.is_visible.return_value = True

        def navigate(url, **kwargs):
            if url == profile.experience_url:
                page.url = "https://my.mines.edu/signin/verify?private=example"

        page.goto.side_effect = navigate
        with patch.object(trailhead, "monotonic", side_effect=[0, 1, 2, 301]):
            with self.assertRaisesRegex(WorkflowUserError, "five minutes") as stopped:
                trailhead.open_test_home(page)
        self.assertNotIn("private", str(stopped.exception))
        self.assertEqual(page.goto.call_count, 2)

    def test_startup_rejects_a_production_redirect_before_reading_any_controls(self):
        page = MagicMock()
        page.url = load_department_profiles()["PROD"].experience_url
        with patch.object(trailhead, "monotonic", side_effect=[0, 1, 301]), self.assertRaisesRegex(
            WorkflowUserError, "PROD"
        ):
            trailhead.open_test_home(page)
        page.get_by_role.assert_not_called()
        page.wait_for_timeout.assert_not_called()

    def test_wrong_tenant_never_counts_as_test_home(self):
        page = MagicMock()
        page.url = load_department_profiles()["TEST"].experience_url + "-other"
        page.get_by_role.return_value.is_visible.return_value = True
        with patch.object(trailhead, "monotonic", side_effect=[0, 1, 301]), self.assertRaisesRegex(
            WorkflowUserError, "five minutes"
        ):
            trailhead.open_test_home(page)
        page.get_by_role.assert_not_called()

    def test_no_production_fallback(self):
        prod = load_department_profiles()["PROD"]
        for invalid in (None, prod):
            with self.subTest(invalid=invalid), patch.object(
                trailhead, "load_department_profiles", return_value={"TEST": invalid, "PROD": prod},
            ):
                page = MagicMock()
                with self.assertRaises(WorkflowUserError):
                    trailhead.open_test_home(page)
                page.goto.assert_not_called()
        frame = MagicMock()
        frame.page.url = prod.experience_url
        with self.assertRaises(WorkflowUserError):
            trailhead.verify_test_form(frame, "GLAEXTR")
        frame.page.get_by_role.assert_not_called()

    def test_rejects_other_frames_even_when_portal_is_test(self):
        frame = MagicMock()
        frame.page.url = load_department_profiles()["TEST"].experience_url
        for url in (
            BANNER_ADMIN_TEST_URL.replace("-test.", "-prod."),
            BANNER_ADMIN_TEST_URL.replace(".com/", ".com.example.org/"),
            BANNER_ADMIN_TEST_URL + "Other",
        ):
            with self.subTest(url=url), self.assertRaisesRegex(WorkflowUserError, "embedded"):
                frame.url = url
                trailhead.verify_test_form(frame, "GLAEXTR")

    def test_requires_a_unique_test_heading_on_the_parent_page(self):
        frame = MagicMock()
        frame.page.url = load_department_profiles()["TEST"].experience_url
        frame.url = BANNER_ADMIN_TEST_URL + "/"
        heading = frame.page.get_by_role.return_value.filter.return_value
        heading.filter.return_value = heading
        for counts in ([1], [0, 0], [0, 2]):
            with self.subTest(counts=counts), self.assertRaises(WorkflowUserError):
                heading.count.side_effect = counts
                trailhead.verify_test_form(frame, "GLAEXTR")
        heading.count.side_effect = [0, 1]
        trailhead.verify_test_form(frame, "GLAEXTR")

    def test_no_chrome_when_debug_logging_is_enabled(self):
        with patch.dict("os.environ", {"PWDEBUG": "1"}), patch("sys.argv", ["preview"]), \
                patch.object(preview, "sync_playwright") as start, redirect_stdout(StringIO()):
            self.assertEqual(preview.main(), 1)
            with self.assertRaisesRegex(WorkflowUserError, "PWDEBUG"), preview.test_session():
                self.fail("Debug logging must stop before launching Chrome.")
            start.assert_not_called()

    def test_browser_error_details_are_private_and_window_stays_open(self):
        with (
            patch.dict("os.environ", {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}),
            patch("sys.argv", ["preview"]),
            patch.object(preview, "sync_playwright"),
            patch.object(preview, "launch_banner_context") as launch,
            patch.object(preview, "open_test_home", side_effect=PlaywrightError("private-url")),
            redirect_stdout(StringIO()) as output,
        ):
            launch.return_value.pages = [MagicMock(context=launch.return_value)]
            self.assertEqual(preview.main(), 1)
            self.assertFalse(launch.call_args.kwargs["accept_downloads"])
            launch.return_value.wait_for_event.assert_called_once_with("close", timeout=0)
            self.assertNotIn("private-url", output.getvalue())


class TestSessionTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict("os.environ", {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}))
        driver = self.enterContext(patch.object(preview, "sync_playwright"))
        self.playwright = driver.return_value.__enter__.return_value
        self.launch = self.enterContext(patch.object(preview, "launch_banner_context"))
        self.home = self.enterContext(patch.object(preview, "open_test_home"))
        self.browser = self.launch.return_value
        self.page = MagicMock(context=self.browser, url=load_department_profiles()["TEST"].experience_url)
        self.browser.pages = [self.page]

    def test_worker_reuses_profile_and_closes_without_waiting_after_a_run(self):
        with preview.test_session() as page:
            self.assertIs(page, self.page)
            self.launch.assert_called_once_with(self.playwright, accept_downloads=False)
            self.browser.set_default_timeout.assert_called_once_with(10_000)
            self.browser.new_page.assert_not_called()
            page.bring_to_front.assert_called_once()
            self.home.assert_called_once_with(page)
            self.browser.close.assert_not_called()
        self.browser.wait_for_event.assert_not_called()
        self.browser.close.assert_called_once_with()

    def test_unverified_redirect_never_reaches_the_workflow(self):
        self.page.url = load_department_profiles()["PROD"].experience_url
        with self.assertRaisesRegex(WorkflowUserError, "outside Trailhead TEST"), preview.test_session():
            self.fail("Unexpected landing page reached the workflow.")
        self.browser.wait_for_event.assert_not_called()
        self.browser.close.assert_called_once_with()

    def test_explicit_review_waits_for_context_even_when_the_original_tab_is_gone(self):
        with preview.test_session() as page:
            self.browser.pages = [MagicMock(context=self.browser)]
            preview.wait_for_close(page)
            self.browser.pages = []
            preview.wait_for_close(page)
            self.browser.close.side_effect = PlaywrightError("already closed")
        self.browser.wait_for_event.assert_called_once_with("close", timeout=0)

    def test_close_error_does_not_hide_the_action_failure(self):
        self.browser.close.side_effect = PlaywrightError("private-url")
        with self.assertRaisesRegex(WorkflowUserError, "do not retry"), preview.test_session():
            raise WorkflowUserError("Unconfirmed, do not retry.")
        self.browser.close.assert_called_once_with()


class PopulationPreviewTests(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.frame = MagicMock()
        self.frame.get_by_text.return_value.or_.return_value.filter.return_value.count.return_value = 0
        self.frame.locator.return_value.count.return_value = 0
        self.frame.locator.return_value.filter.return_value.count.return_value = 0
        self.frame.locator.return_value.evaluate_all.return_value = True
        self.frame.locator.return_value.inner_text.side_effect = [
            "AR_STU", "JPHOU", "AR_SFRA_ELIG_REG_NEW", "TEST_USER",
        ]
        self.go = MagicMock()
        self.delete = MagicMock()
        self.frame.get_by_role.side_effect = self._role
        self.enterContext(patch.object(preview, "open_test_form", return_value=self.frame))
        self.verify = self.enterContext(patch.object(preview, "verify_test_form"))
        self.count = self.enterContext(patch.object(preview, "read_count", return_value=23))
        self.fields = {}
        for key, initial in (("Application", ""), ("Selection ID", ""), ("Creator ID", "TEST_USER"),
                             ("User ID", "TEST_USER")):
            field = self.fields[key] = MagicMock()
            field.input_value.return_value = initial
            field.evaluate.side_effect = [False, True, False] * 6
            field.fill.side_effect = lambda value, f=field: setattr(f.input_value, "return_value", value)
        self.delete.count.return_value = 1
        self.delete.get_attribute.return_value = "false"
        self.enterContext(patch.object(preview, "_field", side_effect=lambda frame, label: self.fields[label]))

    def _role(self, role, **kwargs):
        return {"button": self.go, "checkbox": self.delete}[role]

    def test_read_only_lookup_corrects_creator_and_preserves_operator(self):
        self.assertEqual(preview.inspect_population(MagicMock()), 23)
        self.fields["Application"].fill.assert_called_once_with("AR_STU")
        self.fields["Selection ID"].fill.assert_called_once_with("AR_SFRA_ELIG_REG_NEW")
        self.fields["Creator ID"].fill.assert_called_once_with("JPHOU")
        self.fields["Creator ID"].press.assert_called_once_with("Shift+Tab")
        self.fields["User ID"].fill.assert_not_called()
        self.delete.click.assert_not_called()
        self.frame.get_by_role.assert_any_call("button", name="Go", exact=True)
        self.go.focus.assert_called_once_with()
        self.go.click.assert_called_once_with()
        self.assertNotIn("TEST_USER", self.output.getvalue())

    def test_go_focus_rechecks_keys_before_query(self):
        def change_creator():
            self.fields["Creator ID"].input_value.return_value = "OTHER"

        self.go.focus.side_effect = change_creator
        with self.assertRaisesRegex(WorkflowUserError, "Creator ID"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_not_called()

    def test_go_focus_rechecks_delete_all_before_query(self):
        def change_delete():
            self.delete.get_attribute.return_value = "true"

        self.go.focus.side_effect = change_delete
        with self.assertRaisesRegex(WorkflowUserError, "Delete All"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_not_called()

    def test_go_focus_rechecks_notifications_before_query(self):
        def show_warning():
            self.frame.locator.return_value.evaluate_all.return_value = False

        self.go.focus.side_effect = show_warning
        with self.assertRaisesRegex(WorkflowUserError, "validation message"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_not_called()

    def test_existing_creator_and_empty_population(self):
        self.fields["Creator ID"].input_value.return_value = "JPHOU"
        self.count.return_value = 0
        self.assertEqual(preview.inspect_population(MagicMock()), 0)
        self.fields["Creator ID"].fill.assert_not_called()

    def test_never_attempts_go_on_unsafe_or_changed_state(self):
        def change_operator(_):
            self.fields["User ID"].input_value.return_value = "DIFFERENT"

        self.fields["Selection ID"].press.side_effect = change_operator
        with self.assertRaisesRegex(WorkflowUserError, "User ID"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_not_called()

    def test_checked_missing_or_rechecked_delete_all_stops_lookup(self):
        for present, values in ((0, []), (1, ["true"]), (1, [None]), (1, ["mixed"]), (1, ["false"] * 3 + ["true"])):
            with self.subTest(present=present, values=values):
                self.delete.count.return_value = present
                self.delete.get_attribute.side_effect = values
                with self.assertRaisesRegex(WorkflowUserError, "Delete All"):
                    preview.inspect_population(MagicMock())
                self.go.click.assert_not_called()

    def test_missing_selection_is_not_an_empty_list(self):
        self.frame.locator.return_value.filter.return_value.count.return_value = 1
        with self.assertRaisesRegex(WorkflowUserError, "does not exist"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_not_called()

    def test_unexpected_message_in_validation_snapshot_blocks_go(self):
        self.frame.locator.return_value.evaluate_all.return_value = False
        with self.assertRaisesRegex(WorkflowUserError, "validation message"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_not_called()

    def test_mismatched_user_after_go_rejects_result(self):
        self.frame.locator.return_value.inner_text.side_effect = [
            "AR_STU", "JPHOU", "AR_SFRA_ELIG_REG_NEW", "DIFFERENT",
        ]
        with self.assertRaisesRegex(WorkflowUserError, "displayed User ID"):
            preview.inspect_population(MagicMock())
        self.go.click.assert_called_once_with()
        self.assertNotIn("DIFFERENT", self.output.getvalue())


class PopulationCountTests(unittest.TestCase):
    def test_empty_notice_waits_for_a_rendered_blank_id_cell(self):
        frame = MagicMock()
        grid, counters, ids, errors = (MagicMock() for _ in range(4))
        frame.locator.side_effect = [grid, counters, ids, errors, errors]
        errors.count.return_value = 0
        ids.evaluate_all.side_effect = [None, False]
        counters.all_inner_texts.return_value = ["Record 1 of 1"]
        frame.get_by_text.return_value.filter.return_value.count.return_value = 1
        self.assertEqual(preview.read_count(frame), 0)
        grid.wait_for.assert_called_once()
        self.assertEqual(ids.evaluate_all.call_count, 2)

    def test_matching_grid_pagers_report_the_total_once(self):
        counters = ["Record 2 of 1,238"] * 2
        self.assertEqual(preview._record_total(counters, populated=True, empty=False), 1238)
        self.assertEqual(preview._record_total(["Record 1 of 1"], populated=True, empty=False), 1)

    def test_blank_row_requires_a_no_records_message(self):
        counters = ["Record 1 of 1"] * 2
        self.assertEqual(preview._record_total(counters, populated=False, empty=True), 0)
        self.assertIsNone(preview._record_total(counters, populated=False, empty=False))
        self.assertIsNone(preview._record_total(counters, populated=True, empty=True))
        self.assertIsNone(preview._record_total(["Record 1 of 5"], populated=False, empty=True))

    def test_rejects_ambiguous_results_and_key_block_footer(self):
        for counters in ([], ["Record: 1/1"], ["1 of 2"], ["Record 3 of 2"], ["Record 1 of 2", "Record 1 of 3"]):
            with self.subTest(counters=counters):
                self.assertIsNone(preview._record_total(counters, populated=True, empty=False))
