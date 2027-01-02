"""Headless Qt interaction tests; no production inputs or shared policy writes."""

from __future__ import annotations

import json
import logging
import os
import queue
import tempfile
import sys
import time
import unittest
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from unittest.mock import PropertyMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QDate, QMimeData, QPoint, QPointF, Qt, QUrl, QTimer
from PySide6.QtGui import QDropEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox, QStatusBar,
)

from app.gui.main import AutomationApplication
from app.gui.models import ParameterDefinition, ParameterKind, SfraAction, WorkflowContext, WorkflowDefinition, WorkflowMode, WorkflowResult
from app.gui.pages.access_management import ProfileDialog
from app.gui.pages.workflow_detail import WorkflowDetailPage
from app.gui.services.access import (
    AccessConfigurationError, add_view, rename_view, remove_view, load_access_configuration,
)
from app.gui.services.drag_drop import FileInput
from app.gui.services.execution import WorkflowExecutor
from app.gui.services.parameters import parse_parameters
from app.gui.theme import apply_theme
from app.gui.workflow_registry import get_workflow
from app.gui.progress import WorkflowProgressWidget
from shared.progress import ProgressUpdate


class QtGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])
        apply_theme(cls.qt)

    def setUp(self):
        self.callback_errors = []
        original_hook = sys.excepthook
        sys.excepthook = lambda *error: self.callback_errors.append(error)
        self.addCleanup(setattr, sys, "excepthook", original_hook)
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.enterContext(patch.dict(os.environ, {"OneDriveCommercial": str(self.root / "OneDrive")}))
        bursar = self.root / "OneDrive" / "GRP-Bursar Office - General" / "Y-Brswork"
        self.refund_folder = bursar / "Refund" / "RFND"
        self.refund_folder.mkdir(parents=True)
        self.wf_quarterly_recon = bursar / "Collections" / "W&F" / "Quarterly Recon"
        self.wf_quarterly_recon.mkdir(parents=True)
        self.policy = self.root / "policy.json"
        self.payload = {
            "schemaVersion": 3,
            "metadata": {"ownerLogin": "OWNER"},
            "ownerProtection": None,
            "users": {
                "OWNER": {"displayName": "Example Owner", "jobTitle": "Manager", "view": "administrator"},
                "STAFF": {"displayName": "Example Staff", "jobTitle": "Analyst", "view": "analyst"},
            },
            "views": {"administrator": {"workflows": ["*"]}, "analyst": {"workflows": []},
                      "cashier": {"workflows": []}},
        }
        self.write_policy()
        self.window = None

    def tearDown(self):
        if self.window:
            self.window.close()
            self.window.deleteLater()
        self.qt.processEvents()
        self.assertEqual(self.callback_errors, [], "An exception escaped a Qt signal callback")

    def write_policy(self):
        self.policy.write_text(json.dumps(self.payload), encoding="utf-8")

    def open_app(self, login="OWNER"):
        self.window = AutomationApplication(user_login_override=login, access_config_path=self.policy)
        self.window.show()
        self.qt.processEvents()
        return self.window

    def test_app_zoom_changes_existing_and_new_pages_and_resets(self):
        self.addCleanup(apply_theme, self.qt)
        window = self.open_app()
        original_font = window.current_page.font().pointSizeF()
        original_page = window.current_page
        QTest.keyClick(window, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(window, Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier)
        self.qt.processEvents()
        self.assertIs(window.current_page, original_page)
        self.assertAlmostEqual(window.current_page.font().pointSizeF(), original_font * .75)
        self.assertIn("font-size: 21px", self.qt.styleSheet())
        self.assertFalse(window.zoom_out_action.isEnabled())
        window.show_access_management()
        self.assertAlmostEqual(window.current_page.font().pointSizeF(), original_font * .75)
        for _ in range(5):
            QTest.keyClick(window, Qt.Key.Key_Plus, Qt.KeyboardModifier.ControlModifier)
        self.qt.processEvents()
        self.assertFalse(window.zoom_in_action.isEnabled())
        self.assertAlmostEqual(window.current_page.font().pointSizeF(), original_font * 1.5)
        QTest.keyClick(window, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
        self.qt.processEvents()
        self.assertEqual(window.zoom_percent, 100)
        self.assertAlmostEqual(window.current_page.font().pointSizeF(), original_font)
        QTest.keyClick(window, Qt.Key.Key_Plus,
                       Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
        self.assertEqual(window.zoom_percent, 115)
        QTest.keyClick(window, Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier)
        QTest.keyClick(window, Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier)
        self.assertEqual(window.zoom_percent, 115)
        window.zoom_out_action.trigger()
        self.assertEqual(window.zoom_percent, 100)
        self.assertIsNone(window.findChild(QStatusBar))

    def test_navigation_can_be_hidden_and_restored_without_losing_page(self):
        window = self.open_app()
        original = window.current_page
        old_width = window.content.width()
        window.sidebar_action.setChecked(False)
        self.qt.processEvents()
        self.assertFalse(window.sidebar_scroll.isVisible())
        self.assertGreater(window.content.width(), old_width)
        self.assertIs(window.current_page, original)
        window.sidebar_action.setChecked(True)
        self.qt.processEvents()
        self.assertTrue(window.sidebar_scroll.isVisible())

    def test_admin_navigation_and_every_registered_form_render(self):
        window = self.open_app()
        self.assertFalse(window.access_button.isHidden())
        for workflow in window.visible_workflows:
            window.show_workflow(workflow)
            self.qt.processEvents()
            self.assertEqual(set(window.current_page.inputs), {p.key for p in workflow.parameters})
            self.assertIsInstance(window.current_page.progress, WorkflowProgressWidget)
            self.assertEqual(window.current_page.progress.bar.accessibleName(), "Current stage progress")
        window.show_access_management()
        self.assertEqual(window.current_page.table.rowCount(), 2)
        window.show_home()
        window.current_page.search.setText("Refund")
        self.assertEqual(sum(not card.isHidden() for card, _ in window.current_page.cards), 1)

    def home_groups(self):
        return [
            (heading.text(), [frame.findChild(QLabel, "section").text() for frame in frames])
            for heading, frames in self.window.current_page.categories
        ]

    def test_admin_home_groups_workflows_alphabetically_by_primary_role(self):
        home = self.open_app().current_page
        self.assertEqual(self.home_groups(), [
            ("Assistant Bursar", [
                "1098-T Reconciliation", "Canadian TL11A Review", "CSMF Recon",
                "Refund Review", "SFRA Holds", "Textbook Brokers", "Textbook Recon",
            ]),
            ("Bursar", ["Student Testing Population"]),
            ("Cashier", ["Check Scan Review", "Set Up Report Watcher"]),
            ("Collections", ["W&F - Banner Recon", "Write-Off Activity Review"]),
            ("Grad Contracts", ["1305 Graduate Contract Recon"]),
            ("Office", ["Historical Trends", "Refresh Banner Detail Codes"]),
        ])

        for query, role, count in (
            ("assistant bursar", "Assistant Bursar", 7),
            ("SFRA", "Assistant Bursar", 1),
            ("Testing", "Bursar", 1),
            ("Fee Assessment", "Bursar", 1),
            ("Cashier Tools", "Cashier", 2),
        ):
            with self.subTest(query=query):
                home.search.setText(query)
                self.assertEqual([h.text() for h, _ in home.categories if not h.isHidden()], [role])
                self.assertEqual(sum(not card.isHidden() for card, _ in home.cards), count)
        home.search.setText("1098-T")
        self.assertEqual(
            [card.findChild(QLabel, "section").text() for card, _ in home.cards if not card.isHidden()],
            ["1098-T Reconciliation", "Student Testing Population"],
        )
        home.search.setText("no such workflow")
        self.assertTrue(all(heading.isHidden() for heading, _ in home.categories))
        self.assertFalse(home.empty.isHidden())
        home.search.clear()
        self.assertTrue(all(not heading.isHidden() for heading, _ in home.categories))
        self.assertTrue(home.empty.isHidden())

    def test_sfra_is_hidden_even_with_explicit_staff_grant(self):
        self.payload["views"]["analyst"]["workflows"] = ["sfra"]
        self.write_policy()
        self.assertFalse(self.open_app("STAFF").visible_workflows)

    def test_sfra_requires_dates_and_only_reviews_visible_inputs(self):
        window = self.open_app()
        window.show_workflow(get_workflow("sfra"))
        page = window.current_page
        inputs = page.inputs
        self.assertEqual(inputs["action"].text(), SfraAction.REVIEW.value)
        self.assertEqual(page.mode.count(), 1)
        self.assertEqual(page.mode.currentData(), "TEST")
        inputs["directory"].setText(str(self.root))
        with patch.object(page, "_confirm", return_value=False) as confirm:
            with patch("app.gui.date_picker.choose_date", return_value=None):
                inputs["last_add_date"].button.click()
            page._run()
            confirm.assert_not_called()
            self.assertIn("Last day", page.error.text())
            with patch("app.gui.date_picker.choose_date", return_value=QDate.currentDate().addDays(4)):
                inputs["last_add_date"].button.click()
            choices = {b.text(): b for b in inputs["action"].options.buttons()}
            choices[SfraAction.RESUME.value].click()
            self.assertFalse(inputs["prepared_csv"].isHidden())
            self.assertIn("Skip import", page.sfra_notice.text())
            page._run()
            confirm.assert_not_called()
            inputs["prepared_csv"].setText("missing.csv")
            inputs["after_completed"].setText("invalid time")
            choices[SfraAction.INSIGHTS.value].click()
            self.assertTrue(inputs["prepared_csv"].isHidden())
            self.assertTrue(inputs["after_completed"].isHidden())
            self.assertIn("without submitting", page.sfra_notice.text())
            with patch("app.gui.date_picker.choose_date", return_value=QDate(2098, 11, 4)):
                inputs["hold_cutoff"].button.click()
            inputs["terms"].setText("invalid")
            page._run()
            confirm.assert_not_called()
            self.assertIn("six-digit", page.error.text())
            inputs["terms"].setText("209910, 209955")
            page._run()
            self.assertEqual(set(confirm.call_args.args[0].parameters), set(SfraAction.INSIGHTS.fields))
            self.assertEqual(confirm.call_args.args[0].parameters["hold_cutoff"], "2098-11-04")
            choices[SfraAction.REVIEW.value].click()
            page._run()
            self.assertEqual(set(confirm.call_args.args[0].parameters), set(SfraAction.REVIEW.fields))
        self.assertFalse(window.executor.is_running)

    def test_sfra_self_test_runs_once_through_gui_worker_and_resets_to_review(self):
        import pandas as pd
        from workflows.sfra import review_test as review

        window = self.open_app()
        window.show_workflow(get_workflow("sfra"))
        page = window.current_page
        inputs = page.inputs
        next(b for b in inputs["action"].options.buttons() if b.text() == SfraAction.SCHEDULE.value).click()
        inputs["directory"].setText(str(self.root))
        with patch("app.gui.date_picker.choose_date", return_value=QDate.currentDate().addDays(74)):
            inputs["last_add_date"].button.click()

        def confirm(dialog):
            labels = [item.text() for item in dialog.findChildren(QLabel)]
            self.assertIn("75 days", labels)
            self.assertIn("TEST MODE", labels)
            buttons = dialog.findChild(QDialogButtonBox)
            self.assertTrue(buttons.button(QDialogButtonBox.StandardButton.Cancel).isDefault())
            submit = next(item for item in buttons.buttons() if item.text() == "Schedule my TEST account")
            submit.click()
            return dialog.result()

        self.enterContext(patch("app.gui.services.sfra.get_shared_gui_access_path", return_value=self.policy))
        self.enterContext(patch("app.gui.services.sfra.get_current_login", return_value="OWNER"))
        session = self.enterContext(patch.object(review.preview, "test_session"))
        browser = session.return_value.__enter__.return_value
        wait = self.enterContext(patch.object(review.preview, "wait_for_close"))
        self.enterContext(patch.object(review, "verify_test_page"))
        self.enterContext(patch.object(review, "return_to_test_home"))
        rows = pd.DataFrame([{"id": "00000007", "last_name": "", "active_ab": False}])
        self.enterContext(patch.object(review, "_operator_fixture", return_value=("M00000007", rows)))
        lookup = self.enterContext(patch.object(review.preview, "lookup_population"))
        lookup.return_value = review.preview.Population(browser.main_frame, "M00000007", 0)
        browser.main_frame.page = browser
        self.enterContext(patch.object(review.schedule_test, "check_before_self_test", return_value=None))
        importer = self.enterContext(patch.object(review.import_test, "run", return_value=1))
        designer = self.enterContext(patch.object(review.bpa_test, "prepare_for_review"))
        submit = self.enterContext(patch.object(review.schedule_test, "submit_self_test",
                                                return_value=review.RunCounts(1, 0)))
        with patch.object(QMessageBox, "warning") as warning:
            with patch.object(QDialog, "exec", return_value=QDialog.DialogCode.Rejected):
                page._run()
            session.assert_not_called()
            with patch.object(QDialog, "exec", new=confirm):
                page._run()
                page._run()
            self.assertFalse(page.run_button.isEnabled())
            deadline = time.monotonic() + 5
            while page.result_queue is not None and time.monotonic() < deadline:
                QTest.qWait(20)
            self.assertIsNone(page.result_queue)
            warning.assert_not_called()
        self.assertEqual(page.output_path.read_bytes(), b"ID,Last Name\r\n00000007,\r\n")
        importer.assert_called_once()
        designer.assert_called_once_with(browser, days=75)
        submit.assert_called_once_with(browser, cwid="00000007", prior=None)
        wait.assert_not_called()
        self.assertIn("awaiting signature", page.status_label.text())
        self.assertNotIn("00000007", page.status_label.text())
        self.assertEqual(inputs["action"].text(), SfraAction.REVIEW.value)
        self.assertTrue(page.run_button.isEnabled())

    def test_shared_collections_report_keeps_its_role_in_grad_contracts_view(self):
        self.payload["users"]["STAFF"]["view"] = "Grad Contracts"
        self.payload["views"]["Grad Contracts"] = {
            "workflows": ["graduate_contract_recon", "wf_mines_balance_recon", "write_off_activity"],
        }
        self.write_policy()
        window = self.open_app("STAFF")
        self.assertEqual(self.home_groups(), [
            ("Collections", ["W&F - Banner Recon"]),
            ("Grad Contracts", ["1305 Graduate Contract Recon"]),
        ])
        home = window.current_page
        home.search.setText("collections")
        self.assertEqual([h.text() for h, _ in home.categories if not h.isHidden()], ["Collections"])

        self.payload["views"]["Grad Contracts"]["workflows"] = ["graduate_contract_recon"]
        self.write_policy()
        window.show_home()
        self.assertEqual(self.home_groups(), [("Grad Contracts", ["1305 Graduate Contract Recon"])])

    def test_backup_cashier_sees_only_granted_cashier_jobs_under_cashier(self):
        self.payload["users"]["STAFF"]["view"] = "Third Party Specialist"
        grants = ["check_scan_review"]
        self.payload["views"]["Third Party Specialist"] = {"workflows": grants}
        self.write_policy()
        window = self.open_app("STAFF")
        self.assertEqual(self.home_groups(), [("Cashier", ["Check Scan Review"])])

        grants.append("setup_report_watcher")
        self.write_policy()
        window.show_home()
        self.assertEqual(self.home_groups(), [("Cashier", ["Check Scan Review", "Set Up Report Watcher"])])

    def test_timestamped_outputs_refresh_on_selection_review_and_rerun(self):
        window = self.open_app()
        for workflow_id in ("refund_review", "graduate_contract_recon", "trends"):
            with self.subTest(workflow=workflow_id):
                definition = get_workflow(workflow_id)
                with patch("app.gui.workflow_registry.datetime") as clock:
                    clock.now.return_value = datetime(2026, 10, 13, 9, 0, 0)
                    window.show_workflow(definition)
                    page = window.current_page
                    self.assertTrue(page.inputs["output_file"].text().endswith("20261013_090000.xlsx"))
                    for parameter in definition.parameters:
                        if parameter.kind in {ParameterKind.INPUT_FILE, ParameterKind.MULTI_INPUT_FILE} and parameter.required:
                            source = self.root / f"{parameter.key}.xlsx"
                            source.touch()
                            page.inputs[parameter.key].setText(str(source))
                    for minute in (1, 2):
                        clock.now.return_value = datetime(2026, 10, 13, 9, minute, 0)
                        results = queue.Queue()
                        with patch.object(page, "_confirm", return_value=True) as confirmation, \
                             patch.object(window.executor, "run_async", return_value=results) as run:
                            page._run()
                        context = run.call_args.args[1]
                        output = context.parameters["output_file"]
                        self.assertTrue(output.name.endswith(f"20261013_090{minute}00.xlsx"))
                        self.assertEqual(confirmation.call_args.args[0].parameters["output_file"], output)
                        self.assertEqual(page.inputs["output_file"].text(), str(output))
                        results.put(WorkflowResult(True, "Done", output_path=output))
                        page._poll_result()
                        self.assertEqual(page.output_path, output)
                    custom = self.root / "chosen-output.xlsx"
                    page.inputs["output_file"].setText(str(custom))
                    clock.now.return_value = datetime(2026, 10, 13, 10, 0, 0)
                    with patch.object(page, "_confirm", return_value=False) as confirmation:
                        page._run()
                    self.assertEqual(confirmation.call_args.args[0].parameters["output_file"], custom)
                    self.assertEqual(page.inputs["output_file"].text(), str(custom))

    def test_fixed_output_default_is_preserved_on_review(self):
        output = self.root / "fixed.xlsx"
        definition = WorkflowDefinition(
            "fixed", "Fixed", "Example", "Testing", lambda _: WorkflowResult(True, "Done"),
            parameters=(ParameterDefinition("output_file", "Output", ParameterKind.OUTPUT_FILE, default=output),),
        )
        executor = WorkflowExecutor(logging.getLogger("test"), self.root / "log.txt")
        page = WorkflowDetailPage(None, definition, executor, lambda: None)
        with patch.object(page, "_confirm", return_value=False) as confirmation:
            page._run()
        self.assertEqual(confirmation.call_args.args[0].parameters["output_file"], output)
        self.assertEqual(page.inputs["output_file"].text(), str(output))
        page.close()

    def test_1305_default_output_follows_fiscal_rollover_without_creating_folders_on_review(self):
        window = self.open_app()
        with patch("app.gui.workflow_registry.datetime") as clock:
            clock.now.return_value = datetime(2026, 6, 30, 23, 59)
            window.show_workflow(get_workflow("graduate_contract_recon"))
            page = window.current_page
            control = page.inputs["output_file"]
            self.assertEqual(Path(control.text()).parent.parts[-3:],
                             ("FY26", "1305 - Grad Contract (1323)", "P12 - June 2026"))
            for key in ("workday_file", "banner_file"):
                source = self.root / f"{key}.xlsx"
                source.touch()
                page.inputs[key].setText(str(source))
            clock.now.return_value = datetime(2026, 7, 1, 0, 1)
            with patch.object(page, "_confirm", return_value=False) as confirmation:
                page._run()
            output = confirmation.call_args.args[0].parameters["output_file"]
            self.assertEqual(output.parent.parts[-3:],
                             ("FY27", "1305 - Grad Contract (1323)", "P01 - July 2026"))
            self.assertEqual(output.name, "1305_recon_20260701_000100.xlsx")
            self.assertFalse(output.parent.exists())

    def test_1305_form_opens_with_empty_output_when_onedrive_is_unconfigured(self):
        window = self.open_app()
        with patch.dict(os.environ, {"OneDriveCommercial": "", "USERPROFILE": ""}):
            window.show_workflow(get_workflow("graduate_contract_recon"))
            control = window.current_page.inputs["output_file"]
            self.assertEqual(control.text(), "")

    def test_recon_has_one_card_and_admin_can_choose_sql(self):
        window = self.open_app()
        self.assertEqual(sum(item.name == "Textbook Recon" for item in window.visible_workflows), 1)
        window.show_workflow(get_workflow("textbook_recon_manual"))
        page = window.current_page
        self.assertEqual(page.recon_source.count(), 2)
        self.assertEqual(page.recon_source.currentData(), "manual")
        broker = self.root / "brokers.xlsx"
        broker.touch()
        page.inputs["brokers_file"].setText(str(broker))
        page.inputs["frst_file"].setText(str(self.root / "not-present.xlsx"))
        page.recon_source.setCurrentIndex(page.recon_source.findData("sql"))
        self.assertTrue(page.inputs["frst_file"].isHidden())
        self.assertTrue(page.inputs["book_file"].isHidden())
        self.assertTrue(page.production_warning.isVisible())
        captured = []
        with patch.object(page, "_confirm", side_effect=lambda context: captured.append(context) or False):
            page._run()
        self.assertEqual(captured[0].mode, WorkflowMode.PRODUCTION)
        self.assertEqual(captured[0].parameters["banner_source"], "sql")
        self.assertNotIn("frst_file", captured[0].parameters)

    def test_student_testing_type_switch_preserves_separate_inputs_and_reviews(self):
        window = self.open_app()
        window.show_workflow(get_workflow("population_testing"))
        page = window.current_page
        selector = page.inputs["testing_type"]
        choices = {button.text(): button for button in selector.options.buttons()}
        self.assertEqual(set(choices), {"Fee Assessment", "1098-T"})
        self.assertEqual(selector.text(), "Fee Assessment")
        self.assertNotIn("tax_year", page.inputs)
        self.assertNotIn("Additional Accounts", page.inputs["staff_names"].toPlainText())
        semester = self.root / "semester.xlsx"
        semester.touch()
        page.inputs["input_file"].setText(str(semester))
        page.inputs["staff_names"].setPlainText("Semester Tester")
        percent = page.inputs["sample_percent"]
        percent.setText("invalid")
        page._run()
        self.assertFalse(page.error.isHidden())

        choices["1098-T"].click()
        self.assertTrue(page.error.isHidden())
        self.assertFalse(percent.isVisibleTo(page))
        self.assertEqual(float(page.inputs["sample_percent"].text()), 25)
        self.assertNotIn("Additional Accounts", page.inputs["staff_names"].toPlainText())
        self.assertEqual(page.inputs["input_file"].text(), "")
        self.assertEqual(page.inputs["output_file"].text(), "")
        annual = self.root / "annual.xlsx"
        annual.touch()
        page.inputs["input_file"].setText(str(annual))
        page.inputs["output_file"].setText(str(self.root / "annual-result.xlsx"))
        page.inputs["staff_names"].setPlainText("Annual Tester")
        year = page.inputs["tax_year"]
        year.setValue(2025)
        page.inputs["sample_percent"].clear()
        with self.assertRaisesRegex(ValueError, "Enter a sample percentage"):
            page._parse_parameters()
        for invalid in ("0", "-1", "2.5"):
            page.inputs["students_per_environment"].setText(invalid)
            with self.assertRaises(ValueError):
                page._parse_parameters()
        page.inputs["students_per_environment"].setText("100")
        with patch.object(page, "_confirm", return_value=False) as confirm:
            page._run()
        context = confirm.call_args.args[0]
        self.assertEqual(context.workflow_id, "population_testing")
        self.assertIsNone(context.mode)
        self.assertEqual(context.parameters, {
            "sample_percent": None, "students_per_environment": 100,
            "testing_type": "1098-T", "tax_year": 2025, "staff_names": ("Annual Tester",),
            "input_file": annual, "output_file": self.root / "annual-result.xlsx",
        })

        choices["Fee Assessment"].click()
        self.assertFalse(year.isVisibleTo(page))
        self.assertEqual(percent.text(), "invalid")
        percent.setText("30")
        params = page._parse_parameters()
        self.assertEqual(params["testing_type"], "Fee Assessment")
        self.assertEqual(params["input_file"], semester)
        self.assertEqual(params["staff_names"], ("Semester Tester",))
        self.assertEqual(params["sample_percent"], 30)
        self.assertIsNone(params["students_per_environment"])
        page.inputs["students_per_environment"].setText("100")
        self.assertEqual(page._parse_parameters(), {**params, "students_per_environment": 100})
        self.assertNotIn("tax_year", params)
        choices["1098-T"].click()
        self.assertEqual(page._parse_parameters(), context.parameters)

    def test_refund_admin_source_selection_and_manual_validation(self):
        window = self.open_app()
        window.show_workflow(get_workflow("refund_review"))
        page = window.current_page
        self.assertEqual(page.refund_source.count(), 3)
        self.assertEqual(page.refund_source.currentData(), "manual")
        with self.assertRaisesRegex(ValueError, "was not found"):
            page._parse_parameters()
        transaction = self.root / "transactions.csv"
        context = self.root / "context.xlsx"
        transaction.touch()
        context.touch()
        page.inputs["transaction_file"].setText(str(transaction))
        page.inputs["context_file"].setText(str(context))
        parsed = page._parse_parameters()
        self.assertEqual(parsed["refund_source"], "manual")
        self.assertEqual(parsed["transaction_file"], transaction)
        for source in ("sql", "standalone_sql"):
            with self.subTest(source=source):
                page.refund_source.setCurrentIndex(page.refund_source.findData(source))
                self.assertTrue(page.inputs["transaction_file"].isHidden())
                self.assertTrue(page.inputs["context_file"].isHidden())
                self.assertTrue(page.production_warning.isVisible())
                with patch.object(page, "_confirm", return_value=False) as confirm:
                    page._run()
                selected = confirm.call_args.args[0]
                self.assertEqual(selected.mode, WorkflowMode.PRODUCTION)
                self.assertEqual(selected.parameters["refund_source"], source)
                self.assertNotIn("transaction_file", selected.parameters)
                self.assertNotIn("context_file", selected.parameters)
        page.refund_source.setCurrentIndex(0)
        self.assertFalse(page.inputs["transaction_file"].isHidden())
        self.assertTrue(page.production_warning.isHidden())

    def test_refund_review_refreshes_shared_output_for_fiscal_rollover(self):
        window = self.open_app()
        with patch("app.gui.workflow_registry.datetime") as clock:
            clock.now.return_value = datetime(2026, 6, 30, 23, 59)
            window.show_workflow(get_workflow("refund_review"))
            page = window.current_page
            june = self.refund_folder / "FY26" / "Daily Pending Refunds" / "P12 - June 2026"
            self.assertEqual(Path(page.inputs["output_file"].text()).parent, june)
            page.refund_source.setCurrentIndex(page.refund_source.findData("sql"))
            clock.now.return_value = datetime(2026, 7, 1, 0, 1)
            with patch.object(page, "_confirm", return_value=False) as confirmation:
                page._run()
            output = confirmation.call_args.args[0].parameters["output_file"]
            july = self.refund_folder / "FY27" / "Daily Pending Refunds" / "P01 - July 2026"
            self.assertEqual(output.parent, july)
            self.assertTrue(output.name.endswith("_20260701_000100.xlsx"))
            self.assertEqual(list(self.refund_folder.iterdir()), [])

    def test_refund_form_offers_no_default_when_shared_refund_folder_is_missing(self):
        self.refund_folder.rmdir()
        window = self.open_app()
        window.show_workflow(get_workflow("refund_review"))
        self.assertEqual(window.current_page.inputs["output_file"].text(), "")
        self.assertFalse(self.refund_folder.exists())

    def test_refund_is_admin_only_even_with_explicit_staff_grant(self):
        self.payload["views"]["analyst"]["workflows"] = ["refund_review"]
        self.write_policy()
        window = self.open_app("STAFF")
        self.assertEqual(window.visible_workflows, ())
        with patch.object(QMessageBox, "warning"):
            window.show_workflow(get_workflow("refund_review"))
        self.assertFalse(isinstance(window.current_page, WorkflowDetailPage))

    def test_staff_recon_offers_only_manual_files(self):
        self.payload["views"]["analyst"]["workflows"] = ["textbook_recon_manual"]
        self.write_policy()
        window = self.open_app("STAFF")
        self.assertEqual([item.name for item in window.visible_workflows], ["Textbook Recon"])
        window.show_workflow(window.visible_workflows[0])
        page = window.current_page
        self.assertEqual(page.recon_source.count(), 1)
        self.assertEqual(page.recon_source.currentData(), "manual")
        self.assertFalse(page.inputs["frst_file"].isHidden())
        self.assertFalse(page.inputs["book_file"].isHidden())
        self.assertTrue(page.production_warning.isHidden())

    def test_grad_contract_sponsor_sees_1305_uploads_only(self):
        self.payload["views"]["Grad Contract Sponsor"] = {"workflows": ["graduate_contract_recon"]}
        self.payload["users"]["STAFF"]["view"] = "Grad Contract Sponsor"
        self.write_policy()
        window = self.open_app("STAFF")
        self.assertEqual([item.workflow_id for item in window.visible_workflows], ["graduate_contract_recon"])
        window.show_workflow(window.visible_workflows[0])
        page = window.current_page
        self.assertEqual(page.recon_source.count(), 1)
        self.assertEqual(page.recon_source.currentData(), "manual")
        self.assertEqual(page.recon_source.accessibleName(), "Insights Report")
        self.assertEqual(page.inputs["banner_file"].accessibleName(),
                         "Banner Activity by Date & Detail Code download")
        banner_label = next(label for label in page.findChildren(QLabel)
                            if label.buddy() is page.inputs["banner_file"].editor)
        self.assertEqual(banner_label.text(), "Banner Activity by Date && Detail Code download")
        self.assertFalse(page.inputs["banner_file"].isHidden())
        self.assertEqual(page.inputs["detail_codes"].text(), "TPDT, TPLE, Z0LE")
        self.assertEqual(page.inputs["workday_file"].accessibleName(), "Trial Balance (1305)")
        self.assertEqual(page.inputs["worktag_file"].accessibleName(), "Find Journal Lines (Previously used worktags)")
        self.assertFalse(page.inputs["worktag_file"].isHidden())
        self.assertEqual(page.mode.count(), 0)
        self.assertTrue(page.inputs["start_date"].calendarPopup())
        for key in ("start_date", "end_date", "detail_codes"):
            self.assertTrue(page.inputs[key].isHidden())
        self.assertEqual(page.inputs["workday_file"].parentWidget(), page.inputs["worktag_file"].parentWidget())
        self.assertEqual(page.inputs["workday_file"].parentWidget().objectName(), "workdayInputs")
        self.assertEqual(page.inputs["banner_file"].parentWidget().objectName(), "bannerInputs")
        self.assertTrue(page.production_warning.isHidden())
        banner = self.root / "banner.csv"
        banner.touch()
        page.inputs["banner_file"].setText(str(banner))
        with self.assertRaisesRegex(ValueError, r"Trial Balance \(1305\) is required"):
            page._parse_parameters()
        for key in ("workday_file", "worktag_file"):
            paths = tuple(self.root / f"{key}_{year}.csv" for year in (2025, 2026))
            for path in paths:
                path.touch()
            with patch("app.gui.services.drag_drop.QFileDialog.getOpenFileNames",
                       return_value=([str(path) for path in paths], "")):
                page.inputs[key]._browse()
            self.assertEqual(page._parse_parameters()[key], paths)

    def test_1305_report_settings_buttons_open_the_matching_workday_filters(self):
        window = self.open_app()
        window.show_workflow(get_workflow("graduate_contract_recon"))
        page = window.current_page
        expected_settings = {
            "Report settings for Trial Balance (1305)": (
                ("Company", "Colorado School of Mines"),
                ("Ledger", "Actuals"),
                ("Book", "Common Book"),
                ("Year", "The year being reconciled"),
                ("Ledger Account/Summary", "1305:Graduate Contract Receivable"),
                ("Translation Currency", "USD"),
            ),
            "Report settings for Find Journal Lines (Previously used worktags)": (
                ("Company", "Colorado School of Mines"),
                ("Year", "The year being reconciled"),
                ("Period", "The period(s) being reconciled"),
                ("Ledgers", "1631E:Graduate RA TA Tuition Account Fringe\n5893E:Fellowships"),
            ),
        }
        buttons = {control.accessibleName(): control for control in page.findChildren(QPushButton)
                   if control.text() == "Report settings…"}
        self.assertEqual(buttons.keys(), expected_settings.keys())
        shown = {}

        def inspect_dialog():
            dialog = QApplication.activeModalWidget()
            try:
                form = dialog.findChild(QFormLayout)
                shown[dialog.windowTitle()] = tuple(
                    (form.itemAt(row, QFormLayout.ItemRole.LabelRole).widget().text(),
                     form.itemAt(row, QFormLayout.ItemRole.FieldRole).widget().text())
                    for row in range(form.rowCount())
                )
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Close).click()
            finally:
                if dialog.isVisible():
                    dialog.reject()

        for control in buttons.values():
            QTimer.singleShot(0, inspect_dialog)
            control.click()
        self.assertEqual(shown, expected_settings)
        self.assertEqual(page.inputs["workday_file"].text(), "")
        self.assertEqual(page.inputs["worktag_file"].text(), "")

    def test_admin_1305_offers_upload_and_prod_without_optional_banner_file(self):
        window = self.open_app()
        window.show_workflow(get_workflow("graduate_contract_recon"))
        page = window.current_page
        self.assertEqual(page.inputs["detail_codes"].text(), "TPDT, TPLE, Z0LE")
        self.assertFalse(page.inputs["detail_codes"].isReadOnly())
        self.assertEqual(page.recon_source.count(), 2)
        for key in ("start_date", "end_date", "detail_codes"):
            self.assertTrue(page.inputs[key].isHidden())
        page.recon_source.setCurrentIndex(page.recon_source.findData("sql"))
        for key in ("start_date", "end_date", "detail_codes"):
            self.assertFalse(page.inputs[key].isHidden())
        self.assertTrue(page.inputs["banner_file"].isHidden())
        self.assertFalse(page.inputs["workday_file"].isHidden())
        self.assertFalse(page.inputs["worktag_file"].isHidden())
        self.assertFalse(page.production_warning.isHidden())
        wd = self.root / "synthetic_wd.xlsx"; wd.touch()
        page.inputs["workday_file"].setText(str(wd))
        self.assertEqual(page._parse_parameters()["detail_codes"], "TPDT, TPLE, Z0LE")
        self.assertEqual(page._parse_parameters()["worktag_file"], ())
        tags = self.root / "synthetic_tags.xlsx"; tags.touch()
        page.inputs["worktag_file"].setText(str(tags))
        self.assertEqual(page._parse_parameters()["worktag_file"], (tags,))
        page.inputs["detail_codes"].setText("TPDT")
        values = page._parse_parameters()
        self.assertEqual(values["detail_codes"], "TPDT")
        page.inputs["detail_codes"].setText("TPLE, Z0LE, SYN1")
        self.assertEqual(page._parse_parameters()["detail_codes"], "TPLE, Z0LE, SYN1")
        self.assertEqual(values["banner_source"], "sql")
        self.assertNotIn("banner_file", values)
        self.assertRegex(values["start_date"], r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
        page.recon_source.setCurrentIndex(page.recon_source.findData("manual"))
        for key in ("start_date", "end_date", "detail_codes"):
            self.assertTrue(page.inputs[key].isHidden())
        self.assertFalse(page.inputs["banner_file"].isHidden())
        bn = self.root / "synthetic_banner.xlsx"; bn.touch()
        page.inputs["banner_file"].editor.setText(str(bn))
        page.inputs["detail_codes"].setText("")
        manual_values = page._parse_parameters()
        for key in ("start_date", "end_date", "detail_codes"):
            self.assertNotIn(key, manual_values)

    def test_wf_staff_has_one_insights_upload_and_separate_batch_agency_section(self):
        self.payload['views']['analyst']['workflows'] = ['wf_mines_balance_recon']
        self.write_policy()
        window = self.open_app('STAFF')
        window.show_workflow(get_workflow('wf_mines_balance_recon'))
        page = window.current_page
        self.assertEqual(page.recon_source.count(), 1)
        self.assertEqual(page.mode.count(), 0)
        self.assertFalse(page.inputs['banner_file'].isHidden())
        self.assertNotIn('detail_codes', page.inputs)
        self.assertNotIn('submission_percentage', page.inputs)
        self.assertEqual(page.inputs['banner_file'].parentWidget().objectName(), 'bannerInputs')
        self.assertEqual(page.inputs['wf_files'].parentWidget().objectName(), 'wfInputs')
        paths = [self.root / f'synthetic_wf_{index}.xlsx' for index in range(3)]
        for path in paths:
            path.touch()
        batch = page.inputs['wf_files']
        self.assertTrue(batch.accept_paths(tuple(paths[:2])))
        self.assertTrue(batch.accept_paths(tuple(paths[1:])))
        for key in ('banner_file',):
            path = self.root / f'{key}.xlsx'
            path.touch()
            page.inputs[key].setText(str(path))
        parameters = page._parse_parameters()
        self.assertEqual(parameters['wf_files'], tuple(paths))
        self.assertEqual(parameters['banner_source'], 'manual')
        self.assertEqual(parameters['output_file'].parents[2], self.wf_quarterly_recon)
        self.assertNotIn('detail_codes', parameters)

    def test_wf_admin_queries_combined_report_but_keeps_agency_upload_and_prod_review(self):
        window = self.open_app()
        window.show_workflow(get_workflow('wf_mines_balance_recon'))
        page = window.current_page
        self.assertEqual(page.recon_source.count(), 2)
        page.recon_source.setCurrentIndex(page.recon_source.findData('sql'))
        self.assertTrue(page.inputs['banner_file'].isHidden())
        self.assertNotIn('submission_percentage', page.inputs)
        self.assertFalse(page.inputs['wf_files'].isHidden())
        self.assertFalse(page.production_warning.isHidden())
        wf = self.root / 'agency.xlsx'
        wf.touch()
        page.inputs['wf_files'].setText(str(wf))
        parameters = page._parse_parameters()
        self.assertNotIn('banner_file', parameters)
        self.assertNotIn('submission_percentage', parameters)
        captured = []
        with patch.object(page, '_confirm', side_effect=lambda context: captured.append(context) or False):
            page._run()
        self.assertEqual(captured[0].mode, WorkflowMode.PRODUCTION)
        self.assertEqual(captured[0].parameters['output_file'].parents[2], self.wf_quarterly_recon)
        page.recon_source.setCurrentIndex(page.recon_source.findData('manual'))
        self.assertFalse(page.inputs['banner_file'].isHidden())
        self.assertNotIn('detail_codes', page.inputs)

    def test_admin_trends_matches_banner_output_blocks_and_source_switching(self):
        window = self.open_app()
        window.show_workflow(get_workflow("trends"))
        page = window.current_page
        self.assertNotIn("workday_file", page.inputs)
        self.assertNotIn("worktag_file", page.inputs)
        self.assertEqual(page.inputs["banner_file"].parentWidget().objectName(), "bannerInputs")
        self.assertEqual(page.inputs["output_file"].parentWidget().objectName(), "workflowOutputs")
        self.assertEqual(page.recon_source.count(), 2)
        self.assertEqual(page.recon_source.currentData(), "manual")
        self.assertTrue(page.production_warning.isHidden())
        annual = self.root / "TGIACCD_fy2026.xlsx"; annual.touch()
        page.inputs["banner_file"].setText(str(annual))
        self.assertNotIn("detail_codes_file", page.inputs)
        manual = page._parse_parameters()
        self.assertEqual(manual["banner_file"], (annual,))
        self.assertNotIn("first_fiscal_year", manual)
        for key in ("first_fiscal_year", "last_fiscal_year"):
            self.assertIsInstance(page.inputs[key], QSpinBox)
            self.assertTrue(page.inputs[key].isHidden())
        page.recon_source.setCurrentIndex(page.recon_source.findData("sql"))
        self.assertTrue(page.inputs["banner_file"].isHidden())
        self.assertFalse(page.production_warning.isHidden())
        year = page.inputs["first_fiscal_year"]
        self.assertFalse(year.isHidden())
        year.setValue(2024); year.stepUp()
        self.assertEqual(year.value(), 2025)
        year.lineEdit().setText("2023"); year.interpretText()
        self.assertEqual(year.value(), 2023)
        year.setFocus()
        wheel = QWheelEvent(QPointF(year.rect().center()),
                            QPointF(year.mapToGlobal(year.rect().center())),
                            QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
        QApplication.sendEvent(year, wheel)
        self.assertEqual(year.value(), 2024)
        parsed = page._parse_parameters()
        self.assertEqual(parsed["first_fiscal_year"], 2024)
        self.assertNotIn("banner_file", parsed)
        contexts = []
        page._confirm = lambda context: contexts.append(context) or False
        page._run()
        self.assertEqual(contexts[0].mode, WorkflowMode.PRODUCTION)
        page.recon_source.setCurrentIndex(page.recon_source.findData("manual"))
        page._run()
        self.assertIsNone(contexts[1].mode)
        results = queue.Queue()
        page._confirm = lambda context: True
        with patch.object(window.executor, "run_async", return_value=results):
            page._run()
        self.assertFalse(page.form.isEnabled())
        self.assertFalse(page.run_button.isEnabled())
        self.assertFalse(page.back_button.isEnabled())
        self.assertFalse(page.recon_source.isEnabled())
        self.assertFalse(year.isEnabled())
        results.put(WorkflowResult(True, "Done", output_path=self.root / "result.xlsx"))
        page._poll_result()
        self.assertTrue(page.form.isEnabled())
        self.assertTrue(page.run_button.isEnabled())

    def test_staff_view_and_missing_policy_fail_closed(self):
        window = self.open_app("STAFF")
        self.assertTrue(window.access_button.isHidden())
        self.assertTrue(window.connections_button.isHidden())
        self.assertEqual(window.visible_workflows, ())
        window.show_access_management()
        self.assertTrue(window.access_button.isHidden())
        self.policy.unlink()
        window.show_home()
        self.assertEqual(window.visible_workflows, ())
        self.assertIsNotNone(window.access_error)

    def test_connections_are_admin_only_and_recheck_revocation(self):
        window = self.open_app()
        self.assertFalse(window.connections_button.isHidden())
        window.show_connections()
        page = window.current_page
        self.assertEqual(page.mode.currentData(), "TEST")
        self.payload["users"]["OWNER"]["active"] = False
        self.write_policy()
        with patch.object(window.executor, "run_async") as run:
            page._run("connect")
        run.assert_not_called()
        self.assertTrue(window.connections_button.isHidden())

    def _open_learned_makers(self, window):
        from app.gui.pages.learned_makers import LearnedMakersDialog

        snapshot = self.policy.parent / f"check_makers.{'a' * 32}.json"
        snapshot.write_text(json.dumps({"version": 1, "corrections": [
            {"detected": "n0rth shore llc", "approved": "North Shroe LLC"},
            {"detected": "example dental", "approved": "Example Dental Inc"},
        ]}), encoding="utf-8")
        window.show_workflow(get_workflow("check_scan_review"))
        manage, = [button for button in window.current_page.findChildren(QPushButton)
                   if button.text() == "Manage learned makers"]
        opened = []
        with patch.object(LearnedMakersDialog, "exec", lambda dialog: opened.append(dialog)):
            manage.click()
        dialog, = opened
        self.assertEqual(dialog.table.rowCount(), 2)
        return dialog

    def test_check_admin_can_filter_edit_delete_and_restore_learned_makers(self):
        dialog = self._open_learned_makers(self.open_app())
        table = dialog.table

        def matching_rows():
            return [row for row in range(table.rowCount()) if not table.isRowHidden(row)]

        dialog.search.setText("N0RTH")
        row, = matching_rows()
        self.assertEqual(table.item(row, 1).text(), "North Shroe LLC")
        table.setCurrentCell(row, 1)
        with patch.object(QInputDialog, "getText", return_value=("North Shore LLC", True)):
            dialog.edit_button.click()
        row, = matching_rows()
        self.assertEqual(table.item(row, 2).text(), "North Shore LLC")
        table.setCurrentCell(row, 1)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as prompt:
            dialog.delete_button.click()
        self.assertEqual(prompt.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertEqual(matching_rows(), [row])
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog.delete_button.click()
            self.assertEqual(matching_rows(), [])
            dialog.show_deleted.setChecked(True)
            row, = matching_rows()
            table.setCurrentCell(row, 1)
            dialog.restore_button.click()
        dialog.show_deleted.setChecked(False)
        row, = matching_rows()
        self.assertEqual(table.item(row, 1).text(), "North Shroe LLC")
        dialog.close()

    def test_cashier_workflow_grant_does_not_allow_maker_management_after_demotion(self):
        self.payload["users"]["STAFF"]["view"] = "administrator"
        self.payload["views"]["cashier"]["workflows"] = ["check_scan_review"]
        self.write_policy()
        window = self.open_app("STAFF")
        dialog = self._open_learned_makers(window)
        dialog.table.setCurrentCell(0, 1)
        self.payload["users"]["STAFF"]["view"] = "cashier"
        self.write_policy()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            dialog.delete_button.click()
        self.assertTrue(dialog.error.text())
        dialog.close()
        window.show_workflow(get_workflow("check_scan_review"))
        self.assertIsInstance(window.current_page, WorkflowDetailPage)
        self.assertFalse(any(button.text() == "Manage learned makers"
                             for button in window.current_page.findChildren(QPushButton)))

    def test_revocation_is_checked_before_opening_workflow(self):
        window = self.open_app()
        self.payload["users"]["OWNER"]["active"] = False
        self.payload["users"]["STAFF"]["view"] = "administrator"
        self.write_policy()
        with patch.object(QMessageBox, "warning"):
            window.show_workflow(get_workflow("refund_review"))
        self.assertEqual(window.visible_workflows, ())
        self.assertTrue(window.access_button.isHidden())

    def test_profile_form_requires_explicit_view_and_preserves_login(self):
        configuration = load_access_configuration(self.policy)
        dialog = ProfileDialog(None, configuration)
        dialog.login.setText("NEW")
        dialog.name.setText("New Person")
        dialog.title.setText("Cashier")
        dialog._validate()
        self.assertIsNone(dialog.result_profile)
        dialog.view.setCurrentIndex(dialog.view.findData("cashier"))
        dialog._validate()
        self.assertEqual(dialog.result_profile.view, "cashier")
        edit = ProfileDialog(None, configuration, configuration.profile_for_login("OWNER"))
        self.assertTrue(edit.login.isReadOnly())
        dialog.close()
        edit.close()

    def test_admin_save_and_revoke_use_existing_policy_service(self):
        window = self.open_app()
        window.show_access_management()
        page = window.current_page
        users = dict(page.configuration.users)
        users["staff"] = replace(users["staff"], view="cashier", active=False)
        self.assertTrue(page._save(replace(page.configuration, users=users)))
        saved = load_access_configuration(self.policy)
        self.assertIsNone(saved.profile_for_login("STAFF"))
        self.assertEqual(saved.raw_profile_for_login("STAFF").view, "cashier")
        self.assertTrue(self.policy.with_name(".policy.backup.json").exists())

    def test_permissions_dialog_changes_only_selected_view(self):
        window = self.open_app()
        window.show_access_management()
        page = window.current_page

        def edit():
            dialog = QApplication.activeModalWidget()
            combo = dialog.findChild(QComboBox)
            combo.setCurrentIndex(combo.findData("analyst"))
            next(check for check in dialog.findChildren(QCheckBox)
                     if check.text() == "Student Testing Population").setChecked(True)
            controls = dialog.findChild(QDialogButtonBox)
            controls.button(QDialogButtonBox.StandardButton.Save).click()

        QTimer.singleShot(0, edit)
        page._edit_view()
        saved = load_access_configuration(self.policy)
        self.assertEqual(saved.workflows_by_view["analyst"], frozenset({"population_testing"}))
        self.assertEqual(saved.workflows_by_view["cashier"], frozenset())
        self.assertEqual(saved.workflows_by_view["administrator"], frozenset({"*"}))

    def test_owner_password_dialog_writes_verifier_and_blocks_unapproved_edits(self):
        window = self.open_app()
        window.show_access_management()
        page = window.current_page

        def set_password():
            dialog = QApplication.activeModalWidget()
            fields = dialog.findChildren(QLineEdit)
            # With no current password, only new/confirm fields are in the dialog.
            for field in fields:
                field.setText("synthetic-owner-secret")
            dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()

        QTimer.singleShot(0, set_password)
        page._set_owner_password()
        self.assertIsNotNone(load_access_configuration(self.policy).owner_protection)
        self.assertNotIn("synthetic-owner-secret", self.policy.read_text())
        users = dict(page.configuration.users)
        users["owner"] = replace(users["owner"], job_title="Updated title")
        with patch.object(QMessageBox, "warning"):
            self.assertFalse(page._save(replace(page.configuration, users=users)))
        self.assertEqual(load_access_configuration(self.policy).users["owner"].job_title, "Manager")

    def test_view_rules_preserve_assignments_and_reject_invalid_changes(self):
        configuration = load_access_configuration(self.policy)
        added = add_view(configuration, "  Accounting Manager  ")
        self.assertEqual(added.workflows_by_view["accounting manager"], frozenset())
        for name in ("", "  ", "ANALYST", "Administrator", "Bad\nName"):
            with self.assertRaises(AccessConfigurationError):
                add_view(configuration, name)
        renamed = rename_view(configuration, "analyst", "AR Specialist")
        self.assertEqual(renamed.users["staff"].view, "ar specialist")
        self.assertEqual(renamed.users["staff"].job_title, "Analyst")
        revoked_users = dict(configuration.users)
        revoked_users["staff"] = replace(revoked_users["staff"], active=False)
        with self.assertRaises(AccessConfigurationError):
            remove_view(replace(configuration, users=revoked_users), "analyst")
        for operation in (lambda: rename_view(configuration, "administrator", "Boss"),
                          lambda: remove_view(configuration, "administrator"),
                          lambda: rename_view(configuration, "analyst", "cashier")):
            with self.assertRaises(AccessConfigurationError):
                operation()
        self.assertNotIn("accounting manager", remove_view(added, "accounting manager").workflows_by_view)

    def test_admin_can_create_rename_and_remove_views_from_dialog(self):
        # A second administrator can manage views without the owner's password.
        self.payload["users"]["DELEGATE"] = {
            "displayName": "Example Delegate", "jobTitle": "Bursar", "view": "administrator"
        }
        self.write_policy()
        window = self.open_app("DELEGATE")
        window.show_access_management()
        page = window.current_page

        def edit():
            dialog = QApplication.activeModalWidget()
            try:
                buttons = {widget.text(): widget for widget in dialog.findChildren(QPushButton)}
                combo = dialog.findChild(QComboBox)
                with patch.object(QInputDialog, "getText", return_value=("Collections", True)):
                    buttons["Add view"].click()
                self.assertEqual(combo.currentData(), "collections")
                self.assertTrue(all(not check.isChecked() for check in dialog.findChildren(QCheckBox)))
                next(check for check in dialog.findChildren(QCheckBox)
                     if check.text() == "Student Testing Population").setChecked(True)
                combo.setCurrentIndex(combo.findData("analyst"))
                with patch.object(QInputDialog, "getText", return_value=("AR Specialist", True)):
                    buttons["Rename view"].click()
                combo.setCurrentIndex(combo.findData("cashier"))
                with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                    buttons["Remove view"].click()
                dialog.findChild(QDialogButtonBox).button(QDialogButtonBox.StandardButton.Save).click()
            finally:
                dialog.reject()

        QTimer.singleShot(0, edit)
        page._edit_view()
        saved = load_access_configuration(self.policy)
        self.assertEqual(saved.workflows_by_view["collections"], frozenset({"population_testing"}))
        self.assertEqual(saved.users["staff"].view, "ar specialist")
        self.assertNotIn("analyst", saved.workflows_by_view)
        self.assertNotIn("cashier", saved.workflows_by_view)
        self.assertEqual(saved.workflows_by_view["administrator"], frozenset({"*"}))
        profile = ProfileDialog(None, saved)
        self.assertGreaterEqual(profile.view.findData("collections"), 0)
        profile.close()

    def test_cancel_view_changes_does_not_write_policy(self):
        window = self.open_app()
        window.show_access_management()
        original = self.policy.read_bytes()

        def edit():
            dialog = QApplication.activeModalWidget()
            try:
                add = next(widget for widget in dialog.findChildren(QPushButton) if widget.text() == "Add view")
                with patch.object(QInputDialog, "getText", return_value=("Temporary", True)):
                    add.click()
            finally:
                dialog.reject()

        QTimer.singleShot(0, edit)
        window.current_page._edit_view()
        self.assertEqual(self.policy.read_bytes(), original)

    def test_native_drop_with_spaces_accumulates_without_duplicates(self):
        source = self.root / "file with spaces.csv"
        source.touch()
        field = FileInput(ParameterDefinition("files", "Files", ParameterKind.MULTI_INPUT_FILE))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(source))])
        event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        field.dropEvent(event)
        self.assertTrue(event.isAccepted())
        field.accept_paths((source,))
        self.assertEqual(field.text(), str(source))
        self.assertFalse(field.accept_paths((self.root,)))
        self.assertEqual(field.text(), str(source))
        single = FileInput(ParameterDefinition("file", "File", ParameterKind.INPUT_FILE))
        self.assertFalse(single.accept_paths((source, source)))
        self.assertEqual(single.text(), "")
        field.close()
        single.close()

    def test_directory_picker_accepts_one_folder_and_preserves_selection_on_cancel_or_bad_drop(self):
        folder = self.root / "Restricted files"
        folder.mkdir()
        field = FileInput(ParameterDefinition("directory", "Output folder", ParameterKind.DIRECTORY))
        self.addCleanup(field.close)
        with patch("app.gui.services.drag_drop.QFileDialog.getExistingDirectory",
                   side_effect=[str(folder), ""]) as browse:
            field._browse()
            self.assertEqual(field.text(), str(folder))
            field._browse()
            browse.assert_called_with(field, "Output folder", str(folder))
            self.assertEqual(field.text(), str(folder))
        for bad_drop in ((), (self.policy,), (folder, self.root), (Path("."),)):
            with self.subTest(paths=bad_drop):
                self.assertFalse(field.accept_paths(bad_drop))
                self.assertEqual(field.text(), str(folder))
        mime = QMimeData()
        mime.setUrls([QUrl.fromLocalFile(str(self.root))])
        event = QDropEvent(QPointF(10, 10), Qt.DropAction.CopyAction, mime,
                           Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        field.dropEvent(event)
        self.assertTrue(event.isAccepted())
        self.assertEqual(field.text(), str(self.root))
        self.assertTrue(field.error.isHidden())

    def test_directory_parameter_requires_an_existing_absolute_folder(self):
        folder = self.root / "Restricted files"
        folder.mkdir()
        parameter = ParameterDefinition("directory", "Output folder", ParameterKind.DIRECTORY)
        self.assertEqual(parse_parameters((parameter,), {"directory": f'"{folder}"'}), {"directory": folder})
        for path in ("", ".", str(self.policy), str(folder / "missing")):
            with self.subTest(path=path), self.assertRaises(ValueError):
                parse_parameters((parameter,), {"directory": path})
        self.assertEqual(parse_parameters((replace(parameter, required=False),), {"directory": ""}),
                         {"directory": None})

    def test_existing_parameter_validation_preserved(self):
        percent = ParameterDefinition("p", "Percent", ParameterKind.PERCENT, minimum=1, maximum=100)
        names = ParameterDefinition("n", "Names", ParameterKind.NAME_LIST)
        self.assertEqual(parse_parameters((percent, names), {"p": "25", "n": "One, Two\nThree"}),
                         {"p": 25.0, "n": ("One", "Two", "Three")})
        for value in ("nan", "inf", "101", "0"):
            with self.assertRaises(ValueError):
                parse_parameters((percent,), {"p": value})
        with self.assertRaises(ValueError):
            parse_parameters((names,), {"n": "One\nOne"})

    def test_textbook_workflow_shows_only_sftp_term_input(self):
        window = self.open_app()
        window.show_workflow(get_workflow("textbook_brokers"))
        page = window.current_page
        self.assertEqual(set(page.inputs), {"term_code"})
        self.assertIn("SFTP", page.definition.description)

    def test_textbook_preparation_prompts_and_selects_archive_for_same_term(self):
        window = self.open_app()
        window.show_workflow(get_workflow("textbook_brokers"))
        page = window.current_page
        results = queue.Queue()
        with patch.object(page, "_confirm", return_value=True), patch.object(window.executor, "run_async", return_value=results) as run:
            page.inputs["term_code"].setText("202680")
            page._run()
        self.assertEqual(run.call_args.args[1].parameters["step"], "prepare")
        self.assertFalse(page.form.isEnabled())
        results.put(WorkflowResult(True, "Prepared", self.root / "TSPLOAD.csv"))
        with patch.object(QMessageBox, "information") as prompt:
            page._poll_result()
        prompt.assert_called_once()
        self.assertIn("Complete TSPLOAD", prompt.call_args.args[2])
        self.assertEqual(page.textbook_step.currentData(), "archive")
        self.assertEqual(page.inputs["term_code"].text(), "202680")
        self.assertTrue(page.form.isEnabled())
        self.assertIsNone(page.result_queue)

    def test_textbook_no_pending_or_failure_does_not_offer_archive(self):
        window = self.open_app()
        window.show_workflow(get_workflow("textbook_brokers"))
        page = window.current_page
        for result in (WorkflowResult(True, "No pending files"), WorkflowResult(False, "Failed")):
            page.active_context = WorkflowContext("textbook_brokers", {"term_code": "202680", "step": "prepare"})
            page.result_queue = queue.Queue()
            page.result_queue.put(result)
            with patch.object(QMessageBox, "information") as prompt, patch.object(QMessageBox, "warning"):
                page._poll_result()
            prompt.assert_not_called()
            self.assertEqual(page.textbook_step.currentData(), "prepare")

    def test_textbook_archive_confirmation_defaults_to_no_and_cancel_never_runs(self):
        window = self.open_app()
        window.show_workflow(get_workflow("textbook_brokers"))
        page = window.current_page
        page.textbook_step.setCurrentIndex(page.textbook_step.findData("archive"))
        with patch.object(page, "_confirm", return_value=True), patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No) as prompt, patch.object(window.executor, "run_async") as run:
            page._run()
        self.assertEqual(prompt.call_args.args[-1], QMessageBox.StandardButton.No)
        self.assertIn("completed TSPLOAD", prompt.call_args.args[2])
        run.assert_not_called()
        self.assertIsNone(page.result_queue)

    def test_textbook_archive_sends_confirmation_and_rechecks_access(self):
        window = self.open_app()
        window.show_workflow(get_workflow("textbook_brokers"))
        page = window.current_page
        page.inputs["term_code"].setText("202680")
        page.textbook_step.setCurrentIndex(page.textbook_step.findData("archive"))
        for authorized in (False, True):
            with patch.object(page, "_confirm", return_value=True), patch.object(page, "authorize", side_effect=[True, authorized]), patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), patch.object(window.executor, "run_async", return_value=queue.Queue()) as run:
                page._run()
            if not authorized:
                run.assert_not_called()
            else:
                context = run.call_args.args[1]
                self.assertEqual(context.parameters["term_code"], "202680")
                self.assertIs(context.parameters["banner_upload_confirmed"], True)
                page.result_queue.put(WorkflowResult(True, "Archived", self.root / "uploaded.csv"))
                with patch.object(QMessageBox, "information") as prompt:
                    page._poll_result()
                prompt.assert_not_called()
        self.assertIsNone(page.result_queue)

    def test_production_defaults_to_test_and_cancel_does_not_run(self):
        definition = WorkflowDefinition("modes", "Modes", "Example", "Testing",
                                        lambda _: WorkflowResult(True, "Done"),
                                        supported_modes=(WorkflowMode.PRODUCTION, WorkflowMode.TEST))
        executor = WorkflowExecutor(logging.getLogger("test"), self.root / "log.txt")
        page = WorkflowDetailPage(None, definition, executor, lambda: None)
        self.assertEqual(page.mode.currentData(), "TEST")
        page.mode.setCurrentIndex(page.mode.findData("PROD"))
        self.assertFalse(page.production_warning.isHidden())
        with patch.object(page, "_confirm", return_value=False) as confirmation:
            page._run()
        self.assertEqual(confirmation.call_args.args[0].mode, WorkflowMode.PRODUCTION)
        self.assertFalse(executor.is_running)
        self.assertIsNone(page.result_queue)
        page.close()

    def start_synthetic_refund(self):
        window = self.open_app()
        window.show_workflow(get_workflow("refund_review"))
        page = window.current_page
        page.refund_source.setCurrentIndex(page.refund_source.findData("sql"))
        results = queue.Queue()
        self.assertTrue(page.cancel_button.isHidden())
        with patch.object(page, "_confirm", return_value=True), patch.object(window.executor, "run_async", return_value=results):
            page._run()
        return window, page, results

    def test_refund_cancel_returns_navigation_without_error_dialog(self):
        window, page, results = self.start_synthetic_refund()
        self.assertFalse(page.cancel_button.isHidden())
        self.assertFalse(page.back_button.isEnabled())
        with patch.object(window.executor, "cancel", return_value=True) as cancel:
            QTest.mouseClick(page.cancel_button, Qt.MouseButton.LeftButton)
        cancel.assert_called_once()
        self.assertFalse(page.cancel_button.isEnabled())
        self.assertIn("Cancelling", page.status_label.text())
        results.put(WorkflowResult(False, "Workflow cancelled. No output was published.", cancelled=True))
        with patch.object(QMessageBox, "warning") as warning:
            page._poll_result()
        warning.assert_not_called()
        self.assertFalse(window._busy)
        self.assertTrue(page.cancel_button.isHidden())
        self.assertTrue(page.back_button.isEnabled())
        self.assertTrue(page.form.isEnabled())
        self.assertTrue(page.output_button.isHidden())
        self.assertIn("Cancelled", page.status_label.text())
        window.show_home()
        self.assertIsNot(window.current_page, page)

    def test_refund_close_can_cancel_and_close_after_result(self):
        window, page, results = self.start_synthetic_refund()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), patch.object(window.executor, "cancel", return_value=True) as cancel:
            self.assertFalse(window.close())
        cancel.assert_called_once()
        self.assertTrue(window._close_after_cancel)
        results.put(WorkflowResult(False, "Cancelled", cancelled=True))
        page._poll_result()
        self.qt.processEvents()
        self.assertFalse(window.isVisible())

    def test_refund_close_decline_leaves_run_active(self):
        window, page, results = self.start_synthetic_refund()
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No), patch.object(window.executor, "cancel") as cancel:
            self.assertFalse(window.close())
        cancel.assert_not_called()
        self.assertFalse(window._close_after_cancel)
        self.assertTrue(window._busy)
        results.put(WorkflowResult(False, "Cancelled", cancelled=True))
        page._poll_result()

    def test_refund_close_when_run_finishes_during_confirmation(self):
        window, page, results = self.start_synthetic_refund()

        def finish_while_prompt_is_open(*args, **kwargs):
            results.put(WorkflowResult(True, "Done", self.root / "review.xlsx"))
            page._poll_result()
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=finish_while_prompt_is_open), patch.object(window.executor, "cancel") as cancel:
            self.assertFalse(window.close())
        cancel.assert_not_called()
        self.qt.processEvents()
        self.assertFalse(window.isVisible())

    def test_shared_progress_tracks_any_workflow_and_stops_on_success(self):
        window = self.open_app()
        window.show_workflow(get_workflow("setup_report_watcher"))
        page = window.current_page
        results = queue.Queue()
        with patch.object(page, "_confirm", return_value=True), patch.object(window.executor, "run_async", return_value=results):
            page._run()
        self.assertFalse(page.progress.isHidden())
        self.assertEqual(page.progress.bar.maximum(), 0)
        with patch.object(WorkflowExecutor, "progress_snapshot", new_callable=PropertyMock, return_value=ProgressUpdate("Registering tasks", 2, 5)):
            page._poll_result()
        self.assertEqual(page.progress.bar.value(), 40)
        self.assertIn("2 of 5 completed", page.progress.stage_label.text())
        self.assertIn("Registering tasks", page.progress.stage_label.accessibleName())
        self.assertIn("2 of 5", page.progress.bar.accessibleDescription())
        self.assertEqual(page.progress.bar.focusPolicy(), Qt.FocusPolicy.StrongFocus)
        results.put(WorkflowResult(True, "Done"))
        page._poll_result()
        self.assertEqual(page.progress.bar.value(), 100)
        self.assertEqual(page.progress.stage_label.text(), "Completed")
        self.assertFalse(page.timer.isActive())

    def test_progress_elapsed_time_and_stop_do_not_claim_completion(self):
        widget = WorkflowProgressWidget()
        self.addCleanup(widget.close)
        with patch("app.gui.progress.monotonic", return_value=100):
            widget.start()
        with patch("app.gui.progress.monotonic", return_value=161):
            widget.refresh(ProgressUpdate("Reading accounts", 1, 4))
            self.assertEqual(widget.time_label.text(), "Elapsed: 01:01")
            widget.finish(success=False, cancelled=True)
        self.assertEqual(widget.bar.value(), 25)
        self.assertIn("Cancelled during: Reading accounts", widget.stage_label.text())
        with patch("app.gui.progress.monotonic", return_value=200):
            widget.start()
            widget.finish(success=False, cancelled=False)
        self.assertEqual(widget.bar.maximum(), 100)
        self.assertEqual(widget.bar.value(), 0)
        self.assertIn("Stopped", widget.stage_label.text())

    def test_updates_are_available_to_staff_and_restart_blocks_workflows(self):
        from app.gui.pages.updates import UpdatesPage
        from app.gui.services.updates import InstalledRevision, RepositoryUpdater, UpdatePlan

        with patch.object(RepositoryUpdater, "installed_revision", return_value=InstalledRevision("main", "a" * 12)):
            window = self.open_app("STAFF")
        self.assertFalse(window.updates_button.isHidden())
        with patch("app.gui.services.updates.get_current_login", return_value="STAFF"):
            window.show_updates()
        page = window.current_page
        self.assertIsInstance(page, UpdatesPage)
        self.assertTrue(page.branch_controls.isHidden())
        self.assertTrue(page.refresh_button.isHidden())
        self.assertIn("main", page.branch_label.text())
        self.assertTrue(page.check_button.isEnabled())
        plan = UpdatePlan(self.root, "main", "origin", "refs/remotes/origin/main",
                          "a" * 40, "b" * 40, 1, True)
        page.result_queue = queue.Queue()
        page.result_queue.put((plan, None))
        page.installing = False
        window._set_busy(True)
        with patch.object(QMessageBox, "warning"):
            self.assertFalse(window.close())
        page._poll()
        self.assertTrue(page.install_button.isEnabled())
        self.assertIn("Setup must be run again", page.status.text())
        page.result_queue = queue.Queue()
        page.result_queue.put((plan, None))
        page.installing = True
        window._set_busy(True)
        page._poll()
        self.assertTrue(window._restart_required)
        self.assertFalse(window.home_button.isEnabled())
        self.assertFalse(window.updates_button.isEnabled())
        self.assertIn("run setup.ps1", page.status.text())
        window.show_home()
        window.show_connections()
        window.show_workflow(get_workflow("refund_review"))
        self.assertIs(window.current_page, page)
        self.assertTrue(window.close())

    def test_protected_owner_refreshes_active_branches_and_invalidates_preview(self):
        from app.gui.services.updates import BranchSwitchPlan, InstalledRevision, RepositoryUpdater

        with patch.object(RepositoryUpdater, "installed_revision", return_value=InstalledRevision("feat/cashier", "a" * 12)):
            window = self.open_app()
        with patch("app.gui.services.updates.get_current_login", return_value="OWNER"):
            window.show_updates()
        page = window.current_page
        self.assertTrue(page.refresh_button.isVisible())
        self.assertEqual(page.branch_picker.currentText(), "feat/cashier")
        self.assertEqual(page.branch_picker.count(), 1)

        def refresh(*names):
            with patch.object(page.updater, "refresh_branches", return_value=names):
                page.refresh_button.click()
                self.assertFalse(page.branch_picker.isEnabled())
                self.assertFalse(page.refresh_button.isEnabled())
                deadline = time.monotonic() + 3
                while page.result_queue is not None and time.monotonic() < deadline:
                    self.qt.processEvents()
                    time.sleep(0.01)
            self.assertFalse(window._busy)
            self.assertTrue(page.refresh_button.isEnabled())

        refresh("Development", "feat/accounting", "feat/cashier", "main")
        self.assertEqual([page.branch_picker.itemText(i) for i in range(page.branch_picker.count())],
                         ["main", "Development", "feat/accounting", "feat/cashier"])
        self.assertEqual(page.branch_picker.currentText(), "feat/cashier")
        page.branch_picker.setCurrentText("feat/accounting")
        page.result_queue = queue.Queue()
        plan = BranchSwitchPlan(self.root, ("feat/cashier", "origin", "refs/remotes/origin/feat/cashier", "a" * 40),
                                "feat/accounting", "b" * 40, "0.38.1", False)
        page.result_queue.put((plan, None))
        page._poll()
        self.assertTrue(page.install_button.isEnabled())
        self.assertIn("feat/accounting", page.status.text())
        refresh("Development", "main")
        self.assertEqual(page.branch_picker.count(), 2)
        self.assertIsNone(page.plan)
        self.assertFalse(page.install_button.isEnabled())
        self.assertIn("no longer", page.status.text())
        refresh("main")
        self.assertEqual(page.branch_picker.count(), 1)
        self.assertEqual(page.branch_picker.currentText(), "main")
        refresh()
        self.assertEqual(page.branch_picker.count(), 0)
        self.assertIn("0.38.1", page.status.text())
        self.assertFalse(page.check_button.isEnabled())
        refresh("main", "Development")
        self.assertTrue(page.check_button.isEnabled())

    def test_admin_previews_stable_revision_before_install_and_restart(self):
        from app.gui.services.updates import (
            BranchSwitchPlan, EquivalentBranches, InstalledRevision, RepositoryUpdater, UpdatePlan,
        )

        self.payload["users"]["ADMIN"] = dict(self.payload["users"]["OWNER"])
        self.write_policy()
        with patch.object(RepositoryUpdater, "installed_revision", return_value=InstalledRevision("Development", "a" * 12)):
            window = self.open_app("ADMIN")
        with patch("app.gui.services.updates.get_current_login", return_value="ADMIN"):
            window.show_updates()
        page = window.current_page
        self.assertFalse(page.branch_controls.isHidden())
        self.assertTrue(page.refresh_button.isHidden())
        self.assertEqual([page.branch_picker.itemText(i) for i in range(page.branch_picker.count())],
                         ["main", "Development"])
        self.assertEqual(page.branch_picker.currentText(), "Development")
        plan = BranchSwitchPlan(self.root, ("Development", "origin", "refs/remotes/origin/Development", "a" * 40),
                                "main", "b" * 40, "0.34.0", True)

        def wait_for_result():
            deadline = time.monotonic() + 3
            while page.result_queue is not None and time.monotonic() < deadline:
                self.qt.processEvents()
                time.sleep(0.01)

        current = UpdatePlan(self.root, "Development", "origin", "refs/remotes/origin/Development",
                             "a" * 40, "a" * 40, 0, False, branches_equivalent=True)
        with patch.object(page.updater, "check", return_value=current) as check_current:
            page.check_button.click()
            wait_for_result()
            check_current.assert_called_once_with(compare_branches=True)
        self.assertIn("main and Development are on the same commit", page.status.text())
        self.assertFalse(page.install_button.isEnabled())

        page.branch_picker.setCurrentText("main")
        equivalent = EquivalentBranches("Development", "a" * 40, "a" * 40)
        with patch.object(page.updater, "check_branch", return_value=equivalent):
            page.check_button.click()
            wait_for_result()
        self.assertIn("main and Development are on the same commit", page.status.text())
        self.assertFalse(page.install_button.isEnabled())
        self.assertIsNone(page.plan)

        with patch.object(page.updater, "check_branch", return_value=plan) as check:
            page.check_button.click()
            wait_for_result()
            check.assert_called_once_with("main")
        self.assertFalse(window._busy)
        self.assertFalse(window._restart_required)
        self.assertIn("0.34.0", page.status.text())
        self.assertIn("Development", page.branch_label.text())
        self.assertEqual(page.install_button.text(), "Install from main")
        page.branch_picker.setCurrentText("Development")
        self.assertFalse(page.install_button.isEnabled())
        self.assertIsNone(page.plan)
        page.branch_picker.setCurrentText("main")
        with patch.object(page.updater, "check_branch", return_value=plan):
            page.check_button.click()
            wait_for_result()
        with patch.object(page.updater, "switch_branch") as switch:
            page.install_button.click()
            self.assertFalse(page.branch_picker.isEnabled())
            wait_for_result()
            switch.assert_called_once_with(plan)
        self.assertTrue(window._restart_required)
        self.assertIn("main", page.branch_label.text())
        self.assertIn("run setup.ps1", page.status.text())
        self.assertFalse(page.close_button.isHidden())
        self.assertEqual(window.running_revision.branch, "Development")

    def test_update_check_runs_in_worker_and_failures_allow_retry(self):
        from app.gui.services.updates import UpdateError

        window = self.open_app()
        window.show_updates()
        page = window.current_page
        with patch.object(page.updater, "check", side_effect=UpdateError("Synthetic network failure")):
            page._start(install=False)
            self.assertTrue(window._busy)
            self.assertFalse(window.updates_button.isEnabled())
            original = window.current_page
            window.show_home()
            self.assertIs(window.current_page, original)
            deadline = time.monotonic() + 3
            while page.result_queue is not None and time.monotonic() < deadline:
                self.qt.processEvents()
                time.sleep(0.01)
        self.assertIsNone(page.result_queue)
        self.assertFalse(window._busy)
        self.assertTrue(page.check_button.isEnabled())
        self.assertFalse(page.install_button.isEnabled())
        self.assertIn("Synthetic network failure", page.status.text())

    def test_running_workflow_blocks_close_and_navigation(self):
        window = self.open_app()
        original = window.current_page
        window._set_busy(True)
        window.show_home()
        self.assertIs(window.current_page, original)
        with patch.object(QMessageBox, "warning"):
            self.assertFalse(window.close())
        window._set_busy(False)
        self.assertTrue(window.close())


if __name__ == "__main__":
    unittest.main()
