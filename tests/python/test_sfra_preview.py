"""Synthetic safeguards for the GLAEXTR diagnostic. No browser or sign-in."""

from contextlib import redirect_stdout
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import Error as PlaywrightError

from banner import trailhead
from banner.config import BANNER_ADMIN_TEST_URL
from shared.insights.config import load_department_profiles
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview


class TrailheadTests(unittest.TestCase):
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
        page.url = profile.settings.sso_start_url
        page.get_by_role.return_value.is_visible.return_value = True
        trailhead.open_test_home(page)
        self.assertEqual([call.args[0] for call in page.goto.call_args_list],
                         [profile.settings.sso_start_url, profile.experience_url])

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
