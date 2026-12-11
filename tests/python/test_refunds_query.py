from __future__ import annotations

import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import unittest
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

import pandas as pd
from openpyxl import load_workbook

from data_processing.refunds import REPORT_COLUMNS, RefundParameters, allocate_refunds
from data_processing.refunds.export import (
    REFUND_BREAKDOWN_COLUMNS, WORKBOOK_HEADERS, WORKBOOK_COLUMNS, THIRD_PARTY_COLUMNS,
)
from data_processing.refunds.extract import (
    ExtractSettings, render_extract_sql, render_non_allowable_policy_sql, render_student_address_sql,
)
from data_processing.refunds.pipeline import run_refund_download_pipeline, run_standalone_refund_pipeline
from tests.python import test_refunds_workflow as python_cases


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
REFUNDS_QUERY = REPOSITORY_ROOT / "query" / "AR" / "refunds" / "Refunds.sql"


def address_row(*, address_type="PR", sequence=1, nation="US", state="CO",
                status=None, from_date=None, to_date=None, street="1 Synthetic Road",
                zip_code="80401", pidm=1):
    return (pidm, address_type, sequence, street, None, None, "Synthetic City",
            state, zip_code, nation, status, from_date, to_date)


class RefundsQueryContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.query = REFUNDS_QUERY.read_text(encoding="utf-8")
        cls.normalized_query = re.sub(r"\s+", " ", cls.query).upper()

    def section(self, start: str, end: str) -> str:
        return self.query[self.query.index(start) : self.query.index(end)].upper()

    def test_query_is_one_read_only_statement(self) -> None:
        body = re.sub(r"/\*.*?\*/|--[^\n]*", "", self.query, flags=re.S)
        body = re.sub(r"'(?:''|[^'])*'", "''", body)
        self.assertEqual(body.count(";"), 1)
        self.assertNotRegex(body.upper(), r"\b(CREATE|INSERT|UPDATE|DELETE|DROP|TRUNCATE|CALL)\b")
        self.assertTrue(body.lstrip().startswith("WITH RECURSIVE"))

    def test_history_is_loaded_once_after_candidate_selection(self) -> None:
        screening = self.section("screening_transactions AS MATERIALIZED", "account_balance_rollup AS")
        self.assertIn("FROM REPORT_SCOPE_PIDMS V", screening)
        self.assertIn("T.TBRACCD_PIDM = V.PIDM", screening)
        self.assertNotIn("TAISMGR.TBRACCD", self.query[self.query.index("account_balance_rollup AS"):].upper())
        self.assertNotIn("AND F.FULL_ACCOUNT_BALANCE < 0", self.normalized_query)

    def test_recursion_uses_per_account_vectors_without_pair_relation_rescans(self) -> None:
        allocation = self.section("allocation_final AS MATERIALIZED", "allocation_transfer_summary AS")
        self.assertIn("CROSS JOIN LATERAL", allocation)
        self.assertIn("I.PRIORITY_MATCHES", allocation)
        self.assertIn("MIN(K.VALUE::INTEGER)", allocation)
        self.assertIn("TITLE_IV_GIVEN_BY_FY", allocation)
        self.assertIn("TITLE_IV_RECEIVED_BY_FY", allocation)
        self.assertNotIn("JOIN ALLOCATION_PAIRS", allocation)
        self.assertNotIn("JOIN NUMBERED_PAYMENT_SOURCES", allocation)
        self.assertNotIn("PRECURRENT_LOCAL_ALLOCATION", self.normalized_query)

    def test_settlement_requires_known_zero_balances(self) -> None:
        history = self.section("open_term_balances AS", "allocation_ledger AS")
        self.assertIn("RAW_TRANSACTION_BALANCE IS DISTINCT FROM 0", history)
        self.assertIn("CUMULATIVE_BALANCE = 0 AND UNRESOLVED_PREFIX = 0", history)

    def test_whole_account_settlement_uses_individual_balances_and_known_amounts(self) -> None:
        start = self.query.index("account_balance_rollup AS (")
        end = self.query.index("\n/*", start)
        # Execute the production account screening CTEs. MAX of boolean inputs
        # is SQLite's equivalent of PostgreSQL BOOL_OR for these non-null flags.
        query = "WITH " + self.query[start:end].rstrip().removesuffix(",")
        query = query.replace("BOOL_OR(", "MAX(")
        query += " SELECT pidm FROM account_balances ORDER BY pidm"
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("""CREATE TABLE screening_transactions (
            pidm int, accounting_amount numeric, type_ind text, is_payment bool,
            is_title_iv int, raw_amount numeric, is_charge bool,
            non_allowable_charge_ind text, raw_transaction_balance numeric,
            amount_missing_ind int, activity_date text)
        """)
        for pidm, fee_balance, aid_balance, aid_amount in (
            (1, 0, 0, 1040),       # Fully settled, including the current term.
            (2, 40, -40, 1040),    # Zero total, two unresolved transactions.
            (3, None, 0, 1040),    # Missing charge balance.
            (4, 0, None, 1040),    # Missing aid balance.
            (5, 0, 0, 1050),       # Real net credit despite zero row balances.
            (6, 0, 0, 1040),       # Additional missing amount below.
            (7, 0, 0, 1040),       # Additional offsetting rows below.
        ):
            database.executemany("INSERT INTO screening_transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                (pidm, 1000, "C", False, 0, 1000, True, "N", 0, 0, "2099-08-31"),
                (pidm, 40, "C", False, 0, 40, True, "Y", fee_balance, 0, "2099-08-31"),
                (pidm, -aid_amount, "P", True, 1, aid_amount, False, None, aid_balance, 0, "2099-08-31"),
            ])
        database.executemany("INSERT INTO screening_transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
            (6, 0, "C", False, 0, 0, True, "N", 0, 1, "2099-08-31"),
            (7, 40, "C", False, 0, 40, True, "Y", 40, 0, "2099-08-31"),
            (7, -40, "C", False, 0, -40, True, "Y", -40, 0, "2099-08-31"),
        ])
        self.assertEqual([row[0] for row in database.execute(query)], [2, 3, 4, 5, 6, 7])

    def test_title_iv_exception_retains_source_reconciliation(self) -> None:
        totals = self.section("refund_totals AS", "joined AS")
        self.assertIn("UC.UNPAID_CHARGE_AMOUNT = UC.NON_ALLOWABLE_BALANCE", totals)
        self.assertIn("BS.UNUSED_TITLE_IV_AMOUNT", totals)
        split = self.section("joined AS", "parent_plus_calculation AS")
        self.assertIn("COALESCE(SC.MISSING_AID_BALANCE_COUNT, 0) > 0", split)
        self.assertIn("<> FT.TOTAL_REFUND_AMOUNT", split)

    def test_schema_inventory_requires_new_metadata(self) -> None:
        schema_query = REFUNDS_QUERY.with_name("validate_refund_schema.sql").read_text(
            encoding="utf-8"
        )
        self.assertIn("('TAISMGR', 'TBBDETC', 'PRIORITY')", schema_query)
        self.assertIn("('TAISMGR', 'TBBDETC', 'DCAT_CODE')", schema_query)
        self.assertIn("('TAISMGR', 'TBBDETC', 'TIV_IND')", schema_query)
        self.assertNotIn("NON_ALLOW_CHG_IND", schema_query)

    def test_stored_aid_comparison_only_blocks_missing_source_data(self) -> None:
        start = self.query.index("stored_balance_comparison AS MATERIALIZED (")
        start = self.query.index("SELECT", start)
        comparison = self.query[start:self.query.index("\n),", start)]
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.executescript("""
            CREATE TABLE account_balances (pidm int);
            INSERT INTO account_balances VALUES (1);
            CREATE TABLE numbered_payment_sources (
                pidm int, payment_key int, stored_unused_amount numeric,
                fund_type text, stored_balance_missing bool);
            CREATE TABLE selected_balance_sources (
                pidm int, payment_key int, source_credit_amount numeric);
            INSERT INTO selected_balance_sources VALUES (1, 1, 100);
        """)
        for fund_type in ("TITLE_IV", "NON_TITLE_IV_FA", "CASH"):
            for unused, missing in ((0, False), (50, False), (150, False), (0, True)):
                with self.subTest(fund_type=fund_type, unused=unused, missing=missing):
                    database.execute("DELETE FROM numbered_payment_sources")
                    database.execute("INSERT INTO numbered_payment_sources VALUES (1, 1, ?, ?, ?)",
                                     (unused, fund_type, missing))
                    pidm, differences, missing_aid = database.execute(comparison).fetchone()
                    self.assertEqual(pidm, 1)
                    self.assertEqual(differences, 1)
                    self.assertEqual(missing_aid, int(missing and fund_type != "CASH"))

    def test_recipient_and_review_gates_preserve_reconciliation_and_authorization(self) -> None:
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.create_function("GREATEST", 2, max)
        for label, start_marker, end_marker, base, blockers in (
            ("recipient", "CASE WHEN v.invalid_priority_count > 0", " AS refund_split_blocked_ind",
             {"ft.total_refund_amount": 100, "bs.balance_source_credit_total": 100,
              "al.included_balance": -100},
             {"fr.missing_fdpl_auth_count": 1, "fr.conflicting_fdpl_auth_count": 1,
              "sc.missing_aid_balance_count": 1, "bs.balance_source_credit_total": 101,
              "al.included_balance": -99, "v.invalid_charge_flag_count": 1,
              "v.future_term_count": 1, "n.void_review_count": 1}),
            ("review", "CASE WHEN j.refund_split_blocked_ind = 'Y'", " AS allocation_review_required_ind",
             {"j.refund_split_blocked_ind": "N", "j.total_refund_amount": 100,
              "j.balance_source_credit_total": 100, "j.full_account_balance": -100},
             {"j.refund_split_blocked_ind": "Y", "j.missing_transaction_balance_count": 1,
              "j.balance_source_credit_total": 101, "j.unpaid_charge_amount": 1}),
        ):
            start = self.query.index(start_marker)
            expression = self.query[start:self.query.index(end_marker, start)]
            fields = dict.fromkeys(re.findall(r"\b\w+\.\w+\b", expression), 0)
            fields.update(base)
            # Include the diagnostic count even when the gate does not read it.
            fields[f"{'sc' if label == 'recipient' else 'j'}.stored_balance_difference_count"] = 2
            for changed, value in [(None, None), *blockers.items()]:
                with self.subTest(gate=label, blocker=changed):
                    values = fields | ({changed: value} if changed else {})
                    aliases = sorted({key.split('.')[0] for key in values})
                    sources, parameters = [], []
                    for alias in aliases:
                        columns = [key for key in values if key.startswith(alias + '.')]
                        sources.append("(SELECT " + ", ".join(f"? AS {key.split('.')[1]}" for key in columns) + f") {alias}")
                        parameters.extend(values[key] for key in columns)
                    result = database.execute(f"SELECT {expression} FROM " + " CROSS JOIN ".join(sources), parameters).fetchone()[0]
                    self.assertEqual(result, "Y" if changed else "N")

    def test_future_credit_and_tppy_term_balances_execute_without_server(self) -> None:
        start = self.query.index("account_term_balances AS MATERIALIZED (")
        end = self.query.index("/* Clearing uses original surviving payments", start)
        fragment = self.query[start:end].rstrip().removesuffix(",")
        # SQLite MAX is equivalent to BOOL_OR for these non-null test flags.
        statement = "WITH params AS (SELECT '209980' AS target_term), " + fragment.replace("BOOL_OR(", "MAX(")
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.execute("""CREATE TABLE candidate_transactions (
            pidm int, term_code text, term_sort int, accounting_amount numeric,
            amount_missing_ind int, detail_code text)
        """)
        database.executemany("INSERT INTO candidate_transactions VALUES (?, ?, ?, ?, ?, ?)", [
            (1, "210010", 210010, -100, 0, "PAY0"),  # Credit in a future term.
            (2, "210010", 210010, 100, 0, "TUIN"),   # Debt is not credit.
            (3, "210010", 210010, -100, 0, "PAY0"),
            (3, "210010", 210010, 100, 0, "TUIN"),   # Same-term net zero.
            (4, "209980", 209980, -100, 0, "PAY0"),  # Current-term credit.
            (5, "210010", 210010, -100, 0, "PAY0"),
            (5, "210055", 210055, 100, 0, "TUIN"),   # Other terms do not offset.
            (6, "210010", 210010, -100, 0, "TPPY"),
            (6, "210010", 210010, 0, 1, "TUIN"),     # Unknown: sponsor review only.
            (7, "210099", None, -100, 0, "PAY0"),    # Unsupported term.
            (8, "210010", 210010, -100, 0, "TPPY"),
            (8, "210010", 210010, 100, 0, "TPPY"),
            (8, "210010", 210010, -1, 0, "PAY0"),    # Reversed TPPY, net credit.
            (9, "210010", 210010, -100, 0, "TPPY"),
            (9, "210010", 210010, 100, 0, "TUIN"),   # Paid sponsor term.
            (10, "210010", 210010, -100, 0, "PAY0"),
            (10, "210055", 210055, -100, 0, "PAY0"), # One result per account.
        ])
        self.assertEqual(database.execute(statement + " SELECT pidm FROM future_term_credit_review ORDER BY pidm").fetchall(),
                         [(1,), (5,), (8,), (10,)])
        self.assertEqual(database.execute(statement + " SELECT pidm FROM tppy_credit_term_review ORDER BY pidm").fetchall(),
                         [(6,), (8,)])

    def test_title_iv_balance_due_display_is_binary(self) -> None:
        # Execute the actual final-column expression without requiring a live server.
        start = self.query.index("CASE WHEN f.total_refund_amount > GREATEST(-f.full_account_balance, 0)")
        end = self.query.index(" AS title_iv_balance_due_note", start)
        expression = self.query[start:end]
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.create_function("GREATEST", 2, max)
        for refund, balance, blocked, expected in (
            (200, -100, "N", "Yes"),
            (200, 0, "N", "Yes"),
            (200, 100, "N", "Yes"),
            (200, -100, "Y", "No"),
            (200, -200, "N", "No"),
        ):
            with self.subTest(refund=refund, balance=balance, blocked=blocked):
                actual = database.execute(
                    f"SELECT {expression} FROM (SELECT ? AS total_refund_amount, "
                    "? AS full_account_balance, ? AS refund_split_blocked_ind) f",
                    (refund, balance, blocked),
                ).fetchone()[0]
                self.assertEqual(actual, expected)

    def test_posted_refund_history_and_void_matching_execute_without_server(self) -> None:
        start = self.query.index("refund_history_balances AS MATERIALIZED (")
        end = self.query.index("net_source_checks AS MATERIALIZED (", start)
        fragment = self.query[start:end].rstrip().removesuffix(",")
        fragment = fragment.replace("p.target_term::integer", "CAST(p.target_term AS integer)")
        statement = """WITH params AS (SELECT '209980' AS target_term),
            allocation_transactions AS (
                SELECT * FROM candidate_transactions WHERE term_sort <= 209980
            ), """ + fragment
        database = sqlite3.connect(":memory:")
        self.addCleanup(database.close)
        database.create_function("GREATEST", 2, max)
        database.create_function("LEAST", 2, min)
        database.execute("""CREATE TABLE candidate_transactions (
            pidm int, term_code text, term_sort int, tran_number int,
            detail_code text, raw_amount numeric, raw_transaction_balance numeric,
            accounting_amount numeric, amount_missing_ind int, is_charge bool
        )""")
        normal = python_cases.RefundAllocationTests.issued_refund_then_adjustment()
        voided = python_cases.RefundAllocationTests.voided_check_and_reissue()
        cases = [
            ("funded", normal, [(3, 1000, 1)], []),
            ("void/reissue", voided, [(5, 2000, 1)], []),
            ("unsettled", [replace(t, stored_balance=1000) if t.tran_number == 3 else t
                           for t in normal], [(3, 1000, 0)], []),
            ("unfunded", [python_cases.Transaction("ARFD", "C", "800", 100, tran_number=1),
                          python_cases.Transaction("PAY0", "P", "000", 150, -50, tran_number=2)],
             [(1, 100, 0)], []),
            ("later settled", [python_cases.Transaction("ARFD", "C", "800", 100, tran_number=1),
                               python_cases.Transaction("PAY0", "P", "000", 100, tran_number=2),
                               python_cases.Transaction("NEWG", "P", "000", 50, -50, tran_number=3)],
             [(1, 100, 1)], []),
            ("partial void", [replace(t, amount=-1000) if t.detail_code == "RFDV" else t
                              for t in voided], [(3, 2000, 1), (5, 2000, 0)], [(1, 1)]),
        ]
        for label, transactions, expected, void_checks in cases:
            with self.subTest(case=label):
                database.execute("DELETE FROM candidate_transactions")
                database.executemany("INSERT INTO candidate_transactions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", [
                    (1, t.term, int(t.term), t.tran_number, t.detail_code, t.amount,
                     t.stored_balance, -t.amount if t.type_ind == "P" else t.amount,
                     int(t.amount is None), t.type_ind == "C") for t in transactions
                ])
                actual = database.execute(statement + " SELECT tran_number, refund_amount, settled_history "
                                          "FROM posted_refund_sources ORDER BY tran_number").fetchall()
                self.assertEqual(actual, expected)
                self.assertEqual(database.execute(statement + " SELECT * FROM refund_void_checks").fetchall(), void_checks)

    def test_standalone_policy_matches_maintained_snapshot(self) -> None:
        self.assertEqual(self.query.count("/* BEGIN GENERATED NON-ALLOWABLE CODES */"), 1)
        self.assertEqual(self.query, render_non_allowable_policy_sql(self.query))
        self.assertNotRegex(self.query.lower(), r"tbbde(?:tc|ct)_non_allow_chg_ind")

    def test_standalone_address_selection_matches_shared_source(self) -> None:
        self.assertEqual(self.query.count("/* BEGIN GENERATED STUDENT ADDRESSES */"), 1)
        self.assertEqual(self.query, render_student_address_sql(self.query))


