"""Synthetic R1 import, exact amount, FY storage and output acceptance cases."""

import csv
import json
import os
import re
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

from app.gui.models import WorkflowContext, WorkflowMode
from app.gui.services.csmf_loans import run_csmf_loans
from data_processing.csmf_loans import MONTHLY_RUN, OUTSTANDING_RUN
from data_processing.csmf_loans.balances import BalanceStore, balance_summary, prepare_opening_balances
from data_processing.csmf_loans.sources import (
    LOANS, opening_values, prepare_activity, project_number, read_journal, read_trial_balance,
)
from shared.cancellation import CancellationToken, WorkflowCancelled
from shared.mines_paths import get_csmf_foundation_filing_directory


JOURNAL_HEADERS = ["Project", "Ledger Account", "Journal Number", "Accounting Date", "Source",
                   "Line Memo", "Ledger Debit Amount", "Ledger Credit Amount"]
JULY = datetime(2026, 7, 10, 12, tzinfo=timezone.utc)
AUGUST = datetime(2026, 8, 10, 12, tzinfo=timezone.utc)


def journal_row(account="1621", day="2026-07-15", debit=100, credit=None, project="694511", memo="Synthetic activity", journal="J-001", source="Manual Journal"):
    return [project, account + ":Synthetic account", journal, day, source, memo, debit, credit]


def write_csv(path, headers, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["Synthetic report"])
        writer.writerow(headers)
        writer.writerows(rows)


def raw_principal_rollforward(sheet):
    ref = f"'{sheet.title}'"
    formula = f"{ref}!F7"
    labels_by_row = {cell.value: cell.row for cell in sheet["A"]}
    for labels, subtotal, criteria in (
        ({"Payment", "Record AP - 2881"}, "Payment Total", ("Payment",)),
        ({"Loan Disbursement", "Loan Reversal", "Record AR - 2881", "Record AR - 2402"},
         "Record AR - 2881 Total", ("<>Record AR - 2881", "<>Record AR - 2402")),
        ({"1621 — Unclassified"}, "1621 — Unclassified Total", ()),
    ):
        rows = [cell.row for cell in sheet["A"] if cell.value in labels] or [labels_by_row[subtotal] + 1]
        amounts = f"{ref}!F{rows[0]}:F{rows[-1]}"
        directions = f"{ref}!G{rows[0]}:G{rows[-1]}"
        principal_only = "".join(f',{ref}!A{rows[0]}:A{rows[-1]},"{criterion}"' for criterion in criteria)
        formula += (f'+SUMIFS({amounts},{directions},"Debit"{principal_only})'
                    f'-SUMIFS({amounts},{directions},"Credit"{principal_only})')
    return formula


def loan_subtotal_formula(sheet, *, include_other=False):
    labels = {
        "Beginning Balance Total", "Payment Total", "Interest on loans Total",
        "Late fees on loans Total", "Record AR - 2881 Total", "Payables (2100/2402) Total",
        "1382 Totals", "1621 — Unclassified Total", "Payables (2881) Total",
    }
    if include_other:
        labels.add("Other ledger activity — review Total")
    amounts = [f"H{cell.row}" for cell in sheet["A"] if cell.value in labels]
    return f"=SUM({','.join(amounts)})"


class CsmfTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.cache = self.root / "shared" / "balances"
        self.journal = self.root / "journal.csv"
        self.trial = self.root / "trial.csv"
        self.output = self.root / "review.xlsx"
        self.balance_rows = [[f"Fund: 32 Other data <br> Project: {project} Synthetic Loan", 1000 + i]
                             for i, project in enumerate(LOANS)]
        self.write_trial()
        self.write_journal([journal_row()])
        directory = patch("data_processing.csmf_loans.balances.get_shared_csmf_balances_directory", return_value=self.cache)
        directory.start(); self.addCleanup(directory.stop)

    def write_trial(self, rows=None):
        write_csv(self.trial, ["Worktags", "Debit Amount"], self.balance_rows if rows is None else rows)

    def write_journal(self, rows):
        write_csv(self.journal, JOURNAL_HEADERS, rows)

    def selection(self, now=JULY):
        return prepare_opening_balances(2027, self.trial, now=now)

    def run_workflow(self, selection=None, upload=True, cancellation=None, output=None, run_option=MONTHLY_RUN):
        return run_csmf_loans(WorkflowContext("csmf_loans", {
            "fiscal_year": 2027, "journal_file": self.journal,
            "trial_balance_file": self.trial if upload else None,
            "output_file": output or self.output,
            "run_option": run_option,
            **({"_opening_balances": selection} if selection is not None else {}),
        }, cancellation=cancellation))

    def workbook(self, path=None):
        book = load_workbook(path or self.output)
        self.addCleanup(book.close)
        return book

    def test_project_tags_match_exact_identifier_and_ignore_unrelated_tags(self):
        for value in ("Fund: 694511 <br> Project: 694512 Loan", "Fund: 32\nProject: 694512 Loan",
                      "<span>Project: 694512</span>"):
            self.assertEqual(project_number(value, worktags=True), "694512")
        self.assertEqual(project_number("Fund: 694511", worktags=True), "")
        self.assertEqual(project_number("Project: 6945119", worktags=True), "")
        self.assertEqual(project_number(694511.0), "694511")
        with self.assertRaisesRegex(ValueError, "More than one"):
            project_number("Project: 694511 Project: 694512")

    def test_trial_accepts_partial_projects_without_accounting_date_but_rejects_duplicates(self):
        source = read_trial_balance(self.trial)
        self.assertEqual(dict(opening_values(source))["694511"], Decimal("1000.00"))
        self.write_trial(self.balance_rows + [self.balance_rows[0]])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.selection()
        self.write_trial(self.balance_rows[:-1])
        self.assertNotIn("694521", dict(opening_values(read_trial_balance(self.trial))))
        self.assertIsNone(dict(self.selection().balances.values)["694521"])
        self.assertFalse(self.cache.exists())

    def test_invalid_opening_value_is_not_silently_zero_or_rounded(self):
        for amount in ("invalid", "NaN", "1.234", "=SUM(A1)"):
            with self.subTest(amount=amount):
                self.write_trial([[self.balance_rows[0][0], amount], *self.balance_rows[1:]])
                with self.assertRaisesRegex(ValueError, "Debit Amount"):
                    self.selection()

    def test_workbook_header_detection_and_reordered_columns(self):
        path = self.root / "journal.xlsx"
        book = Workbook(); sheet = book.active
        sheet.append(["Workday"]); sheet.append(["Company: CSM"])
        sheet.append(list(reversed(JOURNAL_HEADERS)))
        sheet.append(list(reversed(journal_row())))
        book.save(path); book.close()
        activity = prepare_activity(read_journal(path), 2027)
        self.assertEqual(activity.rows[0].amount, 100)
        self.assertEqual(activity.rows[0].project, "694511")
        self.assertEqual(activity.rows[0].source_row, 4)

    def test_source_dates_sort_newest_first_and_preserve_same_date_ties_and_duplicates(self):
        self.write_journal([journal_row(day="2026-07-05", debit=20, journal="J-002"),
                            journal_row(day="2026-08-05", debit=None, credit=15),
                            journal_row(day="2026-08-05", debit=30, journal="J-002"),
                            journal_row(day="2026-08-05", debit=40),
                            journal_row(day="2026-07-05", debit=20, journal="J-002")])
        activity = prepare_activity(read_journal(self.journal), 2027)
        self.assertEqual(activity.periods, ("P01", "P02"))
        self.assertEqual([row.amount for row in activity.rows], [15, 40, 30, 20, 20])
        self.assertEqual([row.direction for row in activity.rows], ["Credit", "Debit", "Debit", "Debit", "Debit"])
        self.assertEqual([row.source_row for row in activity.rows], [4, 6, 5, 3, 7])
        self.assertTrue(all(row.section == "payment" for row in activity.rows))

    def test_loan_worksheets_show_newest_dates_first_within_each_section(self):
        rows = []
        for project in ("694511", "694516"):
            rows.extend([journal_row(project=project, day="2026-07-05", debit=100),
                         journal_row(project=project, day="2026-08-05", debit=200),
                         journal_row(project=project, account="2100", day="2026-07-02", debit=50),
                         journal_row(project=project, account="2402", day="2026-08-07", debit=None, credit=60)])
        self.write_journal(rows)
        self.run_workflow()
        book = self.workbook()
        for project in ("694511", "694516"):
            with self.subTest(project=project):
                sheet = book[f"{LOANS[project]} - {project}"]
                payables, = [cell.row for cell in sheet["A"] if cell.value == "Mines Payables"]
                detail_rows = (12, 13, payables + 1, payables + 2)
                self.assertEqual([sheet.cell(row, 3).value.date().isoformat() for row in detail_rows],
                                 ["2026-08-05", "2026-07-05", "2026-08-07", "2026-07-02"])
                self.assertEqual([sheet.cell(row, 8).value for row in detail_rows], [-200, -100, 60, -50])
                self.assertEqual(sheet["A7"].value, "Beginning Balance of the FY")
                self.assertEqual(sheet["H14"].value, "=SUM(H12:H13)")
                self.assertEqual(sheet[f"H{payables + 3}"].value, f"=SUM(H{payables + 1}:H{payables + 2})")
        self.assertEqual([cell.value for cell in book["Journal Lines"]["D"]][1:], [row[3] for row in rows])

    def test_source_direction_and_original_values_are_preserved(self):
        self.write_journal([journal_row(debit=None, credit=25), journal_row(debit=-5),
                            journal_row(debit=0, credit=None)])
        self.run_workflow()
        sheet = self.workbook()["Parsons - 694511"]
        self.assertEqual([(sheet.cell(row, 6).value, sheet.cell(row, 7).value, sheet.cell(row, 8).value)
                          for row in (12, 13, 14)], [(25, "Credit", 25), (-5, "Debit", 5), (0, "Debit", 0)])

    def test_1621_source_classification_and_adjusted_signs(self):
        cases = [
            ("SIS", 100, None, "loan_activity", "Loan Disbursement", -100),
            ("SIS", None, 25, "loan_activity", "Loan Reversal", 25),
            ("SIS", -5, None, "loan_activity", "Loan Disbursement", 5),
            ("SIS", None, -7, "loan_activity", "Loan Reversal", -7),
            ("SIS", 0, None, "loan_activity", "Loan Disbursement", 0),
            ("SIS", None, 0, "loan_activity", "Loan Reversal", 0),
            (" sis ", 10, None, "loan_activity", "Loan Disbursement", -10),
            ("Journal", 10, None, "payment", "Payment", -10),
            ("Manual Journal", None, 15, "payment", "Payment", 15),
            ("Journal Import", -5, None, "payment", "Payment", 5),
            ("External JOURNAL Import", None, -7, "payment", "Payment", -7),
            ("SIS Journal", 10, None, "payment", "Payment", -10),
            ("SIS Import", 10, None, "1621", "1621 — Unclassified", -10),
            ("Manual Entry", None, 15, "1621", "1621 — Unclassified", 15),
            ("", -5, None, "1621", "1621 — Unclassified", 5),
        ]
        for source, debit, credit, section, label, adjusted in cases:
            with self.subTest(source=source, debit=debit, credit=credit):
                self.write_journal([journal_row(source=source, debit=debit, credit=credit)])
                row, = prepare_activity(read_journal(self.journal), 2027).rows
                self.assertEqual(row.section, section)
                self.assertEqual(row.label, label)
                self.assertEqual(row.adjusted_amount, Decimal(str(adjusted)))
                self.assertEqual(row.amount, Decimal(str(debit if debit is not None else credit)))
                self.assertEqual(row.direction, "Debit" if debit is not None else "Credit")
                self.assertEqual(row.source, source.strip())

    def test_other_accounts_keep_classification_and_apply_debit_credit_sign_rule(self):
        for source in ("SIS", "Manual Journal"):
            for account, section in (("2100", "payables"), ("2402", "payables"), ("2881", "2881"), ("1382", "1382"),
                                     ("5909R", "5909R"), ("8309R", "8309R"), ("9999", "other")):
                with self.subTest(source=source, account=account):
                    self.write_journal([journal_row(account=account, source=source),
                                        journal_row(account=account, source=source, debit=None, credit=-25)])
                    rows = prepare_activity(read_journal(self.journal), 2027).rows
                    self.assertEqual([row.section for row in rows], [section, section])
                    self.assertEqual([row.adjusted_amount for row in rows], [-100, -25])

    def test_every_section_and_footnote_negates_debits_and_preserves_credits(self):
        categories = [
            ("1621", "SIS"), ("1621", "Manual Journal"), ("1621", "Unknown"),
            ("2100", "Manual Journal"), ("2100", "Supplier Invoice Payment"),
            ("2402", "SIS"), ("2881", "Manual Journal"), ("1382", "SIS"), ("5909R", "SIS"),
            ("8309R", "Manual Journal"), ("9999", "Unknown"),
        ]
        cases = [(125.5, None, -125.5), (-5.25, None, 5.25), (0, None, 0),
                 (None, 125.5, 125.5), (None, -5.25, -5.25), (None, 0, 0)]
        rows = []
        expected = {}
        for account, source in categories:
            for debit, credit, adjusted in cases:
                journal = f"J-{len(rows):03d}"
                rows.append(journal_row(account=account, source=source, debit=debit, credit=credit, journal=journal))
                expected[journal] = (debit if debit is not None else credit,
                                     "Debit" if debit is not None else "Credit", adjusted)
        self.write_journal(rows)
        original = self.journal.read_bytes()
        self.run_workflow()
        saved = BalanceStore(2027).path.read_bytes()
        self.run_workflow(upload=False, output=self.root / "reuse.xlsx")
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(BalanceStore(2027).path.read_bytes(), saved)
        for path in (self.output, self.root / "reuse.xlsx"):
            sheet = self.workbook(path)["Parsons - 694511"]
            details = [row for row in sheet.iter_rows(min_row=7) if row[1].value in expected]
            self.assertEqual(len(details), len(expected))
            self.assertEqual({row[1].value: (row[5].value, row[6].value, row[7].value) for row in details}, expected)
            self.assertEqual((sheet["F7"].value, sheet["H7"].value), (1000, -1000))

    def test_classified_1621_sections_sort_and_total_independently_for_every_loan(self):
        rows = []
        for project in LOANS:
            rows.extend([
                journal_row(project=project, source="SIS", debit=100, day="2026-07-15"),
                journal_row(project=project, source="SIS", debit=None, credit=25, day="2026-08-15"),
                journal_row(project=project, debit=40, day="2026-07-15"),
                journal_row(project=project, source="Journal Import", debit=None, credit=15, day="2026-08-15"),
                journal_row(project=project, source="SIS Import", debit=7, day="2026-09-15"),
            ])
        self.write_journal(rows)
        original = self.journal.read_bytes()
        result = self.run_workflow()
        self.assertIn("35 activity rows", result.message)
        self.assertIn("7 1621 rows have unclassified sources", result.message)
        saved = BalanceStore(2027).path.read_bytes()
        self.run_workflow(upload=False, output=self.root / "reuse.xlsx")
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(BalanceStore(2027).path.read_bytes(), saved)
        for path in (self.output, self.root / "reuse.xlsx"):
            book = self.workbook(path)
            self.assertEqual(book["Current FY Activity"]["H2"].value, "Included periods: P01, P02, P03")
            for project, loan in LOANS.items():
                with self.subTest(workbook=path.name, project=project):
                    sheet = book[f"{loan} - {project}"]
                    positions = {cell.value: cell.row for cell in sheet["A"]}
                    disbursements = positions["Loan Disbursements/Reversals"] + 1
                    unclassified = positions["Activity for Review"] + 1
                    detail = (12, 13, disbursements, disbursements + 1, unclassified)
                    self.assertEqual([sheet.cell(row, 1).value for row in detail],
                                     ["Payment", "Payment", "Loan Reversal", "Loan Disbursement", "1621 — Unclassified"])
                    self.assertEqual([sheet.cell(row, 3).value.month for row in detail],
                                     [8, 7, 8, 7, 9])
                    self.assertEqual([sheet.cell(row, 6).value for row in detail], [15, 40, 25, 100, 7])
                    self.assertEqual([sheet.cell(row, 8).value for row in detail], [15, -40, 25, -100, -7])
                    self.assertEqual([sheet.cell(row, 7).value for row in detail],
                                     ["Credit", "Debit", "Credit", "Debit", "Debit"])
                    self.assertEqual(sheet["H14"].value, "=SUM(H12:H13)")
                    self.assertEqual(positions["Record AR - 2881 Total"], disbursements + 2)
                    self.assertEqual(sheet.cell(disbursements + 2, 8).value,
                                     f"=SUM(H{disbursements}:H{disbursements + 1})")
                    self.assertEqual(sheet.cell(unclassified + 1, 8).value, f"=SUM(H{unclassified}:H{unclassified})")
                    for blank_row in (15, disbursements + 3, unclassified + 2):
                        self.assertTrue(all(cell.value is None for cell in sheet[blank_row]))
            self.assertEqual([cell.value for cell in book["Journal Lines"]["G"]][1:],
                             [str(row[6]) if row[6] is not None else None for row in rows])
            self.assertEqual([cell.value for cell in book["Journal Lines"]["E"]][1:], [row[4] for row in rows])

    def test_ambiguous_or_invalid_journal_lines_fail_without_writes(self):
        for row in (journal_row(debit=20, credit=10), journal_row(debit=None, credit=None),
                    journal_row(debit=0, credit=0), journal_row(day="bad-date"),
                    journal_row(debit="1.001"), journal_row(day="2025-08-01")):
            with self.subTest(row=row):
                self.write_journal([row])
                with self.assertRaises(ValueError):
                    self.run_workflow()
                self.assertFalse(self.output.exists())
                self.assertFalse(self.cache.exists())

    def test_account_rules_and_unknown_accounts_preserve_review_evidence(self):
        self.write_journal([journal_row(account=account, day="2026-08-15") for account in
                            ("1021", "1036", "1382", "1621", "2100", "2402", "2881", "5909R", "8309R", "9999")]
                           + [journal_row(project="999999")])
        result = self.run_workflow()
        book = self.workbook(); sheet = book["Parsons - 694511"]
        self.assertEqual(len(book["Journal Lines"]["A"]), 12)
        labels = [cell.value for cell in sheet["A"] if cell.value]
        self.assertIn("Payment", labels)
        self.assertIn("Payables — 2100", labels)
        self.assertIn("Payables — 2402", labels)
        self.assertIn("Payables (2881)", labels)
        self.assertIn("AR", labels)
        self.assertIn("1382 Totals", labels)
        self.assertIn("Other — 9999", labels)
        self.assertIn("Mines Receivables", labels)
        self.assertNotIn("Receivables", labels)
        self.assertIn("8 activity rows", result.message)
        self.assertIn("1 rows use unmapped", result.message)
        self.assertNotIn("unclassified sources", result.message)

    def test_ar_only_upload_stays_in_mines_receivables_and_contributes_once_to_each_loan_total(self):
        rows = []
        for project in LOANS:
            rows.extend([
                journal_row(project=project, account="1382", source="SIS",
                            day="2026-08-01", debit=100, journal="AR-001"),
                journal_row(project=project, account="1382", source="Manual Journal",
                            day="2026-09-01", debit=None, credit=25, journal="AR-002"),
            ])
        self.write_journal(rows)
        original = self.journal.read_bytes()
        activity = prepare_activity(read_journal(self.journal), 2027)
        self.assertEqual(len(activity.rows), 14)
        self.assertEqual(activity.other_account_count, 0)
        self.assertTrue(all(row.section == "1382" and row.label == "AR" and not row.prior_year_activity
                            for row in activity.rows))
        result = self.run_workflow()
        self.assertIn("14 activity rows", result.message)
        self.assertEqual(self.journal.read_bytes(), original)
        book = self.workbook()
        for project, loan in LOANS.items():
            with self.subTest(project=project):
                sheet = book[f"{loan} - {project}"]
                positions = {cell.value: cell.row for cell in sheet["A"]}
                first = positions["Mines Receivables"] + 1
                totals = first + 2
                empty_2881 = positions["Payables (2881) Total"] + 1
                self.assertEqual(sheet[f"H{empty_2881 - 1}"].value, f"=SUM(H{empty_2881}:H{empty_2881})")
                self.assertEqual([sheet.cell(row, 1).value for row in (first, first + 1)], ["AR", "AR"])
                self.assertEqual([sheet.cell(row, 2).value for row in (first, first + 1)], ["AR-002", "AR-001"])
                self.assertEqual([sheet.cell(row, 3).value.month for row in (first, first + 1)], [9, 8])
                self.assertEqual([(sheet.cell(row, 6).value, sheet.cell(row, 7).value, sheet.cell(row, 8).value)
                                  for row in (first, first + 1)], [(25, "Credit", 25), (100, "Debit", -100)])
                self.assertEqual(positions["1382 Totals"], totals)
                self.assertEqual(sheet[f"H{totals}"].value, f"=SUM(H{first}:H{first + 1})")
                self.assertEqual(positions["Mines & Foundation Payments Subtotal"], totals + 2)
                self.assertEqual(sheet.cell(positions["Loan Total"], 8).value, loan_subtotal_formula(sheet))
                self.assertTrue(all(cell.value is None for row in (first - 2, totals + 1) for cell in sheet[row]))
        source = book["Journal Lines"]
        self.assertEqual([cell.value for cell in source["C"]][1:], [row[2] for row in rows])
        self.assertTrue(all(cell.value == "Included" for cell in list(source["I"])[1:]))

    def test_zero_two_and_five_rows_place_totals_and_next_section_correctly(self):
        for count in (0, 2, 5):
            with self.subTest(count=count):
                self.write_journal([journal_row() for _ in range(count)] + [journal_row(account="2100")])
                output = self.root / f"count-{count}.xlsx"
                self.run_workflow(output=output)
                sheet = self.workbook(output)["Parsons - 694511"]
                total_row = 12 + count
                self.assertEqual(sheet.cell(total_row, 1).value, "Payment Total")
                self.assertEqual(sheet.cell(total_row + 2, 1).value, "Interest")
                self.assertEqual(sheet.cell(total_row + 8, 1).value, "Loan Disbursements/Reversals")
                self.assertEqual(sheet.cell(total_row + 15, 1).value, "Payables — 2100")
                self.assertEqual(sheet.cell(total_row, 8).value,
                                 f"=SUM(H12:H{total_row - 1})" if count else "=SUM(H13:H13)")
                self.assertEqual(sheet["H8"].value, '=IF(COUNT(H7)=0,"",SUM(H7:H7))')
                self.assertIsNone(sheet.cell(total_row + 1, 1).value)
                self.assertEqual(sheet.cell(sheet.max_row, 1).value, "Loan Total")
                self.assertEqual(sheet.max_row, 40 + count)

    def test_loan_total_includes_opening_and_all_sections_without_counting_details_twice(self):
        self.write_journal([
            journal_row(debit=100), journal_row(debit=None, credit=20),
            journal_row(source="SIS", debit=80), journal_row(source="SIS", debit=None, credit=10),
            journal_row(source="Unknown", debit=3),
            journal_row(account="2100", debit=40), journal_row(account="2402", debit=None, credit=40),
            journal_row(account="2881", debit=9), journal_row(account="1382", debit=8, day="2026-08-15"),
            journal_row(account="5909R", debit=2),
            journal_row(account="8309R", debit=1), journal_row(account="9999", debit=7),
        ])
        self.run_workflow()
        book = self.workbook()
        for project, loan in LOANS.items():
            with self.subTest(project=project):
                sheet = book[f"{loan} - {project}"]
                positions = {cell.value: cell.row for cell in sheet["A"]}
                total_row = sheet.max_row
                has_other = project == "694511"
                self.assertEqual("Other ledger activity — review Total" in positions, has_other)
                ar_detail = positions["Mines Receivables"] + 1
                ar_sum_row = ar_detail if has_other else ar_detail + 1
                self.assertEqual(sheet.cell(positions["1382 Totals"], 8).value,
                                 f"=SUM(H{ar_sum_row}:H{ar_sum_row})")
                self.assertEqual(sheet.cell(total_row, 1).value, "Loan Total")
                self.assertEqual(sheet.cell(total_row, 8).value, loan_subtotal_formula(sheet, include_other=has_other))
                self.assertEqual(sheet.cell(total_row, 8).data_type, "f")
                self.assertTrue(sheet.cell(total_row, 8).font.bold)
                self.assertEqual(sheet.cell(total_row, 8).number_format, sheet["H8"].number_format)
                self.assertTrue(all(cell.value is None for cell in sheet[total_row - 1]))
                self.assertTrue(all(sheet.cell(total_row, column).value is None for column in range(2, 8)))

    def test_loan_total_keeps_blank_and_zero_opening_balances_distinct(self):
        self.write_trial([[self.balance_rows[0][0], 0]])
        self.write_journal([journal_row(project="694516", debit=None, credit=75)])
        self.run_workflow()
        book = self.workbook()
        bruce = book["Bruce - 694516"]
        self.assertIsNone(bruce["H7"].value)
        self.assertEqual(bruce["H8"].value, '=IF(COUNT(H7)=0,"",SUM(H7:H7))')
        self.assertEqual(bruce["H13"].value, "=SUM(H12:H12)")
        self.assertEqual(bruce.cell(bruce.max_row, 8).value, loan_subtotal_formula(bruce))
        for project in ("694511", "694512"):
            sheet = book[f"{LOANS[project]} - {project}"]
            self.assertEqual(sheet["H7"].value, 0 if project == "694511" else None)
            self.assertEqual(sheet.cell(sheet.max_row, 8).value, loan_subtotal_formula(sheet))

    def test_prior_year_payment_requires_exact_account_source_and_opening_july_cutoff(self):
        source_name = "Supplier Invoice Payment"
        cases = [
            (2027, "2100", source_name, "2026-07-01", True),
            (2027, "2100", source_name, "2026-07-31", True),
            (2027, "2100", " supplier invoice payment ", "2026-07-15", True),
            (2027, "2100", source_name, "2026-08-01", False),
            (2027, "2100", source_name, "2027-06-30", False),
            (2028, "2100", source_name, "2027-07-31", True),
            (2028, "2100", source_name, "2027-08-01", False),
            (2027, "2402", source_name, "2026-07-31", False),
            (2027, "1621", source_name, "2026-07-31", False),
            (2027, "2100", "Supplier Invoice Payment Adjustment", "2026-07-31", False),
            (2027, "2100", "Manual Journal", "2026-07-31", False),
            (2027, "2100", "", "2026-07-31", False),
        ]
        for year, account, source, day, expected in cases:
            with self.subTest(year=year, account=account, source=source, day=day):
                self.write_journal([journal_row(account=account, source=source, day=day)])
                activity = prepare_activity(read_journal(self.journal), year)
                row, = activity.rows
                self.assertEqual(row.prior_year_activity, expected)
                self.assertEqual(row.amount, 100)
                self.assertEqual(row.adjusted_amount, -100)
                if expected:
                    self.assertEqual(row.section, "payables")
                    self.assertIn("excluded from activity totals", activity.source.dispositions[row.source_row])
        for day in ("2026-06-30", "2027-07-01", "2027-07-31"):
            with self.subTest(outside_fy=day):
                self.write_journal([journal_row(account="2100", source=source_name, day=day)])
                with self.assertRaisesRegex(ValueError, "not selected FY2027"):
                    prepare_activity(read_journal(self.journal), 2027)

    def test_prior_year_payments_move_below_loan_total_and_are_excluded_from_both_totals(self):
        rows = []
        for project in ("694511", "694516"):
            rows.extend([
                journal_row(project=project, account="2100", source="Supplier Invoice Payment",
                            day="2026-07-01", debit=100, journal="PY-001"),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment",
                            day="2026-08-01", debit=40, journal="CURRENT-001"),
                journal_row(project=project, account="2402", source="Supplier Invoice Payment",
                            day="2026-07-15", debit=30, journal="CURRENT-002"),
                journal_row(project=project, account="2100", day="2026-07-15", debit=20, journal="CURRENT-003"),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment",
                            day="2026-07-31", debit=None, credit=-25, journal="PY-002"),
            ])
        self.write_journal(rows)
        original = self.journal.read_bytes()
        self.run_workflow()
        book = self.workbook()
        self.assertEqual(self.journal.read_bytes(), original)
        for project, loan in LOANS.items():
            with self.subTest(project=project):
                sheet = book[f"{loan} - {project}"]
                positions = {cell.value: cell.row for cell in sheet["A"]}
                if project not in {"694511", "694516"}:
                    self.assertEqual(sheet.max_row, positions["Loan Total"])
                    self.assertNotIn("Prior FY Loan Activity", positions)
                    continue
                payable_total = positions["Payables (2100/2402) Total"]
                self.assertEqual(sheet.cell(payable_total, 8).value, f"=SUM(H{payable_total - 3}:H{payable_total - 1})")
                self.assertEqual([sheet.cell(row, 8).value for row in range(payable_total - 3, payable_total)], [-40, -30, -20])
                total = positions["Loan Total"]
                self.assertEqual(sheet.cell(total, 8).value, loan_subtotal_formula(sheet))
                self.assertEqual(positions["Prior FY Loan Activity"], total + 1)
                caption = total + 2
                self.assertEqual(sheet.cell(caption, 1).value,
                                 "Footnote* — Payment of a prior fiscal year obligation recorded in the current fiscal year.")
                self.assertIn(f"A{caption}:H{caption}", sheet.merged_cells)
                self.assertTrue(sheet.cell(caption, 1).font.italic)
                self.assertEqual(sheet.max_row, caption + 2)
                footnotes = (caption + 1, caption + 2)
                self.assertEqual([sheet.cell(row, 1).value for row in footnotes], ["Payables — 2100*", "Payables — 2100*"])
                self.assertEqual([sheet.cell(row, 2).value for row in footnotes], ["PY-002", "PY-001"])
                self.assertEqual([sheet.cell(row, 3).value.day for row in footnotes], [31, 1])
                self.assertEqual([(sheet.cell(row, 6).value, sheet.cell(row, 7).value, sheet.cell(row, 8).value)
                                  for row in footnotes], [(-25, "Credit", -25), (100, "Debit", -100)])
                journals = [cell.value for cell in sheet["B"] if cell.row >= 7 and cell.value]
                self.assertEqual(sorted(journals), ["CURRENT-001", "CURRENT-002", "CURRENT-003", "PY-001", "PY-002"])
        source = book["Journal Lines"]
        self.assertEqual([cell.value for cell in source["C"]][1:], [row[2] for row in rows])
        self.assertEqual(sum("excluded from activity totals" in str(cell.value) for cell in source["I"]), 4)
        self.assertEqual(book["Parsons - 694511"].max_column, 8)
        self.assertIn('"AP due — 2402"', book["Current FY Activity"]["N6"].value)

    def test_prior_year_ar_uses_inclusive_opening_july_cutoff_for_every_source(self):
        for year in (2027, 2028):
            for source_name in ("SIS", "Manual Journal", "Supplier Invoice Payment", ""):
                for day, expected in ((f"{year - 1}-07-01", True), (f"{year - 1}-07-31", True),
                                      (f"{year - 1}-08-01", False), (f"{year}-06-30", False)):
                    with self.subTest(year=year, source=source_name, day=day):
                        self.write_journal([journal_row(account="1382", source=source_name, day=day)])
                        activity = prepare_activity(read_journal(self.journal), year)
                        row, = activity.rows
                        self.assertEqual(row.prior_year_activity, expected)
                        self.assertEqual((row.section, row.label, row.amount, row.adjusted_amount),
                                         ("1382", "AR", 100, -100))
                        status = activity.source.dispositions[row.source_row]
                        if expected:
                            self.assertEqual(status, "Footnote; prior fiscal year accounts receivable activity excluded from activity totals")
                        else:
                            self.assertEqual(status, "Included")
        for day in ("2026-06-30", "2027-07-01"):
            with self.subTest(outside_fy=day):
                self.write_journal([journal_row(account="1382", day=day)])
                with self.assertRaisesRegex(ValueError, "not selected FY2027"):
                    prepare_activity(read_journal(self.journal), 2027)

    def test_ar_and_payable_footnotes_are_separate_and_excluded_from_current_totals(self):
        rows = []
        for project in LOANS:
            rows.extend([
                journal_row(project=project, account="1382", source="SIS", day="2026-07-01", debit=80, journal="AR-PRIOR-001"),
                journal_row(project=project, account="1382", source="", day="2026-07-31", debit=None, credit=10, journal="AR-PRIOR-002"),
                journal_row(project=project, account="1382", day="2026-08-01", debit=100, journal="AR-CURRENT-001"),
                journal_row(project=project, account="1382", day="2026-09-01", debit=None, credit=25, journal="AR-CURRENT-002"),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment", day="2026-07-31", debit=None, credit=30, journal="PAY-PRIOR"),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment", day="2026-08-01", debit=20, journal="PAY-CURRENT"),
                journal_row(project=project, account="2100", day="2026-07-15", debit=5, journal="PAY-MANUAL"),
            ])
        self.write_journal(rows)
        original = self.journal.read_bytes()
        self.run_workflow()
        self.assertEqual(self.journal.read_bytes(), original)
        book = self.workbook()
        for project, loan in LOANS.items():
            with self.subTest(project=project):
                sheet = book[f"{loan} - {project}"]
                self.assertEqual(sheet.freeze_panes, "A7")
                self.assertIsNone(sheet.sheet_view.pane.xSplit)
                self.assertEqual(sheet.sheet_view.pane.ySplit, 6)
                positions = {cell.value: cell.row for cell in sheet["A"]}
                payables = positions["Payables (2100/2402) Total"]
                self.assertEqual(sheet.cell(payables, 8).value, f"=SUM(H{payables - 2}:H{payables - 1})")
                ar = positions["1382 Totals"]
                self.assertEqual([sheet.cell(row, 1).value for row in (ar - 2, ar - 1)], ["AR", "AR"])
                self.assertEqual(sheet.cell(ar, 8).value, f"=SUM(H{ar - 2}:H{ar - 1})")
                self.assertEqual([sheet.cell(row, 8).value for row in (ar - 2, ar - 1)], [25, -100])
                total = positions["Loan Total"]
                self.assertLess(positions["Payables (2881) Total"], total)
                self.assertEqual(sheet.cell(total, 8).value, loan_subtotal_formula(sheet))
                heading = total + 1
                self.assertEqual(positions["Prior FY Loan Activity"], heading)
                self.assertEqual(sheet.cell(heading, 1).fill.fgColor.rgb[-6:], "CC4628")
                self.assertEqual(sheet.cell(heading, 1).alignment.horizontal, "left")
                self.assertIn(f"A{heading}:H{heading}", sheet.merged_cells)
                payable_caption = heading + 1
                ar_caption = heading + 4
                self.assertEqual(sheet.cell(payable_caption, 1).value,
                                 "Footnote* — Payment of a prior fiscal year obligation recorded in the current fiscal year.")
                self.assertEqual(sheet.cell(payable_caption + 1, 1).value, "Payables — 2100*")
                self.assertEqual(sheet.cell(ar_caption, 1).value,
                                 "Footnote** — Prior fiscal year accounts receivable activity recorded in the current fiscal year.")
                ar_footnotes = (ar_caption + 1, ar_caption + 2)
                self.assertEqual([sheet.cell(row, 1).value for row in ar_footnotes], ["AR**", "AR**"])
                self.assertEqual([sheet.cell(row, 3).value.day for row in ar_footnotes], [31, 1])
                self.assertEqual([(sheet.cell(row, 6).value, sheet.cell(row, 7).value, sheet.cell(row, 8).value)
                                  for row in (payable_caption + 1, *ar_footnotes)],
                                 [(30, "Credit", 30), (10, "Credit", 10), (80, "Debit", -80)])
                self.assertEqual(sheet.max_row, ar_caption + 2)
                for caption in (payable_caption, ar_caption):
                    self.assertIn(f"A{caption}:H{caption}", sheet.merged_cells)
                    self.assertTrue(sheet.cell(caption, 1).font.italic)
                self.assertTrue(all(cell.value is None for cell in sheet[ar_caption - 1]))
                journals = [cell.value for cell in sheet["B"] if cell.row >= 7 and cell.value]
                self.assertEqual(sorted(journals), sorted(row[2] for row in rows if row[0] == project))
                self.assertNotIn("AR Total", [cell.value for cell in sheet["A"]])
        statuses = [cell.value for cell in list(book["Journal Lines"]["I"])[1:]]
        self.assertEqual(sum("accounts receivable activity excluded" in status for status in statuses), 14)
        self.assertEqual(sum("payment excluded" in status for status in statuses), 7)

    def test_ar_only_footnotes_leave_1382_totals_zero_and_preserve_ties(self):
        rows = []
        for project in LOANS:
            rows.extend([
                journal_row(project=project, account="1382", source="SIS", day="2026-07-31", debit=25, journal="AR-002"),
                journal_row(project=project, account="1382", source="", day="2026-07-31", debit=0, journal="AR-001"),
                journal_row(project=project, account="1382", day="2026-07-31", debit=50, journal="AR-001"),
            ])
        self.write_journal(rows)
        self.run_workflow()
        book = self.workbook()
        for project, loan in LOANS.items():
            with self.subTest(project=project):
                sheet = book[f"{loan} - {project}"]
                positions = {cell.value: cell.row for cell in sheet["A"]}
                blank = positions["1382 Totals"] + 1
                self.assertEqual(sheet[f"H{blank - 1}"].value, f"=SUM(H{blank}:H{blank})")
                total = positions["Loan Total"]
                self.assertEqual(sheet.cell(total, 8).value, loan_subtotal_formula(sheet))
                self.assertEqual(positions["Prior FY Loan Activity"], total + 1)
                self.assertEqual(sheet.cell(total + 2, 1).value,
                                 "Footnote** — Prior fiscal year accounts receivable activity recorded in the current fiscal year.")
                self.assertEqual(sheet.max_row, total + 5)
                self.assertEqual([sheet.cell(row, 8).value for row in range(total + 3, total + 6)], [0, -50, -25])

    def test_all_footnoted_activity_keeps_payables_zero_and_loan_total_at_opening_balance(self):
        rows = []
        for project in LOANS:
            rows.extend([
                journal_row(project=project, account="2100", source="Supplier Invoice Payment",
                            day="2026-07-31", debit=25, journal="PY-002"),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment",
                            day="2026-07-31", debit=0, journal="PY-001"),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment",
                            day="2026-07-31", debit=50, journal="PY-001"),
            ])
        self.write_journal(rows)
        self.run_workflow()
        book = self.workbook()
        for project, loan in LOANS.items():
            with self.subTest(project=project):
                sheet = book[f"{loan} - {project}"]
                positions = {cell.value: cell.row for cell in sheet["A"]}
                blank = positions["Payables (2100/2402) Total"] + 1
                self.assertEqual(sheet[f"H{blank - 1}"].value, f"=SUM(H{blank}:H{blank})")
                total = positions["Loan Total"]
                self.assertEqual(sheet.cell(total, 8).value, loan_subtotal_formula(sheet))
                self.assertEqual(sheet.max_row, total + 5)
                self.assertEqual([sheet.cell(row, 8).value for row in range(total + 3, total + 6)], [0, -50, -25])

    def test_tab_order_and_unwrapped_journal_source_text(self):
        memo = '=HYPERLINK("https://invalid.example")\nSecond line of source text'
        self.write_journal([journal_row(memo=memo)])
        self.run_workflow()
        book = self.workbook()
        self.assertEqual(book.sheetnames, [
            "CSMF Payable - JR1XXXXXXXXX", "CSMF Receivable - JR1XXXXXXXXX", "Current Period Activity", "Current FY Activity",
            "Parsons - 694511", "Combined - 694512", "CSM Board - 694513", "Welch - 694514",
            "Lewis - 694518", "Pearson - 694521", "Bruce - 694516", "Journal Lines", "Opening Balances",
        ])
        self.assertEqual(book.active.title, "CSMF Payable - JR1XXXXXXXXX")
        self.assertTrue(all(sheet.sheet_state == "visible" for sheet in book.worksheets[:-2]))
        self.assertTrue(all(sheet.sheet_state == "hidden" for sheet in book.worksheets[-2:]))
        self.assertEqual(book["Parsons - 694511"]["E12"].data_type, "s")
        journal = book["Journal Lines"]
        self.assertEqual([cell.value for cell in journal[1]], JOURNAL_HEADERS + ["Import Status"])
        self.assertEqual(journal["F2"].data_type, "s")
        self.assertEqual(journal["F2"].value, memo)
        self.assertFalse(any(cell.alignment.wrap_text for row in journal for cell in row))
        self.assertIsNone(journal.row_dimensions[2].height)
        self.assertEqual(journal.freeze_panes, "A2")
        self.assertIn("0.00", book["Parsons - 694511"]["F12"].number_format)
        self.assertEqual(book["Combined - 694512"]["H7"].value, -1001)

    def test_frozen_headers_and_darker_activity_totals(self):
        self.run_workflow()
        book = self.workbook()
        for draft in book.worksheets[:2]:
            self.assertEqual(draft.freeze_panes, "A8")
        for activity, totals in ((book["Current Period Activity"], "IM"), (book["Current FY Activity"], "PS")):
            self.assertEqual(activity.freeze_panes, "D6")
            self.assertEqual(activity["A5"].value, "Loan")
            for column in totals:
                for row in range(6, 14):
                    total = activity[f"{column}{row}"]
                    adjacent = activity.cell(row, total.column - 1)
                    self.assertEqual(total.fill.patternType, "solid")
                    self.assertLess(sum(bytes.fromhex(total.fill.fgColor.rgb[-6:])),
                                    sum(bytes.fromhex(adjacent.fill.fgColor.rgb[-6:])))

    def test_current_period_activity_uses_utc_with_year_boundaries_and_missing_periods(self):
        self.write_journal([journal_row(day="2026-11-15"), journal_row(day="2026-12-01")])
        for run_date, month, period_label in (
            (date(2026, 12, 1), datetime(2026, 11, 1), "Included period: P05"),
            (date(2026, 12, 10), datetime(2026, 11, 1), "Included period: P05"),
            (date(2026, 12, 11), datetime(2026, 12, 1), "Included period: P06"),
            (date(2027, 1, 10), datetime(2026, 12, 1), "Included period: P06"),
            (date(2027, 1, 11), datetime(2027, 1, 1), "No uploaded activity for P07."),
            (date(2027, 7, 10), datetime(2027, 6, 1), "No uploaded activity for P12."),
            (date(2027, 7, 11), datetime(2027, 7, 1), "P01 (FY2028) is outside uploaded FY2027."),
        ):
            with self.subTest(run_date=run_date):
                output = self.root / f"{run_date}.xlsx"
                with patch("data_processing.csmf_loans.export.datetime") as clock:
                    clock.now.return_value = datetime(run_date.year, run_date.month, run_date.day, 0, 15,
                                                      tzinfo=timezone.utc)
                    self.run_workflow(output=output)
                    clock.now.assert_called_once_with(timezone.utc)
                book = self.workbook(output)
                sheet = book["Current Period Activity"]
                self.assertEqual(sheet["D2"].value, month)
                self.assertEqual(sheet["D2"].number_format, "mmmm yyyy")
                self.assertEqual(sheet["H2"].value, period_label)
                self.assertIsNone(book["Current FY Activity"]["D3"].value)
                if run_date == date(2027, 7, 11):
                    for cell in ("D6", "F6", "I13", "M6", "D19", "F19", "G19", "D26", "F26", "G26"):
                        self.assertIsNone(sheet[cell].value)

    def test_upload_date_sets_every_loan_period_and_the_catch_up_month(self):
        self.write_journal([
            journal_row(day="2027-01-15"),
            journal_row(day="2026-12-15"),
            journal_row(project="694512", day="2026-09-30"),
            journal_row(project="694512", day="2027-03-19", account="1021"),
            journal_row(project="694516", day="2026-07-31", account="2100", source="Supplier Invoice Payment"),
            journal_row(project="999999", day="2027-07-01"),
        ])
        for option, month in (
            (MONTHLY_RUN, datetime(2027, 6, 1)),
            (OUTSTANDING_RUN, datetime(2027, 3, 1)),
        ):
            with self.subTest(option=option):
                output = self.root / f"{option}.xlsx"
                with patch("data_processing.csmf_loans.export.datetime") as clock:
                    clock.now.return_value = datetime(2027, 7, 10, tzinfo=timezone.utc)
                    self.run_workflow(output=output, run_option=option)
                book = self.workbook(output)
                sheet = book["Current Period Activity"]
                self.assertEqual([sheet[cell].value for cell in ("A2", "D2")],
                                 ["Reconciliation month", month])
                self.assertEqual(sheet["D2"].number_format, "mmmm yyyy")
                if option == OUTSTANDING_RUN:
                    self.assertEqual(sheet["H2"].value, "No included loan activity for P09.")
                for project, loan in LOANS.items():
                    self.assertEqual(book[f"{loan} - {project}"]["B4"].value, "Activity through P09")

    def test_current_period_activity_layout_and_formula_windows(self):
        self.write_journal([
            journal_row(day="2026-10-01", source="SIS"),
            journal_row(day="2026-11-01", source="SIS"),
            journal_row(day="2026-11-30", source="SIS", debit=None, credit=10),
            journal_row(day="2026-11-30", debit=None, credit=20),
            journal_row(day="2026-11-01", source="Unmapped", debit=3),
            journal_row(day="2026-10-01", account="5909R", debit=None, credit=2),
            journal_row(day="2026-11-01", account="5909R", debit=None, credit=9),
            journal_row(day="2026-11-01", account="8309R", debit=None, credit=4),
            journal_row(day="2026-10-01", account="1382", debit=25),
            journal_row(day="2026-11-01", account="1382", debit=90, source="Manual Journal EIB", journal="AR-BOOK"),
            journal_row(day="2026-11-01", account="2881", debit=None, credit=90, source="Manual Journal EIB", journal="AR-BOOK"),
            journal_row(day="2026-12-01", account="1382", debit=50),
            journal_row(day="2026-12-01", debit=None, credit=40),
            journal_row(day="2026-12-01", account="2402", debit=None, credit=10, source="Manual Journal EIB"),
        ])
        with patch("data_processing.csmf_loans.export.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 8, tzinfo=timezone.utc)
            self.run_workflow()
        book = self.workbook()
        sheet = book["Current Period Activity"]
        self.assertEqual(sheet.max_column, 13)
        self.assertIn("A2:C2", sheet.merged_cells)
        self.assertNotIn("A2:G2", sheet.merged_cells)
        self.assertTrue(all(cell.value is None for cell in sheet[3]))
        self.assertIn("$A$1:$M$34", sheet.print_area)
        for region in ("A1:M1", "H2:M2", "A4:D4", "F4:I4", "K4:M4", "A17:M17", "H18:M18", "H19:M19", "H25:M25"):
            self.assertIn(region, sheet.merged_cells)
        for cell in ("A1", "H2"):
            self.assertEqual(sheet[cell].alignment.horizontal, "center")
        for column in ("E", "J"):
            self.assertTrue(all(sheet[f"{column}{row}"].value is None for row in range(3, 15)))
        self.assertEqual(sheet.column_dimensions["E"].width, 3)
        self.assertTrue(all(sheet[f"E{row}"].value is None for row in range(18, 27)))
        self.assertEqual([sheet[cell].value for cell in ("A4", "F4", "K4")], ["Loan Balance", "AP", "AR"])
        self.assertEqual([sheet[cell].value for cell in ("F5", "H5", "L5", "M5")],
                         ["P05\nPayments", "Late Charges", "P05\nLoan Activity (Net)", "Total Due From\nFoundation"])
        self.assertEqual([sheet[cell].value for cell in ("F18", "G18", "H18")],
                         ["GL Principal\n(1621)", "Variance", "Notes / Outstanding Items"])
        for cell in ("F6", "G6", "H6", "K6", "L6"):
            self.assertIn('">="&$D$2', sheet[cell].value)
            self.assertIn('"<"&EDATE($D$2,1)', sheet[cell].value)
        for cell in ("D19", "F19"):
            self.assertIn('"<"&EDATE($D$2,1)', sheet[cell].value)
            self.assertNotIn('">="&$D$2', sheet[cell].value)
        self.assertIn('"<"&$D$2', sheet["D6"].value)
        self.assertNotIn("EDATE", sheet["D6"].value)
        self.assertIn('"Payment"', sheet["F6"].value)
        self.assertIn('"Interest on loans"', sheet["G6"].value)
        self.assertIn('"Late fees on loans"', sheet["H6"].value)
        self.assertTrue(sheet["L6"].value.startswith("=-SUMIFS("))
        for account in ("2881", "2402"):
            self.assertIn(f'"<>Record AR - {account}"', sheet["L6"].value)
        self.assertTrue(sheet["L7"].value.startswith("=-SUMIFS('Combined - 694512'!"))
        unclassified_row, = [cell.row for cell in book["Parsons - 694511"]["A"]
                             if cell.value == "1621 — Unclassified"]
        self.assertTrue(sheet["K6"].value.startswith(
            f"=SUMIFS('Parsons - 694511'!H{unclassified_row}:H{unclassified_row},"
        ))
        self.assertTrue(sheet["K7"].value.startswith("=SUMIFS('Combined - 694512'!"))
        for row in range(6, 13):
            self.assertEqual(sheet[f"I{row}"].value, f"=ROUND(SUM(F{row}:H{row}),2)")
            self.assertEqual(sheet[f"M{row}"].value, f"=ROUND(SUM(K{row}:L{row}),2)")
        self.assertEqual(sheet["I13"].value, "=SUM(I6:I12)")
        self.assertEqual(sheet["M13"].value, "=SUM(M6:M12)")
        self.assertEqual(sheet["G19"].value, "=ROUND(D19-F19,2)")
        self.assertEqual(sheet["F26"].value, "=SUM(F19:F25)")
        self.assertEqual(sheet["G26"].value, "=ROUND(D26-F26,2)")
        self.assertIn("outstanding FY amounts in F:I and M", sheet["A16"].value)
        self.assertTrue(book["Current FY Activity"]["F6"].value.startswith("=SUMIFS("))
        self.assertNotIn("EDATE", book["Current FY Activity"]["N6"].value)
        self.assertEqual(book["Current FY Activity"]["Q6"].value, "=ROUND(-F6,2)")

    def test_current_fy_recon_links_dynamic_subtotals_for_all_uploaded_periods(self):
        rows = []
        for index, project in enumerate(LOANS):
            rows.extend([
                journal_row(project=project, source="SIS", day="2026-07-15", debit=100),
                journal_row(project=project, source="SIS", day="2026-09-15", debit=None, credit=25),
                journal_row(project=project, source="Unknown", day="2026-09-15", debit=3),
                journal_row(project=project, day="2026-07-15", debit=None, credit=40),
                journal_row(project=project, account="5909R", day="2026-07-15", debit=None, credit=10),
                journal_row(project=project, account="8309R", day="2026-09-15", debit=2),
                journal_row(project=project, account="2100", day="2026-09-15", debit=5),
                journal_row(project=project, account="2402", day="2026-09-15", debit=None, credit=5),
                journal_row(project=project, account="2881", day="2026-09-15", debit=None, credit=7),
                journal_row(project=project, account="1382", day="2026-09-15", debit=None, credit=11),
                journal_row(project=project, account="9999", day="2026-09-15", debit=4),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment", day="2026-07-31", debit=800),
                journal_row(project=project, account="1382", day="2026-07-31", debit=900),
            ])
            # Distinct row counts move each loan's subtotals independently.
            rows.extend(journal_row(project=project, day="2026-09-15", debit=None, credit=1)
                        for _ in range(index))
        # Excluded accounts/projects must not move the reporting month forward.
        rows.extend([journal_row(account="1021", day="2027-06-30"),
                     journal_row(project="999999", day="2027-06-30")])
        self.write_journal(rows)
        original = self.journal.read_bytes()
        result = self.run_workflow()
        self.assertIn("AR compares net disbursements with CashNet receipts", result.message)
        self.assertIn("Pending Items compares raw and adjusted 1621 principal", result.message)
        self.assertIn("Current FY Activity summarizes all uploaded FY activity", result.message)
        self.assertEqual(self.journal.read_bytes(), original)
        book = self.workbook()
        summary = book["Current FY Activity"]
        self.assertEqual(summary["A2"].value, "FY2027 — All uploaded activity")
        self.assertEqual(summary["H2"].value, "Included periods: P01, P03")
        self.assertIsNone(summary["D3"].value)
        self.assertIn("across all uploaded FY periods", summary["A28"].value)
        self.assertEqual(summary["D5"].value, "Beginning\nBalance")
        self.assertEqual(summary["E5"].value, "Adjustments/\nReclass")
        self.assertEqual(summary["H5"].value, "Net Change\nin Principal")
        self.assertEqual(summary["J5"].value, "Interest")
        self.assertEqual(summary["K5"].value, "Late Charges")
        self.assertEqual(summary["D18"].value, "Expected Ending\nPrincipal")
        self.assertEqual(summary["E18"].value, "GL Principal\n(1621)")
        expected_projects = ("694511", "694512", "694513", "694514", "694518", "694521", "694516")
        for row, project in enumerate(expected_projects, 6):
            with self.subTest(project=project):
                loan = book[f"{LOANS[project]} - {project}"]
                total_cells = {cell.value: f"H{cell.row}" for cell in loan["A"]
                               if isinstance(cell.value, str) and cell.value.endswith("Total")}
                self.assertEqual(summary.cell(row, 1).value, LOANS[project].upper())
                self.assertEqual(summary.cell(row, 3).value, project)
                self.assertEqual(summary[f"E{row}"].value, f"='{loan.title}'!{total_cells['1621 — Unclassified Total']}")
                for column, label in (("J", "Interest on loans"), ("K", "Late fees on loans")):
                    detail, = [cell.row for cell in loan["A"] if cell.value == label]
                    self.assertEqual(summary[f"{column}{row}"].value,
                                     f'=SUMIFS(\'{loan.title}\'!H{detail}:H{detail},'
                                     f'\'{loan.title}\'!A{detail}:A{detail},"{label}")')
                activity_rows = [cell.row for cell in loan["A"] if cell.value in {"Loan Disbursement", "Loan Reversal"}]
                first, last = activity_rows[0], activity_rows[-1]
                activity_labels = f"'{loan.title}'!A{first}:A{last}"
                loan_activity = (f'SUMIFS(\'{loan.title}\'!H{first}:H{last},'
                                 f'{activity_labels},"<>Record AR - 2881",{activity_labels},"<>Record AR - 2402")')
                self.assertEqual(summary.cell(row, 6).value, f"={loan_activity}")
                payment_rows = [cell.row for cell in loan["A"] if cell.value == "Payment"]
                first, last = payment_rows[0], payment_rows[-1]
                payments = f'SUMIFS(\'{loan.title}\'!H{first}:H{last},\'{loan.title}\'!A{first}:A{last},"Payment")'
                self.assertEqual(summary.cell(row, 7).value, f"={payments}")
                opening = f"'{loan.title}'!F7"
                raw_balance = raw_principal_rollforward(loan)
                self.assertEqual(summary.cell(row, 4).value,
                                 f'=IF({opening}="",0,{raw_balance})')
                self.assertEqual(summary.cell(row, 8).value, f"=SUM(E{row}:G{row})")
                self.assertEqual(summary.cell(row, 12).value, f"=SUM(J{row}:K{row})")
                pending = row + 13
                self.assertEqual(summary[f"D{pending}"].value, f'=IF({opening}="",0,ROUND({raw_balance},2))')
                adjusted_opening = f"'{loan.title}'!H7"
                unclassified = f"'{loan.title}'!{total_cells['1621 — Unclassified Total']}"
                self.assertEqual(summary[f"E{pending}"].value,
                                 f'=IF({adjusted_opening}="",0,ROUND(-SUM({adjusted_opening},{payments},{loan_activity},{unclassified}),2))')
                ar_row, = [cell.row for cell in loan["A"] if cell.value == "AR"]
                self.assertEqual(summary[f"Q{row}"].value, f"=ROUND(-F{row},2)")
                self.assertEqual(summary[f"R{row}"].value,
                                 f'=ROUND(-SUMIF(\'{loan.title}\'!D{ar_row}:D{ar_row},"CashNet",'
                                 f"'{loan.title}'!H{ar_row}:H{ar_row}),2)")
                self.assertEqual(summary[f"F{pending}"].value, f'=ROUND(D{pending}-E{pending},2)')
                self.assertIsNone(summary.cell(pending, 7).value)
        self.assertEqual(summary["D13"].value, '=SUM(D6:D12)')
        self.assertEqual(summary["F22"].number_format, '$#,##0.00;[Red]($#,##0.00);$0.00')
        self.assertEqual([summary[cell].value for cell in ("C31", "C32", "C33", "C34")], [None] * 4)
        self.assertEqual(summary["C32"].number_format, "mm/dd/yyyy")
        self.assertEqual(summary.page_setup.orientation, "landscape")
        self.assertIn("$A$1:$S$34", str(summary.print_area))
        self.assertTrue({"A1:S1", "A4:H4", "J4:L4", "N3:P3", "Q3:S3", "A17:L17", "A30:D30"}.issubset(
            {str(region) for region in summary.merged_cells}))
        all_text = " ".join(str(cell.value) for row in summary for cell in row if cell.value is not None)
        for obsolete in ("Banner", "Acct 4580", "Acct 4511", "'A 4580'", "'A 4511'", "[1]", "-1360", "-1365"):
            self.assertNotIn(obsolete, all_text)

        self.assertEqual([cell.value for cell in summary[4][13:19]], [
            "Total Due to\nFoundation", "Total Paid to\nFoundation", "Net AP",
            "Total Due from\nFoundation", "Total Paid from\nFoundation", "Net AR",
        ])
        self.assertEqual(summary["N13"].value, '=IF(COUNT(N6:N12)=ROWS(N6:N12),SUM(N6:N12),"Review")')
        self.assertEqual(summary["O13"].value, '=IF(COUNT(O6:O12)=ROWS(O6:O12),SUM(O6:O12),"Review")')
        self.assertEqual(summary["Q13"].value, "=SUM(Q6:Q12)")
        self.assertEqual(summary["R13"].value, "=SUM(R6:R12)")
        self.assertEqual([cell.value for cell in summary["D26:F26"][0]], [
            "=SUM(D19:D25)", "=SUM(E19:E25)", "=ROUND(D26-E26,2)",
        ])
        for row in range(6, 14):
            self.assertEqual(summary[f"P{row}"].value, f'=IF(COUNT(N{row}:O{row})=2,ROUND(SUM(N{row}:O{row}),2),"Review")')
            self.assertEqual(summary[f"S{row}"].value, f"=ROUND(SUM(Q{row}:R{row}),2)")

    def test_foundation_ap_matches_memo_qualified_journals_including_late_fees(self):
        board = "694513"
        welch = "694514"
        transfer = {"project": board, "day": "2026-09-08", "journal": "TRANSFER",
                    "source": "Manual Journal EIB", "memo": "CSM Board CSMF Payable Jul - Aug"}
        self.write_journal([
            journal_row(project=board, day="2026-08-31", debit=None, credit=300),
            journal_row(project=board, day="2026-08-31", account="5909R", debit=None, credit=30),
            journal_row(account="2402", debit=None, credit=335, **transfer),
            journal_row(account="2881", debit=300, **(transfer | {"memo": "Board CSMF: Pay (July/August)"})),
            journal_row(account="5909R", debit=30, **(transfer | {"source": " manual journal EIB "})),
            journal_row(account="8309R", debit=5, **(transfer | {"memo": "BOARD csmf payment Jul–Aug"})),
            journal_row(project=board, day="2026-10-31", debit=None, credit=50),
            journal_row(project=board, day="2026-10-31", account="5909R", debit=None, credit=5),
            journal_row(account="1382", debit=None, credit=25, **(transfer | {"source": "CashNet"})),
            journal_row(account="2881", debit=6, **(transfer | {"source": "Manual Journal"})),
            journal_row(account="2402", debit=None, credit=80, **(transfer | {"project": welch})),
            journal_row(account="2881", debit=30, **(transfer | {"project": welch, "day": "2026-09-09"})),
            journal_row(account="2881", debit=50, **(transfer | {"project": welch, "memo": "Other adjustment"})),
        ])
        self.run_workflow()
        book = self.workbook()
        board_loan = book[f"{LOANS[board]} - {board}"]
        board_values = {label: amount for label, *_, amount in board_loan.iter_rows(min_row=10, values_only=True)
                        if label in {"AP due — 2402", "Record AP - 2881", "AP paid — 5909R", "AP paid — 8309R", "AR"}}
        self.assertEqual(board_values, {"AP due — 2402": 335, "Record AP - 2881": -300,
                                        "AP paid — 5909R": -30, "AP paid — 8309R": -5, "AR": 25})
        positions = {cell.value: cell.row for cell in board_loan["A"]}
        structure = ("Current FY Loan Activity", "Principal", "Record AP - 2881", "Payment Total",
                     "Interest", "Interest on loans Total", "Late Fees",
                     "Late fees on loans Total", "Loan Disbursements/Reversals", "Record AR - 2881 Total",
                     "Current FY Loan Subtotals", "Mines & Foundation Payments",
                     "Mines Payables", "Payables (2100/2402) Total", "Mines Receivables", "1382 Totals",
                     "Mines & Foundation Payments Subtotal", "Activity for Review",
                     "1621 — Unclassified Total", "Payables (2881) Total", "Loan Total")
        order = [positions[label] for label in structure]
        self.assertEqual(order, sorted(order))
        for color, labels in (
            ("1F4E78", ("Current FY Loan Activity",)),
            ("2C6696", ("Principal", "Interest", "Late Fees", "Loan Disbursements/Reversals")),
            ("50316E", ("Mines & Foundation Payments",)),
            ("78569B", ("Mines Payables", "Mines Receivables")),
            ("28634C", ("Activity for Review",)),
        ):
            for label in labels:
                header = board_loan.cell(positions[label], 1)
                self.assertEqual(header.fill.fgColor.rgb[-6:], color, label)
                self.assertEqual(header.alignment.horizontal, "left", label)
        for color, labels in (
            ("CFDCE9", ("Current FY Loan Subtotals", "Record AR - 2881 Total", "Loan Total")),
            ("EBE0F4", ("Payables (2100/2402) Total", "1382 Totals", "Mines & Foundation Payments Subtotal")),
            ("DDEFE4", ("1621 — Unclassified Total", "Payables (2881) Total")),
        ):
            for label in labels:
                self.assertTrue(all(cell.fill.fgColor.rgb[-6:] == color for cell in board_loan[positions[label]]),
                                label)
        self.assertNotIn("Prior FY Loan Activity", positions)
        payment_start = positions["Principal"] + 1
        payment_end = positions["Payment Total"] - 1
        self.assertEqual([board_loan[f"A{row}"].value for row in range(payment_start, payment_end + 1)],
                         ["Payment", "Record AP - 2881", "Payment"])
        self.assertEqual(board_loan[f"H{payment_end + 1}"].value, f"=SUM(H{payment_start}:H{payment_end})")
        self.assertTrue(all(cell.value is None for cell in board_loan[positions["Late fees on loans Total"] + 1]))
        self.assertEqual(positions["Loan Disbursements/Reversals"], positions["Late fees on loans Total"] + 2)
        loan_refs = board_loan.cell(positions["Loan Total"], 8).value.removeprefix("=SUM(").removesuffix(")").split(",")
        for subtotal, parts in (
            ("Current FY Loan Subtotals", ("Payment Total", "Interest on loans Total", "Late fees on loans Total",
                                           "Record AR - 2881 Total")),
            ("Mines & Foundation Payments Subtotal", ("Payables (2100/2402) Total", "1382 Totals")),
        ):
            refs = ",".join(f"H{positions[label]}" for label in parts)
            group = board_loan.cell(positions[subtotal], 8)
            self.assertEqual(group.value, f"=ROUND(SUM({refs}),2)")
            self.assertTrue(group.number_format.endswith("$0.00"))
            self.assertNotIn(group.coordinate, loan_refs)
        self.assertEqual(board_loan.max_column, 8)
        welch_loan = book[f"{LOANS[welch]} - {welch}"]
        welch_labels = [cell.value for cell in welch_loan["A"]]
        self.assertIn("Review AP — 2402", welch_labels)
        review_start = welch_labels.index("Activity for Review")
        review_end = welch_labels.index("Payables (2881) Total")
        self.assertIn("Review AP — 2881", welch_labels[review_start + 1:review_end])
        self.assertNotIn("Record AP - 2881", welch_labels)
        summary = book["Current FY Activity"]
        self.assertIn('"AP paid — 8309R"', summary["O8"].value)
        self.assertIn('"Record AP - 2881"', summary["O8"].value)
        self.assertEqual(summary["G8"].value,
                         f'=SUMIFS(\'{board_loan.title}\'!H{payment_start}:H{payment_end},'
                         f'\'{board_loan.title}\'!A{payment_start}:A{payment_end},"Payment")')
        self.assertIn('"Review AP — 2402"', summary["O9"].value)
        self.assertIn('"Review AP — 2881"', summary["N9"].value)
        self.assertNotIn("EDATE", summary["O8"].value)

    def test_payable_draft_links_all_period_columns_and_memos(self):
        clock = patch("data_processing.csmf_loans.export.datetime")
        clock.start().now.return_value = datetime(2026, 11, 22, tzinfo=timezone.utc)
        self.addCleanup(clock.stop)
        board = {"project": "694513", "debit": None, "memo": "Unisa pmt synthetic collections"}
        prior = {"project": "694513", "day": "2026-09-08", "journal": "PRIOR",
                 "source": "Manual Journal EIB", "memo": "CSM Board CSMF Payable Jul - Aug"}
        ar = {"project": "694514", "day": "2026-09-20", "journal": "AR",
              "source": "Manual Journal EIB", "memo": "Synthetic receivable"}
        rows = [
            journal_row(day="2026-08-31", credit=300, **board),
            journal_row(day="2026-08-31", account="5909R", credit=30, **board),
            journal_row(day="2026-07-31", account="8309R", credit=5, **board),
            journal_row(account="2402", debit=None, credit=335, **prior),
            journal_row(account="2881", debit=300, **prior),
            journal_row(account="5909R", debit=30, **prior),
            journal_row(account="8309R", debit=5, **prior),
            journal_row(day="2026-09-30", credit=50, **board),
            journal_row(day="2026-09-30", account="5909R", credit=5, **board),
            journal_row(day="2026-10-31", credit=60, **board),
            journal_row(day="2026-10-31", account="5909R", credit=6, **board),
            journal_row(day="2026-10-31", account="8309R", credit=3, **board),
            journal_row(project="694514", day="2026-09-30", debit=None, credit=90,
                        memo="UNISA PMT synthetic principal"),
            journal_row(project="694514", day="2026-10-15", debit=100, source="SIS"),
            journal_row(project="694514", day="2026-10-16", debit=None, credit=40, memo="Write-off"),
            journal_row(account="1382", debit=100, **ar),
            journal_row(account="2881", debit=None, credit=100, **ar),
        ]
        self.write_journal(rows)
        self.assertTrue(self.run_workflow().success)
        sheet = self.workbook()["CSMF Payable - JR1XXXXXXXXX"]
        self.assertEqual(list(sheet.iter_rows(min_row=1, max_row=6, max_col=3, values_only=True)), [
            ("Banner Index", "=", "Grant, Proj, or Oper (only one, cannot be all)"),
            ("Banner Fund", "=", "Additional Worktag"),
            ("Banner Account", "=", "Ledger Account (balance sheet account) -OR- SC or RC "
                                    "(one or the other) plus the Ledger Account of that SC or RC"),
            ("Amount", "=", "Debit or Credit (only one, cannot be both)"),
            ("Gray Fields", "=", "(will be blank for most JEs)"),
            (None, None, None),
        ])
        self.assertEqual({str(merged) for merged in sheet.merged_cells.ranges},
                         {f"C{row}:M{row}" for row in range(1, 6)})
        self.assertEqual([sheet[f"A{row}"].font.color.rgb for row in range(1, 6)],
                         ["FF00B050", "FFED7D31", "FF0070C0", "FF7030A0", "FFA5A5A5"])
        self.assertEqual(tuple(cell.value for cell in sheet[7]),
                         ("Ledger Acct", "Debit", "Credit", "Memo", "Ext Ref ID", "SC", "RC",
                          "Grant", "Proj", "Oper", "CC", "Bank Acct", "Additional Worktags"))
        self.assertEqual([cell.font.color.rgb for cell in sheet[7]],
                         ["FF0070C0", "FF7030A0", "FF7030A0", "FF000000", "FFA5A5A5",
                          "FF0070C0", "FF0070C0", "FF00B050", "FF00B050", "FF00B050",
                          "FFA5A5A5", "FFA5A5A5", "FFED7D31"])
        period = "'Current Period Activity'"
        projects = ("694511", "694512", "694513", "694514", "694518", "694521", "694516")
        for period_row, (first, project) in enumerate(zip(range(8, 36, 4), projects), 6):
            lines = list(sheet.iter_rows(min_row=first, max_row=first + 3, values_only=True))
            self.assertEqual([line[0] for line in lines], ["2881", "5909R", "8309R", "2402"])
            self.assertEqual([line[1] for line in lines], [*(f"={period}!{c}{period_row}" for c in "FGH"), None])
            self.assertEqual([line[2] for line in lines], [None, None, None, f"={period}!I{period_row}"])
            memo = f'="{LOANS[project]} CSMF Payable "&TEXT({period}!$D$2,"mmm")'
            self.assertEqual([line[3] for line in lines], [memo] * 4)
            self.assertEqual([line[6] for line in lines], [None, "4580", "4511", None])
            self.assertEqual([line[8] for line in lines], [project] * 4)
        self.assertEqual([c.value for c in sheet[39][:3]], ["Totals:", "=SUM(B8:B38)", "=SUM(C8:C38)"])

    def test_catch_up_drafts_link_to_posted_balances_and_report_incomplete_journals(self):
        posted_ap = {"day": "2026-10-05", "journal": "AP", "source": "Manual Journal EIB",
                     "memo": "Parsons CSMF Payable Sep"}
        old_ar = {"day": "2026-09-15", "journal": "OLD-AR", "source": "Manual Journal EIB"}
        new_ar = {"day": "2026-10-06", "journal": "NEW-AR", "source": "Manual Journal EIB"}
        pending = posted_ap | {"project": "694512", "journal": "PENDING"}
        unbalanced = new_ar | {"project": "694514", "journal": "UNBALANCED"}
        write_csv(self.journal, JOURNAL_HEADERS + ["Status"], [
            [*journal_row(day="2026-09-30", debit=None, credit=300, memo="Unisa pmt Sep"), "Posted"],
            [*journal_row(account="5909R", day="2026-09-30", debit=None, credit=30,
                          memo="Unisa pmt Sep"), "Posted"],
            [*journal_row(account="8309R", day="2026-09-30", debit=None, credit=5,
                          memo="Unisa pmt Sep"), "Posted"],
            [*journal_row(day="2026-11-30", debit=None, credit=50, memo="Unisa pmt Nov"), "Posted"],
            [*journal_row(day="2026-11-30", debit=None, credit=90, memo="Unisa pmt Nov"), "In Progress"],
            [*journal_row(account="2881", debit=200, **posted_ap), "Posted"],
            [*journal_row(account="5909R", debit=20, **posted_ap), "Posted"],
            [*journal_row(account="8309R", debit=5, **posted_ap), "Posted"],
            [*journal_row(account="2402", debit=None, credit=225, **posted_ap), "Posted"],
            [*journal_row(source="SIS", day="2026-08-30", debit=135), "Posted"],
            [*journal_row(source="SIS", day="2026-08-31", debit=None, credit=10), "Posted"],
            [*journal_row(account="1382", debit=40, **old_ar), "Posted"],
            [*journal_row(account="2881", debit=None, credit=40, **old_ar), "Posted"],
            [*journal_row(account="1382", debit=50, **new_ar), "Posted"],
            [*journal_row(account="2402", debit=None, credit=50, **new_ar), "Posted"],
            [*journal_row(account="1382", day="2026-11-30", source="CashNet", debit=None, credit=10), "Posted"],
            [*journal_row(account="2881", debit=15, **pending), "Posted"],
            [*journal_row(account="2402", debit=None, credit=15, **pending), "In Progress"],
            [*journal_row(account="1382", debit=15, **(new_ar | {"project": "694512"})), "In Progress"],
            [*journal_row(account="2402", debit=None, credit=15, **(new_ar | {"project": "694512"})), "Posted"],
            [*journal_row(account="1382", debit=20, **unbalanced), "Posted"],
        ])
        monthly_path = self.root / "monthly.xlsx"
        with patch("data_processing.csmf_loans.export.datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 15, tzinfo=timezone.utc)
            self.run_workflow(output=monthly_path)
            self.assertIn("Catch-up drafts", self.run_workflow(upload=False, run_option=OUTSTANDING_RUN).message)
        monthly = self.workbook(monthly_path)
        book = self.workbook()
        self.assertEqual(book.sheetnames, monthly.sheetnames)
        period = book["Current Period Activity"]
        self.assertEqual(period["A2"].value, "Reconciliation month")
        self.assertEqual(period["D2"].value, datetime(2026, 11, 1))
        self.assertEqual(period["H2"].value, "Included period: P05")
        self.assertEqual(period["F5"].value, "P05\nPayments")
        self.assertEqual(period["L5"].value, "P05\nLoan Activity (Net)")
        for name in book.sheetnames:
            with self.subTest(sheet=name):
                self.assertEqual(book[name].dimensions, monthly[name].dimensions)
                self.assertEqual(str(book[name].merged_cells), str(monthly[name].merged_cells))
                for row in book[name].iter_rows():
                    for cell in row:
                        original = monthly[name][cell.coordinate]
                        self.assertEqual(cell.style_id, original.style_id)
                        catch_up_amount = (name == "Current Period Activity" and 6 <= cell.row <= 13
                                           and cell.column in (6, 7, 8, 9, 13))
                        catch_up_month = (name == "Current Period Activity"
                                          and cell.coordinate in {"D2", "H2", "F5", "L5"})
                        draft_total = ((name, cell.row) in {(book.sheetnames[0], 39), (book.sheetnames[1], 26)}
                                       and cell.column in (2, 3))
                        if not (catch_up_amount or catch_up_month or draft_total):
                            self.assertEqual(cell.value, original.value)

        payable = book["CSMF Payable - JR1XXXXXXXXX"]
        receivable = book["CSMF Receivable - JR1XXXXXXXXX"]
        loan = book["Parsons - 694511"]
        for address, expected in (("F6", 150), ("G6", 10), ("H6", 0), ("M6", -35)):
            cell = period[address]
            self.assertRegex(cell.value, r"^=ROUND\(-?SUM\(")
            references = re.findall(r"Parsons - 694511'!\$H\$(\d+)(?::\$H\$(\d+))?", cell.value)
            self.assertTrue(references)
            rows = {row for first, last in references for row in range(int(first), int(last or first) + 1)}
            self.assertEqual(sum(loan[f"H{row}"].value for row in rows), expected)
        self.assertEqual(period["I6"].value, "=ROUND(SUM(F6:H6),2)")
        self.assertEqual([period[address].value for address in ("F7", "G7", "H7", "I7", "M7", "M9")], ["Review"] * 6)
        self.assertEqual([payable[cell].value for cell in ("B8", "B9", "B10", "C11")],
                         [f"='Current Period Activity'!{column}6" for column in "FGHI"])
        self.assertEqual([receivable[cell].value for cell in ("B8", "C9")], ["='Current Period Activity'!M6"] * 2)
        self.assertEqual([payable[cell].value for cell in ("B39", "C39")], ["Review"] * 2)
        self.assertEqual([receivable[cell].value for cell in ("B26", "C26")], ["Review"] * 2)

    def test_catch_up_flags_negative_balances_in_current_period_activity(self):
        payable_journal = {"day": "2026-10-05", "journal": "AP", "source": "Manual Journal EIB",
                           "memo": "Parsons CSMF Payable Sep"}
        self.write_journal([
            journal_row(account="2881", debit=10, **payable_journal),
            journal_row(account="2402", debit=None, credit=10, **payable_journal),
            journal_row(day="2026-10-31", source="SIS", debit=None, credit=5),
        ])
        self.run_workflow(run_option=OUTSTANDING_RUN)
        period = self.workbook()["Current Period Activity"]
        self.assertEqual([period[cell].value for cell in ("F6", "G6", "H6", "I6", "M6")], ["Review"] * 5)

    def test_large_catch_up_uses_defined_formulas_without_adding_cells(self):
        self.write_journal([
            journal_row(debit=None, credit=1, memo=memo)
            for _ in range(205) for memo in ("Unisa pmt Jul", "Other activity")
        ])
        self.run_workflow(run_option=OUTSTANDING_RUN)
        book = self.workbook()
        self.assertEqual(book["Parsons - 694511"].max_column, 8)
        names = [name for name in book.defined_names if name.startswith("CatchUp_694511_2881_")]
        self.assertEqual(len(names), 3)
        formula = book["Current Period Activity"]["F6"].value
        refs = [row for name in names for row in re.findall(r"'Parsons - 694511'!\$H\$(\d+)",
                                                            book.defined_names[name].attr_text)]
        self.assertEqual(len(set(refs)), 205)
        self.assertTrue(all(name in formula for name in names))

    def test_foundation_ar_separates_bookings_reclasses_and_receipts(self):
        welch = "694514"
        combined = "694512"
        transfer = {"project": welch, "day": "2026-09-08", "journal": "TRANSFER",
                    "source": "Manual Journal EIB"}
        booking = {"project": welch, "day": "2026-09-09", "journal": "AR-BOOKING",
                   "source": "Manual Journal EIB"}
        periods = (
            ("P02", [
                journal_row(project=welch, account="2100", day="2026-07-31", debit=900,
                            source="Supplier Invoice Payment"),
                journal_row(project=welch, account="1382", day="2026-07-31", debit=None, credit=800,
                            source="CashNet"),
                journal_row(project=welch, day="2026-07-31", debit=None, credit=100),
                journal_row(project=welch, account="5909R", day="2026-07-31", debit=None, credit=10),
                journal_row(project=welch, day="2026-08-31", debit=None, credit=200),
                journal_row(project=welch, account="5909R", day="2026-08-31", debit=None, credit=20),
                journal_row(project=welch, day="2026-08-14", debit=40, source="SIS"),
                journal_row(project=welch, day="2026-08-18", debit=60, source="SIS"),
            ], (0, 0), (0, 0)),
            ("P03", [
                journal_row(account="2402", debit=None, credit=330, **transfer),
                journal_row(account="5909R", debit=30, **transfer),
                journal_row(account="2881", debit=300, **(transfer | {"source": " manual journal eib "})),
                journal_row(account="2881", debit=25, **(transfer | {"project": combined})),
                journal_row(account="1382", debit=100, **booking),
                journal_row(account="2881", debit=None, credit=100, **booking),
                journal_row(account="1382", debit=25, **(booking | {"project": combined})),
                journal_row(project=welch, day="2026-09-30", debit=None, credit=50),
                journal_row(project=welch, account="5909R", day="2026-09-30", debit=None, credit=5),
                journal_row(project=welch, account="8309R", day="2026-09-30", debit=None, credit=7),
                journal_row(project=welch, account="2881", day="2026-09-30", debit=9,
                            journal="UNPAIRED", source="Manual Journal EIB"),
                journal_row(account="2881", debit=None, credit=20,
                            **(booking | {"project": combined})),
            ], (100, 0), (25, 0)),
            ("P04", [
                journal_row(project=welch, account="1382", day="2026-10-30", debit=None, credit=35,
                            source="CashNet"),
                journal_row(project=welch, account="2100", day="2026-10-30", debit=80,
                            source="Supplier Invoice Payment"),
                journal_row(project=welch, account="2402", day="2026-10-30", debit=80,
                            source="Manual Journal EIB"),
            ], (100, -35), (25, 0)),
            ("P05", [
                journal_row(project=welch, account="1382", day="2026-11-14", debit=None, credit=65,
                            source="CashNet"),
            ], (100, -100), (25, 0)),
        )
        rows = []
        for period, new_rows, expected_welch, expected_combined in periods:
            with self.subTest(period=period):
                rows.extend(new_rows)
                self.write_journal(rows)
                path = self.root / f"{period}.xlsx"
                self.run_workflow(output=path)
                book = self.workbook(path)
                self.assertTrue(book["Current FY Activity"]["H2"].value.endswith(period))
                for project, expected in ((welch, expected_welch), (combined, expected_combined), ("694516", (0, 0))):
                    loan = book[f"{LOANS[project]} - {project}"]
                    self.assertEqual(loan.max_column, 8)
                    details = [(direction, Decimal(str(amount))) for label, _, _, _, _, _, direction, amount in
                               loan.iter_rows(min_row=10, values_only=True) if label == "AR"]
                    ar = tuple(-sum(amount for direction, amount in details if direction == match)
                               for match in ("Debit", "Credit"))
                    self.assertEqual(ar, expected)
                if period != "P02":
                    loan = book[f"{LOANS[welch]} - {welch}"]
                    booking_lines = [label for label, journal, *_ in loan.iter_rows(min_row=10, values_only=True)
                                     if journal == "AR-BOOKING"]
                    self.assertEqual(booking_lines, ["Record AR - 2881", "AR"])
                    ar_total, = [cell.row for cell in loan["A"] if cell.value == "1382 Totals"]
                    ar_details = [cell.row for cell in loan["A"] if cell.value == "AR"]
                    self.assertEqual(loan[f"H{ar_total}"].value, f"=SUM(H{ar_details[0]}:H{ar_details[-1]})")
                    booking, = [cell.row for cell in loan["A"] if cell.value == "Record AR - 2881"]
                    activity_heading, = [cell.row for cell in loan["A"] if cell.value == "Loan Disbursements/Reversals"]
                    self.assertLess(activity_heading, booking)
                    self.assertLess(booking, ar_details[0])
                    self.assertEqual(loan[f"H{booking}"].value, 100)
                    other = book[f"{LOANS[combined]} - {combined}"]
                    self.assertIn("Payables (2881)", [cell.value for cell in other["A"]])

    def test_receivable_draft_links_period_amount_for_both_accounts(self):
        prior = {"project": "694513", "source": "Manual Journal EIB",
                 "journal": "PRIOR-AR", "day": "2026-09-08"}
        rows = [
            journal_row(project="694513", day="2026-08-31", debit=100, source="SIS"),
            journal_row(project="694513", day="2026-08-31", debit=None, credit=10, source="SIS"),
            journal_row(account="1382", debit=90, **prior),
            journal_row(account="2881", debit=None, credit=90, **prior),
            journal_row(project="694513", account="1382", day="2026-10-31", debit=None, credit=90, source="CashNet"),
            journal_row(project="694513", day="2026-09-30", debit=200, source="SIS"),
            journal_row(project="694513", day="2026-10-31", debit=None, credit=25, source="SIS"),
            journal_row(project="694512", day="2026-09-30", debit=300, source="SIS"),
            journal_row(project="694512", day="2026-10-31", debit=90, source="SIS"),
            journal_row(project="694511", day="2026-10-31", debit=65, memo="Unrelated manual adjustment"),
        ]
        self.write_journal(rows)
        with patch("data_processing.csmf_loans.export.datetime") as clock:
            clock.now.return_value = datetime(2026, 11, 22, tzinfo=timezone.utc)
            self.assertTrue(self.run_workflow().success)
        book = self.workbook()
        board = book["CSM Board - 694513"]
        positions = {cell.value: cell.row for cell in board["A"]}
        first = positions["Loan Disbursements/Reversals"] + 1
        total = positions["Record AR - 2881 Total"]
        activity = [(row[0], row[-1]) for row in board.iter_rows(min_row=first, max_row=total - 1, values_only=True)]
        self.assertEqual(activity, [
            ("Loan Reversal", 25), ("Loan Disbursement", -200), ("Record AR - 2881", 90),
            ("Loan Disbursement", -100), ("Loan Reversal", 10),
        ])
        self.assertEqual(board[f"H{total}"].value, f"=SUM(H{first}:H{total - 1})")
        self.assertTrue(board[f"H{total}"].number_format.endswith("$0.00"))
        self.assertNotIn("Loan Activity Total", positions)
        activity_labels = f"'{board.title}'!A{first}:A{total - 1}"
        self.assertEqual(book["Current FY Activity"]["F8"].value,
                         f'=SUMIFS(\'{board.title}\'!H{first}:H{total - 1},'
                         f'{activity_labels},"<>Record AR - 2881",{activity_labels},"<>Record AR - 2402")')
        sheet = book["CSMF Receivable - JR1XXXXXXXXX"]
        payable = book["CSMF Payable - JR1XXXXXXXXX"]
        for row in range(1, 8):
            self.assertEqual([(cell.value, cell.style_id) for cell in sheet[row]],
                             [(cell.value, cell.style_id) for cell in payable[row]])
        self.assertEqual({str(merged) for merged in sheet.merged_cells.ranges},
                         {f"C{row}:M{row}" for row in range(1, 6)})
        projects = ("694511", "694512", "694513", "694514", "694518", "694521", "694516")
        period = "'Current Period Activity'"
        memo_month = f'TEXT({period}!$D$2,"mmm")'
        for period_row, (row, project) in enumerate(zip(range(8, 22, 2), projects), 6):
            name = "Board" if project == "694513" else LOANS[project]
            amount = f"={period}!M{period_row}"
            self.assertEqual([cell.value for cell in sheet[row]],
                             ["1382", amount, None, f'="Req {name} funds for new loans - "&{memo_month}',
                              None, None, None, None, project, None, None, None, None])
            self.assertEqual([cell.value for cell in sheet[row + 1]],
                             ["2402", None, amount, f'="+{name} loan adminstr\'d for CSMF - "&{memo_month}',
                              None, None, None, None, project, None, None, None, None])
        self.assertEqual([cell.value for cell in sheet[26][:3]], ["Totals:", "=SUM(B8:B25)", "=SUM(C8:C25)"])
        self.assertEqual(sheet["L26"].value, "Date:")
        self.assertIsNone(sheet["D26"].value)
        self.assertIsNone(sheet["M26"].value)

    def test_receivable_2402_credit_returns_to_the_ar_block_after_posting(self):
        booking = {"source": "Manual Journal EIB", "day": "2026-09-30", "journal": "NEW-AR"}
        self.write_journal([
            journal_row(day="2026-09-24", debit=100, source="SIS"),
            journal_row(account="1382", debit=100, **booking),
            journal_row(account="2402", debit=None, credit=100, **booking),
            journal_row(account="1382", day="2026-10-01", debit=None, credit=40, source=" cashnet "),
            journal_row(account="1382", day="2026-10-01", debit=None, credit=25, source="Manual Journal EIB"),
            journal_row(account="2402", debit=None, credit=50, **(booking | {"day": "2026-10-01"})),
        ])
        self.run_workflow()
        book = self.workbook()
        loan = book["Parsons - 694511"]
        labels = {cell.value: cell.row for cell in loan["A"]}
        self.assertEqual(loan.cell(labels["Record AR - 2402"], 8).value, 100)
        self.assertLess(labels["Loan Disbursements/Reversals"], labels["Record AR - 2402"])
        self.assertLess(labels["Record AR - 2402"], labels["Record AR - 2881 Total"])
        self.assertNotIn("AP due — 2402", labels)
        unmatched = [row[7] for row in loan.values if row[0] == "Review AP — 2402"]
        self.assertEqual(unmatched, [50])
        summary = book["Current FY Activity"]
        self.assertIn('"<>Record AR - 2402"', summary["F6"].value)
        self.assertEqual(summary["Q6"].value, "=ROUND(-F6,2)")
        self.assertIn('"CashNet"', summary["R6"].value)
        self.assertEqual(summary["S6"].value, "=ROUND(SUM(Q6:R6),2)")

    def test_current_fy_activity_lists_periods_across_calendar_boundaries(self):
        from dataclasses import replace
        from data_processing.csmf_loans.export import build_workbook

        for year, prior, first, last, period in (
            (2027, None, "2026-07-01", "2026-07-31", "P01"),
            (2027, "2026-12-31", "2027-01-01", "2027-01-31", "P07"),
            (2028, "2028-01-31", "2028-02-01", "2028-02-29", "P08"),
            (2028, "2028-05-31", "2028-06-01", "2028-06-30", "P12"),
        ):
            with self.subTest(year=year, period=period):
                rows = [journal_row(day=first, source="SIS", debit=100),
                        journal_row(day=last, debit=None, credit=40)]
                if prior:
                    rows += [journal_row(day=prior, source="Unknown", debit=-5),
                             journal_row(day=prior, debit=None, credit=-4)]
                self.write_journal(rows)
                activity = prepare_activity(read_journal(self.journal), year)
                book = build_workbook(activity, replace(self.selection().balances, fiscal_year=year), app_version="test")
                self.addCleanup(book.close)
                summary = book["Current FY Activity"]
                self.assertNotIn("Reconciliation month", [cell.value for cell in summary["A"]])
                self.assertEqual(summary["H2"].value, "Included periods: " + ", ".join(activity.periods))
                self.assertIn(period, summary["H2"].value)

    def test_recon_beginning_balance_includes_every_1621_source_and_uploaded_period(self):
        rows = []
        for project in LOANS:
            rows.extend([
                journal_row(project=project, source="SIS", day="2026-07-15", debit=100),
                journal_row(project=project, source="SIS", day="2026-08-01", debit=None, credit=25),
                journal_row(project=project, day="2026-09-30", debit=None, credit=40),
                journal_row(project=project, day="2026-10-01", debit=7),
                journal_row(project=project, source="Unknown", day="2026-10-10", debit=None, credit=3),
                journal_row(project=project, source="Unknown", day="2026-10-11", debit=2),
                journal_row(project=project, source="Unknown", day="2026-10-12", debit=-5),
                journal_row(project=project, source="Unknown", day="2026-10-13", debit=None, credit=-4),
                journal_row(project=project, source="", day="2026-10-14", debit=0),
                journal_row(project=project, account="2100", source="Supplier Invoice Payment", day="2026-07-31", debit=None, credit=800),
                journal_row(project=project, account="1382", day="2026-07-31", debit=900),
                journal_row(project=project, account="1382", day="2026-11-30", debit=None, credit=11),
            ])
        # The last period can come from another loan and a different
        # ledger. It does not impose a cutoff on the 1621 beginning-balance sum.
        rows.append(journal_row(project="694516", account="2881", day="2026-12-01", debit=None, credit=17))
        self.write_journal(rows)
        original = self.journal.read_bytes()
        self.run_workflow()
        self.assertEqual(self.journal.read_bytes(), original)
        book = self.workbook()
        summary = book["Current FY Activity"]
        self.assertTrue(summary["H2"].value.endswith("P06"))
        self.assertIn("FY opening + all uploaded 1621 debits - credits", summary["A15"].value)
        for row in range(6, 13):
            project = summary.cell(row, 3).value
            loan = book[f"{LOANS[project]} - {project}"]
            opening = f"'{loan.title}'!F7"
            self.assertEqual(summary.cell(row, 4).value,
                             f'=IF({opening}="",0,{raw_principal_rollforward(loan)})')
            self.assertEqual(loan["F7"].value, 1000 + list(LOANS).index(project))

    def test_current_fy_recon_retains_unisa_identifiers_in_both_sections(self):
        self.run_workflow()
        summary = self.workbook()["Current FY Activity"]
        self.assertEqual(summary["B5"].value, "Unisa\nAcct")
        self.assertEqual(summary["B18"].value, "Unisa\nAcct")
        expected = [("694511", "6304"), ("694512", "6308"), ("694513", "6309"),
                    ("694514", "6311"), ("694518", "6313"), ("694521", "6315"), ("694516", None)]
        for row, (project, account) in enumerate(expected, 6):
            with self.subTest(project=project):
                self.assertEqual(summary.cell(row, 3).value, project)
                self.assertEqual(summary.cell(row, 2).value, account)
                self.assertEqual(summary.cell(row + 13, 2).value, f'=IF(B{row}="","",B{row})')
                for visible_row in (row, row + 13, 5, 18):
                    self.assertNotIn(f"B{visible_row}", summary.merged_cells)
        self.assertIsNone(summary["B12"].value)

    def test_current_fy_recon_preserves_blank_openings_and_zero_activity_sections(self):
        self.write_trial([["Project: 694511 Parsons", 0], ["Project: 694516 Bruce", None]])
        self.write_journal([journal_row(project="694516", account="1382", day="2026-07-31")])
        self.run_workflow()
        book = self.workbook()
        summary = book["Current FY Activity"]
        for row in range(6, 13):
            project = summary.cell(row, 3).value
            loan = book[f"{LOANS[project]} - {project}"]
            self.assertEqual(loan["H7"].value, 0 if project == "694511" else None)
            opening = f"'{loan.title}'!F7"
            self.assertEqual(summary.cell(row, 4).value,
                             f'=IF({opening}="",0,{raw_principal_rollforward(loan)})')
            totals = {cell.value: cell.row for cell in loan["A"]}
            for column, subtotal, criteria in (
                ("F", "Record AR - 2881 Total", ("<>Record AR - 2881", "<>Record AR - 2402")),
                ("G", "Payment Total", ("Payment",)),
                ("J", "Interest on loans Total", ("Interest on loans",)),
                ("K", "Late fees on loans Total", ("Late fees on loans",)),
            ):
                blank = totals[subtotal] + 1
                filters = "".join(f',\'{loan.title}\'!A{blank}:A{blank},"{criterion}"' for criterion in criteria)
                self.assertEqual(summary[f"{column}{row}"].value, f"=SUMIFS('{loan.title}'!H{blank}:H{blank}{filters})")
                self.assertIsNone(loan[f"H{blank}"].value)
            blank_ar = totals["1382 Totals"] + 1
            self.assertEqual(summary[f"R{row}"].value,
                             f'=ROUND(-SUMIF(\'{loan.title}\'!D{blank_ar}:D{blank_ar},"CashNet",'
                             f"'{loan.title}'!H{blank_ar}:H{blank_ar}),2)")
            unclassified_total = totals["1621 — Unclassified Total"]
            self.assertEqual(summary[f"E{row}"].value, f"='{loan.title}'!H{unclassified_total}")
            self.assertEqual(loan[f"H{unclassified_total}"].value, f"=SUM(H{unclassified_total + 1}:H{unclassified_total + 1})")
        self.assertNotIn("=0", {cell.value for sheet in book for row in sheet for cell in row})
        self.assertIn("Missing openings contribute $0.00", summary["A28"].value)
        self.assertEqual(summary["H2"].value, "Included periods: P01")
        self.assertEqual(summary["D13"].value, '=SUM(D6:D12)')

    def test_current_fy_recon_uses_selected_fy_and_all_twelve_periods(self):
        from dataclasses import replace
        from data_processing.csmf_loans.export import build_workbook

        self.write_journal([journal_row(day=f"{2027 if month >= 7 else 2028}-{month:02d}-15")
                            for month in range(1, 13)])
        activity = prepare_activity(read_journal(self.journal), 2028)
        book = build_workbook(activity, replace(self.selection().balances, fiscal_year=2028), app_version="test")
        self.addCleanup(book.close)
        summary = book["Current FY Activity"]
        self.assertEqual(summary["A2"].value, "FY2028 — All uploaded activity")
        self.assertEqual(summary["H2"].value, "Included periods: " + ", ".join(f"P{i:02d}" for i in range(1, 13)))
        self.assertEqual(summary["F5"].value, "FY2028\nLoan Activity (Net)")
        self.assertEqual(summary["G5"].value, "FY2028\nPayments")

    def test_beginning_adjusted_amount_flips_sign_without_changing_saved_or_source_values(self):
        cases = [(1000, -1000), (-25, 25), (0, 0), (None, None),
                 (250, -250), (-500, 500), (123.45, -123.45)]
        for row, (amount, _) in zip(self.balance_rows, cases):
            row[1] = amount
        self.write_trial()
        self.run_workflow(self.selection())
        store = BalanceStore(2027); saved, _ = store.load(); raw = store.path.read_bytes()
        self.run_workflow(upload=False, output=self.root / "reuse.xlsx")
        self.assertEqual(store.path.read_bytes(), raw)
        for path in (self.output, self.root / "reuse.xlsx"):
            book = self.workbook(path)
            summary = book["Current FY Activity"]
            summary_rows = {summary.cell(row, 3).value: row for row in range(6, 13)}
            for row_number, ((project, loan), (amount, adjusted)) in enumerate(zip(LOANS.items(), cases), 2):
                with self.subTest(workbook=path.name, project=project):
                    sheet = book[f"{loan} - {project}"]
                    self.assertEqual(sheet["F7"].value, amount)
                    opening = f"'{sheet.title}'!F7"
                    self.assertEqual(summary.cell(summary_rows[project], 4).value,
                                     f'=IF({opening}="",0,{raw_principal_rollforward(sheet)})')
                    self.assertEqual(sheet["G7"].value, "Debit" if amount is not None else None)
                    self.assertEqual(sheet["H7"].value, adjusted)
                    self.assertEqual(sheet["H8"].value, '=IF(COUNT(H7)=0,"",SUM(H7:H7))')
                    self.assertEqual(book["Opening Balances"].cell(row_number, 4).value, amount)
                    self.assertEqual(dict(saved.values)[project], Decimal(str(amount)) if amount is not None else None)
            self.assertEqual(book["Parsons - 694511"]["H12"].value, -100)

    def test_first_use_requires_trial_and_preview_does_not_write(self):
        with self.assertRaisesRegex(ValueError, "Upload Trial Balance"):
            prepare_opening_balances(2027)
        selection = self.selection()
        self.assertIn("2026-07-10", balance_summary(selection))
        self.assertIn("$1,000.00", balance_summary(selection))
        self.assertFalse(self.cache.exists())

    def test_july_upload_august_reuse_preserves_exact_cache_and_date(self):
        self.run_workflow(self.selection())
        store = BalanceStore(2027)
        raw = store.path.read_bytes(); mtime = store.path.stat().st_mtime_ns
        selection = prepare_opening_balances(2027, now=AUGUST)
        self.assertIn("2026-07-10", selection.balances.updated_at)
        self.run_workflow(selection, upload=False, output=self.root / "august.xlsx")
        self.assertEqual(store.path.read_bytes(), raw)
        self.assertEqual(store.path.stat().st_mtime_ns, mtime)
        self.assertIn("2026-07-10", self.workbook(self.root / "august.xlsx")["Opening Balances"]["E2"].value)

    def test_replacement_updates_date_and_values_preserves_other_year_and_backup(self):
        self.run_workflow(self.selection())
        store = BalanceStore(2027); old = store.path.read_bytes()
        other = self.cache / "FY2026.json"; other.write_text("other FY remains untouched")
        self.balance_rows[0][1] = 1500; self.write_trial()
        self.run_workflow(self.selection(AUGUST), output=self.root / "replacement.xlsx")
        saved, _ = store.load()
        self.assertEqual(dict(saved.values)["694511"], 1500)
        self.assertIn("2026-08-10", saved.updated_at)
        self.assertEqual(store.path.with_suffix(".backup.json").read_bytes(), old)
        self.assertEqual(other.read_text(), "other FY remains untouched")

    def test_bad_replacement_preserves_saved_values(self):
        self.run_workflow(self.selection()); store = BalanceStore(2027)
        old = store.path.read_bytes()
        self.write_trial([[self.balance_rows[0][0], "invalid"]])
        with self.assertRaises(ValueError):
            self.run_workflow(output=self.root / "bad.xlsx")
        self.assertEqual(store.path.read_bytes(), old)
        self.assertFalse((self.root / "bad.xlsx").exists())

    def test_stale_preview_and_changed_upload_cannot_publish(self):
        stale = self.selection()
        self.run_workflow(self.selection())
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            self.run_workflow(stale, output=self.root / "stale.xlsx")
        current = self.selection(); self.balance_rows[0][1] = 999; self.write_trial()
        with self.assertRaisesRegex(ValueError, "changed after preview"):
            self.run_workflow(current, output=self.root / "changed.xlsx")
        self.assertFalse((self.root / "stale.xlsx").exists())
        self.assertFalse((self.root / "changed.xlsx").exists())

    def test_existing_output_cancel_and_cache_failure_preserve_sources(self):
        originals = (self.journal.read_bytes(), self.trial.read_bytes())
        self.output.write_bytes(b"existing")
        with self.assertRaises(ValueError):
            self.run_workflow()
        self.assertEqual(self.output.read_bytes(), b"existing")
        token = CancellationToken(); token.request()
        with self.assertRaises(WorkflowCancelled):
            self.run_workflow(cancellation=token, output=self.root / "cancel.xlsx")
        with patch.object(BalanceStore, "save_locked", side_effect=OSError("synthetic disk failure")):
            with self.assertRaises(OSError):
                self.run_workflow(output=self.root / "failed.xlsx")
        self.assertFalse((self.root / "failed.xlsx").exists())
        self.assertFalse(BalanceStore(2027).path.exists())
        self.assertEqual(originals, (self.journal.read_bytes(), self.trial.read_bytes()))

    def test_shared_output_creates_only_missing_fiscal_folders_on_run(self):
        onedrive = self.root / "OneDrive"
        foundation = (onedrive / "GRP-Bursar Office - General" / "Y-Brswork"
                      / "External Partners" / "CSM Foundation")
        with patch.dict(os.environ, {"OneDriveCommercial": str(onedrive)}):
            output = foundation / "FY27" / "P05 - November 2026" / "review.xlsx"
            with self.assertRaisesRegex(ValueError, "CSM Foundation folder is unavailable"):
                self.run_workflow(output=output)
            self.assertFalse(foundation.exists())
            foundation.mkdir(parents=True)
            self.assertEqual(get_csmf_foundation_filing_directory(date(2026, 11, 22)), output.parent)
            token = CancellationToken()
            token.request()
            with self.assertRaises(WorkflowCancelled):
                self.run_workflow(cancellation=token, output=output)
            self.assertFalse(output.parent.exists())
            self.assertTrue(self.run_workflow(output=output).success)
            self.assertIn("Current FY Activity", self.workbook(output).sheetnames)
            with self.assertRaisesRegex(ValueError, "Output already exists"):
                self.run_workflow(output=output)
            arbitrary = foundation / "other" / "review.xlsx"
            with self.assertRaisesRegex(ValueError, "output folder does not exist"):
                self.run_workflow(output=arbitrary)
            self.assertFalse(arbitrary.parent.exists())

    def test_cache_atomic_failure_keeps_previous_file(self):
        self.run_workflow(self.selection()); store = BalanceStore(2027); old = store.path.read_bytes()
        self.write_trial([[self.balance_rows[0][0], 1500]])
        selection = self.selection(AUGUST)
        with patch("data_processing.csmf_loans.balances.os.replace", side_effect=OSError("synthetic failure")):
            with self.assertRaises(OSError):
                self.run_workflow(selection, output=self.root / "failed.xlsx")
        self.assertEqual(store.path.read_bytes(), old)
        self.assertFalse((self.root / "failed.xlsx").exists())
        self.assertEqual(list(self.cache.glob("*.lock")), [])
        self.assertEqual(list(self.cache.glob("*.tmp")), [])

    def test_invalid_saved_balance_payload_does_not_fall_back(self):
        self.run_workflow(self.selection()); store = BalanceStore(2027)
        payload = json.loads(store.path.read_text()); payload["balances"].pop("694511")
        store.path.write_text(json.dumps(payload))
        with self.assertRaisesRegex(ValueError, "Saved FY2027"):
            prepare_opening_balances(2027)

    def test_no_prod_mode_can_be_selected(self):
        with self.assertRaisesRegex(ValueError, "do not use TEST or PROD"):
            run_csmf_loans(WorkflowContext("csmf_loans", {}, WorkflowMode.PRODUCTION))

    def test_missing_bruce_opening_balance_keeps_tab_and_collection_activity(self):
        self.write_trial([row for row in self.balance_rows if "694516" not in row[0]])
        self.write_journal([journal_row(project="694516", debit=None, credit=75)])
        self.run_workflow(self.selection())
        book = self.workbook(); sheet = book["Bruce - 694516"]
        self.assertEqual(len(book.sheetnames[:8]), 8)
        for cell in ("F7", "G7", "H7"):
            self.assertIsNone(sheet[cell].value)
        self.assertEqual(sheet["H8"].value, '=IF(COUNT(H7)=0,"",SUM(H7:H7))')
        self.assertEqual((sheet["F12"].value, sheet["G12"].value, sheet["H12"].value), (75, "Credit", 75))
        self.assertIsNone(book["Opening Balances"]["D6"].value)
        self.assertIsNone(book["Opening Balances"]["E6"].value)
        payload = json.loads(BalanceStore(2027).path.read_text())
        self.assertIsNone(payload["balances"]["694516"]["amount"])
        self.assertIsNone(payload["balances"]["694516"]["updated_at"])
        self.assertIn("694516 · Bruce: Blank", balance_summary(prepare_opening_balances(2027)))

    def test_first_upload_may_contain_only_one_loan(self):
        self.write_trial([self.balance_rows[0]])
        self.run_workflow(self.selection())
        selection = prepare_opening_balances(2027)
        self.assertEqual(dict(selection.balances.values), {p: Decimal("1000.00") if p == "694511" else None for p in LOANS})
        self.run_workflow(selection, upload=False, output=self.root / "reuse.xlsx")
        self.assertIsNone(self.workbook(self.root / "reuse.xlsx")["Combined - 694512"]["H7"].value)

    def test_partial_update_preserves_other_values_dates_sources_and_fiscal_years(self):
        self.run_workflow(self.selection())
        store = BalanceStore(2027); old = store.path.read_bytes(); original, _ = store.load()
        other = self.cache / "FY2026.json"; other.write_text("other FY")
        self.trial = self.root / "one-loan.csv"
        self.write_trial([[self.balance_rows[0][0], 1500]])
        selection = self.selection(AUGUST)
        self.assertEqual(store.path.read_bytes(), old)
        self.assertEqual(selection.uploaded_projects, ("694511",))
        self.run_workflow(selection, output=self.root / "partial.xlsx")
        updated, _ = store.load(); projects = dict(updated.projects)
        self.assertEqual(projects["694511"].amount, Decimal("1500.00"))
        self.assertIn("2026-08-10", projects["694511"].updated_at)
        self.assertEqual(projects["694511"].source_name, "one-loan.csv")
        for project, balance in original.projects:
            if project != "694511":
                self.assertEqual(projects[project], balance)
        sheet = self.workbook(self.root / "partial.xlsx")["Opening Balances"]
        self.assertIn("2026-08-10", sheet["E2"].value)
        self.assertIn("2026-07-10", sheet["E3"].value)
        self.assertEqual((sheet["F2"].value, sheet["F3"].value), ("one-loan.csv", "trial.csv"))
        self.assertEqual(other.read_text(), "other FY")
        self.assertEqual(store.path.with_suffix(".backup.json").read_bytes(), old)
        saved = store.path.read_bytes(); mtime = store.path.stat().st_mtime_ns
        self.run_workflow(upload=False, output=self.root / "reuse.xlsx")
        self.assertEqual(store.path.read_bytes(), saved)
        self.assertEqual(store.path.stat().st_mtime_ns, mtime)

    def test_explicit_blank_null_and_zero_updates_remain_distinct(self):
        self.run_workflow(self.selection())
        store = BalanceStore(2027); original, _ = store.load()
        for i, amount in enumerate((None, "", " ", "null", "NULL", 0)):
            with self.subTest(amount=amount):
                self.write_trial([[self.balance_rows[4][0], amount]])
                output = self.root / f"blank-{i}.xlsx"
                self.run_workflow(self.selection(AUGUST), output=output)
                saved, _ = store.load(); projects = dict(saved.projects)
                value = projects["694516"].amount
                if amount == 0:
                    self.assertEqual(value, Decimal("0.00"))
                    self.assertEqual(self.workbook(output)["Bruce - 694516"]["G7"].value, "Debit")
                else:
                    self.assertIsNone(value)
                    self.assertIsNone(self.workbook(output)["Bruce - 694516"]["H7"].value)
                self.assertIn("2026-08-10", projects["694516"].updated_at)
                self.assertEqual(projects["694511"], dict(original.projects)["694511"])

    def test_empty_or_unrelated_trial_does_not_create_or_update_saved_balances(self):
        for rows in ([], [["Project: 999999 Other", 100]]):
            with self.subTest(rows=rows):
                self.write_trial(rows)
                with self.assertRaisesRegex(ValueError, "no configured loan projects"):
                    self.selection()
                self.assertFalse(self.cache.exists())

    def test_legacy_cache_reuses_without_writes_and_migrates_on_partial_upload(self):
        initial = self.selection().balances
        legacy = {"schema_version": 1, "fiscal_year": 2027, "updated_at": initial.updated_at,
                  "source_name": initial.source_name, "source_sha256": initial.source_digest,
                  "balances": {p: str(amount) for p, amount in initial.values}}
        store = BalanceStore(2027); self.cache.mkdir(parents=True)
        store.path.write_text(json.dumps(legacy), encoding="utf-8")
        raw = store.path.read_bytes(); mtime = store.path.stat().st_mtime_ns
        cached = prepare_opening_balances(2027)
        self.run_workflow(cached, upload=False)
        self.assertEqual(store.path.read_bytes(), raw)
        self.assertEqual(store.path.stat().st_mtime_ns, mtime)
        self.assertEqual(cached.balances, initial)
        self.write_trial([[self.balance_rows[0][0], 1500]])
        self.run_workflow(self.selection(AUGUST), output=self.root / "update.xlsx")
        self.assertEqual(json.loads(store.path.read_text())["schema_version"], 2)
        self.assertEqual(store.path.with_suffix(".backup.json").read_bytes(), raw)
        saved, _ = store.load()
        self.assertEqual(dict(saved.projects)["694512"], dict(initial.projects)["694512"])

    def test_invalid_project_provenance_is_not_treated_as_a_blank_balance(self):
        self.run_workflow(self.selection()); store = BalanceStore(2027)
        raw = store.path.read_text()
        for fields in ({"amount": "invalid"}, {"source_sha256": "invalid"}, {"updated_at": "2026-07-10"},
                       {"updated_at": None, "source_name": None, "source_sha256": None}):
            with self.subTest(fields=fields):
                payload = json.loads(raw); payload["balances"]["694511"].update(fields)
                store.path.write_text(json.dumps(payload))
                with self.assertRaisesRegex(ValueError, "Saved FY2027"):
                    prepare_opening_balances(2027)


if __name__ == "__main__":
    unittest.main()
