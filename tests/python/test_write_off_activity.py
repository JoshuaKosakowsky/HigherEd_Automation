"""Exercise the registered workflow with synthetic Excel files and Banner tables."""

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
from openpyxl import Workbook, load_workbook

from app.gui.models import WorkflowContext, WorkflowMode
from app.gui.workflow_registry import get_workflow
from data_processing.write_off_activity import read_cwids
from shared.cancellation import CancellationToken, WorkflowCancelled
from shared.workflow_errors import WorkflowUserError

SERVICE = "app.gui.services.write_off_activity"


class WriteOffActivityTests(unittest.TestCase):
    def setUp(self):
        self.definition = get_workflow("write_off_activity")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "source.xlsx"
        self.output = root / "review.xlsx"
        self.context = WorkflowContext(
            self.definition.workflow_id, {"cwid_file": self.source, "output_file": self.output},
            self.definition.default_mode, CancellationToken(),
        )
        self.enterContext(patch(f"{SERVICE}.get_shared_gui_access_path", return_value=root / "policy.json"))
        self.policy = self.enterContext(patch(f"{SERVICE}.load_access_configuration")).return_value
        self.policy.is_administrator.return_value = True
        self.profiles = {"TEST": MagicMock(), "PROD": MagicMock()}
        self.enterContext(patch(f"{SERVICE}.load_department_profiles", return_value=self.profiles))
        self.client = MagicMock()
        self.auth = self.enterContext(patch(f"{SERVICE}.build_authenticated_client",
                                            return_value=(self.client, "synthetic")))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.client.run_sql.side_effect = lambda sql: pd.read_sql_query(sql, self.db)
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS saturn;
            ATTACH DATABASE ':memory:' AS taismgr;
            CREATE TABLE saturn.spriden (spriden_pidm INTEGER, spriden_id TEXT, spriden_change_ind TEXT);
            CREATE TABLE taismgr.tbraccd (
                tbraccd_pidm INTEGER, tbraccd_trans_date TEXT, tbraccd_tran_number INTEGER,
                tbraccd_detail_code TEXT, tbraccd_activity_date TEXT);
            CREATE TABLE taismgr.tbbdetc (tbbdetc_detail_code TEXT, tbbdetc_type_ind TEXT);
            INSERT INTO taismgr.tbbdetc VALUES ('PAY','P'), ('CHG','C');
            INSERT INTO saturn.spriden VALUES
                (1,'001',NULL), (2,'SYN-B',NULL), (3,'EMPTY',NULL), (4,'UNDATED',NULL),
                (5,'PARTIAL',NULL), (1,'OLD','I'), (1,'MULTI',NULL), (2,'MULTI',NULL),
                (6,'UNKNOWN-TYPE',NULL), (7,'001','I');
            INSERT INTO taismgr.tbraccd VALUES
                (1,'2024-12-31',99,'CHG','2027-01-01'),
                (1,'2025-01-02 23:30:00-07:00',2,'PAY','2025-01-02'),
                (2,'2025-02-01',3,'PAY',NULL), (2,'2025-02-01',4,'CHG',NULL),
                (4,NULL,5,'PAY','2026-01-01'), (5,NULL,6,'PAY',NULL),
                (5,'2022-05-01',7,'CHG',NULL), (6,'2025-03-01',8,'=1+1',NULL),
                (7,'2030-01-01',10,'PAY',NULL);
        """)

    def upload(self, *cells):
        book = Workbook()
        for cell in cells:
            book.active.append([cell, "IGNORE"])
        book.create_sheet("Other").append(["IGNORE"])
        book.active = 1
        book.save(self.source)

    def run_review(self):
        return self.definition.runner(self.context)

    def test_registered_workflow_preserves_order_and_uses_transaction_date(self):
        self.assertTrue(self.definition.administrator_only)
        self.assertEqual(self.definition.default_mode, WorkflowMode.TEST)
        self.upload("CWID", " SYN-B ", None, "001", "SYN-B", "UNKNOWN-TYPE")
        original = self.source.read_bytes()
        with patch(f"{SERVICE}.date") as clock, patch("data_processing.write_off_activity.BATCH_SIZE", 2):
            clock.today.return_value = date(2025, 2, 2)
            result = self.run_review()
        self.assertTrue(result.success)
        self.assertEqual(result.output_path, self.output)
        self.assertEqual(self.source.read_bytes(), original)
        self.assertIs(self.auth.call_args.args[0], self.profiles["TEST"].settings)
        self.assertEqual(self.client.run_sql.call_count, 2)
        sheet = load_workbook(self.output)["Latest Activity"]
        self.assertEqual([cell.value for cell in sheet["A"][1:]], ["SYN-B", "001", "SYN-B", "UNKNOWN-TYPE"])
        self.assertEqual([cell.value for cell in sheet["H"][1:]], [2, 4, 5, 6])
        self.assertEqual(sheet["B2"].value.date(), date(2025, 2, 1))
        self.assertEqual(sheet["E2"].value, "Charge")
        self.assertEqual(sheet["G2"].value, "4")
        self.assertEqual(sheet["B3"].value.date(), date(2025, 1, 2))
        self.assertEqual(sheet["C3"].value, 31)
        self.assertEqual(sheet["E3"].value, "Payment")
        self.assertEqual(sheet["J3"].value, "TEST")
        self.assertEqual(sheet["F5"].data_type, "s")
        self.assertEqual(sheet["B5"].value.date(), date(2025, 3, 1))
        self.assertEqual(sheet["C5"].value, -27)
        self.assertNotIn("001", result.message)

    def test_unmatched_and_missing_dates_are_not_inactivity(self):
        self.upload("OLD", "MULTI", "EMPTY", "UNDATED", "PARTIAL", 123)
        self.run_review()
        sheet = load_workbook(self.output)["Latest Activity"]
        self.assertEqual([cell.value for cell in sheet["D"][1:]], [
            "CWID not found", "Multiple accounts", "No transactions", "No transaction dates",
            "Some dates missing", "CWID not found",
        ])
        for i in (2, 3, 4, 5, 7):
            self.assertTrue(all(sheet.cell(i, col).value is None for col in (2, 3, 5, 6, 7)))
        self.assertEqual(sheet["B6"].value.date(), date(2022, 5, 1))
        self.assertEqual(sheet["A7"].value, "123")

    def test_invalid_input_rejected_before_sign_in_without_echoing_data(self):
        for value in ("=A2", "SENSITIVE'--", True, 1.5, -2, 1234567890123456, "#REF!", None):
            with self.subTest(value=value):
                self.upload("CWID", value)
                with self.assertRaises(ValueError) as caught:
                    self.run_review()
                self.assertNotIn("SENSITIVE", str(caught.exception))
        self.auth.assert_not_called()

    def test_ignores_other_columns_and_handles_headerless_numeric_ids(self):
        self.upload(123, "00045", "TEST-001")
        self.assertEqual(read_cwids(self.source), {1: "123", 2: "00045", 3: "TEST-001"})

    def test_excel_zero_padding_is_preserved(self):
        self.upload("CWID", 1)
        book = load_workbook(self.source)
        book.worksheets[0]["A2"].number_format = "000"
        book.save(self.source)
        self.assertEqual(read_cwids(self.source), {2: "001"})

    def test_production_choice_uses_selected_profile_across_full_batches(self):
        self.upload(*(f"SYN-{n}" for n in range(500)), "001")
        self.definition.runner(WorkflowContext(self.definition.workflow_id, self.context.parameters,
                                               WorkflowMode.PRODUCTION))
        self.assertIs(self.auth.call_args.args[0], self.profiles["PROD"].settings)
        self.assertEqual(self.client.run_sql.call_count, 2)
        sheet = load_workbook(self.output)["Latest Activity"]
        self.assertEqual(sheet.max_row, 502)
        self.assertEqual(sheet["J502"].value, "PROD")
        self.assertEqual(sheet["B502"].value.date(), date(2025, 1, 2))

    def test_incomplete_or_wrong_batch_is_never_published(self):
        self.upload("001", "SYN-B")
        def broken(sql):
            frame = pd.read_sql_query(sql, self.db)
            if fault == "cap":
                frame.attrs["rows_truncated"] = True
            elif fault == "missing":
                frame = frame.iloc[:1]
            elif fault == "duplicate":
                frame["cwid"] = "001"
            elif fault == "wrong":
                frame.loc[0, "cwid"] = "OTHER"
            else:
                raise RuntimeError("SENSITIVE " + sql)
            return frame
        self.client.run_sql.side_effect = broken
        for fault in ("cap", "missing", "duplicate", "wrong", "error"):
            with self.subTest(fault=fault), self.assertRaises(WorkflowUserError) as caught:
                self.run_review()
            self.assertNotIn("SENSITIVE", str(caught.exception))
            self.assertTrue(caught.exception.__suppress_context__)
            self.assertFalse(self.output.exists())

    def test_cancellation_between_batches(self):
        self.upload("001", "SYN-B")
        def cancel(sql):
            self.context.cancellation.request()
            return pd.read_sql_query(sql, self.db)
        self.client.run_sql.side_effect = cancel
        with patch("data_processing.write_off_activity.BATCH_SIZE", 1), self.assertRaises(WorkflowCancelled):
            self.run_review()
        self.assertEqual(self.client.run_sql.call_count, 1)
        self.assertFalse(self.output.exists())

    def test_access_mode_and_overwrite_guards(self):
        self.upload("001")
        self.policy.is_administrator.return_value = False
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.run_review()
        self.policy.is_administrator.return_value = True
        with self.assertRaisesRegex(ValueError, "TEST or PROD"):
            self.definition.runner(WorkflowContext(self.definition.workflow_id, self.context.parameters))
        self.output.write_bytes(b"keep")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.run_review()
        self.assertEqual(self.output.read_bytes(), b"keep")
        self.auth.assert_not_called()
