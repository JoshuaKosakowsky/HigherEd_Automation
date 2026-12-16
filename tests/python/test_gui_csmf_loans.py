"""Headless GUI review shows the actual opening balances before any write."""

import logging
import os
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QLabel

from app.gui.models import WorkflowContext, WorkflowResult
from app.gui.pages.workflow_detail import WorkflowDetailPage
from app.gui.services.execution import WorkflowExecutor
from app.gui.workflow_registry import get_workflow
from data_processing.csmf_loans import MONTHLY_RUN, OUTSTANDING_RUN
from data_processing.csmf_loans.balances import BalanceStore, prepare_opening_balances
from data_processing.csmf_loans.sources import LOANS
from shared.mines_paths import MinesPathError, get_shared_csmf_balances_directory
from test_csmf_loans import JOURNAL_HEADERS, JULY, journal_row, write_csv


class CsmfGuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication([])

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name); self.cache = self.root / "shared"
        self.journal = self.root / "journal.csv"; self.trial = self.root / "trial.csv"
        write_csv(self.journal, JOURNAL_HEADERS, [journal_row()])
        write_csv(self.trial, ["Worktags", "Debit Amount"],
                  [[f"Fund: 32 <br> Project: {project} Loan", 1000] for project in LOANS])
        patched = patch("data_processing.csmf_loans.balances.get_shared_csmf_balances_directory", return_value=self.cache)
        patched.start(); self.addCleanup(patched.stop)
        self.executor = WorkflowExecutor(logging.getLogger("csmf-test"), self.root / "gui.log")
        self.page = WorkflowDetailPage(None, get_workflow("csmf_loans"), self.executor, lambda: None)
        self.addCleanup(self.page.deleteLater)
        self.page.inputs["fiscal_year"].setValue(2027)
        self.page.inputs["journal_file"].setText(str(self.journal))
        self.page.inputs["output_file"].setText(str(self.root / "output.xlsx"))

    def cached(self):
        selection = prepare_opening_balances(2027, self.trial, now=JULY)
        store = BalanceStore(2027)
        with store.locked(None):
            store.save_locked(selection.balances)
        return store

    def test_first_fy_review_requires_trial_and_does_not_run(self):
        with patch.object(self.page, "_confirm") as confirm, patch.object(self.executor, "run_async") as run:
            self.page._run()
        confirm.assert_not_called(); run.assert_not_called()
        self.assertIn("Upload Trial Balance", self.page.error.text())

    def test_run_choice_defaults_to_monthly_and_passes_catch_up_to_review(self):
        self.assertEqual(self.page._parse_parameters()["run_option"], MONTHLY_RUN)
        self.page.inputs["trial_balance_file"].setText(str(self.trial))
        monthly, catch_up = self.page.inputs["run_option"].options.buttons()
        catch_up.click()
        self.assertFalse(monthly.isChecked())
        with patch.object(self.page, "_confirm", return_value=False) as confirm:
            self.page._run()
        self.assertEqual(confirm.call_args.args[0].parameters["run_option"], OUTSTANDING_RUN)

    def test_first_upload_is_previewed_without_saving_on_cancel(self):
        self.page.inputs["trial_balance_file"].setText(str(self.trial))
        with patch.object(self.page, "_confirm", return_value=False) as confirm, patch.object(self.executor, "run_async") as run:
            self.page._run()
        selection = confirm.call_args.args[0].parameters["_opening_balances"]
        self.assertEqual(len(selection.balances.values), 7)
        self.assertFalse(self.cache.exists()); run.assert_not_called()

    def test_saved_july_values_are_shown_when_reviewing_later(self):
        store = self.cached(); previous = store.path.read_bytes()
        with patch.object(self.page, "_confirm", return_value=False) as confirm:
            self.page._run()
        selection = confirm.call_args.args[0].parameters["_opening_balances"]
        self.assertIn("2026-07-10", selection.balances.updated_at)
        self.assertIsNone(selection.trial_path)
        self.assertEqual(store.path.read_bytes(), previous)

    def test_review_dialog_contains_all_values_and_saved_timestamp(self):
        self.cached()
        selection = prepare_opening_balances(2027)
        captured = []

        def reject(dialog):
            captured.extend(label.text() for label in dialog.findChildren(QLabel))
            return QDialog.DialogCode.Rejected

        with patch("app.gui.pages.workflow_detail.QDialog.exec", reject):
            self.assertFalse(self.page._confirm(WorkflowContext("csmf_loans", {"_opening_balances": selection})))
        text = "\n".join(captured)
        self.assertIn("Latest Trial Balance upload: 2026-07-10", text)
        for project in LOANS:
            self.assertIn(project, text)
        self.assertEqual(text.count("$1,000.00"), 7)

    def test_partial_upload_review_retains_saved_values_and_accepts_missing_bruce(self):
        write_csv(self.trial, ["Worktags", "Debit Amount"],
                  [[f"Project: {project} Loan", 1000] for project in LOANS if project != "694516"])
        self.cached()
        write_csv(self.trial, ["Worktags", "Debit Amount"], [["Project: 694511 Parsons", 1500]])
        self.page.inputs["trial_balance_file"].setText(str(self.trial))
        with patch.object(self.page, "_confirm", return_value=False) as confirm:
            self.page._run()
        selection = confirm.call_args.args[0].parameters["_opening_balances"]
        projects = dict(selection.balances.projects)
        self.assertEqual(projects["694511"].amount, 1500)
        self.assertEqual(projects["694512"].amount, 1000)
        self.assertIn("2026-07-10", projects["694512"].updated_at)
        self.assertIsNone(projects["694516"].amount)
        # Cancelling the preview preserves the old values.
        saved, _ = BalanceStore(2027).load()
        self.assertEqual(dict(saved.values)["694511"], 1000)

    def test_changing_fy_does_not_reuse_another_years_balances(self):
        self.cached(); self.page.inputs["fiscal_year"].setValue(2028)
        with patch.object(self.page, "_confirm") as confirm:
            self.page._run()
        confirm.assert_not_called()
        self.assertIn("FY2028", self.page.error.text())

    def test_shared_path_errors_stay_in_form_and_do_not_start_run(self):
        with patch("data_processing.csmf_loans.balances.prepare_opening_balances", side_effect=MinesPathError("Shared location unavailable")), patch.object(self.page, "_confirm") as confirm:
            self.page._run()
        confirm.assert_not_called()
        self.assertIn("Shared location unavailable", self.page.error.text())

    def test_damaged_trial_workbook_shows_error_without_opening_review(self):
        damaged = self.root / "damaged.xlsx"
        damaged.write_bytes(b"not an Excel archive")
        self.page.inputs["trial_balance_file"].setText(str(damaged))
        with patch.object(self.page, "_confirm") as confirm, patch.object(self.executor, "run_async") as run:
            self.page._run()
        confirm.assert_not_called(); run.assert_not_called()
        self.assertIn("Trial Balance could not be read", self.page.error.text())
        self.assertFalse(self.cache.exists())

    def test_registry_and_shared_storage_use_existing_environment_paths(self):
        definition = get_workflow("csmf_loans")
        self.assertEqual(definition.name, "CSMF Recon")
        self.assertEqual(definition.supported_modes, ())
        self.assertTrue(definition.cancellable)
        self.assertFalse(next(p for p in definition.parameters if p.key == "trial_balance_file").required)
        path = get_shared_csmf_balances_directory({"OneDriveCommercial": "C:/Synthetic/Institution"})
        self.assertEqual(path.name, "csmf_opening_balances")
        self.assertIn(Path("C:/Synthetic/Institution"), path.parents)

    def test_registry_runner_calls_csmf_service_on_first_run(self):
        definition = get_workflow("csmf_loans")
        context = WorkflowContext("csmf_loans", {})
        with patch("app.gui.services.csmf_loans.run_csmf_loans",
                   return_value=WorkflowResult(True, "Completed")) as run:
            result = self.executor.run_async(definition, context).get(timeout=5)
        self.assertTrue(result.success)
        run.assert_called_once()
        dispatched = run.call_args.args[0]
        self.assertEqual(dispatched.workflow_id, context.workflow_id)
        self.assertIsNotNone(dispatched.cancellation)

    def test_july_default_targets_previous_months_fy(self):
        definition = get_workflow("csmf_loans")
        factory = next(p for p in definition.parameters if p.key == "fiscal_year").default_factory
        with patch("app.gui.workflow_registry.date") as clock:
            clock.today.return_value = date(2027, 7, 10)
            self.assertEqual(factory(), 2027)
            clock.today.return_value = date(2027, 8, 10)
            self.assertEqual(factory(), 2028)

    def test_output_default_refreshes_for_current_fiscal_period_without_creating_folders(self):
        onedrive = self.root / "OneDrive"
        foundation = (onedrive / "GRP-Bursar Office - General" / "Y-Brswork"
                      / "External Partners" / "CSM Foundation")
        foundation.mkdir(parents=True)
        with (
            patch.dict(os.environ, {"OneDriveCommercial": str(onedrive)}),
            patch("app.gui.workflow_registry.datetime") as clock,
        ):
            clock.now.return_value = datetime(2026, 6, 30, 23, 59)
            page = WorkflowDetailPage(None, get_workflow("csmf_loans"), self.executor, lambda: None)
            self.addCleanup(page.deleteLater)
            self.assertEqual(Path(page.inputs["output_file"].text()),
                             foundation / "FY26" / "P12 - June 2026" / "CSMF_Recon_20260630_235900.xlsx")
            page.inputs["journal_file"].setText(str(self.journal))
            page.inputs["trial_balance_file"].setText(str(self.trial))
            for now, period in ((datetime(2026, 7, 1), "P01 - July 2026"),
                                (datetime(2026, 11, 22), "P05 - November 2026")):
                with self.subTest(now=now):
                    clock.now.return_value = now
                    with patch.object(page, "_confirm", return_value=False) as confirm:
                        page._run()
                    self.assertTrue(confirm.called, page.error.text())
                    output = confirm.call_args.args[0].parameters["output_file"]
                    self.assertEqual(output, foundation / "FY27" / period / f"CSMF_Recon_{now:%Y%m%d_%H%M%S}.xlsx")
        self.assertEqual(list(foundation.iterdir()), [])

    def test_output_default_is_blank_without_the_synced_foundation_folder(self):
        output = next(p for p in get_workflow("csmf_loans").parameters if p.key == "output_file")
        with patch.dict(os.environ, {"OneDriveCommercial": str(self.root / "not-synced")}):
            self.assertEqual(output.default_factory(), "")


if __name__ == "__main__":
    unittest.main()
