"""Run the standalone TSAACCT query against synthetic Banner records."""

import sqlite3
import unittest
from pathlib import Path


QUERY = (Path(__file__).resolve().parents[2] / "query" / "AR" / "holds"
         / "tsaacct_delinquency_balances.sql").read_text(encoding="utf-8")


class TsaacctDelinquencyBalanceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.create_function("CHR", 1, chr)
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS taismgr;
            ATTACH DATABASE ':memory:' AS saturn;
            CREATE TABLE taismgr.tbbacct (tbbacct_pidm INTEGER, tbbacct_deli_code TEXT);
            CREATE TABLE saturn.spriden (spriden_pidm INTEGER, spriden_id TEXT,
                spriden_first_name TEXT, spriden_last_name TEXT, spriden_change_ind TEXT);
            CREATE TABLE taismgr.tbraccd (tbraccd_pidm INTEGER, tbraccd_term_code TEXT,
                tbraccd_detail_code TEXT, tbraccd_amount NUMERIC);
            CREATE TABLE taismgr.tbbdetc (tbbdetc_detail_code TEXT, tbbdetc_type_ind TEXT);
            INSERT INTO taismgr.tbbdetc VALUES ('CHG', 'C'), ('PAY', ' p '),
                ('BAD', 'X'), ('DUP', 'C'), ('DUP', 'C');
        """)

    def account(self, pidm, code):
        self.db.execute("INSERT INTO taismgr.tbbacct VALUES (?, ?)", (pidm, code))
        self.db.execute("INSERT INTO saturn.spriden VALUES (?, ?, 'Sam', 'Example', NULL)",
                        (pidm, f"TEST-{pidm}"))

    def test_all_nonblank_codes_include_paid_and_credit_accounts(self):
        for pidm, code in enumerate([" rh ", "Z1", None, "", "   ", "\t \r\n"], 1):
            self.account(pidm, code)
        self.db.executescript("""
            INSERT INTO taismgr.tbraccd VALUES
                (1, '209980', 'CHG', 100), (1, '210010', 'PAY', 100),
                (2, '209980', 'CHG', 100), (2, '210010', 'PAY', 125);
        """)
        result = self.db.execute(QUERY)
        self.assertEqual([col[0] for col in result.description], [
            "CWID", "Last Name", "First Name", "Delinquency Code", "Current Account Balance",
        ])
        self.assertEqual(result.fetchall(), [
            ("TEST-1", "Example", "Sam", "RH", 0),
            ("TEST-2", "Example", "Sam", "Z1", -25),
        ])

    def test_distinct_codes_share_one_balance_with_signed_reversals(self):
        self.account(1, "RH")
        self.db.executescript("""
            INSERT INTO taismgr.tbbacct VALUES (1, ' rh '), (1, 'Z2');
            INSERT INTO saturn.spriden VALUES (1, 'OLD', 'Prior', 'Name', 'N');
            INSERT INTO taismgr.tbraccd VALUES
                (1, '209980', 'CHG', 120.006), (1, '210010', 'PAY', 40),
                (1, '209980', 'CHG', -10), (1, '210010', 'PAY', -5);
        """)
        self.assertEqual(self.db.execute(QUERY).fetchall(), [
            ("TEST-1", "Example", "Sam", "RH", 75.01),
            ("TEST-1", "Example", "Sam", "Z2", 75.01),
        ])

    def test_no_activity_or_incomplete_postings_leave_balance_unknown(self):
        self.account(1, "Z3")
        for pidm, (detail, amount) in enumerate(
            [("CHG", None), ("MISSING", 10), ("BAD", 10), ("DUP", 10)], 2
        ):
            self.account(pidm, "Z3")
            self.db.executemany("INSERT INTO taismgr.tbraccd VALUES (?, '209980', ?, ?)",
                                [(pidm, "CHG", 100), (pidm, detail, amount)])
        self.assertEqual(self.db.execute(QUERY).fetchall(), [
            (f"TEST-{pidm}", "Example", "Sam", "Z3", None) for pidm in range(1, 6)
        ])

    def test_missing_or_ambiguous_identity_preserves_account_and_balance(self):
        self.account(1, "Z4")
        self.db.executescript("""
            INSERT INTO saturn.spriden VALUES (1, 'SECOND', 'Other', 'Name', NULL);
            INSERT INTO taismgr.tbbacct VALUES (2, 'Z5');
            INSERT INTO taismgr.tbraccd VALUES (1, '209980', 'CHG', 50), (2, '209980', 'CHG', 25);
        """)
        self.assertEqual(self.db.execute(QUERY).fetchall(), [
            (None, None, None, "Z4", 50), (None, None, None, "Z5", 25),
        ])
