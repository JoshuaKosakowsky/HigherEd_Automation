"""Verify the native SQL and the app export with synthetic Banner records."""

import sqlite3
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
from openpyxl import load_workbook

from app.gui.models import WorkflowContext, WorkflowMode
from app.gui.services.insights import run_insights_connection
from shared.banner.term import get_banner_term
from shared.insights.paged_report import ROW_COUNT, ROW_NUMBER
from shared.insights.query_catalog import get_query


QUERY = get_query("current_term_account_balances")
COLUMNS = ("CWID", "First Name", "Last Name", "Registration Term", "Account Balance",
           "Preferred Phone")


class CurrentTermAccountBalanceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_function("TO_CHAR", 2, lambda value, pattern: date.fromisoformat(value).strftime(
            {"YYYY": "%Y", "MMDD": "%m%d"}[pattern]
        ))
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS saturn;
            ATTACH DATABASE ':memory:' AS taismgr;
            CREATE TABLE saturn.sfrstcr (sfrstcr_pidm INTEGER, sfrstcr_term_code TEXT,
                sfrstcr_rsts_code TEXT);
            CREATE TABLE saturn.stvrsts (stvrsts_code TEXT, stvrsts_incl_sect_enrl TEXT);
            INSERT INTO saturn.stvrsts VALUES ('RE', 'Y'), ('RW', ' y '), ('WL', 'N'), ('DW', 'N');
            CREATE TABLE saturn.spriden (spriden_pidm INTEGER, spriden_id TEXT,
                spriden_first_name TEXT, spriden_last_name TEXT, spriden_change_ind TEXT);
            CREATE TABLE saturn.sprtele (sprtele_pidm INTEGER, sprtele_seqno INTEGER,
                sprtele_phone_area TEXT, sprtele_phone_number TEXT, sprtele_phone_ext TEXT,
                sprtele_primary_ind TEXT, sprtele_status_ind TEXT);
            CREATE TABLE saturn.sprhold (sprhold_pidm INTEGER, sprhold_hldd_code TEXT,
                sprhold_from_date TEXT, sprhold_to_date TEXT);
            CREATE TABLE taismgr.tbraccd (tbraccd_pidm INTEGER, tbraccd_term_code TEXT,
                tbraccd_detail_code TEXT, tbraccd_amount NUMERIC);
            CREATE TABLE taismgr.tbbdetc (tbbdetc_detail_code TEXT, tbbdetc_type_ind TEXT);
            INSERT INTO taismgr.tbbdetc VALUES ('CHARGE', 'C'), ('PAY', ' p '),
                ('BAD', 'X'), ('DUP', 'C'), ('DUP', 'C');
        """)

    def register(self, pidm, term="209980", status="RE"):
        self.db.execute("INSERT INTO saturn.sfrstcr VALUES (?, ?, ?)", (pidm, term, status))

    def account(self, pidm, amount, *, term="209980", status="RE"):
        self.register(pidm, term, status)
        self.db.execute("INSERT INTO saturn.spriden VALUES (?, ?, 'Synthetic', 'Student', NULL)",
                        (pidm, f"TEST-{pidm}"))
        self.post(pidm, amount, term)

    def post(self, pidm, amount, term="209980", code="CHARGE"):
        self.db.execute("INSERT INTO taismgr.tbraccd VALUES (?, ?, ?, ?)", (pidm, term, code, amount))

    def run_sql(self, sql, run_date=date(2099, 10, 2)):
        # Run the report itself with a fixed clock and a PostgreSQL date-format shim.
        return pd.read_sql_query(sql.replace("CURRENT_DATE", f"'{run_date.isoformat()}'"), self.db)

    def report(self, run_date=date(2099, 10, 2)):
        result = self.run_sql(QUERY.render_sql(), run_date)
        self.assertEqual(tuple(result.columns), (*COLUMNS, ROW_COUNT, ROW_NUMBER))
        self.assertEqual(result[ROW_COUNT].tolist(), [len(result)] * len(result))
        self.assertEqual(result[ROW_NUMBER].tolist(), list(range(1, len(result) + 1)))
        return result

    def test_active_registrations_and_all_term_net_balance_include_collections(self):
        self.account(1, 60, status="RW")
        self.register(1, status="RE")
        self.post(1, 600, "209880")
        self.post(1, 200, "210010", "PAY")
        self.post(1, -10, "209955")
        self.post(1, -5, "209910", "PAY")
        self.db.executemany("INSERT INTO saturn.sprhold VALUES (1, 'CO', ?, ?)", [
            ("2099-01-01", "2100-01-01"), ("2098-01-01", "2098-12-31"),
        ])
        for pidm, status in ((2, "WL"), (3, "DW"), (4, "UNKNOWN")):
            self.account(pidm, 500, status=status)
        self.account(5, 500, term="209955")
        self.account(6, 1)
        self.post(6, 99, "209880")
        self.post(6, 1, "209980", "PAY")

        result = self.report()
        self.assertEqual(result["CWID"].tolist(), ["TEST-1", "TEST-6"])
        self.assertEqual(result["Account Balance"].tolist(), [455, 99])
        self.assertEqual(result["Registration Term"].tolist(), ["209980", "209980"])

    def test_term_boundary_dates_agree_with_mines_configuration(self):
        for pidm, term in enumerate(("209910", "209955", "209980", "210010"), 1):
            self.account(pidm, 50, term=term)
        for value in ("2099-05-15", "2099-05-16", "2099-07-15", "2099-07-16",
                      "2099-12-31", "2100-01-01"):
            with self.subTest(run_date=value):
                run_date = date.fromisoformat(value)
                self.assertEqual(self.report(run_date)["Registration Term"].tolist(),
                                 [get_banner_term(run_date).code])

    def test_nonpositive_and_unreliable_balances_are_excluded(self):
        self.account(1, 0.004)
        self.account(2, 0.006)
        self.account(3, 100)
        self.post(3, 100, "209955", "PAY")
        self.account(4, -30)
        for pidm, (amount, code) in enumerate(((None, "CHARGE"), (5, "UNKNOWN"),
                                               (5, "BAD"), (5, "DUP")), 5):
            self.account(pidm, 100)
            self.post(pidm, amount, "209910", code)
        self.register(9)

        result = self.report()
        self.assertEqual(result["CWID"].tolist(), ["TEST-2"])
        self.assertEqual(result["Account Balance"].tolist(), [0.01])

    def test_only_unique_current_identities_are_reported(self):
        self.account(1, 100)
        self.account(2, 50)
        self.register(3)
        self.post(3, 25)
        self.db.executemany("INSERT INTO saturn.spriden VALUES (?, ?, 'Synthetic', 'Student', ?)", [
            (1, "OLD-1", "I"), (2, "OTHER-2", None), (3, "OLD-3", "I"),
        ])
        self.db.executemany("INSERT INTO saturn.sprtele VALUES (?, 1, NULL, '5550100', NULL, 'Y', NULL)",
                            [(1,), (2,), (3,)])

        result = self.report()
        self.assertEqual(result["CWID"].tolist(), ["TEST-1", None, None])
        self.assertEqual(result["Preferred Phone"].tolist(), ["5550100", None, None])

    def test_one_active_primary_phone_per_student_without_dropping_missing_contacts(self):
        for pidm in range(1, 5):
            self.account(pidm, 100 - pidm)
        self.db.executemany("INSERT INTO saturn.sprtele VALUES (?, ?, ?, ?, ?, ?, ?)", [
            (1, 1, None, "5550100", None, "Y", "A"),
            (1, 2, " 303 ", " 5550101 ", " 42 ", "Y", None),
            (1, 2, None, "5550102", None, "Y", "A"),
            (1, 3, None, "5550103", None, "Y", " i "),
            (1, 4, None, "   ", None, "Y", "A"),
            (1, 5, None, "5550105", None, "N", "A"),
            (1, None, None, "5550100", None, "Y", "A"),
            (2, 1, " ", "5550106", " ", "Y", "A"),
            (3, 1, None, "5550107", None, "N", "A"),
        ])

        result = self.report()
        self.assertEqual(result["CWID"].tolist(), ["TEST-1", "TEST-2", "TEST-3", "TEST-4"])
        self.assertEqual(result["Account Balance"].tolist(), [99, 98, 97, 96])
        self.assertEqual(result["Preferred Phone"].tolist(), ["(303) 5550101 x42", "5550106", None, None])

    def test_app_exports_the_native_report_without_pagination_columns(self):
        self.account(1, 50)
        self.account(2, 100)
        self.db.execute("INSERT INTO saturn.sprtele VALUES (2, 1, '303', '5550102', '42', 'Y', NULL)")
        with tempfile.TemporaryDirectory() as directory, patch(
            "app.gui.services.insights.get_shared_gui_access_path",
            return_value=Path(directory) / "access.json",
        ), patch("app.gui.services.insights.load_access_configuration") as policy, patch(
            "app.gui.services.insights.build_authenticated_client"
        ) as build:
            policy.return_value.is_administrator.return_value = True
            client = MagicMock()
            client.__enter__.return_value = client
            build.return_value = (client, "cached session")
            # Simulate an API page limit smaller than the client's requested size.
            client.run_sql.side_effect = lambda sql: self.run_sql(sql.replace("LIMIT 1000", "LIMIT 1"))
            output = Path(directory) / "account_balances.xlsx"
            result = run_insights_connection(WorkflowContext("insights_query_export", {
                "action": "query_export", "query_id": QUERY.query_id, "output_path": str(output),
            }, WorkflowMode.TEST))
            self.assertTrue(result.success, result.message)
            self.assertEqual(client.run_sql.call_count, 2)
            report_sql = QUERY.sql_path.read_text(encoding="utf-8").strip().removesuffix(";")
            for call in client.run_sql.call_args_list:
                self.assertIn(report_sql, call.args[0])
            workbook = load_workbook(output, read_only=True)
            try:
                headings, first, second = workbook.active.values
                self.assertEqual(headings, COLUMNS)
                self.assertEqual((first[0], *first[-2:]), ("TEST-2", 100, "(303) 5550102 x42"))
                self.assertEqual((second[0], *second[-2:]), ("TEST-1", 50, None))
            finally:
                workbook.close()
