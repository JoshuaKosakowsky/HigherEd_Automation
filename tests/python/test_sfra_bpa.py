"""Simulate the TEST Designer. No browser, SSO, student data or real workflow."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timezone
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from playwright.sync_api import TimeoutError as PlaywrightTimeout

from shared.insights.config import load_department_profiles
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import bpa_test as bpa
from workflows.sfra import preview, schedule_test


class DesignerFixture(unittest.TestCase):
    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.page = MagicMock()
        self.page.url = load_department_profiles()["TEST"].experience_url + "/app/designer"
        self.page.get_by_role.side_effect = self.role
        self.heading = {name: MagicMock() for name in (
            "Business Process Automation / Designer", "Business Process Automation", "Bursar - SFRA",
            "Start", "Financial Responsibility Agreement", "Start Properties", "Approval Task Properties",
            "Add SFRA Hold", "Add Person Hold Properties", "Remove Person Hold", "Remove Person Hold Properties",
        )}
        self.third = MagicMock()
        self.third.count.return_value = 0
        self.dialog = MagicMock()
        self.dialog.count.return_value = 0
        self.home, self.menu, self.app, self.link = (MagicMock() for _ in range(4))
        self.page.locator.side_effect = self.locator
        self.panels, self.blocks, self.fields = {}, {}, {}
        self.hold = self.panels["Add SFRA Hold"] = MagicMock()
        self.hold_block, self.cancellation, self.assignee = (MagicMock() for _ in range(3))
        self.hold_block.input_value.return_value = "Add SFRA Hold"
        self.hold_controls = {
            ("textbox", "Block"): self.hold_block,
            ("combobox", "Hold Expiration Expire Hold"): self.cancellation,
            ("combobox", "Assignee(s) Started For"): self.assignee,
        }
        self.hold.get_by_role.side_effect = lambda role, *, name, exact: self.hold_controls[role, name]
        self.date, self.term, self.errors, self.results = (MagicMock() for _ in range(4))
        self.date.is_checked.return_value = self.term.is_checked.return_value = False
        self.date.check.side_effect = lambda: setattr(self.date.is_checked, "return_value", True)
        self.hold_controls["radio", "When the workflow reaches this step (date based)"] = self.date
        self.hold_controls["radio", "For a specific academic term (term based)"] = self.term
        self.expiration = MagicMock()
        self.expiration.is_checked.return_value = False
        self.expiration.check.side_effect = lambda: setattr(self.expiration.is_checked, "return_value", True)
        self.hold_controls["checkbox", "Remove hold on Workflow Expiration"] = self.expiration
        self.search = self.hold.get_by_label.return_value
        self.search.input_value.return_value = ""
        self.search.fill.side_effect = lambda text: setattr(self.search.input_value, "return_value", text)
        self.result = self.results.get_by_text.return_value
        self.results.count.return_value = self.result.count.return_value = 1
        self.result.click.side_effect = lambda: setattr(self.search.input_value, "return_value", bpa.HOLD_TYPE)
        self.remove = self.panels["Remove Person Hold"] = MagicMock()
        self.paired, self.detail, self.recipient = (MagicMock() for _ in range(3))
        remove_block = MagicMock()
        remove_block.input_value.return_value = "Remove Person Hold"
        paired_controls = {
            ("textbox", "Block"): remove_block,
            ("combobox", "Select Hold Block Add SFRA Hold"): self.paired,
            ("textbox", "Must Sign SFRA, Bursar x3158 (AB)"): self.detail,
            ("combobox", "Assignee(s) Started For"): self.recipient,
        }
        self.remove.get_by_role.side_effect = lambda role, *, name, exact: paired_controls[role, name]
        self.unit = MagicMock()
        for block, spin_name in (("Start", "Expiration Date"), ("Financial Responsibility Agreement", "Value")):
            panel, name, field = MagicMock(), MagicMock(), MagicMock()
            self.panels[block], self.blocks[block], self.fields[block] = panel, name, field
            name.input_value.return_value = block
            field.input_value.return_value = "120"
            field.fill.side_effect = lambda text, field=field: setattr(field.input_value, "return_value", text)
            controls = {("spinbutton", spin_name): field, ("textbox", "Block"): name}
            if block != "Start":
                controls["combobox", "Unit Days"] = self.unit
            panel.get_by_role.side_effect = lambda role, *, name, exact, lookup=controls: lookup[role, name]

    def locator(self, selector, *, has_text=None):
        if selector == "a:visible":
            self.assertRegex("Bursar - SFRA", has_text)
            self.assertNotRegex("Bursar - SFRA Copy", has_text)
            self.assertNotRegex("Old Bursar - SFRA", has_text)
            return self.link
        self.assertIn('[role="dialog"]', selector)
        return self.modal

    def role(self, role, *, name=None, exact=False):
        # Only these controls are permitted. Even locating a Save/Publish/Run
        # button fails the test, as would interacting with another block.
        if role in {"dialog", "alertdialog"}:
            return self.dialog
        if role == "listbox":
            return self.results
        if role == "heading" and not isinstance(name, str):
            self.assertTrue(name.match("Financial Responsibility Agreement (2)"))
            return self.third
        self.assertTrue(exact)
        if role == "heading":
            return self.heading[name]
        if role == "group":
            return self.panels[name]
        return {
            ("button", "Capabilities"): self.menu,
            ("button", "Modeler Error Panel and Upgrade"): self.errors,
            ("link", "Trailhead Test home"): self.home,
            ("link", "Business Process Automation"): self.app,
        }[role, name]

    def assert_untouched(self):
        for field in self.fields.values():
            field.fill.assert_not_called()


class DesignerTests(DesignerFixture):
    def test_uses_existing_page_and_one_calculation_then_reopens_both_panels(self):
        self.heading["Business Process Automation / Designer"].is_visible.side_effect = [False] + [True] * 20
        self.heading["Business Process Automation"].is_visible.return_value = False
        with patch.object(bpa, "date") as calendar, patch.object(
            bpa, "sfra_expiration_days", wraps=bpa.sfra_expiration_days
        ) as calculate:
            calendar.today.return_value = date(2099, 1, 1)
            bpa.run(self.page, last_add_date=date(2099, 3, 16))
            calculate.assert_called_once_with(date(2099, 1, 1), date(2099, 3, 16))
        for control in (self.menu, self.app, self.link):
            control.click.assert_called_once()
        self.page.context.new_page.assert_not_called()
        self.page.goto.assert_not_called()
        for block, field in self.fields.items():
            field.fill.assert_called_once_with("75")
            field.blur.assert_called_once()
            self.assertEqual(self.heading[block].click.call_count, 3)
        self.assertIn("TEST draft ready", self.output.getvalue())
        self.heading["Add SFRA Hold"].click.assert_not_called()

    def test_hold_panel_stops_on_wrong_block_or_changed_assignment_or_cancellation(self):
        for check, invalid in (
            (self.hold_block.input_value, "Remove Person Hold"),
            (self.cancellation.is_visible, False),
            (self.assignee.is_visible, False),
        ):
            with patch.object(check, "return_value", invalid), self.assertRaises(WorkflowUserError):
                bpa._hold_panel(self.page)
        self.cancellation.click.assert_not_called()
        self.assignee.click.assert_not_called()

    def test_date_based_hold_searches_for_sfra_and_reopens_both_duration_panels(self):
        with patch.object(bpa, "date") as calendar:
            calendar.today.return_value = date(2099, 1, 1)
            bpa.run(self.page, last_add_date=date(2099, 3, 16), add_sfra_hold=True)
        self.date.check.assert_called_once()
        self.term.check.assert_not_called()
        self.search.fill.assert_called_once_with("SFRA")
        self.results.get_by_text.assert_called_once_with("Must Sign SFRA, Bursar x3158 (AB)", exact=True)
        self.result.click.assert_called_once()
        self.expiration.check.assert_called_once()
        self.cancellation.click.assert_not_called()
        self.heading["Remove Person Hold"].click.assert_called_once()
        self.paired.click.assert_not_called()
        self.detail.fill.assert_not_called()
        self.recipient.click.assert_not_called()
        self.assertEqual(self.heading["Add SFRA Hold"].click.call_count, 2)
        self.errors.wait_for.assert_called_once_with(state="hidden", timeout=8_000)
        for block, value in self.fields.items():
            self.assertEqual(self.heading[block].click.call_count, 4)
            value.fill.assert_called_once_with("75")

    def test_already_configured_rechecks_without_replacing_the_hold(self):
        self.date.is_checked.return_value = True
        self.expiration.is_checked.return_value = True
        self.search.input_value.return_value = bpa.HOLD_TYPE
        bpa.configure_hold(self.page, 120)
        self.date.check.assert_not_called()
        self.expiration.check.assert_not_called()
        self.search.fill.assert_not_called()
        self.result.click.assert_not_called()
        self.assert_untouched()

    def test_removal_on_expiration_must_survive_reopening_the_panel(self):
        self.expiration.check.side_effect = None
        with self.assertRaisesRegex(WorkflowUserError, "removal on expiration"):
            bpa.configure_hold(self.page, 120)
        self.assertNotIn("Verified date-based", self.output.getvalue())

    def test_wrong_environment_term_based_or_another_hold_is_never_replaced(self):
        self.term.is_checked.return_value = True
        with self.assertRaises(WorkflowUserError):
            bpa.configure_hold(self.page, 120)
        self.date.check.assert_not_called()
        self.term.is_checked.return_value = False
        self.date.is_checked.return_value = True
        for invalid in ("Different hold (XX)", "Must Sign SFRA, Bursar x3158 (XY)"):
            self.search.input_value.return_value = invalid
            with self.assertRaisesRegex(WorkflowUserError, "different hold"):
                bpa.configure_hold(self.page, 120)
        self.page.url = load_department_profiles()["PROD"].experience_url
        with self.assertRaisesRegex(WorkflowUserError, "outside Trailhead TEST"):
            bpa.configure_hold(self.page, 120)
        self.search.fill.assert_not_called()
        self.result.click.assert_not_called()
        self.expiration.check.assert_not_called()

    def test_ambiguous_lookup_cannot_select_a_hold(self):
        self.result.count.return_value = 2
        with self.assertRaisesRegex(WorkflowUserError, "unique AB"):
            bpa.configure_hold(self.page, 120)
        self.result.click.assert_not_called()

    def test_lost_selection_incorrect_link_or_remaining_error_cannot_pass(self):
        self.date.is_checked.return_value = True
        self.search.input_value.return_value = bpa.HOLD_TYPE
        for check in (self.paired.is_disabled, self.detail.is_disabled, self.recipient.is_visible):
            check.return_value = False
            with self.assertRaisesRegex(WorkflowUserError, "Remove"):
                bpa.configure_hold(self.page, 120)
            check.return_value = True
        self.search.input_value.side_effect = [bpa.HOLD_TYPE, bpa.HOLD_TYPE, ""]
        with self.assertRaisesRegex(WorkflowUserError, "retain"):
            bpa.configure_hold(self.page, 120)
        self.search.input_value.side_effect = None
        self.errors.wait_for.side_effect = PlaywrightTimeout("private")
        with self.assertRaisesRegex(WorkflowUserError, "validation indicator") as error:
            bpa.configure_hold(self.page, 120)
        self.assertNotIn("private", str(error.exception))
        self.assertNotIn("Verified date-based", self.output.getvalue())

    def test_already_open_designer_and_matching_values_only_need_readback(self):
        bpa.open_designer(self.page)
        bpa.populate_fields(self.page, 120)
        self.menu.click.assert_not_called()
        self.link.click.assert_not_called()
        self.assert_untouched()

    def test_wrong_tenant_or_production_stops_before_navigation_or_typing(self):
        for url in (load_department_profiles()["PROD"].experience_url,
                    "https://experience-test.elluciancloud.com/comtemp-other"):
            self.page.url = url
            with self.subTest(url=url), self.assertRaises(WorkflowUserError):
                bpa.populate_fields(self.page, 75)
        self.page.get_by_role.assert_not_called()
        self.assert_untouched()

    def test_wrong_designer_extra_agreement_or_dialog_stops_before_typing(self):
        for check, invalid in (
            (self.home.is_visible, False), (self.heading["Bursar - SFRA"].is_visible, False),
            (self.heading[bpa.AGREEMENT].is_visible, False), (self.third.count, 1), (self.dialog.count, 1),
        ):
            with patch.object(check, "return_value", invalid), self.assertRaises(WorkflowUserError):
                bpa.populate_fields(self.page, 75)
        self.assert_untouched()

    def test_second_field_wrong_block_unit_or_locked_prevents_both_edits(self):
        for check, invalid in (
            (self.blocks[bpa.AGREEMENT].input_value, "Different task"),
            (self.unit.is_visible, False),
            (self.fields[bpa.AGREEMENT].is_editable, False),
            (self.panels["Start"].get_by_text.return_value.is_visible, False),
        ):
            with patch.object(check, "return_value", invalid), self.assertRaises(WorkflowUserError):
                bpa.populate_fields(self.page, 75)
        self.assert_untouched()

    def test_invalid_duration_stops_before_interacting(self):
        for days in (0, -1, 366, 1.5, True):
            with self.subTest(days=days), self.assertRaises(WorkflowUserError):
                bpa.populate_fields(self.page, days)
        self.page.get_by_role.assert_not_called()

    def test_lost_edit_after_switching_panels_is_not_reported_as_success(self):
        self.fields["Start"].input_value.side_effect = ["120", "75", "120"]
        with self.assertRaisesRegex(WorkflowUserError, "did not retain"):
            bpa.populate_fields(self.page, 75)
        self.assertNotIn("draft ready", self.output.getvalue())

    def test_editor_rejecting_first_value_stops_before_editing_second(self):
        self.fields["Start"].fill.side_effect = None
        with self.assertRaisesRegex(WorkflowUserError, "rejected"):
            bpa.populate_fields(self.page, 75)
        self.fields[bpa.AGREEMENT].fill.assert_not_called()

    def test_test_session_does_not_report_a_population_count_for_a_draft(self):
        with (
            patch.dict("os.environ", {"DEBUG": "", "PWDEBUG": "", "SSLKEYLOGFILE": ""}),
            patch.object(preview, "sync_playwright"),
            patch.object(preview, "launch_banner_context") as launch,
            patch.object(preview, "open_test_home"),
        ):
            launch.return_value.pages = [self.page]
            self.page.context = launch.return_value
            self.assertEqual(preview.run_test_session(lambda page: None, "TEST draft"), 0)
        self.assertNotIn("GLAEXTR", self.output.getvalue())
        launch.return_value.wait_for_event.assert_called_once_with("close", timeout=0)


class PublicationTests(DesignerFixture):
    """Simulate the state transitions of one existing draft in the TEST Designer."""

    def setUp(self):
        super().setUp()
        self.date.is_checked.return_value = True
        self.expiration.is_checked.return_value = True
        self.search.input_value.return_value = bpa.HOLD_TYPE
        self.errors.count.return_value = 0
        self.save, self.publish, self.confirm, self.cancel = (MagicMock() for _ in range(4))
        self.action, self.close, self.panel_heading = (MagicMock() for _ in range(3))
        self.action.count.return_value = 0
        self.panel_heading.is_visible.return_value = False
        self.workflow_rows = MagicMock()
        self.ready, self.success, self.modal = (MagicMock() for _ in range(3))
        self.ready.count.return_value = self.success.count.return_value = 0
        self.page.get_by_text.side_effect = self.receipt
        self.modal.count.return_value = 1
        self.modal.inner_text.return_value = "Ready to Publish\nName: Bursar - SFRA\nDescription: Agreement"
        self.modal.get_by_role.side_effect = self.confirmation_button
        self.title, self.workflow, self.execution = (MagicMock() for _ in range(3))
        self.modal.get_by_text.side_effect = self.confirmation_text
        self.execution.count.return_value = self.modal.locator.return_value.count.return_value = 0
        self.events = []
        self.set_saved(False)
        self.save.click.side_effect = self.save_once
        self.ready.wait_for.side_effect = lambda **kw: self.events.append("ready")
        self.publish.click.side_effect = lambda **kw: self.events.append("publish")
        self.confirm.click.side_effect = lambda **kw: self.events.append("confirm")
        self.success.wait_for.side_effect = lambda **kw: self.events.append("receipt")

    def set_saved(self, saved):
        self.save.is_enabled.return_value = self.publish.is_disabled.return_value = not saved
        self.save.is_disabled.return_value = self.publish.is_enabled.return_value = saved

    def save_once(self, **kwargs):
        self.events.append("save")
        self.set_saved(True)

    def role(self, role, *, name=None, exact=False):
        if role == "row":
            return self.workflow_rows
        if role == "button" and hasattr(name, "fullmatch"):
            for label, button in (("SAVE", self.save), ("PUBLISH", self.publish),
                                  ("OK TO PUBLISH", self.action),
                                  ("Modeler Error Panel and Upgrade", self.errors)):
                if name.fullmatch(label):
                    return button
            self.fail("Unexpected Designer action")
        return super().role(role, name=name, exact=exact)

    def receipt(self, text, *, exact):
        self.assertTrue(exact)
        notice = {"Ready to publish.": self.ready, "Process published successfully.": self.success}[text]
        notice.filter.return_value = notice
        return notice

    def confirmation_button(self, role, *, name, level=None):
        if role == "heading":
            self.assertEqual(level, 2)
            self.assertTrue(name.fullmatch("Ready to Publish Close"))
            return self.panel_heading
        self.assertEqual(role, "button")
        if name.fullmatch("OK TO PUBLISH"):
            return self.confirm
        if name.fullmatch("Close"):
            return self.close
        self.assertIsNotNone(name.fullmatch("CANCEL"))
        return self.cancel

    def confirmation_text(self, name, *, exact=False):
        if not isinstance(name, str):
            self.assertIsNotNone(name.search("Schedule now"))
            self.assertIsNotNone(name.search("Run now"))
            return self.execution
        self.assertTrue(exact)
        return {"Ready to Publish": self.title, "Bursar - SFRA": self.workflow}[name]

    def test_existing_draft_is_checked_then_published_once_without_editing_or_navigating(self):
        bpa.save_and_publish(self.page, 120)
        self.assertEqual(self.events, ["save", "ready", "publish", "confirm", "receipt"])
        self.assertIn("published successfully in TEST", self.output.getvalue())
        self.assert_untouched()
        self.search.fill.assert_not_called()
        self.expiration.check.assert_not_called()
        self.page.goto.assert_not_called()
        self.page.context.new_page.assert_not_called()
        with self.assertRaises(WorkflowUserError):
            bpa.save_and_publish(self.page, 120)
        self.save.click.assert_called_once()
        self.confirm.click.assert_called_once()

    def start_from_published_workflow(self):
        self.set_saved(True)
        self.heading[bpa.APPLICATION].is_visible.return_value = False
        designer = self.heading[bpa.APPLICATION + " / Designer"]
        designer.is_visible.return_value = False
        self.link.click.side_effect = lambda: setattr(designer.is_visible, "return_value", True)
        row = self.workflow_rows.filter.return_value
        row.count.return_value = 1
        row.get_by_text.return_value.is_visible.return_value = True
        return row

    def test_same_published_settings_are_read_back_without_a_second_publication(self):
        row = self.start_from_published_workflow()
        bpa.prepare_for_review(self.page, days=120)
        self.workflow_rows.filter.assert_called_once_with(has=self.link)
        row.get_by_text.assert_called_once_with("PUBLISHED", exact=True)
        self.heading[bpa.REMOVE_HOLD].click.assert_called_once()
        self.assert_untouched()
        self.expiration.check.assert_not_called()
        self.page.reload.assert_not_called()
        self.assertEqual(self.events, [])

    def test_prepared_submission_stops_on_changed_settings_without_editing(self):
        self.start_from_published_workflow()
        with self.assertRaisesRegex(WorkflowUserError, "Expiration Date"):
            bpa.prepare_for_review(self.page, days=75, verify_only=True)
        self.assert_untouched()
        self.expiration.check.assert_not_called()
        self.assertEqual(self.events, [])

    def test_inspecting_a_clean_workflow_can_enable_save_without_a_setting_change(self):
        self.start_from_published_workflow()
        self.heading[bpa.REMOVE_HOLD].click.side_effect = lambda: self.set_saved(False)
        self.page.reload.side_effect = lambda **kw: self.set_saved(True)
        bpa.prepare_for_review(self.page, days=120)
        self.page.reload.assert_called_once()
        self.assert_untouched()
        self.assertEqual(self.events, [])

    def test_old_unsaved_edits_and_unpublished_workflows_are_preserved(self):
        with self.assertRaisesRegex(WorkflowUserError, "unsaved"):
            bpa.prepare_for_review(self.page, days=120)
        self.page.goto.assert_not_called()
        self.page.reload.assert_not_called()
        row = self.start_from_published_workflow()
        row.get_by_text.return_value.is_visible.return_value = False
        with self.assertRaisesRegex(WorkflowUserError, "published"):
            bpa.prepare_for_review(self.page, days=120)
        self.link.click.assert_not_called()
        row.get_by_text.return_value.is_visible.return_value = True
        self.set_saved(False)
        with self.assertRaisesRegex(WorkflowUserError, "unsaved"):
            bpa.prepare_for_review(self.page, days=75)
        self.assert_untouched()
        self.assertEqual(self.events, [])

    def test_changed_duration_updates_only_that_field_and_publishes_once(self):
        self.start_from_published_workflow()
        self.fields[bpa.AGREEMENT].input_value.return_value = "75"
        self.fields["Start"].blur.side_effect = lambda: self.set_saved(False)
        bpa.prepare_for_review(self.page, days=75)
        self.fields["Start"].fill.assert_called_once_with("75")
        self.fields[bpa.AGREEMENT].fill.assert_not_called()
        self.page.reload.assert_not_called()
        self.assertEqual(self.events, ["save", "ready", "publish", "confirm", "receipt"])

    def test_expiration_change_alone_still_requires_save_and_publish(self):
        self.start_from_published_workflow()
        self.expiration.is_checked.return_value = False

        def enable_expiration():
            self.expiration.is_checked.return_value = True
            self.set_saved(False)

        self.expiration.check.side_effect = enable_expiration
        bpa.prepare_for_review(self.page, days=120)
        self.assert_untouched()
        self.assertEqual(self.events, ["save", "ready", "publish", "confirm", "receipt"])

    def test_explicit_combined_mode_and_no_abbreviations(self):
        argv = ["bpa_test", "--last-add-date", "2099-03-16"]
        with patch.object(preview, "run_test_session") as session:
            for options in (["--publish"], ["--add-sfra-hold", "--pub"]):
                with patch("sys.argv", argv + options), redirect_stderr(StringIO()), self.assertRaises(SystemExit):
                    bpa.main()
            session.assert_not_called()
            with patch("sys.argv", argv + ["--add-sfra-hold", "--publish"]), patch.object(bpa, "date") as calendar:
                calendar.fromisoformat.side_effect = date.fromisoformat
                calendar.today.return_value = date(2099, 1, 1)
                bpa.main()
                session.call_args.args[0](self.page)
        self.assertEqual(self.events, ["save", "ready", "publish", "confirm", "receipt"])
        self.assertNotIn("Nothing saved", self.output.getvalue())

    def test_wrong_durations_hold_or_environment_block_save(self):
        with self.assertRaises(WorkflowUserError):
            bpa.save_and_publish(self.page, 75)
        self.expiration.is_checked.return_value = False
        with self.assertRaises(WorkflowUserError):
            bpa.save_and_publish(self.page, 120)
        self.page.url = load_department_profiles()["PROD"].experience_url
        with self.assertRaises(WorkflowUserError):
            bpa.save_and_publish(self.page, 120)
        self.save.click.assert_not_called()
        self.assert_untouched()

    def test_stale_receipt_or_changed_state_prevents_save(self):
        for notice in (self.ready, self.success):
            notice.count.return_value = 1
            with self.assertRaises(WorkflowUserError):
                bpa.save_and_publish(self.page, 120)
            notice.count.return_value = 0
        self.save.is_enabled.side_effect = [True, False]
        with self.assertRaises(WorkflowUserError):
            bpa.save_and_publish(self.page, 120)
        self.save.click.assert_not_called()

    def test_uncertain_save_never_reaches_publish_or_retries(self):
        self.ready.wait_for.side_effect = PlaywrightTimeout("private")
        with self.assertRaisesRegex(WorkflowUserError, "Save outcome uncertain") as result:
            bpa.save_and_publish(self.page, 120)
        self.assertNotIn("private", str(result.exception))
        self.assertEqual(self.events, ["save"])

    def test_save_receipt_without_clean_toolbar_is_not_enough(self):
        self.errors.count.return_value = 1
        with self.assertRaisesRegex(WorkflowUserError, "not ready"):
            bpa.save_and_publish(self.page, 120)
        self.assertEqual(self.events, ["save", "ready"])

    def test_wrong_name_duplicate_dialog_or_execution_options_stop_confirmation(self):
        for check, invalid, normal in (
            (self.workflow.is_visible, False, True), (self.title.is_visible, False, True),
            (self.modal.count, 2, 1), (self.execution.count, 1, 0),
            (self.modal.locator.return_value.count, 1, 0),
        ):
            self.set_saved(False)
            check.return_value = invalid
            with self.subTest(check=check), self.assertRaisesRegex(WorkflowUserError, "dialog"):
                bpa.save_and_publish(self.page, 120)
            check.return_value = normal
        self.confirm.click.assert_not_called()

    def test_switch_to_another_test_workflow_during_confirmation_stops(self):
        self.publish.click.side_effect = lambda **kw: setattr(self.page, "url", self.page.url + "/other")
        with self.assertRaisesRegex(WorkflowUserError, "address changed"):
            bpa.save_and_publish(self.page, 120)
        self.confirm.click.assert_not_called()

    def test_name_in_description_is_not_workflow_identity(self):
        self.modal.inner_text.return_value = "Ready to Publish\nName: Different\nDescription: Bursar - SFRA"
        with self.assertRaisesRegex(WorkflowUserError, "dialog"):
            bpa.save_and_publish(self.page, 120)
        self.confirm.click.assert_not_called()

    def test_missing_confirmation_dialog_is_not_retried(self):
        self.action.wait_for.side_effect = PlaywrightTimeout("private")
        with self.assertRaisesRegex(WorkflowUserError, "OK TO PUBLISH.*No confirmation attempted"):
            bpa.save_and_publish(self.page, 120)
        self.assertEqual(self.events, ["save", "ready", "publish"])
        self.confirm.click.assert_not_called()

    def test_publish_click_timeout_is_distinct_from_missing_dialog_and_never_retried(self):
        self.publish.click.side_effect = PlaywrightTimeout("private")
        with self.assertRaisesRegex(WorkflowUserError, "Publish button.*No confirmation attempted") as caught:
            bpa.save_and_publish(self.page, 120)
        self.assertNotIn("private", str(caught.exception))
        self.publish.click.assert_called_once()
        self.action.wait_for.assert_not_called()
        self.confirm.click.assert_not_called()

    def test_container_with_heading_and_close_uses_only_verified_confirmation(self):
        panel = self.modal
        self.modal = MagicMock()
        self.modal.count.return_value = 0
        self.action.locator.return_value = panel
        self.title.is_visible.return_value = False
        self.panel_heading.is_visible.return_value = True
        bpa.save_and_publish(self.page, 120)
        self.assertEqual(self.events, ["save", "ready", "publish", "confirm", "receipt"])
        self.action.wait_for.assert_called_once_with(state="visible", timeout=30_000)
        self.action.click.assert_not_called()

    def test_unverified_container_or_preexisting_publish_action_never_confirms(self):
        self.action.count.return_value = 1
        with self.assertRaisesRegex(WorkflowUserError, "Nothing saved"):
            bpa.save_and_publish(self.page, 120)
        self.save.click.assert_not_called()
        self.publish.click.assert_not_called()
        self.action.count.return_value = 0
        panel = self.modal
        self.modal = MagicMock()
        self.modal.count.return_value = 0
        self.action.locator.return_value = panel
        for check, invalid, normal in (
            (self.close.is_visible, False, True), (self.workflow.is_visible, False, True),
            (self.execution.count, 1, 0), (panel.count, 0, 1),
        ):
            self.set_saved(False)
            check.return_value = invalid
            with self.assertRaisesRegex(WorkflowUserError, "dialog"):
                bpa.save_and_publish(self.page, 120)
            check.return_value = normal
        self.action.click.assert_not_called()
        self.confirm.click.assert_not_called()

    def test_missing_final_receipt_does_not_republish(self):
        self.success.wait_for.side_effect = PlaywrightTimeout("private")
        with self.assertRaisesRegex(WorkflowUserError, "Do not republish") as result:
            bpa.save_and_publish(self.page, 120)
        self.assertNotIn("private", str(result.exception))
        self.assertEqual(self.events, ["save", "ready", "publish", "confirm"])
        self.assertNotIn("published successfully", self.output.getvalue())


class ScheduleReviewTests(DesignerFixture):
    operator = "TEST_OPERATOR"
    selection = "AR_SFRA_ELIG_REG_NEW"
    title = "AR_STU-^AR_SFRA_ELIG_REG_NEW-^JPHOU-^TEST_OPERATOR"

    def setUp(self):
        super().setUp()
        self.heading["Schedules"] = MagicMock()
        self.buttons = {name: MagicMock() for name in (
            "More", "SAVE", "OPEN IN WORKFLOW RUNS", "SCHEDULE", "CANCEL",
        )}
        self.buttons["SAVE"].is_disabled.return_value = True
        self.buttons["SCHEDULE"].is_disabled.return_value = True
        self.buttons["SCHEDULE"].is_enabled.return_value = False
        self.more = self.heading["Bursar - SFRA"].locator.return_value.and_.return_value
        self.menu_item, self.request, self.option, self.time = (MagicMock() for _ in range(4))
        self.page.get_by_text.side_effect = self.text
        self.menu_item.click.side_effect = lambda: setattr(self.page, "url", self.page.url + "/requests")
        self.opener = self.buttons["SCHEDULE"].element_handle.return_value
        self.opener.click.side_effect = self.open_form
        self.request.is_visible.return_value = self.buttons["CANCEL"].is_visible.return_value = False
        self.radio = {name: MagicMock() for name in (
            "Audience", "Person Filter", "One time", "Recurring", "Schedule Now", "Set a Start Date",
        )}
        for name, control in self.radio.items():
            control.is_checked.return_value = name in ("Audience", "One time")
        self.radio["Person Filter"].check.side_effect = self.choose_person
        self.radio["Schedule Now"].check.side_effect = self.choose_now
        self.search = self.page.get_by_label.return_value
        self.code, self.name = MagicMock(), MagicMock()
        self.code.is_disabled.return_value = self.name.is_disabled.return_value = True
        for field in (self.search, self.code, self.name):
            field.input_value.return_value = ""
        self.search.fill.side_effect = lambda value: setattr(self.search.input_value, "return_value", value)
        self.option.count.return_value = 1
        self.option.click.side_effect = self.choose_option

    def role(self, role, *, name=None, exact=False):
        if role == "button" and not isinstance(name, str):
            matches = [button for label, button in self.buttons.items() if name.fullmatch(label)]
            self.assertEqual(len(matches), 1, "Unexpected workflow action")
            return matches[0]
        if role == "radio":
            return self.radio[name]
        if role == "textbox":
            return {"Person Filter Code": self.code, "Person Filter Title": self.name}[name]
        return super().role(role, name=name, exact=exact)

    def text(self, label, **kwargs):
        if label == "Schedule a Request":
            return self.request
        if label == "Schedules":
            return MagicMock(**{"filter.return_value": self.menu_item})
        if label.search("Schedule is set to run on 01/01/2099, 1:15 PM MST (01/01/2099, 8:15 PM UTC)."):
            return self.time
        option = f"{self.selection} - {self.title}"
        self.assertRegex(option, label)
        for wrong in (option + "2", option.replace("TEST_OPERATOR", "OTHER"), option.replace("JPHOU", "OTHER"),
                      option.replace("AR_STU", "OTHER"), "OTHER - " + self.title):
            self.assertNotRegex(wrong, label)
        return MagicMock(**{"filter.return_value": self.option})

    def open_form(self, **kwargs):
        self.request.is_visible.return_value = self.buttons["CANCEL"].is_visible.return_value = True

    def choose_person(self):
        self.radio["Audience"].is_checked.return_value = False
        self.radio["Person Filter"].is_checked.return_value = True

    def choose_option(self):
        self.code.input_value.return_value = self.selection
        self.name.input_value.return_value = self.title

    def choose_now(self):
        self.radio["Schedule Now"].is_checked.return_value = True
        self.buttons["SCHEDULE"].is_disabled.return_value = False
        self.buttons["SCHEDULE"].is_enabled.return_value = True

    def review(self):
        schedule_test.prepare_review(self.page, operator=self.operator)

    def tearDown(self):
        # Only the pinned list opener may be clicked. In the form the same
        # label resolves to the actual submit button.
        for control in self.buttons.values():
            control.click.assert_not_called()
        self.page.keyboard.press.assert_not_called()
        self.search.press.assert_not_called()
        self.page.context.new_page.assert_not_called()

    def test_one_time_review_uses_exact_operator_and_never_submits(self):
        self.review()
        self.more.click.assert_called_once()
        self.menu_item.click.assert_called_once()
        self.opener.click.assert_called_once()
        self.page.get_by_label.assert_called_once_with("Search Person Filters", exact=True)
        self.search.fill.assert_called_once_with(self.selection)
        self.option.click.assert_called_once()
        self.radio["Schedule Now"].check.assert_called_once()
        self.time.wait_for.assert_called_once()
        self.assertIn("Nothing submitted", self.output.getvalue())
        self.assertNotIn(self.operator, self.output.getvalue())

    def test_invalid_operator_unsaved_draft_or_prod_stops_before_opening_menu(self):
        for invalid in ("", "  ", "A-^B"):
            with self.assertRaises(WorkflowUserError):
                schedule_test.prepare_review(self.page, operator=invalid)
        self.buttons["SAVE"].is_disabled.return_value = False
        with self.assertRaisesRegex(WorkflowUserError, "unsaved"):
            self.review()
        self.page.url = load_department_profiles()["PROD"].experience_url
        with self.assertRaisesRegex(WorkflowUserError, "outside"):
            self.review()
        self.more.click.assert_not_called()

    def test_already_open_form_prevents_click_despite_identical_button_label(self):
        self.open_form()
        with self.assertRaisesRegex(WorkflowUserError, "schedules list"):
            self.review()
        self.opener.click.assert_not_called()

    def test_different_workflow_in_same_tenant_stops_before_form(self):
        self.menu_item.click.side_effect = lambda: setattr(self.page, "url", self.page.url + "/other/requests")
        with self.assertRaises(WorkflowUserError):
            self.review()
        self.opener.click.assert_not_called()

    def test_duplicate_filter_cannot_be_selected(self):
        self.option.count.return_value = 2
        with self.assertRaisesRegex(WorkflowUserError, "exactly one"):
            self.review()
        self.option.click.assert_not_called()

    def test_wrong_operator_readback_stops_before_timing(self):
        def other_operator():
            self.choose_option()
            self.name.input_value.return_value = self.title + "2"

        self.option.click.side_effect = other_operator
        with self.assertRaisesRegex(WorkflowUserError, "filter or recurrence"):
            self.review()
        self.radio["Schedule Now"].check.assert_not_called()

    def test_prefilled_start_date_stops_before_filter(self):
        self.radio["Set a Start Date"].is_checked.return_value = True
        with self.assertRaisesRegex(WorkflowUserError, "blank"):
            self.review()
        self.search.fill.assert_not_called()

    def test_filter_is_rechecked_after_timing(self):
        self.radio["Schedule Now"].check.side_effect = lambda: setattr(self.code.input_value, "return_value", "")
        with self.assertRaisesRegex(WorkflowUserError, "filter or recurrence"):
            self.review()

    def test_changed_tenant_during_filter_selection_blocks_timing(self):
        def change_tenant():
            self.choose_option()
            self.page.url = load_department_profiles()["PROD"].experience_url

        self.option.click.side_effect = change_tenant
        with self.assertRaisesRegex(WorkflowUserError, "outside"):
            self.review()
        self.radio["Schedule Now"].check.assert_not_called()

    def test_time_preview_without_enabled_schedule_is_not_ready(self):
        self.radio["Schedule Now"].check.side_effect = lambda: setattr(
            self.radio["Schedule Now"].is_checked, "return_value", True
        )
        with self.assertRaisesRegex(WorkflowUserError, "not ready"):
            self.review()
        self.assertNotIn("Left open", self.output.getvalue())

    def test_missing_time_preview_is_not_success_and_does_not_leak_operator(self):
        self.time.wait_for.side_effect = PlaywrightTimeout(self.title)
        with self.assertRaises(WorkflowUserError) as error:
            self.review()
        self.assertNotIn(self.operator, str(error.exception))
        self.assertNotIn("Left open", self.output.getvalue())
        self.opener.click.assert_called_once()


class SelfTestSubmissionTests(unittest.TestCase):
    cwid = "00000007"
    operator = "M" + cwid
    title = "AR_STU-^AR_SFRA_ELIG_REG_NEW-^JPHOU-^" + operator
    stamp = "Schedule is set to run on 01/01/2099, 1:15 PM MST (01/01/2099, 8:15 PM UTC)."
    now = datetime(2099, 1, 1, 20, 12, tzinfo=timezone.utc)

    def setUp(self):
        self.output = self.enterContext(redirect_stdout(StringIO()))
        self.page = MagicMock()
        self.url = load_department_profiles()["TEST"].experience_url + "/workflow/test/requests"
        self.page.url = self.url
        self.lookup = self.enterContext(patch.object(preview, "lookup_population"))
        self.population = self.lookup.return_value
        self.population.operator = self.operator
        self.population.frame.page = self.page
        self.verify = self.enterContext(patch.object(schedule_test, "verify_membership"))
        self.holds = self.enterContext(patch.object(schedule_test.soahold, "lookup_ab_holds"))
        self.holds.return_value = schedule_test.soahold.ABHoldStatus(0, 1, (self.now.date(),))
        self.home = self.enterContext(patch.object(schedule_test, "return_to_test_home"))
        self.open = self.enterContext(patch.object(schedule_test, "_open_request", return_value=self.url))
        self.select = self.enterContext(patch.object(schedule_test, "_select_filter"))
        self.check = self.enterContext(patch.object(schedule_test, "_check_request"))
        self.new_row = self.enterContext(patch.object(schedule_test, "_new_row"))
        self.row = self.new_row.return_value
        self.row.count.return_value = 1
        self.verify_run = self.enterContext(patch.object(schedule_test, "check_self_test"))
        self.pin = self.page.get_by_role.return_value.element_handle.return_value
        self.page.get_by_text.return_value.inner_text.return_value = self.stamp
        self.clock = self.enterContext(patch.object(schedule_test, "datetime", wraps=datetime))
        self.clock.now.return_value = self.now

    def test_single_operator_schedule_is_verified_once(self):
        result = schedule_test.submit_self_test(self.page, cwid=self.cwid)
        self.assertIs(result, self.verify_run.return_value)
        self.verify.assert_called_once_with(self.population, (self.cwid,))
        self.open.assert_called_once_with(self.page, new_for=self.title, completed_slot=None)
        self.select.assert_called_once_with(self.page, self.url, self.title)
        self.pin.click.assert_called_once()
        self.verify_run.assert_called_once_with(
            self.page, cwid=self.cwid, slot=schedule_test._slot(self.stamp, self.now), url=self.url,
            previous_request=None,
        )
        self.assertNotIn(self.cwid, self.output.getvalue())

    def test_other_operator_or_wrong_members_stops_before_designer(self):
        with self.assertRaises(WorkflowUserError):
            schedule_test.submit_self_test(self.page, cwid="00000008")
        self.verify.side_effect = WorkflowUserError("different membership")
        with self.assertRaises(WorkflowUserError):
            schedule_test.submit_self_test(self.page, cwid=self.cwid)
        self.open.assert_not_called()
        self.pin.click.assert_not_called()

    def test_stale_or_inconsistent_time_never_submits(self):
        for stamp in (
            self.stamp.replace("1:15", "1:10"), self.stamp.replace("MST", "MDT"),
            self.stamp.replace(":15", ":14"), self.stamp.replace(":15", ":10"),
            self.stamp.replace(":15", ":20"), "No time",
        ):
            self.page.get_by_text.return_value.inner_text.return_value = stamp
            with self.subTest(stamp=stamp), self.assertRaises(WorkflowUserError):
                schedule_test.submit_self_test(self.page, cwid=self.cwid)
        self.pin.click.assert_not_called()

    def test_click_timeout_is_not_retried_or_reported_as_success(self):
        self.pin.click.side_effect = PlaywrightTimeout(self.cwid)
        with self.assertRaisesRegex(WorkflowUserError, "Do not resubmit") as error:
            schedule_test.submit_self_test(self.page, cwid=self.cwid)
        self.pin.click.assert_called_once()
        self.verify_run.assert_not_called()
        self.assertNotIn(self.cwid, str(error.exception))

    def test_multiple_matching_receipts_are_inconclusive(self):
        self.row.count.return_value = 2
        with self.assertRaisesRegex(WorkflowUserError, "uncertain"):
            schedule_test.submit_self_test(self.page, cwid=self.cwid)
        self.pin.click.assert_called_once()
        self.verify_run.assert_not_called()

    def test_history_refuses_upcoming_or_same_day_and_allows_old_finished(self):
        self.page.get_by_role.return_value.count.return_value = 1
        self.page.get_by_text.return_value.filter.return_value.count.return_value = 1
        with patch.object(schedule_test, "_schedule_rows", return_value=self.row):
            for value in ("UPCOMING", "Start Date: 01/01/2099, 1:15 PM EXECUTED", "UNKNOWN",
                          "EXECUTED", "Start Date: 02/31/2098, 1:15 PM EXECUTED",
                          "Start Date: 01/02/2099, 1:15 PM CANCELED"):
                self.row.all_inner_texts.return_value = [value]
                with self.subTest(value=value), self.assertRaises(WorkflowUserError):
                    schedule_test._check_history(self.page, self.title, self.url)
            self.row.all_inner_texts.return_value = ["Start Date: 12/31/2098, 1:15 PM EXECUTED"]
            schedule_test._check_history(self.page, self.title, self.url)

    def test_same_day_requires_one_exact_executed_slot_and_no_open_schedule(self):
        earlier = datetime.fromisoformat("2099-01-01T12:05-07:00")
        card = "Start Date: 01/01/2099, 12:05 PM\nEXECUTED"
        with patch.object(schedule_test, "_schedule_rows", return_value=self.row):
            for texts in ([], [card, card], [card, "UPCOMING"], [card.replace("12:05", "12:10")],
                          [card.replace("EXECUTED", "CANCELED")], [card + " PROCESSING"], [card]):
                self.page.get_by_role.return_value.count.return_value = len(texts)
                self.page.get_by_text.return_value.filter.return_value.count.return_value = len(texts)
                self.row.all_inner_texts.return_value = texts
                if texts == [card]:
                    schedule_test._check_history(self.page, self.title, self.url, completed_slot=earlier)
                else:
                    with self.subTest(cards=texts), self.assertRaises(WorkflowUserError):
                        schedule_test._check_history(self.page, self.title, self.url, completed_slot=earlier)

    def test_completed_slot_is_checked_before_import_and_again_at_submission(self):
        earlier = datetime.fromisoformat("2099-01-01T12:05-07:00")
        with (
            patch.object(schedule_test, "_open_schedules", return_value=self.url),
            patch.object(schedule_test, "_check_history") as history,
            patch.object(schedule_test, "_view_instances") as details,
            patch.object(schedule_test.workflow_runs, "check_completed_instance", return_value="PRIOR") as checked,
        ):
            prior = schedule_test.check_before_self_test(self.page, operator=self.operator, completed_slot=earlier)
            history.assert_called_once_with(self.page, self.title, self.url, completed_slot=earlier)
            details.assert_called_once_with(self.page, self.url, self.title, earlier)
            checked.assert_called_once_with(self.page, title=self.title, cwid=self.cwid, slot=earlier)
            self.pin.click.assert_not_called()
            schedule_test.submit_self_test(self.page, cwid=self.cwid, prior=prior)
            self.open.assert_called_once_with(self.page, new_for=self.title, completed_slot=earlier)
            self.pin.click.assert_called_once()
            self.assertEqual(self.verify_run.call_args.kwargs["previous_request"], "PRIOR")
            self.assertNotIn(self.cwid, repr(prior))
            self.assertNotIn("PRIOR", repr(prior))

    def test_active_hold_or_missing_release_history_blocks_repeat(self):
        prior = schedule_test.CompletedTest(self.now, "PRIOR", self.operator)
        for active, ended in ((1, 1), (0, 0)):
            self.holds.return_value = schedule_test.soahold.ABHoldStatus(active, ended, ())
            with self.assertRaisesRegex(WorkflowUserError, "hold history"):
                schedule_test.submit_self_test(self.page, cwid=self.cwid, prior=prior)
        self.open.assert_not_called()
        self.pin.click.assert_not_called()

    def test_confirmed_schedule_verification_failure_is_not_retried(self):
        self.verify_run.side_effect = WorkflowUserError("Unconfirmed request")
        with self.assertRaisesRegex(WorkflowUserError, "already confirmed. Do not resubmit"):
            schedule_test.submit_self_test(self.page, cwid=self.cwid)
        self.pin.click.assert_called_once()
        self.verify_run.assert_called_once()

    def test_upcoming_refreshes_only_list_then_opens_executed_instances_once(self):
        self.page.get_by_text.return_value.is_visible.return_value = False
        executed = MagicMock()
        executed.is_visible.side_effect = [False, False, True]
        pending = MagicMock()
        drawer = MagicMock()
        drawer.is_visible.side_effect = [False, False, True]
        heading = MagicMock()
        self.page.get_by_role.side_effect = lambda role, **kw: drawer if role == "button" else heading

        def status(label, **kwargs):
            if label == "EXECUTED":
                return executed
            self.assertRegex("UPCOMING", label)
            self.assertRegex("PROCESSING", label)
            return pending

        self.row.get_by_text.side_effect = status
        slot = schedule_test._slot(self.stamp, self.now)
        schedule_test._view_instances(self.page, self.url, self.title, slot)
        self.assertEqual(self.page.reload.call_count, 2)
        self.assertEqual(self.page.wait_for_timeout.call_count, 2)
        self.page.wait_for_timeout.assert_any_call(180_000)
        self.page.get_by_role.assert_any_call(
            "button", exact=True,
            name="Tasks/Calendar drawer automatically opened to bring attention to your new tasks. "
                 "Close tasks/calendar to return to the main content.",
        )
        drawer.click.assert_called_once()
        self.row.get_by_role.return_value.click.assert_called_once()
        self.assertRegex("View Instances", self.row.get_by_role.call_args.kwargs["name"])
        self.pin.click.assert_not_called()

    def test_polling_stops_if_another_request_opens_while_waiting(self):
        self.page.get_by_text.return_value.is_visible.side_effect = [False, True]
        self.row.get_by_text.return_value.is_visible.side_effect = [False, True]
        with self.assertRaisesRegex(WorkflowUserError, "Do not resubmit"):
            schedule_test._view_instances(self.page, self.url, self.title, schedule_test._slot(self.stamp, self.now))
        self.page.reload.assert_not_called()
        self.row.get_by_role.return_value.click.assert_not_called()
        self.pin.click.assert_not_called()