class RefundExtractSqlTests(unittest.TestCase):
    """Execute production extract SQL with only PostgreSQL dialect adapted.

    SQLite fixtures verify population, joins and financial row counts locally;
    the optional PostgreSQL suite remains the native dialect check.
    """

    def setUp(self) -> None:
        self.database = sqlite3.connect(":memory:")
        self.database.row_factory = sqlite3.Row
        for schema in ("taismgr", "saturn", "faismgr"):
            self.database.execute(f"ATTACH DATABASE ':memory:' AS {schema}")
        self.database.create_function("CONCAT", -1, lambda *args: "".join(str(v) for v in args if v is not None))
        self.database.create_function("CONCAT_WS", -1, lambda sep, *args: sep.join(str(v) for v in args if v is not None))
        self.database.create_function("MAKE_DATE", 3, lambda y, m, d: date(int(y), int(m), int(d)).isoformat())

        class DelimitedValues:
            def __init__(self):
                self.values = []

            def step(self, value, sponsor_id, sponsor_pidm, contract_number):
                key = (sponsor_id is None, sponsor_id or "", sponsor_pidm,
                       contract_number is None, contract_number or "")
                self.values.append((key, value))

            def finalize(self):
                return " | ".join(value for _, value in sorted(self.values))

        self.database.create_aggregate("delimited_values", 4, DelimitedValues)
        schemas = {
            "taismgr.tbraccd": "pidm int, term_code text, aidy_code text, tran_number int, detail_code text, amount numeric, balance numeric, effective_date text, activity_date text, feed_date text",
            # Match Insights: neither spelling of Non-Allowable exists here.
            "taismgr.tbbdetc": "detail_code text, desc text, type_ind text, priority text, dcat_code text, tiv_ind text",
            "taismgr.tbbcstu": "stu_pidm int, contract_pidm int, contract_number text, term_code text",
            "taismgr.tbbacct": "pidm int, deli_code text, refund_ind text, activity_date text",
            "saturn.spriden": "pidm int, id text, last_name text, first_name text, change_ind text",
            "saturn.spbpers": "pidm int, dead_ind text, dead_date text, confid_ind text",
            "saturn.sprhold": "pidm int, hldd_code text, to_date text, activity_date text",
            "saturn.spraddr": "pidm int, atyp_code text, seqno int, street_line1 text, street_line2 text, street_line3 text, city text, stat_code text, zip text, natn_code text, status_ind text, from_date text, to_date text",
            "faismgr.rlrpapp": "pidm int, aidy_code text, plus_to_student text, activity_date text",
        }
        for table, columns in schemas.items():
            prefix = table.split(".")[1]
            prefixed = ", ".join(f"{prefix}_{column}" for column in columns.split(", "))
            self.database.execute(f"CREATE TABLE {table} ({prefixed})")
        for code, kind, priority in (("TPPY", "P", "800"), ("Z0LE", "P", "000"), ("FREE", "P", "000"), ("CHG", "C", "899")):
            self.database.execute("INSERT INTO taismgr.tbbdetc VALUES (?, ?, ?, ?, 'CSH', 'N')", (code, "Synthetic", kind, priority))
        for pidm in (1, 2, 3, 4):
            term = "209980" if pidm == 1 else "208080"
            rows = [(pidm, term, "9900", 3, "FREE", 50, -50, "2080-08-01", "2080-08-01", None)]
            if pidm != 3:
                rows += [(pidm, term, "9900", n, "TPPY", amount, 0, "2080-08-01", "2080-08-01", None)
                         for n, amount in ((1, 100), (2, -100))]
            if pidm == 4:
                rows += [(pidm, term, "9900", 4, "CHG", 100, 100, "2080-08-01", "2080-08-01", None)]
            self.database.executemany("INSERT INTO taismgr.tbraccd VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
            self.database.execute("INSERT INTO saturn.spriden VALUES (?, ?, 'Synthetic', 'Student', NULL)", (pidm, f"TEST-{pidm}"))
            self.database.execute("INSERT INTO taismgr.tbbacct VALUES (?, NULL, 'N', '2099-08-31')", (pidm,))
            self.database.execute("INSERT INTO saturn.spraddr VALUES (?, 'PR', 1, '1 Synthetic Road', NULL, NULL, 'Golden', 'CO', '80401', 'US', NULL, NULL, NULL)", (pidm,))
        self.database.executemany("INSERT INTO saturn.spriden VALUES (?, ?, ?, NULL, NULL)",
                                  [(101, "TPS-TEST-1", "Sponsor One"), (102, "TPS-TEST-2", "Sponsor Two")])
        self.database.executemany("INSERT INTO taismgr.tbbcstu VALUES (?, ?, ?, ?)", [
            (1, 101, "0001", "209980"), (1, 101, "0001", "209980"),
            (1, 102, "0002", "209980"), (1, 101, "OLD", "209910"),
        ])
        self.database.executemany("INSERT INTO faismgr.rlrpapp VALUES (1, ?, 'N', '2099-08-31')", [("9900",), ("9899",)])

    def tearDown(self) -> None:
        self.database.close()

    def extract(self, name: str, run_date: date = date(2099, 8, 31),
                target_term: str = "209910") -> pd.DataFrame:
        template = REFUNDS_QUERY.with_name(f"refund_{name}_extract.sql").read_text()
        query = render_extract_sql(template, ExtractSettings(target_term, 1, Path("unused"), run_date=run_date), 0)
        query = query.replace("CAST(run_date - INTERVAL '2 years' AS date)", "date(run_date, '-2 years')")
        query = query.replace("p.run_date - INTERVAL '32 days'", "date(p.run_date, '-32 days')")
        query = query.replace("p.run_date + INTERVAL '1 day'", "date(p.run_date, '+1 day')")
        query = re.sub(r"EXTRACT\(YEAR FROM (\w+)\)", r"SUBSTR(\1, 1, 4)", query)
        query = re.sub(r"DATE '([0-9-]+)'", r"'\1'", query)
        query = query.replace("CAST(h.sprhold_to_date AS date)", "h.sprhold_to_date")
        for column in ("spraddr_from_date", "spraddr_to_date"):
            query = query.replace(f"CAST(a.{column} AS date)", f"a.{column}")
        for column, fallback in (("sponsor_name", "Name"), ("sponsor_id", "ID"), ("contract_number", "Number")):
            expression = f"COALESCE({column}, '[{fallback} unavailable]')"
            query = query.replace(f"STRING_AGG({expression}, ' | '\n            ORDER BY sponsor_id NULLS LAST, sponsor_pidm, contract_number NULLS LAST)",
                                  f"delimited_values({expression}, sponsor_id, sponsor_pidm, contract_number)")
        cursor = self.database.execute(query)
        return pd.DataFrame.from_records([dict(row) for row in cursor.fetchall()],
                                         columns=[column[0] for column in cursor.description])

    def test_context_aggregates_sponsors_without_multiplying_authorizations_or_transactions(self) -> None:
        context = self.extract("context", target_term="209980")
        student = context[context.pidm == 1]
        self.assertEqual(len(student), 2)  # Two PLUS authorizations, not four sponsor combinations.
        self.assertEqual(set(student.sponsor_names), {"Sponsor One | Sponsor Two"})
        self.assertEqual(set(student.sponsor_ids), {"TPS-TEST-1 | TPS-TEST-2"})
        self.assertEqual(set(student.contract_numbers), {"0001 | 0002"})
        self.assertEqual(set(context.extract_row_count), {3})
        self.assertTrue(context[context.pidm == 2].sponsor_names.isna().all())
        transactions = self.extract("transactions")
        self.assertEqual(set(transactions.pidm), {1, 2})  # Old reversed TPPY retained; positive account excluded.
        self.assertEqual(len(transactions), 6)
        self.assertEqual(set(transactions.extract_row_count), {6})
        self.assertIn("feed_date", transactions)
        report = allocate_refunds(transactions, self.extract("context"),
                                  RefundParameters("209910", date(2099, 8, 31)))
        self.assertEqual(dict(zip(report.cwid, report.total_refund_amount)), {"TEST-1": 50, "TEST-2": 50})
        self.assertEqual(set(report.third_party_review_required_ind), {"Y"})

    def test_historical_tppy_still_triggers_review_without_historical_attachments(self) -> None:
        self.database.execute("INSERT INTO taismgr.tbbcstu VALUES (2, 101, 'OLD-2', '208080')")
        row = self.extract("context").query("pidm == 2").iloc[0]
        self.assertIsNone(row.sponsor_ids)
        self.assertIsNone(row.contract_numbers)
        report = allocate_refunds(self.extract("transactions"), self.extract("context"),
                                  RefundParameters("209910", date(2099, 8, 31)))
        self.assertEqual(report.query("cwid == 'TEST-2'").iloc[0].third_party_review_required_ind, "Y")

    def test_real_extract_scope_keeps_title_iv_refunds_on_positive_accounts(self) -> None:
        self.database.executemany("INSERT INTO taismgr.tbbdetc VALUES (?, 'Synthetic', ?, ?, 'FA', ?)",
                                  [("PELL", "P", "800", "Y"), ("LPPF", "C", "789", "N")])
        for pidm, late_fee in ((5, 100), (6, 200), (7, 300)):
            for tran, code, amount, balance in ((1, "CHG", 1000, 0),
                                               (2, "LPPF", late_fee, late_fee),
                                               (3, "PELL", 1200, -200)):
                self.database.execute(
                    "INSERT INTO taismgr.tbraccd VALUES (?, '209910', '9899', ?, ?, ?, ?, '2099-01-01', '2099-01-01', NULL)",
                    (pidm, tran, code, amount, balance))
            self.database.execute("INSERT INTO saturn.spriden VALUES (?, ?, 'Synthetic', 'Student', NULL)",
                                  (pidm, f"TEST-{pidm}"))
            self.database.execute("INSERT INTO taismgr.tbbacct VALUES (?, NULL, 'N', '2099-08-31')", (pidm,))
        transactions = self.extract("transactions")
        self.assertEqual(set(transactions.query("detail_code == 'LPPF'").non_allowable_charge_ind), {"Y"})
        self.assertEqual(set(transactions.query("detail_code == 'PELL'").priority), {"800"})
        report = allocate_refunds(transactions, self.extract("context"),
                                  RefundParameters("209910", date(2099, 8, 31)))
        for pidm, late_fee in ((5, 100), (6, 200), (7, 300)):
            row = report.loc[report.cwid == f"TEST-{pidm}"].iloc[0]
            self.assertEqual(row.total_refund_amount, Decimal(200))
            self.assertEqual(row.full_account_balance, Decimal(late_fee - 200))
            self.assertEqual(row.title_iv_balance_due_note, "Yes")

    def test_settlement_screen_keeps_zero_net_accounts_with_missing_data(self) -> None:
        for pidm, payment_amount, payment_balance in (
            (5, 100, 0), (6, 100, None), (7, None, 0),
        ):
            self.database.executemany(
                "INSERT INTO taismgr.tbraccd VALUES (?, '209910', '9899', ?, ?, ?, ?, "
                "'2099-01-01', '2099-01-01', NULL)",
                [(pidm, 1, "CHG", 100, 0), (pidm, 2, "FREE", payment_amount, payment_balance)],
            )
        for name in ("transactions", "context"):
            with self.subTest(extract=name):
                pids = set(self.extract(name).pidm)
                self.assertNotIn(5, pids)
                self.assertTrue({6, 7}.issubset(pids))

    def test_snapshot_blocks_all_eleven_codes_by_funding_not_priority(self) -> None:
        # Owner's 2026-11-14 snapshot. Include an unlisted charge at 789 to prove
        # priority is not a proxy for the charge restriction.
        codes = {"BIKE": "889", "BLID": "789", "CFEE": "789", "COCC": "779",
                 "COLL": "789", "HCMC": "799", "HLCC": "799", "HLTE": "789",
                 "LPPF": "789", "PENL": "789", "SBAL": "699", "OKAY": "789"}
        self.database.executemany(
            "INSERT INTO taismgr.tbbdetc VALUES (?, 'Synthetic', 'C', ?, 'BIL', 'N')",
            codes.items(),
        )
        cases = []
        for priority in ("800", "000"):
            for title_iv in ("Y", "N"):
                payment_code = f"P{priority[0]}{title_iv}"
                self.database.execute(
                    "INSERT INTO taismgr.tbbdetc VALUES (?, 'Synthetic', 'P', ?, 'FA', ?)",
                    (payment_code, priority, title_iv),
                )
                for code in codes:
                    pidm = len(cases) + 10
                    restricted = title_iv == "Y" and code != "OKAY"
                    cases.append((pidm, code, priority, restricted))
                    for number, detail, amount, balance in (
                        (1, "CHG", 1000, 0), (2, code, 100, 100 if restricted else 0),
                        (3, payment_code, 1200, -200 if restricted else -100),
                    ):
                        self.database.execute(
                            "INSERT INTO taismgr.tbraccd VALUES (?, '209910', '9899', ?, ?, ?, ?, '2099-01-01', '2099-01-01', NULL)",
                            (pidm, number, detail, amount, balance),
                        )
                    self.database.execute(
                        "INSERT INTO saturn.spriden VALUES (?, ?, 'Synthetic', 'Student', NULL)",
                        (pidm, f"TEST-{pidm}"),
                    )
                    self.database.execute(
                        "INSERT INTO taismgr.tbbacct VALUES (?, NULL, 'N', '2099-08-31')", (pidm,),
                    )
                    self.database.execute(
                        "INSERT INTO saturn.spraddr VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        address_row(pidm=pidm),
                    )
        transactions = self.extract("transactions")
        flagged = transactions.loc[transactions.non_allowable_charge_ind == "Y", "detail_code"]
        self.assertEqual(set(flagged), set(codes) - {"OKAY"})
        report = allocate_refunds(transactions, self.extract("context"),
                                  RefundParameters("209910", date(2099, 8, 31)))
        for pidm, code, priority, restricted in cases:
            with self.subTest(code=code, priority=priority, restricted=restricted):
                payment = transactions.loc[(transactions.pidm == pidm) & (transactions.type_ind == "P")].iloc[0]
                self.assertEqual(payment.priority, priority)
                row = report.loc[report.cwid == f"TEST-{pidm}"].iloc[0]
                self.assertEqual(row.student_refund_amount, Decimal(200 if restricted else 100))
                self.assertEqual(row.unpaid_charge_amount, Decimal(100 if restricted else 0))
                self.assertEqual(row.review_status, "READY_FOR_STAFF_REVIEW")
                self.assertEqual(row.title_iv_balance_due_note, "Yes" if restricted else "No")

    def test_missing_detail_metadata_is_not_assumed_allowable(self) -> None:
        self.database.execute(
            "INSERT INTO taismgr.tbraccd VALUES (1, '209910', '9899', 9, 'MISS', 10, 10, '2099-01-01', '2099-01-01', NULL)"
        )
        row = self.extract("transactions").query("detail_code == 'MISS'").iloc[0]
        self.assertIsNone(row.non_allowable_charge_ind)

    def test_sponsor_lists_keep_names_ids_and_contracts_aligned(self) -> None:
        self.database.execute("UPDATE saturn.spriden SET spriden_last_name = 'Zeta' WHERE spriden_pidm = 101")
        self.database.execute("UPDATE saturn.spriden SET spriden_last_name = 'Alpha' WHERE spriden_pidm = 102")
        self.database.execute("INSERT INTO taismgr.tbbcstu VALUES (1, 101, '0003', '209980')")
        row = self.extract("context", target_term="209980").query("pidm == 1").iloc[0]
        self.assertEqual(row.sponsor_names, "Zeta | Zeta | Alpha")
        self.assertEqual(row.sponsor_ids, "TPS-TEST-1 | TPS-TEST-1 | TPS-TEST-2")
        self.assertEqual(row.contract_numbers, "0001 | 0003 | 0002")

    def test_missing_sponsor_identity_retains_contract_for_review(self) -> None:
        self.database.execute("DELETE FROM saturn.spriden WHERE spriden_pidm = 102")
        student = self.extract("context", target_term="209980").query("pidm == 1")
        self.assertIn("[Name unavailable]", student.iloc[0].sponsor_names)
        self.assertIn("[ID unavailable]", student.iloc[0].sponsor_ids)
        self.assertEqual(student.iloc[0].contract_numbers, "0001 | 0002")

    def address_context(self, addresses):
        self.database.execute("DELETE FROM saturn.spraddr WHERE spraddr_pidm = 1")
        self.database.executemany(
            "INSERT INTO saturn.spraddr VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", addresses,
        )
        context = self.extract("context").query("pidm == 1")
        # The two authorization rows must remain two, regardless of address count.
        self.assertEqual(len(context), 2)
        self.assertEqual(context.student_address_review.nunique(dropna=False), 1)
        return context.iloc[0]

    def test_foreign_pr_selects_domestic_pa_without_mixing_address_fields(self):
        row = self.address_context([
            address_row(nation="DE", state="CO"),
            address_row(address_type="PA", nation=None, state="CO", street="2 Synthetic Lane", zip_code="01234"),
        ])
        self.assertEqual(row.student_address_type, "PA")
        self.assertEqual(row.student_address_line1, "2 Synthetic Lane")
        self.assertEqual(row.student_address_zip, "01234")
        self.assertEqual(row.student_address_review, "UPDATE WORKDAY")

    def test_newest_record_per_type_precedes_domestic_selection(self):
        row = self.address_context([
            address_row(sequence=1), address_row(sequence=2, nation="DE"),
            address_row(address_type="TX", street="New address"),
        ])
        self.assertEqual(row.student_address_type, "TX")
        self.assertEqual(row.student_address_line1, "New address")
        self.assertEqual(row.student_address_review, "UPDATE WORKDAY")

    def test_domestic_priority_and_missing_priority_flags(self):
        order = ("PR", "TX", "MA", "PA", "BI")
        for position, selected in enumerate(order):
            with self.subTest(selected=selected):
                addresses = [address_row(address_type=code) for code in reversed(order[position:])]
                row = self.address_context(addresses)
                self.assertEqual(row.student_address_type, selected)
                self.assertEqual(row.student_address_review, None if selected == "PR" else "UPDATE WORKDAY")

    def test_inactive_expired_future_and_blank_records_are_skipped(self):
        addresses = [
            address_row(sequence=1, from_date="2099-08-31", to_date="2099-08-31"),
            address_row(sequence=2, status=" i ", nation="DE"),
            address_row(sequence=3, from_date="2099-09-01", nation="DE"),
            address_row(sequence=4, to_date="2099-08-30", nation="DE"),
            (1, "PR", 5, " ", None, None, None, None, None, None, None, None, None),
        ]
        row = self.address_context(addresses)
        self.assertEqual(row.student_address_nation, "US")
        self.assertIsNone(row.student_address_review)

    def test_blank_nation_uses_confirmed_domestic_states_and_postal_codes(self):
        for state in ("CO", "NY", "DC", "AS", "GU", "MP", "PR", "VI", "AA", "AE", "AP", " co "):
            with self.subTest(state=state):
                row = self.address_context([address_row(nation=" ", state=state)])
                self.assertIsNone(row.student_address_review)
        for nation, state in ((None, None), (None, "ON"), (None, "ZZ"), ("DE", "CO"),
                              (None, "FM"), (None, "MH"), (None, "PW")):
            with self.subTest(nation=nation, state=state):
                row = self.address_context([address_row(nation=nation, state=state)])
                self.assertEqual(row.student_address_review, "Withhold check refund")
        row = self.address_context([address_row(nation=" us ", state=None)])
        self.assertIsNone(row.student_address_review)

    def test_foreign_unknown_and_absent_addresses_withhold_checks(self):
        for addresses in ([], [address_row(nation="DE", state=None)],
                          [address_row(nation=None, state=None)],
                          [address_row(address_type="XX")]):
            with self.subTest(addresses=addresses):
                row = self.address_context(addresses)
                self.assertEqual(row.student_address_review, "Withhold check refund")

    def test_unknown_pr_can_fall_back_to_domestic_bi(self):
        row = self.address_context([
            address_row(nation=None, state=None),
            address_row(address_type="BI"),
        ])
        self.assertEqual(row.student_address_type, "BI")
        self.assertEqual(row.student_address_review, "UPDATE WORKDAY")

    def test_sponsor_attachments_follow_selected_term(self) -> None:
        for term, contracts in (("209910", "OLD"), ("209980", "0001 | 0002"), ("209955", None)):
            with self.subTest(term=term):
                frame = self.extract("context", target_term=term)
                row = frame.query("pidm == 1").iloc[0]
                self.assertEqual(row.sponsor_attachment_term, term)
                self.assertEqual(row.contract_numbers, contracts)


@dataclass(frozen=True)
class RefundTransaction:
    detail_code: str
    type_ind: str
    priority: str | None
    amount: int | str | None
    balance: int | str | None = 0
    term: str = "209980"
    aid_year: str | None = "9900"
    pidm: int = 1
    effective_date: str | None = "2099-08-01"
    activity_date: str = "2099-08-01"
    category: str = "CSH"
    title_iv: str = "N"
    tran_number: int | None = None
    feed_date: str | None = None
    non_allowable: str | None = "N"


class RefundsPostgresPolicyTests(unittest.TestCase):
    """Execute the complete report against synthetic PostgreSQL tables."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.dsn = os.environ.get("REFUNDS_TEST_DSN")
        cls.psql = os.environ.get("REFUNDS_TEST_PSQL") or shutil.which("psql")
        if not cls.dsn:
            raise unittest.SkipTest("Set REFUNDS_TEST_DSN for synthetic PostgreSQL tests")
        if not cls.psql:
            raise RuntimeError("REFUNDS_TEST_DSN is set but psql is unavailable")
        cls.query = REFUNDS_QUERY.read_text(encoding="utf-8")

    @staticmethod
    def worked_example() -> list[RefundTransaction]:
        return [
            RefundTransaction("TUIN", "C", "899", 6000),
            RefundTransaction("FEES", "C", "897", 1000),
            RefundTransaction("OTHR", "C", "700", 500),
            RefundTransaction("PAYA", "P", "899", 2000),
            RefundTransaction("PAYB", "P", "890", 1500),
            RefundTransaction("FDPL", "P", "800", 4000, balance=0,
                              category="FA", title_iv="Y"),
            RefundTransaction("PAYC", "P", "000", 2000, balance=-2000),
        ]

    def run_report(
        self,
        transactions: list[RefundTransaction],
        *,
        authorizations: dict[str, str | list[str]] | None = None,
        refund_hold: bool = False,
        active_ed: bool = True,
        target_term: str = "209980",
        previous_term_override: str | None = None,
        run_date: str = "2099-08-31",
        query: str | None = None,
        context_activity_date: str | None = None,
        addresses: list[tuple[object, ...]] | None = None,
        sponsor_attachments: tuple[tuple[object, ...], ...] = (),
        sponsor_identities: tuple[tuple[object, ...], ...] = (),
        explain: bool = False,
    ) -> list[dict]:
        report_query = re.sub(
            r"\b(?:taismgr|saturn|faismgr)\.", "pg_temp.",
            self.query if query is None else query,
        )
        report_query = report_query.replace(
            "CAST(NULL AS varchar(6)) AS target_term_override",
            f"CAST('{target_term}' AS varchar(6)) AS target_term_override",
        )
        if previous_term_override is not None:
            report_query = report_query.replace(
                "CAST(NULL AS varchar(6)) AS previous_term_override",
                f"CAST('{previous_term_override}' AS varchar(6)) AS previous_term_override",
            )
        report_query = report_query.replace(
            "CURRENT_DATE AS run_date", f"DATE '{run_date}' AS run_date"
        )

        schemas = {
            "tbraccd": "pidm int, term_code text, aidy_code text, tran_number int, "
                "detail_code text, amount numeric, balance numeric, "
                "effective_date date, activity_date timestamp, feed_date date",
            "tbbdetc": "detail_code text, desc text, type_ind text, priority text, "
                "dcat_code text, tiv_ind text",
            "spriden": "pidm int, id text, last_name text, first_name text, change_ind text",
            "spbpers": "pidm int, dead_ind text, dead_date date, confid_ind text, activity_date date",
            "tbbacct": "pidm int, deli_code text, refund_ind text, activity_date date",
            "sprhold": "pidm int, hldd_code text, to_date date, activity_date date",
            "spraddr": "pidm int, atyp_code text, seqno int, street_line1 text, street_line2 text, street_line3 text, city text, stat_code text, zip text, natn_code text, status_ind text, from_date date, to_date date",
            "rlrpapp": "pidm int, aidy_code text, plus_to_student text, activity_date date",
            "tbbcstu": "stu_pidm int, contract_pidm int, contract_number text, term_code text",
        }
        sql = ["BEGIN; SET LOCAL statement_timeout = '20s';"]
        for table, columns in schemas.items():
            prefixed = ", ".join(f"{table}_{column}" for column in columns.split(", "))
            sql.append(f"CREATE TEMP TABLE {table} ({prefixed});")

        def insert(table: str, values: tuple[object, ...]) -> None:
            literals = [
                "NULL" if value is None else "'" + str(value).replace("'", "''") + "'"
                for value in values
            ]
            sql.append(f"INSERT INTO {table} VALUES ({', '.join(literals)});")

        details: dict[str, tuple[str, str | None, str, str]] = {}
        used_numbers: dict[int, set[int]] = {}
        next_numbers: dict[int, int] = {}
        for transaction in transactions:
            definition = (
                transaction.type_ind,
                transaction.priority,
                transaction.category,
                transaction.title_iv,
            )
            if transaction.detail_code in details:
                self.assertEqual(details[transaction.detail_code], definition)
            else:
                details[transaction.detail_code] = definition
                insert("tbbdetc", (transaction.detail_code, "Synthetic source", *definition))

            occupied = used_numbers.setdefault(transaction.pidm, set())
            if transaction.tran_number is None:
                number = next_numbers.get(transaction.pidm, 1)
                while number in occupied:
                    number += 1
            else:
                number = transaction.tran_number
            self.assertNotIn(number, occupied)
            occupied.add(number)
            next_numbers[transaction.pidm] = max(next_numbers.get(transaction.pidm, 1), number + 1)
            insert("tbraccd", (
                transaction.pidm, transaction.term, transaction.aid_year, number,
                transaction.detail_code, transaction.amount, transaction.balance,
                transaction.effective_date, transaction.activity_date, transaction.feed_date,
            ))

        authorization_rows = {"9900": "N"} if authorizations is None else authorizations
        control_date = context_activity_date or run_date
        for address in addresses or []:
            insert("spraddr", address)
        for attachment in sponsor_attachments:
            insert("tbbcstu", attachment)
        for identity in sponsor_identities:
            insert("spriden", identity)
        for pidm in sorted({transaction.pidm for transaction in transactions}):
            if addresses is None:
                insert("spraddr", (pidm, "PR", 1, "1 Synthetic Road", None, None,
                                   "Golden", "CO", "80401", "US", None, None, None))
            insert("spriden", (pidm, f"TEST-{pidm}", "Synthetic", "Example", None))
            insert("spbpers", (pidm, "N", None, "N", run_date))
            insert("tbbacct", (pidm, "RH" if refund_hold else None, "N", control_date))
            if active_ed:
                insert("sprhold", (pidm, "ED", "9999-12-31", control_date))
            for aid_year, values in authorization_rows.items():
                for value in values if isinstance(values, list) else [values]:
                    insert("rlrpapp", (pidm, aid_year, value, control_date))

        if explain:
            # Representative lookup indexes belong only to this temporary fixture.
            sql.extend([
                "CREATE INDEX ON tbraccd (tbraccd_pidm);",
                "CREATE INDEX ON tbraccd (tbraccd_term_code);",
                "CREATE INDEX ON tbraccd (tbraccd_detail_code, tbraccd_effective_date);",
                "CREATE UNIQUE INDEX ON tbbdetc (tbbdetc_detail_code);",
                "CREATE INDEX ON spriden (spriden_id);",
                *(f"ANALYZE {table};" for table in schemas),
            ])
            sql.append("EXPLAIN (ANALYZE, BUFFERS, TIMING OFF, FORMAT JSON) "
                       + report_query.rstrip().removesuffix(";") + "; ROLLBACK;")
        else:
            sql.append(
                "SELECT COALESCE(JSON_AGG(report), '[]'::json) FROM ("
                + report_query.rstrip().removesuffix(";")
                + ") report; ROLLBACK;"
            )
        result = subprocess.run(
            [self.psql, "-X", "-qAt", "--set=ON_ERROR_STOP=1", "--dbname", self.dsn],
            input="\n".join(sql), text=True, capture_output=True, timeout=30, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout, parse_float=Decimal)

    def one(self, transactions: list[RefundTransaction], **kwargs: object) -> dict:
        rows = self.run_report(transactions, **kwargs)
        self.assertEqual(len(rows), 1)
        return rows[0]

    def assert_split(self, row: dict, parent: int | str, student: int | str) -> None:
        parent_amount = Decimal(str(parent))
        student_amount = Decimal(str(student))
        self.assertEqual(row["parent_refund_amount"], parent_amount)
        self.assertEqual(row["student_refund_amount"], student_amount)
        self.assertEqual(row["total_refund_amount"], parent_amount + student_amount)
        self.assertEqual(row["total_unused_payment_amount"], row["total_refund_amount"])
        self.assertEqual(row["refund_split_status"], "CALCULATED_SUBJECT_TO_REVIEW")

    def assert_unassigned_credit(self, row: dict, credit: int | str) -> None:
        self.assertEqual(row["total_refund_amount"], Decimal(str(credit)))
        self.assertIsNone(row["student_refund_amount"])
        self.assertIsNone(row["parent_refund_amount"])
        self.assertEqual(row["review_status"], "MANUAL_REVIEW")
        self.assertEqual(row["proposed_student_delivery"], "NONE")

    def assert_matches_python(self, actual: dict, expected: dict, label: str = "") -> None:
        for column in REPORT_COLUMNS:
            if (column in (*THIRD_PARTY_COLUMNS, "third_party_current_term")
                    and actual["third_party_review_required_ind"] != "Y"):
                self.assertIsNone(actual[column], f"{label}: {column}")
                continue
            a, e = actual[column], expected[column]
            a = None if pd.isna(a) else a
            e = None if pd.isna(e) else e
            if column == "review_reasons":
                a, e = set((a or "").split("; ")), set((e or "").split("; "))
            elif column.endswith("_date"):
                a = pd.Timestamp(a) if a else None
                e = pd.Timestamp(e) if e else None
            self.assertEqual(a, e, f"{label}: {column}")

    def test_standalone_workflow_routes_the_real_report_to_a_workbook(self) -> None:
        transactions = [
            RefundTransaction("CASH", "P", "000", "19.83", balance="-19.83"),
            RefundTransaction("FDPL", "P", "800", "50.36", balance="-50.36", category="FA", title_iv="Y"),
            RefundTransaction("TPPY", "P", "000", 25, balance=-25, pidm=2),
        ]
        client = Mock()
        client.run_sql.side_effect = lambda sql: pd.DataFrame(self.run_report(
            transactions, query=sql,
            sponsor_attachments=((2, 91, "0004", "209980"), (2, 91, "0005", "209980")),
            sponsor_identities=((91, "TPS-001", "Sponsor", "One", None),),
        ))
        with TemporaryDirectory() as directory:
            output, report = run_standalone_refund_pipeline(
                client=client, target_term="209980", run_date=date(2099, 8, 31),
                output_file=Path(directory) / "review.xlsx",
            )
            client.run_sql.assert_called_once_with(self.query)
            self.assertEqual(len(report), 2)
            book = load_workbook(output)
            try:
                for sheet, amount in (("Direct Deposit", 19.83), ("Refund to Parent", 50.36),
                                      ("Third Party Reviews", 25)):
                    headers, values = book[sheet].values
                    self.assertEqual(dict(zip(headers, values))["Refundable Amount"], amount)
                headers, values = book["Third Party Reviews"].values
                third_party = dict(zip(headers, values))
                self.assertEqual(third_party["Sponsor(s)"], "Sponsor One | Sponsor One")
                self.assertEqual(third_party["Contract Number(s)"], "0004 | 0005")
                self.assertEqual(third_party["TPPY Current Term Total"], 25)
                self.assertEqual(third_party["Z0LE Current Term Total"], 0)
                self.assertEqual(book["Run Details"]["B4"].value, 95.19)
            finally:
                book.close()

    def test_worked_example_uses_priority_allocation(self) -> None:
        row = self.one(self.worked_example())
        self.assert_split(row, 0, 2000)
        self.assertEqual(row["review_status"], "READY_FOR_STAFF_REVIEW")
        self.assertNotIn("PAYA", row["balance_sources"])
        self.assertNotIn("PAYB", row["balance_sources"])
        self.assertNotIn("FDPL", row["balance_sources"])
        self.assertIn("PAYC", row["balance_sources"])
        self.assertEqual(
            row["fdpl_priority_tie_rule"],
            "EFFECTIVE_PRIORITY_THEN_EARLIEST_TRAN_NUMBER",
        )

    def test_standalone_sponsor_details_match_flat_extracts_and_python(self) -> None:
        transactions = [
            RefundTransaction("TPPY", "P", "000", 100, balance=-100),
            RefundTransaction("TPPY", "P", "000", -20),
            RefundTransaction("Z0LE", "P", "000", 50, balance=-50),
            RefundTransaction("Z0LE", "P", "000", -10),
            RefundTransaction("Z0LE", "P", "000", -1, term="209910", feed_date="2099-08-25"),
            RefundTransaction("C529", "P", "000", 20, balance=-20, term="209955"),
            RefundTransaction("TPPY", "P", "000", None, pidm=2),
            RefundTransaction("Z0LE", "P", "000", 10, balance=-10, pidm=2, feed_date="2099-08-24"),
            RefundTransaction("Z0LE", "P", "000", -1, pidm=2, feed_date="2099-09-01"),
            RefundTransaction("CASH", "P", "000", 30, balance=-30, pidm=2, term="209955"),
            RefundTransaction("CASH", "P", "000", 25, balance=-25, pidm=3, term="209955"),
        ]
        settings = dict(
            target_term="209955", authorizations={"9900": ["N", "N"]},
            sponsor_attachments=((1, 91, "0004", "209980"), (1, 91, "0004", "209980"),
                                 (1, 91, "0005", "209955"), (1, 92, None, "209910"),
                                 (1, 91, "Ignored", "209880"), (3, 91, "Ignored", "209980")),
            sponsor_identities=((91, "TPS-001", "Sponsor", "One", None),
                                (91, "TPS-OLD", "Retired", "Identity", "I")),
        )
        result = self.run_report(transactions, **settings)
        downloads = {
            name: pd.DataFrame(self.run_report(
                transactions, query=REFUNDS_QUERY.with_name(f"refund_{name}_manual.sql").read_text(),
                **settings,
            ))
            for name in ("transactions", "context")
        }
        expected = allocate_refunds(downloads["transactions"], downloads["context"],
                                    RefundParameters("209955", date(2099, 8, 31)))
        by_cwid = {row["cwid"]: row for row in result}
        self.assertEqual(len(result), 3)
        self.assertEqual(set(by_cwid), set(expected.cwid))
        for row in expected.to_dict("records"):
            self.assert_matches_python(by_cwid[row["cwid"]], row, row["cwid"])
        first = by_cwid["TEST-1"]
        self.assertEqual(first["sponsor_ids"], "TPS-001")
        self.assertEqual(first["contract_numbers"], "0005")
        self.assertEqual(first["third_party_current_term"], "209980")
        self.assertEqual(first["current_term_tppy_total"], 80)
        self.assertEqual(first["current_term_z0le_total"], 40)
        self.assertEqual(first["z0le_activity_last_7_days"], "Y")
        second = by_cwid["TEST-2"]
        self.assertIsNone(second["sponsor_names"])
        self.assertIsNone(second["current_term_tppy_total"])
        self.assertEqual(second["z0le_activity_last_7_days"], "N")
        self.assertIsNone(by_cwid["TEST-3"]["third_party_current_term"])

    def test_prior_posted_refund_alone_does_not_create_zero_balance_refund(self) -> None:
        rows = self.run_report([
            RefundTransaction("ARFD", "C", "800", 100, tran_number=10),
            RefundTransaction("ACHK", "P", "000", 100, tran_number=20),
        ])
        self.assertEqual(rows, [])

    def test_output_columns_follow_requested_order_with_policy_audit(self) -> None:
        expected = """
            cwid last_name first_name full_account_balance total_refund_amount title_iv_balance_due_note
            proposed_student_delivery student_refund_amount proposed_parent_delivery
            parent_refund_amount student_refund_available_amount parent_refund_available_amount
            student_clearing_reserve_amount parent_clearing_reserve_amount clearing_payment_amount
            clearing_insurance_amount clearing_payment_count clearing_next_eligible_date
            clearing_final_eligible_date student_address_type student_address_line1
            student_address_line2 student_address_line3 student_address_city
            student_address_state student_address_zip student_address_nation
            student_check_address_flag balance_sources latest_dc_source plus_to_student_status
            parent_plus_target_term refund_split_status third_party_review_required_ind
            third_party_match_source refund_hold_ind raw_delinquency_code active_ed_ind
            raw_refund_account_ind refund_account_selected_ind fdpl_row_count
            target_term_fdpl_amount fdpl_aidy_code fdpl_priority_tie_rule
            unused_fdpl_amount unused_non_fdpl_amount total_unused_payment_amount
            unpaid_charge_amount allocation_review_required_ind
            previous_term_balance_before_current_payments
            prior_terms_balance_before_current_payments
            title_iv_applied_to_older_fiscal_years unrestricted_applied_to_older_terms
            original_payment_row_count original_payment_total original_payment_detail
            deceased_ind deceased_date confidential_ind plus_auth_row_count
            plus_auth_raw_values negative_source_count ambiguous_source_pool_count
            review_status review_reasons last_ar_activity_date
            account_control_activity_date ed_activity_date plus_auth_activity_date
            sponsor_names sponsor_ids contract_numbers third_party_current_term
            current_term_tppy_total current_term_z0le_total z0le_activity_last_7_days
        """.split()
        self.assertEqual(list(self.one(self.worked_example())), expected)

    def test_cross_fy_title_iv_is_capped_and_refund_uses_unused_funds(self) -> None:
        row = self.one([
            RefundTransaction("OLD", "C", "899", 1000, balance=800, term="209955"),
            RefundTransaction("TIVA", "P", "000", 1200, balance=-1000,
                              category="CSH", title_iv="Y"),
        ])
        self.assert_unassigned_credit(row, 200)
        self.assertEqual(row["total_unused_payment_amount"], 1000)
        self.assertEqual(row["full_account_balance"], -200)
        self.assertEqual(row["unpaid_charge_amount"], 800)
        self.assertEqual(row["title_iv_applied_to_older_fiscal_years"], 200)
        self.assertEqual(row["previous_term_balance_before_current_payments"], 1000)
        self.assertEqual(row["prior_terms_balance_before_current_payments"], 0)
        self.assertEqual(row["allocation_review_required_ind"], "Y")
        self.assertIn("POLICY_REFUND_DIFFERS_FROM_FULL_ACCOUNT_CREDIT", row["review_reasons"])

    def test_positive_full_account_balances_are_excluded(self) -> None:
        rows = self.run_report([
            RefundTransaction("OLD", "C", "899", 1500, balance=1300, term="209955"),
            RefundTransaction("TIVA", "P", "000", 1200, balance=-1000,
                              category="FA", title_iv="Y"),
        ])
        self.assertEqual(rows, [])

    def test_dormant_historical_fiscal_credit_does_not_enter_recursion(self) -> None:
        rows = self.run_report([
            RefundTransaction("PAY0", "P", "000", 100, balance=-100, pidm=1),
            RefundTransaction("OLDP", "P", "000", 100, term="209780", pidm=2),
            RefundTransaction("OLDC", "C", "700", 200, term="209880", pidm=2),
        ])
        self.assertEqual([row["cwid"] for row in rows], ["TEST-1"])

    def test_cwid_validation_filter_limits_the_report_early(self) -> None:
        filtered_query = self.query.replace(
            "CAST(NULL AS varchar(30)) AS cwid_filter",
            "CAST('TEST-2' AS varchar(30)) AS cwid_filter",
        )
        rows = self.run_report([
            RefundTransaction("PAY0", "P", "000", 100, balance=-100, pidm=1),
            RefundTransaction("PAY0", "P", "000", 200, balance=-200, pidm=2),
        ], query=filtered_query)
        self.assertEqual([row["cwid"] for row in rows], ["TEST-2"])

    def test_targeted_filter_can_inspect_historical_only_credit(self) -> None:
        filtered_query = self.query.replace(
            "CAST(NULL AS varchar(30)) AS cwid_filter",
            "CAST('TEST-2' AS varchar(30)) AS cwid_filter",
        )
        rows = self.run_report([
            RefundTransaction("PAY0", "P", "000", 100, balance=-100, pidm=1),
            RefundTransaction(
                "PAY0", "P", "000", 200, balance=-200,
                term="209880", aid_year="9899", pidm=2,
            ),
        ], query=filtered_query)
        self.assertEqual([row["cwid"] for row in rows], ["TEST-2"])
        self.assertEqual(rows[0]["total_refund_amount"], Decimal("200.00"))

    def test_same_fy_title_iv_has_no_cap(self) -> None:
        row = self.one([
            RefundTransaction("OLD", "C", "899", 1000, term="209980"),
            RefundTransaction("TIVA", "P", "000", 1200, balance=-200,
                              term="210010", category="FA", title_iv="Y"),
        ], target_term="210010", run_date="2100-01-31")
        self.assert_split(row, 0, 200)
        self.assertEqual(row["unpaid_charge_amount"], 0)
        self.assertEqual(row["title_iv_applied_to_older_fiscal_years"], 0)
        self.assertEqual(row["previous_term_balance_before_current_payments"], 1000)

    def test_non_title_iv_financial_aid_and_cash_are_unrestricted_cross_fy(self) -> None:
        for category in ("FA", "CSH"):
            with self.subTest(category=category):
                row = self.one([
                    RefundTransaction("OLD", "C", "899", 1000, term="209955"),
                    RefundTransaction("FREE", "P", "000", 1200, balance=-200,
                                      category=category, title_iv="N"),
                ])
                self.assert_split(row, 0, 200)
                self.assertEqual(row["unpaid_charge_amount"], 0)
                self.assertEqual(row["unrestricted_applied_to_older_terms"], 1000)

    def test_prior_surplus_can_pay_current_charges_with_title_iv_cap_retained(self) -> None:
        title_iv = self.one([
            RefundTransaction("TIVA", "P", "000", 1200, balance=-1000,
                              term="209955", aid_year="9899", category="FA", title_iv="Y"),
            RefundTransaction("CURR", "C", "700", 1000, balance=800),
        ])
        self.assert_unassigned_credit(title_iv, 200)
        self.assertEqual(title_iv["total_unused_payment_amount"], 1000)
        self.assertEqual(title_iv["full_account_balance"], -200)
        self.assertEqual(title_iv["unpaid_charge_amount"], 800)

        unrestricted = self.one([
            RefundTransaction("FREE", "P", "000", 500, balance=-200,
                              term="209955", aid_year="9899", category="FA", title_iv="N"),
            RefundTransaction("CURR", "C", "700", 300),
        ])
        self.assert_split(unrestricted, 0, 200)
        self.assertEqual(unrestricted["unpaid_charge_amount"], 0)

    def test_precurrent_fiscal_year_respects_payment_eligibility(self) -> None:
        filtered_query = self.query.replace(
            "CAST(NULL AS varchar(30)) AS cwid_filter",
            "CAST('TEST-1' AS varchar(30)) AS cwid_filter",
        )
        row = self.one([
            RefundTransaction("OLD7", "C", "700", 100, term="209955"),
            RefundTransaction("P899", "P", "899", 100, balance=-100,
                              term="209955"),
            RefundTransaction("P000", "P", "000", 100, term="209955"),
        ], query=filtered_query)
        self.assert_split(row, 0, 100)
        self.assertIn("P899", row["balance_sources"])
        self.assertNotIn("P000", row["balance_sources"])

    def test_title_iv_source_give_cap_is_shared_across_older_years(self) -> None:
        row = self.one([
            RefundTransaction("OLD1", "C", "899", 150, term="209780"),
            RefundTransaction("OLD2", "C", "899", 150, term="209880"),
            RefundTransaction("TIVA", "P", "000", 500, balance=-300,
                              category="FA", title_iv="Y"),
        ])
        self.assert_unassigned_credit(row, 200)
        self.assertEqual(row["total_unused_payment_amount"], 300)
        self.assertEqual(row["unpaid_charge_amount"], 100)
        self.assertEqual(row["title_iv_applied_to_older_fiscal_years"], 200)

    def test_destination_receive_cap_is_shared_across_source_years(self) -> None:
        row = self.one([
            RefundTransaction("OLD", "C", "899", 500, term="209780"),
            RefundTransaction("TIVA", "P", "000", 300, balance=-100,
                              term="209880", aid_year="9899", category="FA", title_iv="Y"),
            RefundTransaction("TIVB", "P", "000", 300, balance=-300,
                              category="FA", title_iv="Y"),
        ])
        self.assert_unassigned_credit(row, 100)
        self.assertEqual(row["total_unused_payment_amount"], 400)
        self.assertEqual(row["unpaid_charge_amount"], 300)

    def test_sponsor_sources_share_common_priority(self) -> None:
        row = self.one([
            RefundTransaction("CHG8", "C", "899", 100, tran_number=10),
            RefundTransaction("FDPL", "P", "800", 100, balance=-100,
                              category="FA", title_iv="Y", tran_number=2),
            RefundTransaction("TPDT", "P", "800", 100, tran_number=3),
        ])
        self.assert_split(row, 0, 100)
        self.assertNotIn("FDPL", row["balance_sources"])
        self.assertIn("TPDT", row["balance_sources"])

    def test_regular_800_ties_use_earliest_transaction_number(self) -> None:
        early_fdpl = self.one([
            RefundTransaction("CHG8", "C", "899", 100, tran_number=10),
            RefundTransaction("FDPL", "P", "800", 100, category="FA", title_iv="Y",
                              tran_number=1),
            RefundTransaction("OT8", "P", "800", 100, balance=-100, tran_number=2),
        ])
        self.assert_split(early_fdpl, 0, 100)

        late_fdpl = self.one([
            RefundTransaction("CHG8", "C", "899", 100, tran_number=10),
            RefundTransaction("FDPL", "P", "800", 100, balance=-100,
                              category="FA", title_iv="Y", tran_number=2),
            RefundTransaction("OT8", "P", "800", 100, tran_number=1),
        ])
        self.assert_split(late_fdpl, 100, 0)

    def test_cofp_and_ordinary_payments_use_transaction_order(self) -> None:
        cofp = self.one([
            RefundTransaction("CHG", "C", "700", 100),
            RefundTransaction("PAY0", "P", "000", 100, balance=-100),
            RefundTransaction("COFP", "P", "000", 100),
        ])
        self.assert_split(cofp, 0, 100)
        self.assertNotIn("PAY0", cofp["balance_sources"])
        self.assertIn("COFP", cofp["balance_sources"])

        ach = self.one([
            RefundTransaction("CHG", "C", "700", 100),
            RefundTransaction("ACHK", "P", "000", 100, balance=-100,
                              effective_date="2099-08-01"),
            RefundTransaction("PAY0", "P", "000", 100),
        ])
        self.assert_split(ach, 0, 100)
        self.assertIn("PAY0", ach["balance_sources"])
        self.assertNotIn("ACHK", ach["balance_sources"])
        self.assertEqual(ach["proposed_student_delivery"], "ARFD (System)")

    def test_payment_priority_wildcard_and_charge_descending_order(self) -> None:
        row = self.one([
            RefundTransaction("C897", "C", "897", 100, tran_number=1),
            RefundTransaction("C899", "C", "899", 100, tran_number=2),
            RefundTransaction("P899", "P", "899", 100, tran_number=3),
            RefundTransaction("P890", "P", "890", 100, tran_number=4),
            RefundTransaction("FDPL", "P", "800", 100, balance=-100,
                              category="FA", title_iv="Y", tran_number=5),
        ])
        self.assert_split(row, 100, 0)
        self.assertEqual(row["unpaid_charge_amount"], 0)

    def test_charge_aggregation_preserves_exact_cents(self) -> None:
        row = self.one([
            RefundTransaction("CHG1", "C", "899", "0.10"),
            RefundTransaction("CHG2", "C", "899", "0.20"),
            RefundTransaction("FDPL", "P", "800", "0.35", balance="-0.05",
                              category="FA", title_iv="Y"),
        ])
        self.assert_split(row, "0.05", 0)

    def test_reversals_net_within_detail_term_and_aid_year(self) -> None:
        row = self.one([
            RefundTransaction("ACHK", "P", "000", 1000, balance=-600,
                              effective_date="2099-08-01", tran_number=1),
            RefundTransaction("ACHK", "P", "000", -400,
                              effective_date="2099-08-20", tran_number=2),
        ])
        self.assert_split(row, 0, 600)
        self.assertEqual(row["negative_source_count"], 1)
        self.assertEqual(row["original_payment_total"], 600)
        self.assertEqual(row["proposed_student_delivery"], "AFRD (Transact)")

    def test_charge_credit_offsets_a_different_detail_at_same_priority(self) -> None:
        row = self.one([
            RefundTransaction("HLTH", "C", "879", 1589),
            RefundTransaction("HIWR", "C", "879", -1589),
            RefundTransaction("PAY0", "P", "000", 100, balance=-100),
        ])
        self.assert_split(row, 0, 100)
        self.assertEqual(row["unpaid_charge_amount"], 0)
        self.assertNotIn("NEGATIVE_NET_SOURCE_REQUIRES_REVIEW", row["review_reasons"] or "")

    def test_cross_detail_charge_credits_do_not_create_false_historical_debt(self) -> None:
        row = self.one([
            RefundTransaction("HLTH", "C", "879", "1111", term="209780"),
            RefundTransaction("HIWR", "C", "879", "-1111", term="209780"),
            RefundTransaction("HLTH", "C", "879", "2222", term="209880"),
            RefundTransaction("HIWR", "C", "879", "-2222", term="209880"),
            RefundTransaction("OLD", "C", "899", "4750.25", term="209955"),
            RefundTransaction("HLTH", "C", "879", "3333", term="209955"),
            RefundTransaction("HIWR", "C", "879", "-3333", term="209955"),
            RefundTransaction("TUIN", "C", "899", "9000", tran_number=20),
            RefundTransaction("FEES", "C", "897", "1500", tran_number=21),
            RefundTransaction("HOUS", "C", "889", "2500", tran_number=22),
            RefundTransaction("HLTH", "C", "879", "1600", tran_number=23),
            RefundTransaction("HIWR", "C", "879", "-1600", tran_number=24),
            RefundTransaction("FDPL", "P", "800", "12000", tran_number=25,
                              category="PPL", title_iv="Y"),
            RefundTransaction("FDSL", "P", "800", "1500", balance="-300", tran_number=26,
                              category="FAL", title_iv="Y"),
            RefundTransaction("FDUL", "P", "800", "500", balance="-500", tran_number=27,
                              category="FAL", title_iv="Y"),
            RefundTransaction("PELL", "P", "800", "1500", balance="-1500", tran_number=28,
                              category="FAG", title_iv="Y"),
            RefundTransaction("SCHP", "P", "000", "6000", balance="-1449.75", tran_number=29,
                              category="FAS", title_iv="N"),
        ], target_term="209980", run_date="2099-08-31")
        self.assert_split(row, 0, "3749.75")
        self.assertEqual(row["unpaid_charge_amount"], 0)
        self.assertEqual(row["title_iv_applied_to_older_fiscal_years"], Decimal("200.00"))
        self.assertEqual(row["unrestricted_applied_to_older_terms"], Decimal("4550.25"))
        self.assertNotIn("NEGATIVE_NET_SOURCE_REQUIRES_REVIEW", row["review_reasons"] or "")

    def test_multiple_fdpl_aid_years_use_each_authorization(self) -> None:
        row = self.one([
            RefundTransaction("FDPL", "P", "800", 300, balance=-300,
                              term="209880", aid_year="9899", category="FA", title_iv="Y"),
            RefundTransaction("FDPL", "P", "800", 300, balance=-300,
                              aid_year="9900", category="FA", title_iv="Y"),
        ], authorizations={"9899": "Y", "9900": "N"})
        self.assert_split(row, 300, 300)
        self.assertEqual(row["plus_to_student_status"], "MIXED")
        self.assertEqual(row["proposed_parent_delivery"], "RFDP")

    def test_missing_or_conflicting_plus_authorization_blocks_split(self) -> None:
        transactions = [
            RefundTransaction("FDPL", "P", "800", 100, balance=-100,
                              category="FA", title_iv="Y")
        ]
        missing = self.one(transactions, authorizations={})
        self.assertIsNone(missing["parent_refund_amount"])
        self.assertIn("PLUS_AUTH_RECORD_MISSING", missing["review_reasons"])
        conflict = self.one(transactions, authorizations={"9900": ["Y", "N"]})
        self.assertIsNone(conflict["parent_refund_amount"])
        self.assertIn("PLUS_AUTH_VALUES_CONFLICT", conflict["review_reasons"])
        invalid = self.one(transactions, authorizations={"9900": ""})
        self.assertIsNone(invalid["parent_refund_amount"])
        self.assertIn("PLUS_AUTH_VALUES_CONFLICT", invalid["review_reasons"])

    def test_ach_boundaries_show_exact_date_and_180_day_warning(self) -> None:
        waiting = self.one([
            RefundTransaction("ACHK", "P", "000", 50, balance=-50,
                              effective_date="2099-08-16")
        ])
        self.assertEqual(
            waiting["proposed_student_delivery"], "NONE"
        )
        self.assertEqual(waiting["review_status"], "WAIT_PAYMENT_CLEARING")
        self.assertEqual(waiting["student_refund_available_amount"], 0)
        self.assertEqual(waiting["student_clearing_reserve_amount"], 50)
        self.assertEqual(waiting["clearing_next_eligible_date"], "2099-09-01")

        day_16 = self.one([
            RefundTransaction("ACHK", "P", "000", 50, balance=-50,
                              effective_date="2099-08-15")
        ])
        self.assertEqual(day_16["proposed_student_delivery"], "AFRD (Transact)")

        day_180 = self.one([
            RefundTransaction("ACHK", "P", "000", 50, balance=-50,
                              effective_date="2099-03-04")
        ])
        self.assertEqual(day_180["proposed_student_delivery"], "AFRD (Transact)")

        day_181 = self.one([
            RefundTransaction("ACHK", "P", "000", 50, balance=-50,
                              effective_date="2099-03-03")
        ])
        self.assertEqual(
            day_181["proposed_student_delivery"], "AFRD (Transact) - May Be Too Old"
        )

    def test_crvc_and_standard_student_delivery_codes(self) -> None:
        crvc = self.one([
            RefundTransaction("CRVC", "P", "000", 50, balance=-50)
        ])
        self.assertEqual(crvc["proposed_student_delivery"], "CRVC (Transact)")

        system = self.one([
            RefundTransaction("PAY0", "P", "000", 50, balance=-50)
        ])
        self.assertEqual(system["proposed_student_delivery"], "ARFD (System)")
        check = self.one([
            RefundTransaction("PAY0", "P", "000", 50, balance=-50)
        ], active_ed=False)
        self.assertEqual(check["proposed_student_delivery"], "RFND (CHECK)")
        hold = self.one([
            RefundTransaction("PAY0", "P", "000", 50, balance=-50)
        ], refund_hold=True)
        self.assertEqual(hold["proposed_student_delivery"], "Refund Hold - Student")

    def test_historical_term_60_can_be_selected_as_previous_term(self) -> None:
        row = self.one([
            RefundTransaction("OLD", "C", "899", 100, term="210060"),
            RefundTransaction("PAY0", "P", "000", 200, balance=-100,
                              term="210080"),
        ], target_term="210080", previous_term_override="210060", run_date="2100-08-31")
        self.assertEqual(row["previous_term_balance_before_current_payments"], 100)
        self.assertEqual(row["prior_terms_balance_before_current_payments"], 0)

    def test_stored_balance_is_diagnostic_and_does_not_replace_reconstruction(self) -> None:
        transactions = self.worked_example()
        transactions[-1] = replace(transactions[-1], balance=0)
        row = self.one(transactions)
        self.assert_split(row, 0, 2000)
        self.assertEqual(row["allocation_review_required_ind"], "N")
        self.assertEqual(row["review_status"], "READY_FOR_STAFF_REVIEW")
        self.assertIn("STORED_BALANCE_DIFFERS_FROM_RECONSTRUCTED_ALLOCATION", row["review_reasons"])

    def test_missing_transaction_amount_blocks_the_split(self) -> None:
        row = self.one(self.worked_example() + [
            RefundTransaction("NULL", "C", "700", None)
        ])
        self.assertIsNone(row["student_refund_amount"])
        self.assertIsNone(row["parent_refund_amount"])
        self.assertIn("MISSING_TRANSACTION_AMOUNT", row["review_reasons"])

    def test_diagnostic_exposes_raw_metadata_without_person_identifiers(self) -> None:
        query = REFUNDS_QUERY.with_name("Refund_allocation_diagnostic.sql").read_text(
            encoding="utf-8"
        )
        transactions = self.worked_example()
        self.assertEqual(self.run_report(transactions, query=query), [])
        query = query.replace(
            "CAST(NULL AS varchar(30)) AS cwid", "CAST('TEST-1' AS varchar(30)) AS cwid"
        )
        rows = self.run_report(transactions, query=query)
        fdpl = next(row for row in rows if row["detail_code"] == "FDPL")
        self.assertEqual(fdpl["category_code"], "FA")
        self.assertEqual(fdpl["title_iv_ind"], "Y")
        self.assertEqual(fdpl["first_tran_number"], fdpl["last_tran_number"])
        self.assertIn("effective", fdpl["transaction_detail"])
        self.assertTrue({"cwid", "pidm", "first_name", "last_name"}.isdisjoint(fdpl))

    def test_manual_and_api_exports_select_same_candidates_with_full_history(self) -> None:
        transactions = [
            # Target activity selects this zero-net account; allocation excludes it.
            RefundTransaction("CHG9", "C", "899", 100, pidm=1),
            RefundTransaction("PAY7", "P", "897", 100, balance=-100, pidm=1),
            # Negative stored payment at the two-year boundary; history is not cut.
            RefundTransaction("PAY0", "P", "000", 20, balance=-20, term="209780", pidm=2),
            RefundTransaction("OLD", "C", "899", 10, term="208980", pidm=2),
            RefundTransaction("PAY0", "P", "000", 10, term="208980", pidm=2),
            # Before boundary, no qualifying activity.
            RefundTransaction("PAY0", "P", "000", 20, balance=-20, term="209755", pidm=3),
            # HOMP at day 32, without target activity or a negative stored payment.
            RefundTransaction("HOMP", "C", "889", 10, term="209955", pidm=4, effective_date="2099-07-30"),
            RefundTransaction("PAY0", "P", "000", 20, term="209955", pidm=4),
            RefundTransaction("HOMP", "C", "889", 10, term="209955", pidm=5, effective_date="2099-07-29"),
            RefundTransaction("PAY0", "P", "000", 20, term="209955", pidm=5),
            RefundTransaction("HOMP", "C", "889", 10, term="209955", pidm=6, effective_date="2099-09-01"),
            RefundTransaction("PAY0", "P", "000", 20, term="209955", pidm=6),
            # Positive full-account balance, despite current activity/unused payment.
            RefundTransaction("CHG9", "C", "899", 100, pidm=7),
            RefundTransaction("PAY7", "P", "897", 50, balance=-50, pidm=7),
            # Fully settled target-term account can be screened out before transfer.
            RefundTransaction("CHG9", "C", "899", 100, pidm=8),
            RefundTransaction("PAY0", "P", "000", 100, pidm=8),
            # Negative charge balance does not qualify as a payment credit.
            RefundTransaction("WAIV", "C", "899", -20, balance=-20, term="209955", pidm=9),
            # Overlap across all three candidate branches must not duplicate rows.
            RefundTransaction("HOMP", "C", "889", 10, pidm=10),
            RefundTransaction("PAY0", "P", "000", 20, balance=-10, pidm=10),
            # Older credits do not erase an all-history debt in the scope filter.
            RefundTransaction("PAY0", "P", "000", 20, balance=-20, pidm=11),
            RefundTransaction("OLD", "C", "899", 30, term="208980", pidm=11),
            # Recent applied TPPY qualifies; day 33 also qualifies in a credit term.
            RefundTransaction("CHG8", "C", "899", 100, term="209955", pidm=12),
            RefundTransaction("TPPY", "P", "800", 100, term="209955", pidm=12,
                              effective_date="2099-07-30"),
            RefundTransaction("FREE", "P", "000", 50, term="209955", pidm=12),
            RefundTransaction("TPPY", "P", "800", 10, term="209955", pidm=13,
                              effective_date="2099-07-29"),
            RefundTransaction("FREE", "P", "000", 50, term="209955", pidm=13),
            # Candidate scope is conservative; Python/SQL review nets reversal.
            RefundTransaction("TPPY", "P", "800", 10, term="209955", pidm=14,
                              effective_date="2099-07-30"),
            RefundTransaction("TPPY", "P", "800", -10, term="209955", pidm=14),
            RefundTransaction("FREE", "P", "000", 50, term="209955", pidm=14),
            # All balances known zero after the late-fee correction.
            RefundTransaction("CHG9", "C", "899", 1000, pidm=15),
            RefundTransaction("LPPF", "C", "789", 40, pidm=15),
            RefundTransaction("PELL", "P", "800", 1040, pidm=15, category="FA", title_iv="Y"),
            # The same net balance with offsetting fee and aid balances.
            RefundTransaction("CHG9", "C", "899", 1000, pidm=16),
            RefundTransaction("LPPF", "C", "789", 40, balance=40, pidm=16),
            RefundTransaction("PELL", "P", "800", 1040, balance=-40, pidm=16, category="FA", title_iv="Y"),
            # Positive balance with a possible Title IV refund.
            RefundTransaction("CHG9", "C", "899", 1000, pidm=17),
            RefundTransaction("LPPF", "C", "789", 300, balance=300, pidm=17),
            RefundTransaction("PELL", "P", "800", 1200, balance=-200, pidm=17, category="FA", title_iv="Y"),
        ]
        root = REFUNDS_QUERY.parent
        expected = {1, 2, 4, 10, 12, 13, 14, 16, 17}
        downloads = {}
        for name in ("transactions", "context"):
            with self.subTest(export=name):
                manual = self.run_report(transactions, query=(root / f"refund_{name}_manual.sql").read_text())
                downloads[name] = pd.DataFrame(manual)
                self.assertEqual({row["pidm"] for row in manual}, expected)
                self.assertTrue(all(row["extract_row_count"] == len(manual) for row in manual))
                template = (root / f"refund_{name}_extract.sql").read_text()
                settings = ExtractSettings("209980", 2, Path("unused"), run_date=date(2099, 8, 31))
                api = []
                for batch in range(2):
                    api.extend(self.run_report(transactions, query=render_extract_sql(template, settings, batch)))
                def comparable(rows):
                    return sorted(
                        (json.dumps({k: v for k, v in row.items() if k != "extract_row_count"}, sort_keys=True)
                         for row in rows)
                    )
                self.assertEqual(comparable(manual), comparable(api))
                if name == "transactions":
                    self.assertEqual(len(manual), sum(t.pidm in expected for t in transactions))
                    self.assertIn("208980", {row["term_code"] for row in manual if row["pidm"] == 2})
                else:
                    self.assertEqual(len(manual), len(expected))

        # Exercise the actual website-download path through the exported workbook.
        with TemporaryDirectory() as directory:
            work = Path(directory)
            for name, frame in downloads.items():
                frame.to_csv(work / f"{name}.csv", index=False)
            output, report = run_refund_download_pipeline(
                parameters=RefundParameters("209980", date(2099, 8, 31)),
                transaction_file=work / "transactions.csv",
                context_file=work / "context.csv",
                output_file=work / "refunds.xlsx",
            )
            expected_refunds = {
                "TEST-2": 20, "TEST-4": 10, "TEST-10": 10,
                "TEST-12": 50, "TEST-13": 60, "TEST-14": 50, "TEST-16": 40, "TEST-17": 200,
            }
            self.assertEqual(dict(zip(report.cwid, report.total_refund_amount)), expected_refunds)
            sql_rows = self.run_report(transactions)
            self.assertEqual({row["cwid"] for row in sql_rows}, set(expected_refunds))
            by_cwid = {row["cwid"]: row for row in report.to_dict("records")}
            for row in sql_rows:
                self.assert_matches_python(row, by_cwid[row["cwid"]], row["cwid"])
            for row in report.to_dict("records"):
                self.assertEqual(row["student_refund_amount"], expected_refunds[row["cwid"]])
                self.assertEqual(row["parent_refund_amount"], Decimal("0.00"))
                if row["cwid"] in {"TEST-4", "TEST-10"}:
                    self.assertIn("Mines Park Charge - Review", row["review_reasons"])
                if row["cwid"] == "TEST-12":
                    self.assertIn("Possible Third Party refund", row["review_reasons"])
                if row["cwid"] == "TEST-14":
                    self.assertIn("Possible Third Party refund", row["review_reasons"] or "")
                if row["cwid"] in {"TEST-16", "TEST-17"}:
                    self.assertEqual(row["title_iv_balance_due_note"], "Yes")
            sheets = pd.read_excel(output, sheet_name=None)
            for name, sheet in sheets.items():
                sponsor_headers = (
                    [WORKBOOK_HEADERS[column] for column in THIRD_PARTY_COLUMNS]
                    if name == "Third Party Reviews" else [f"Unnamed: {index}" for index in range(30, 36)]
                )
                expected_columns = ([WORKBOOK_HEADERS[column] for column in WORKBOOK_COLUMNS]
                                    + sponsor_headers
                                    + [WORKBOOK_HEADERS[column] for column in REFUND_BREAKDOWN_COLUMNS])
                self.assertEqual(sheet.columns.tolist(), expected_columns)
            sheets = {name: sheet.rename(columns={
                header: column for column, header in WORKBOOK_HEADERS.items()
            }) for name, sheet in sheets.items()}
            workbook = pd.concat([
                sheet[["cwid", "tab_refund_amount"]]
                for sheet in sheets.values() if not sheet.empty
            ], ignore_index=True)
            self.assertEqual(dict(zip(workbook.cwid, workbook.tab_refund_amount)), expected_refunds)
            self.assertEqual(set(sheets["Mines Park Reviews"].cwid), {"TEST-4", "TEST-10"})
            self.assertEqual(set(sheets["Third Party Reviews"].cwid), {"TEST-12", "TEST-13", "TEST-14"})

    def test_sql_matches_current_python_allocation_scenarios(self) -> None:
        sql_case = self
        filtered = self.query.replace(
            "CAST(NULL AS varchar(30)) AS cwid_filter",
            "CAST('TEST-1' AS varchar(30)) AS cwid_filter",
        )

        class CompareWithSQL(python_cases.RefundAllocationTests):
            def report(self, transactions, **kwargs):
                expected = super().report(transactions, **kwargs)
                converted = [RefundTransaction(
                    detail_code=t.detail_code, type_ind=t.type_ind, priority=t.priority,
                    amount=t.amount, balance=t.stored_balance, term=t.term,
                    aid_year=t.aid_year, effective_date=t.effective_date,
                    activity_date=t.activity_date, category=t.category, feed_date=t.feed_date,
                    title_iv=t.title_iv, tran_number=t.tran_number, non_allowable=t.non_allowable,
                ) for t in transactions]
                arguments = {key: value for key, value in kwargs.items() if key not in {"expected_rows", "sponsor_context", "progress_reporter"}}
                if sponsor_context := kwargs.get("sponsor_context"):
                    selected_term = arguments.get("target_term", "209980")
                    names = sponsor_context["sponsor_names"].split(" | ")
                    ids = sponsor_context["sponsor_ids"].split(" | ")
                    contracts = sponsor_context["contract_numbers"].split(" | ")
                    arguments["sponsor_identities"] = tuple(
                        (pidm, sponsor_id, name, None, None)
                        for pidm, (sponsor_id, name) in enumerate(zip(ids, names, strict=True), 900)
                    )
                    arguments["sponsor_attachments"] = tuple(
                        (1, pidm, contract, selected_term)
                        for pidm, contract in enumerate(contracts, 900)
                    )
                if "run_date" in arguments:
                    arguments["run_date"] = arguments["run_date"].isoformat()
                # These allocator scenarios intentionally vary flags (including
                # unknown flags) independently of the approved production list.
                # Supply their synthetic classification without inventing an
                # Insights column. Separate extraction tests cover the list.
                flags = {t.detail_code: t.non_allowable for t in transactions}
                literals = [
                    "WHEN '" + code.replace("'", "''") + "' THEN " + (
                        "NULL" if flag is None else "'" + flag.replace("'", "''") + "'"
                    ) for code, flag in flags.items()
                ]
                classification = (
                    "CASE d.tbbdetc_detail_code " + " ".join(literals)
                    + " ELSE NULL END AS non_allowable_charge_ind"
                ) if literals else "CAST(NULL AS text) AS non_allowable_charge_ind"
                scenario_query, count = re.subn(
                    r"CASE\s+WHEN d\.tbbdetc_detail_code IS NULL THEN NULL\s+"
                    r"WHEN UPPER\(TRIM\(d\.tbbdetc_detail_code\)\) IN \(\s+"
                    r"SELECT detail_code FROM non_allowable_detail_codes\) THEN 'Y'\s+"
                    r"ELSE 'N'\s+END AS non_allowable_charge_ind",
                    lambda _: classification, filtered,
                )
                sql_case.assertEqual(count, 1)
                actual = sql_case.run_report(converted, query=scenario_query,
                                             context_activity_date="2099-08-31", **arguments)
                sql_case.assertEqual(len(actual), kwargs.get("expected_rows", 1))
                if actual:
                    sql_case.assert_matches_python(actual[0], expected, self._testMethodName)
                return expected

        for method in unittest.defaultTestLoader.getTestCaseNames(CompareWithSQL):
            with self.subTest(scenario=method):
                CompareWithSQL(method).debug()

    def test_standalone_snapshot_blocks_high_and_low_priority_fees(self) -> None:
        for priority in ("800", "000"):
            for title_iv in ("Y", "N"):
                with self.subTest(priority=priority, title_iv=title_iv):
                    restricted = title_iv == "Y"
                    transactions = [RefundTransaction("TUIN", "C", "899", 1000)]
                    for code, charge_priority in (("BIKE", "889"), ("HCMC", "799"), ("LPPF", "789")):
                        transactions.append(RefundTransaction(
                            code, "C", charge_priority, 25, balance=25 if restricted else 0))
                    transactions.append(RefundTransaction(
                        "AID", "P", priority, 1200, balance=-200 if restricted else -125,
                        category="FA", title_iv=title_iv))
                    row = self.run_report(transactions)[0]
                    self.assertEqual(Decimal(str(row["student_refund_amount"])), Decimal(200 if restricted else 125))
                    self.assertEqual(Decimal(str(row["unpaid_charge_amount"])), Decimal(75 if restricted else 0))

    def test_student_address_selection_matches_python_through_real_extracts(self):
        transactions = [RefundTransaction("FREE", "P", "000", 110, balance=-110),
                        RefundTransaction("ACHK", "P", "000", 100, balance=-100),
                        RefundTransaction("FDPL", "P", "800", 50, balance=-50, category="FA", title_iv="Y")]
        for addresses, flag, selected in (
            ([], "Withhold check refund", None),
            ([address_row()], None, "PR"),
            ([address_row(nation="DE"), address_row(address_type="PA", zip_code="01234")], "UPDATE WORKDAY", "PA"),
            ([address_row(), address_row(sequence=2, nation="DE"), address_row(address_type="TX")], "UPDATE WORKDAY", "TX"),
            ([address_row(nation=" ", state="AE")], None, "PR"),
            ([address_row(from_date="2099-09-01")], "Withhold check refund", None),
        ):
            with self.subTest(addresses=addresses):
                actual = self.one(transactions, active_ed=False, addresses=addresses)
                self.assertEqual(actual["student_check_address_flag"], flag)
                self.assertEqual(actual["student_address_type"], selected)
                downloads = {}
                for name in ("transactions", "context"):
                    downloads[name] = pd.DataFrame(self.run_report(transactions, active_ed=False,
                        addresses=addresses, query=REFUNDS_QUERY.with_name(f"refund_{name}_manual.sql").read_text()))
                expected = allocate_refunds(downloads["transactions"], downloads["context"],
                    RefundParameters("209980", date(2099, 8, 31))).iloc[0].to_dict()
                self.assert_matches_python(actual, expected)

    def test_sql_matches_python_for_seeded_open_history_population(self) -> None:
        rng = random.Random(90210)
        terms = ("209580", "209610", "209655", "209880", "209910", "209955", "209980")
        priorities = ("899", "897", "869", "890", "800", "700", "000")
        transactions = []
        for pidm in range(1, 81):
            for number in range(1, 31):
                kind = "P" if rng.random() < 0.55 else "C"
                priority = rng.choice(priorities)
                tiv = "Y" if kind == "P" and rng.random() < 0.5 else "N"
                code = "FDPL" if kind == "P" and priority == "800" and tiv == "Y" else kind + priority + tiv
                amount = Decimal(rng.randrange(1, 60000)) / 100
                if rng.random() < 0.1:
                    amount = -amount
                transactions.append(RefundTransaction(
                    code, kind, priority, amount, balance=-amount if kind == "P" else amount,
                    term=rng.choice(terms), aid_year="9900", pidm=pidm,
                    category="FA" if tiv == "Y" else "CSH", title_iv=tiv, tran_number=number,
                ))
            # Establish current activity, retaining both credit and positive-net cases.
            transactions.append(RefundTransaction("BASE", "P", "000", 100, balance=-100,
                                                  pidm=pidm, tran_number=31))
        actual = self.run_report(transactions)
        downloads = {}
        for name in ("transactions", "context"):
            downloads[name] = pd.DataFrame(self.run_report(
                transactions, query=REFUNDS_QUERY.with_name(f"refund_{name}_manual.sql").read_text(),
            ))
        expected = allocate_refunds(downloads["transactions"], downloads["context"],
                                    RefundParameters("209980", date(2099, 8, 31)))
        self.assertGreater(len(expected), 20)
        self.assertEqual({row["cwid"] for row in actual}, set(expected.cwid))
        by_cwid = {row["cwid"]: row for row in expected.to_dict("records")}
        for row in actual:
            with self.subTest(cwid=row["cwid"]):
                self.assert_matches_python(row, by_cwid[row["cwid"]], row["cwid"])

    def test_export_two_year_term_boundaries_and_validation_filter(self) -> None:
        root = REFUNDS_QUERY.parent
        template = (root / "refund_transactions_extract.sql").read_text()
        for run_date, target, first, excluded in (
            ("2024-02-29", "202410", "202210", "202180"),
            ("2026-05-16", "202655", "202455", "202410"),
            ("2026-07-16", "202680", "202480", "202455"),
        ):
            transactions = [
                RefundTransaction("PAY0", "P", "000", 10, balance=-10, term=first, pidm=1),
                RefundTransaction("PAY0", "P", "000", 10, balance=-10, term=excluded, pidm=2),
            ]
            with self.subTest(run_date=run_date):
                rows = self.run_report(transactions, query=(root / "refund_transactions_manual.sql").read_text(),
                                       target_term=target, run_date=run_date)
                self.assertEqual({row["pidm"] for row in rows}, {1})
                settings = ExtractSettings(target, 1, Path("unused"), cwid="TEST-2", run_date=date.fromisoformat(run_date))
                targeted = self.run_report(transactions, query=render_extract_sql(template, settings, 0))
                self.assertEqual({row["pidm"] for row in targeted}, {2})


if __name__ == "__main__":
    unittest.main()
