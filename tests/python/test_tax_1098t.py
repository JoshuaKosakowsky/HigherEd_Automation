"""Run the registered 1098-T workflow against synthetic Insights tables and real XLSX files."""

import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
from openpyxl import Workbook, load_workbook

from app.gui.models import WorkflowContext, WorkflowMode
from app.gui.services.access import AccessConfiguration, filter_workflows_for_view
from app.gui.services.parameters import parse_parameters
from app.gui.workflow_registry import get_workflow
from data_processing.tax_1098t.workbook import review_workbook
from shared.cancellation import CancellationToken, WorkflowCancelled
from shared.workflow_errors import WorkflowUserError

SERVICE = "app.gui.services.tax_1098t"


class TaxReviewTests(unittest.TestCase):
    def setUp(self):
        self.definition = get_workflow("tax_1098t")
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.source = root / "ids.xlsx"
        self.output = root / "result.xlsx"
        self.context = WorkflowContext(
            self.definition.workflow_id,
            {"cwid_file": self.source, "output_file": self.output, "tax_year": 2026},
            self.definition.default_mode, CancellationToken(),
        )
        self.enterContext(patch(f"{SERVICE}.get_shared_gui_access_path", return_value=root / "access"))
        self.policy = self.enterContext(patch(f"{SERVICE}.load_access_configuration")).return_value
        self.policy.is_administrator.return_value = True
        self.profiles = {"TEST": MagicMock(), "PROD": MagicMock()}
        self.enterContext(patch(f"{SERVICE}.load_department_profiles", return_value=self.profiles))
        self.client = MagicMock()
        self.auth = self.enterContext(patch(f"{SERVICE}.build_authenticated_client",
                                            return_value=(self.client, "synthetic")))
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_function("translate", 3, lambda s, digits, _: s.translate(
            str.maketrans("", "", digits)) if s is not None else None)
        self.client.run_sql.side_effect = self.query
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS saturn;
            ATTACH DATABASE ':memory:' AS taismgr;
            ATTACH DATABASE ':memory:' AS information_schema;
            CREATE TABLE information_schema.columns (
                table_schema TEXT, table_name TEXT, column_name TEXT, data_type TEXT, ordinal_position INT);
            CREATE TABLE saturn.spriden (spriden_pidm INT, spriden_id TEXT, spriden_change_ind TEXT);
            CREATE TABLE taismgr.tbraccd (
                tbraccd_pidm INT, tbraccd_tran_number INT, tbraccd_trans_date TEXT,
                tbraccd_term_code TEXT, tbraccd_detail_code TEXT, tbraccd_amount NUMERIC,
                tbraccd_aidy_code TEXT, tbraccd_receipt_number TEXT);
            CREATE TABLE taismgr.tbbdetc (tbbdetc_detail_code TEXT, tbbdetc_type_ind TEXT);
            CREATE TABLE taismgr.ttbtaxn (
                ttbtaxn_pidm INT, ttbtaxn_tax_year INT, ttbtaxn_amount_1 NUMERIC,
                ttbtaxn_amount_6 NUMERIC, ttbtaxn_amount_4 NUMERIC, ttbtaxn_amount_5 NUMERIC,
                ttbtaxn_grad_stud_ind TEXT, ttbtaxn_half_time_enrl_ind TEXT,
                ttbtaxn_void_ind TEXT, ttbtaxn_test_mode_ind TEXT);
            CREATE TABLE taismgr.ttvxrcn (
                ttvxrcn_pidm INT, ttvxrcn_tax_year INT, ttvxrcn_unreported NUMERIC);
            INSERT INTO saturn.spriden VALUES
                (1,'001',NULL),(2,'B',NULL),(3,'C',NULL),(4,'MULTI',NULL),(5,'MULTI',NULL),
                (6,'001','I'),(7,'NO-TAX',NULL),(8,'EMPTY',NULL),(9,'UNREQUESTED',NULL);
            INSERT INTO taismgr.ttbtaxn VALUES
                (1,2026,1000,-20,120,-10,'Y','N','N','Y'),
                (1,2025,999,999,999,999,'N','Y','N','N'),
                (2,2026,900,0,0,0,'N','Y','N','N'),
                (3,2026,1100,0,0,0,'N','Y','N','N'),
                (8,2026,0,0,0,0,'N','Y','N','N');
            INSERT INTO taismgr.ttvxrcn VALUES (1,2025,5),(2,2026,100),(3,2026,100);
        """)
        for schema, table in (("saturn", "spriden"), ("taismgr", "tbbdetc"), ("taismgr", "tbraccd"),
                              ("taismgr", "ttbtaxn"), ("taismgr", "ttvxrcn")):
            for pos, name, kind, *_ in self.db.execute(f"PRAGMA {schema}.table_info({table})").fetchall():
                self.db.execute("INSERT INTO information_schema.columns VALUES (?,?,?,?,?)",
                                (schema, table, name, kind, pos))
        self.sequence = 0
        self.add(1, "TUIT", 1000, day="2026-01-01")
        self.add(1, "TUIT", -20, "202580")
        self.add(1, "PELL", -10, "202580", "P", "2526")
        self.add(1, "TSCH", 100, "202680", "P", "2627", "0004")
        self.add(1, "COFP", 10, "202655", "P")
        self.add(1, "FWGR", 20, "202710", "P", day="2026-12-31 23:59:59")
        for pidm in (2, 3, 7, 9):
            self.add(pidm, "TUIT", 1000)
        self.upload("CWID", "001")

    def query(self, sql):
        return pd.read_sql_query(sql, self.db)

    def add(self, pidm, code, amount, term="202610", kind="C", aid=None, receipt=None, day="2026-01-05"):
        self.sequence += 1
        self.db.execute("INSERT INTO taismgr.tbbdetc SELECT ?,? WHERE NOT EXISTS "
                        "(SELECT 1 FROM taismgr.tbbdetc WHERE tbbdetc_detail_code=?)", (code, kind, code))
        self.db.execute("INSERT INTO taismgr.tbraccd VALUES (?,?,?,?,?,?,?,?)",
                        (pidm, self.sequence, day, term, code, amount, aid, receipt))

    def upload(self, *values):
        book = Workbook()
        for value in values:
            book.active.append([value, "UNREQUESTED"])
        book.create_sheet("Other").append(["UNREQUESTED"])
        book.active = 1
        book.save(self.source)

    def run_review(self):
        return self.definition.runner(self.context)

    def rows(self):
        # Check the verified amounts as well as Excel's saved formulas. openpyxl
        # does not calculate formula results when a new workbook is written.
        with patch(f"{SERVICE}.review_workbook", wraps=review_workbook) as export:
            self.result = self.run_review()
        self.reviews = export.call_args.args[1]
        self.assertTrue(self.result.success)
        self.book = load_workbook(self.output)
        self.addCleanup(self.book.close)
        iterator = self.book["Reconciliation"].values
        headings = next(iterator)
        return [dict(zip(headings, values)) for values in iterator]

    def test_registered_default_rollover(self):
        self.assertTrue(self.definition.administrator_only)
        self.assertEqual(self.context.mode, WorkflowMode.TEST)
        year = next(p for p in self.definition.parameters if p.key == "tax_year")
        with patch("app.gui.workflow_registry.date") as clock:
            for day, expected in [(date(2027, 8, 31), 2026), (date(2027, 9, 1), 2027),
                                  (date(2028, 1, 1), 2027)]:
                clock.today.return_value = day
                self.assertEqual(year.default_factory(), expected)

    def test_macro_rules_and_mapping_including_boundaries(self):
        for code in ("FEHS","FEIT","BIKE","LPPF","NSOF","FRST","BOOK","ARFD","RFND","RFDP","RFDV","H123","MXYZ"):
            self.add(1, code, 999)
            self.add(1, code, 999, "202580")
        for code in ("FDUL", "FDSL", "FDPL"):
            self.add(1, code, 999, "202580", "P", "2526")
        self.add(1, "TUIT", 999, "202710")
        self.add(1, "TUIT", 999, "202620")
        self.add(1, "TUIT", 999, aid="2526")
        self.add(1, "TUIT", 999, receipt="0001")
        self.add(1, "CASH", 999, kind="P")
        self.add(1, "TUIT", 999, day="2027-01-01")
        self.add(1, "TUIT", 999, day="2025-12-31 23:59:59")
        self.add(1, "TUIT", 0.01, "202655", receipt=" ")
        self.add(1, "TUIT", -0.01, "202680")
        original = self.source.read_bytes()
        row, = self.rows()
        self.assertEqual(self.source.read_bytes(), original)
        self.assertEqual(self.auth.call_args.args[0], self.profiles["TEST"].settings)
        self.assertEqual(self.book.sheetnames, ["Reconciliation", "Box 1", "Box 4", "Box 5", "Box 6"])
        self.assertEqual(row["Overall Status"], "Match")
        self.assertEqual((row["Grad Student"], row["Half-Time Enrollment"]), ("Y", "N"))
        self.assertEqual(row["Test Mode Indicator"], "Y")
        for box, total, count in [(1, 1000, 3), (4, -20, 1), (5, 120, 4), (6, -10, 1)]:
            comparison = self.reviews["001"].boxes[box]
            self.assertEqual(comparison.calculated, total)
            self.assertEqual(comparison.difference, 0)
            self.assertEqual(row[f"Box {box} TSATAXN"], total)
            self.assertEqual(row[f"Box {box} TSAAREV"],
                             f"=ROUND(SUMPRODUCT(--EXACT(\"ID-\"&$A2,\"ID-\"&'Box {box}'!$A$2:$A${count + 1}),"
                             f"'Box {box}'!$F$2:$F${count + 1}),2)")
            columns = {1: "GH", 4: "MN", 5: "QR", 6: "UV"}[box]
            self.assertEqual(row[f"Box {box} Difference"], f"=ROUND({columns[0]}2-{columns[1]}2,2)")
            self.assertEqual(self.book[f"Box {box}"].max_row, count + 1)
        self.assertEqual(self.book["Box 1"]["C2"].value.date(), date(2026, 1, 1))
        self.assertEqual(self.book["Box 5"]["H3"].value, "0004")

    def test_carryover_both_directions_duplicates_and_prod(self):
        self.upload("B", None, "C", "B", "001")
        self.context = replace(self.context, mode=WorkflowMode.PRODUCTION)
        rows = self.rows()
        self.assertEqual(self.auth.call_args.args[0], self.profiles["PROD"].settings)
        self.assertEqual([r["Source Row"] for r in rows], [1, 3, 4, 5])
        self.assertEqual([r["CWID"] for r in rows], ["B", "C", "B", "001"])
        self.assertEqual([self.reviews[r["CWID"]].boxes[1].difference for r in rows], [100, -100, 100, 0])
        for i, row in enumerate(rows, 2):
            self.assertEqual(row["Box 1 Difference"], f"=ROUND(G{i}-H{i},2)")
            self.assertIn(f"EXACT(\"ID-\"&$A{i},\"ID-\"&'Box 1'!$A$2:$A$4)", row["Box 1 TSAAREV"])
        for r in rows[:3]:
            self.assertEqual(r["Insights"], "PROD")
            self.assertEqual(r["Box 1 Carryover"], 100)
            self.assertEqual(r["Overall Status"], "Explained by carryover")
        self.assertEqual(self.book["Box 1"].max_row, 4)

    def test_carryover_cannot_hide_other_differences_or_round_away_a_cent(self):
        self.upload("001", "B", "C")
        self.db.executescript("""
            UPDATE taismgr.ttbtaxn SET ttbtaxn_amount_6=20, ttbtaxn_amount_5=10,
                ttbtaxn_amount_1=995 WHERE ttbtaxn_pidm=1;
            UPDATE taismgr.ttbtaxn SET ttbtaxn_amount_1=900.01 WHERE ttbtaxn_pidm=2;
            UPDATE taismgr.ttbtaxn SET ttbtaxn_amount_4=10 WHERE ttbtaxn_pidm=3;
        """)
        a, b, c = self.rows()
        self.assertEqual([r["Overall Status"] for r in (a, b, c)], ["Review"] * 3)
        self.assertEqual(self.reviews["001"].boxes[4].difference, -40)
        self.assertEqual(self.reviews["001"].boxes[6].difference, -20)
        self.assertIsNone(a["Box 1 Carryover"])  # only an old tax year exists
        self.assertEqual(self.reviews["B"].boxes[1].difference, Decimal("99.99"))
        self.assertEqual(b["Box 1 Status"], "Difference")
        self.assertEqual(c["Box 1 Status"], "Explained by carryover")
        self.assertEqual(c["Box 5 Status"], "Difference")

    def test_duplicate_tax_carry_and_lookup_exceptions_never_create_false_matches(self):
        self.upload("001", "B", "MULTI", "MISSING", "NO-TAX", "EMPTY", "C")
        self.db.executescript("""
            INSERT INTO taismgr.ttbtaxn SELECT * FROM taismgr.ttbtaxn WHERE ttbtaxn_pidm=1;
            INSERT INTO taismgr.ttvxrcn VALUES (2,2026,100);
            UPDATE taismgr.ttbtaxn SET ttbtaxn_void_ind='Y' WHERE ttbtaxn_pidm=3;
        """)
        rows = self.rows()
        for row, expected in zip(rows, ("Multiple TSATAXN", "Multiple carryover", "Multiple accounts",
                                        "CWID not found", "No TSATAXN", "No TSAAREV", "Void TSATAXN")):
            self.assertEqual(row["Overall Status"], "Review")
            self.assertIn(expected, row["Review Notes"])
        self.assertEqual(self.reviews["001"].boxes[1].calculated, 1000)
        self.assertIsNone(rows[0]["Box 1 Difference"])
        self.assertIsNone(rows[0]["Box 1 TSATAXN"])
        self.assertEqual(rows[0]["TSATAXN Rows"], 2)
        self.assertIsNone(rows[1]["Box 1 Carryover"])
        self.assertIsNone(rows[2]["Box 1 TSAAREV"])

    def test_blank_tax_amount_and_incomplete_transactions(self):
        self.upload("001", "B", "C")
        self.db.execute("UPDATE taismgr.ttbtaxn SET ttbtaxn_amount_4=NULL WHERE ttbtaxn_pidm=1")
        self.add(2, "TUIT", 15, day=None)
        self.add(3, "TUIT", 15, term="BAD")
        a, b, c = self.rows()
        self.assertIsNone(a["Box 5 TSATAXN"])
        self.assertIsNone(a["Box 5 Difference"])
        self.assertEqual(a["Overall Status"], "Review")
        for row in (b, c):
            self.assertIsNone(row["Box 1 TSAAREV"])
            self.assertIn("incomplete TSAAREV", row["Review Notes"])

    def test_similar_ids_stay_separate_in_summary_and_detail(self):
        self.db.execute("INSERT INTO saturn.spriden VALUES (10, '1', NULL)")
        self.add(10, "TUIT", 17.15)
        self.upload("001", 1, "001")
        rows = self.rows()
        self.assertEqual([r["CWID"] for r in rows], ["001", "1", "001"])
        self.assertEqual([cell.value for cell in self.book["Box 1"]["A"][1:]], ["001", "1"])
        self.assertEqual(self.reviews["001"].boxes[1].calculated, 1000)
        self.assertEqual(self.reviews["1"].boxes[1].calculated, Decimal("17.15"))
        for index, row in enumerate(rows, 2):
            self.assertIn(f'EXACT("ID-"&$A{index},"ID-"&', row["Box 1 TSAAREV"])

    def test_zero_activity_box_uses_empty_range_and_banner_text_cannot_execute(self):
        self.upload("B")
        self.add(2, "=1+1", 10)
        self.db.execute("UPDATE taismgr.ttbtaxn SET ttbtaxn_grad_stud_ind='=1+1' WHERE ttbtaxn_pidm=2")
        row, = self.rows()
        self.assertEqual(self.book["Box 1"]["E3"].data_type, "s")
        self.assertEqual(self.book["Reconciliation"]["Y2"].data_type, "s")
        self.assertEqual(self.book["Box 4"].max_row, 1)
        self.assertEqual(self.reviews["B"].boxes[4].calculated, 0)
        self.assertEqual(row["Box 4 TSAAREV"],
                         "=ROUND(SUMPRODUCT(--EXACT(\"ID-\"&$A2,\"ID-\"&'Box 4'!$A$2:$A$2),'Box 4'!$F$2:$F$2),2)")
        self.assertEqual(row["Box 4 TSATAXN"], 0)
        self.assertEqual(row["Box 4 Difference"], "=ROUND(M2-N2,2)")

    def test_repeated_or_missing_transaction_key_requires_review(self):
        self.upload("001", "B", "C")
        self.db.executescript("""
            INSERT INTO taismgr.tbraccd SELECT * FROM taismgr.tbraccd WHERE tbraccd_tran_number=1;
            UPDATE taismgr.ttbtaxn SET ttbtaxn_amount_1=2000 WHERE ttbtaxn_pidm=1;
            UPDATE taismgr.tbraccd SET tbraccd_tran_number=NULL WHERE tbraccd_pidm=2;
            UPDATE taismgr.tbraccd SET tbraccd_tran_number=1 WHERE tbraccd_pidm=3;
        """)
        repeated, missing, other = self.rows()
        for row in (repeated, missing):
            self.assertEqual(row["Overall Status"], "Review")
            self.assertIn("incomplete TSAAREV", row["Review Notes"])
            self.assertIsNone(row["Box 1 TSAAREV"])
            self.assertIsNone(row["Box 1 Difference"])
        self.assertEqual(other["Overall Status"], "Explained by carryover")

    def test_unavailable_carryover_is_disclosed(self):
        self.upload("B")
        self.db.execute("DROP TABLE taismgr.ttvxrcn")
        self.db.execute("DELETE FROM information_schema.columns WHERE table_name='ttvxrcn'")
        row, = self.rows()
        self.assertEqual(row["Overall Status"], "Review")
        self.assertIn("unavailable", row["Carryover Status"])
        self.assertIsNone(row["Box 1 Carryover"])
        self.assertIn("Carryover unavailable", self.result.message)

    def test_missing_tax_schema_stops_before_account_query(self):
        self.db.execute("DELETE FROM information_schema.columns WHERE column_name='ttbtaxn_amount_6'")
        with self.assertRaisesRegex(WorkflowUserError, "schema"):
            self.run_review()
        self.assertFalse(self.output.exists())
        self.assertEqual(self.client.run_sql.call_count, 1)

    def test_inventory_reports_missing_required_fields_before_account_lookup(self):
        self.db.execute("DELETE FROM information_schema.columns WHERE column_name='tbraccd_receipt_number'")
        with self.assertRaisesRegex(WorkflowUserError, "TBRACCD_RECEIPT_NUMBER"):
            self.run_review()
        self.assertEqual(self.client.run_sql.call_count, 1)
        inventory = self.query(self.client.run_sql.call_args.args[0])
        fields = inventory.set_index("column_name")["validation_status"]
        self.assertEqual(fields["tbraccd_receipt_number"], "MISSING")
        self.assertEqual(fields["ttbtaxn_amount_1"], "FOUND")
        self.assertFalse(self.output.exists())

    def test_short_inventory_stops_before_account_lookup(self):
        self.client.run_sql.side_effect = lambda sql: self.query(sql).iloc[:-1]
        with self.assertRaisesRegex(WorkflowUserError, "schema"):
            self.run_review()
        self.assertEqual(self.client.run_sql.call_count, 1)
        self.assertFalse(self.output.exists())

    def test_alternate_tax_owner_and_missing_optional_flags(self):
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS alternate;
            CREATE TABLE alternate.ttbtaxn AS SELECT * FROM taismgr.ttbtaxn;
            UPDATE information_schema.columns SET table_schema='alternate' WHERE table_name='ttbtaxn';
            DELETE FROM information_schema.columns WHERE column_name IN ('ttbtaxn_void_ind','ttbtaxn_test_mode_ind');
            DROP TABLE taismgr.ttbtaxn;
        """)
        row, = self.rows()
        self.assertEqual(row["Overall Status"], "Match")
        self.assertIsNone(row["Void Indicator"])
        self.assertIsNone(row["Test Mode Indicator"])

    def test_capped_response_subdivides_then_rejects_partial_single_id(self):
        self.upload("001", "B", "C")
        def capped(sql):
            frame = self.query(sql)
            if "result_rows" in frame and len(set(frame["cwid"])) > 1:
                return frame.head(1)
            return frame
        self.client.run_sql.side_effect = capped
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(self.client.run_sql.call_count, 6)
        self.context.parameters["output_file"] = self.output.with_name("partial.xlsx")
        def partial(sql):
            frame = self.query(sql)
            if "result_rows" in frame:
                frame.attrs["rows_truncated"] = True
            return frame
        self.client.run_sql.side_effect = partial
        with self.assertRaisesRegex(WorkflowUserError, "truncated"):
            self.run_review()
        self.assertFalse(self.context.parameters["output_file"].exists())

    def test_access_cancellation_unsafe_input_and_no_overwrite(self):
        self.policy.is_administrator.return_value = False
        with self.assertRaisesRegex(ValueError, "administrator"):
            self.run_review()
        self.policy.is_administrator.return_value = True
        self.upload("A'B")
        with self.assertRaisesRegex(ValueError, "A1"):
            self.run_review()
        self.upload("001")
        self.output.write_bytes(b"preserve")
        with self.assertRaisesRegex(ValueError, "already exists"):
            self.run_review()
        self.assertEqual(self.output.read_bytes(), b"preserve")
        self.context.cancellation.request()
        with self.assertRaises(WorkflowCancelled):
            self.run_review()
        self.auth.assert_not_called()

    def test_registry_access_and_manual_year_override(self):
        policy = AccessConfiguration({}, {"staff": frozenset({"*"}), "administrator": frozenset({"*"})})
        self.assertFalse(filter_workflows_for_view([self.definition], policy, "staff"))
        self.assertTrue(filter_workflows_for_view([self.definition], policy, "administrator"))
        values = {"cwid_file": str(self.source), "tax_year": "2025", "output_file": str(self.output)}
        params = parse_parameters(self.definition.parameters, values)
        self.context = replace(self.context, parameters=params)
        self.add(1, "TUIT", 999, "202510", day="2025-12-31")
        row, = self.rows()
        self.assertEqual(row["Tax Year"], 2025)
        self.assertEqual(self.reviews["001"].boxes[1].calculated, 999)
        self.assertEqual(row["Box 1 TSATAXN"], 999)
        self.assertEqual(row["Box 1 Carryover"], 5)
        self.assertEqual(row["Box 1 Status"], "Match")
        with self.assertRaises(ValueError):
            parse_parameters(self.definition.parameters, dict(values, tax_year="2026 OR 1=1"))

    def test_failed_detail_recheck_does_not_publish(self):
        def corrupt(sql):
            frame = self.query(sql)
            if "result_rows" in frame:
                frame.loc[0, "amount"] = "0.01"
            return frame
        self.client.run_sql.side_effect = corrupt
        with self.assertRaises(WorkflowUserError):
            self.run_review()
        self.assertFalse(self.output.exists())

    def test_cancel_after_metadata_prevents_account_lookup(self):
        def cancel(sql):
            self.context.cancellation.request()
            return self.query(sql)
        self.client.run_sql.side_effect = cancel
        with self.assertRaises(WorkflowCancelled):
            self.run_review()
        self.assertEqual(self.client.run_sql.call_count, 1)
        self.assertFalse(self.output.exists())

    def test_batch_boundaries_and_missing_population(self):
        self.upload(*(f"UNMATCHED-{i}" for i in range(101)))
        self.assertEqual(len(self.rows()), 101)
        self.assertEqual(self.client.run_sql.call_count, 3)
        self.assertEqual(self.book["Box 4"].max_row, 1)
        self.context.parameters["output_file"] = self.output.with_name("missing.xlsx")
        self.upload("B", "C")
        def omit(sql):
            frame = self.query(sql)
            if "result_rows" in frame:
                frame = frame.iloc[:1].copy()
                frame["result_rows"] = 1
            return frame
        self.client.run_sql.side_effect = omit
        with self.assertRaises(WorkflowUserError):
            self.run_review()
        self.assertFalse(self.context.parameters["output_file"].exists())

    def test_invalid_excel_text_is_not_echoed_in_writer_error(self):
        self.db.execute("UPDATE taismgr.ttbtaxn SET ttbtaxn_grad_stud_ind=?", ("sensitive\x01text",))
        with self.assertRaisesRegex(WorkflowUserError, "Excel") as error:
            self.run_review()
        self.assertNotIn("sensitive", str(error.exception))
        self.assertTrue(error.exception.__suppress_context__)
        self.assertFalse(self.output.exists())

    def test_failure_redacts_account_information(self):
        self.client.run_sql.side_effect = RuntimeError("sensitive student details")
        with self.assertRaises(WorkflowUserError) as error:
            self.run_review()
        self.assertNotIn("sensitive student details", str(error.exception))
        self.assertFalse(self.output.exists())
