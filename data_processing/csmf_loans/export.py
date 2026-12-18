"""CSMF loan worksheets, journal drafts, and period and fiscal-year summaries."""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from math import ceil

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils import get_column_letter, quote_sheetname
from openpyxl.workbook.defined_name import DefinedName
from openpyxl.worksheet.worksheet import Worksheet

from data_processing.shared.source_exports import SourceData, fiscal_scope
from data_processing.shared.xlsx_output_format import (
    CURRENCY_FORMAT, apply_default_font, format_table_columns, style_header_row,
)
from shared.cancellation import CancellationToken
from .balances import OpeningBalances
from .sources import LOANS, SECTIONS, Activity, LoanActivity


HEADERS = ["Activity", "Journal Number", "Accounting Date", "Source", "Description",
           "Amount", "Debit/Credit", "Adjusted Amount"]
SUBTOTAL_FILL = PatternFill("solid", fgColor="CFDCE9")
VARIANCE_FORMAT = '$#,##0.00;[Red]($#,##0.00);$0.00'
PRIOR_YEAR_FOOTNOTES = (
    ("2100", "*", "Footnote* — Payment of a prior fiscal year obligation recorded in the current fiscal year."),
    ("1382", "**", "Footnote** — Prior fiscal year accounts receivable activity recorded in the current fiscal year."),
)
AP_DUE_LABEL = "AP due — 2402"
AP_PAID_PREFIX = "AP paid — "
AP_REVIEW_PREFIX = "Review AP — "
AP_PAID_ACCOUNTS = ("2881", "5909R", "8309R")
AP_COLLECTION_ACCOUNTS = {"1621": "2881", "5909R": "5909R", "8309R": "8309R"}
CATCH_UP_AP_REVIEW = "Review AP"
CATCH_UP_AR_REVIEW = "Review AR"
CATCH_UP_AR = "AR"
CatchUpRows = dict[str, dict[str, list[tuple[int, Decimal]]]]
RECORD_AP_LABEL = "Record AP - 2881"
RECORD_AR_PREFIX = "Record AR - "
RECORD_AR_LABEL = RECORD_AR_PREFIX + "2881"
PAYABLE_REVENUE_CATEGORIES = {"5909R": "4580", "8309R": "4511"}
PAYABLE_SHEET_NAME = "CSMF Payable - JR1XXXXXXXXX"
RECEIVABLE_SHEET_NAME = "CSMF Receivable - JR1XXXXXXXXX"
PERIOD_SHEET_NAME = "Current Period Activity"
JOURNAL_HEADERS = ("Ledger Acct", "Debit", "Credit", "Memo", "Ext Ref ID", "SC", "RC",
                   "Grant", "Proj", "Oper", "CC", "Bank Acct", "Additional Worktags")
JOURNAL_AMOUNT_FORMAT = BUILTIN_FORMATS[43]  # Accounting format from the journal templates.
PRINCIPAL_SECTIONS = ("payment", "record_ar", "1621")
PRINCIPAL_LABEL_CRITERIA = {
    "payment": ("Payment",),
    "record_ar": (f"<>{RECORD_AR_LABEL}", f"<>{RECORD_AR_PREFIX}2402"),
}
COLLECTION_LABEL_CRITERIA = {account: (SECTIONS[account],) for account in ("5909R", "8309R")}
PERIOD_LABEL_CRITERIA = PRINCIPAL_LABEL_CRITERIA | COLLECTION_LABEL_CRITERIA
FY_LOAN_SECTIONS = ("payment", "5909R", "8309R", "record_ar")
FOUNDATION_SECTIONS = ("payables", "1382")
REVIEW_SECTIONS = ("1621", "2881")
LOAN_DETAIL_SECTIONS = (*FY_LOAN_SECTIONS, *FOUNDATION_SECTIONS, *REVIEW_SECTIONS)
SECTION_HEADINGS = {
    "payment": ("Current FY Loan Activity", "Principal"),
    "5909R": ("Interest",),
    "8309R": ("Late Fees",),
    "record_ar": ("Loan Disbursements/Reversals",),
    "payables": ("Mines & Foundation Payments", "Mines Payables"),
    "1382": ("Mines Receivables",),
    "1621": ("Activity for Review",),
}
LOAN_HEADING_COLORS = {
    "Principal": "2C6696",
    "Interest": "2C6696",
    "Late Fees": "2C6696",
    "Loan Disbursements/Reversals": "2C6696",
    "Mines & Foundation Payments": "50316E",
    "Mines Payables": "78569B",
    "Mines Receivables": "78569B",
    "Activity for Review": "28634C",
    "Prior FY Loan Activity": "CC4628",  # Mines Colorado Red.
}
SECTION_SUBTOTAL_FILLS = {
    **dict.fromkeys(FOUNDATION_SECTIONS, PatternFill("solid", fgColor="EBE0F4")),
    **dict.fromkeys((*REVIEW_SECTIONS, "other"), PatternFill("solid", fgColor="DDEFE4")),
}
GROUP_SUBTOTALS = {
    "record_ar": ("Current FY Loan Subtotals", FY_LOAN_SECTIONS),
    "1382": ("Mines & Foundation Payments Subtotal", FOUNDATION_SECTIONS),
}
REPORT_MONTH_START = "$D$2"
NEXT_REPORT_MONTH = f"EDATE({REPORT_MONTH_START},1)"
FIRST_LOAN_ROW = 6
RECON_LOAN_ORDER = ("694511", "694512", "694513", "694514", "694518", "694521", "694516")
SUMMARY_TOTAL_ROW = FIRST_LOAN_ROW + len(RECON_LOAN_ORDER)
# Reference identifiers remain useful even though Unisa reports are not inputs.
RECON_UNISA_ACCOUNTS = {
    "694511": "6304", "694512": "6308", "694513": "6309", "694514": "6311",
    "694518": "6313", "694521": "6315", "694516": None,
}


def _foundation_receivable_credits(project_rows: list[Activity]) -> tuple[set[int], set[int]]:
    """Identify balanced AR credits and rows needing review before drafting again."""
    journals = defaultdict(list)
    for row in project_rows:
        if (row.source.casefold() == "manual journal eib"
                and (row.account, row.direction) in {("1382", "Debit"), ("2881", "Credit"), ("2402", "Credit")}):
            journals[(row.day, row.journal.casefold())].append(row)
    booking_credits = set()
    review_rows = set()
    for (_, journal), entries in journals.items():
        debit_rows = {row.source_row for row in entries if row.account == "1382" and row.amount}
        if not debit_rows:
            continue
        if not journal or sum(row.adjusted_amount for row in entries) != 0:
            review_rows.update(debit_rows)
            continue
        booking_credits.update(row.source_row for row in entries if row.direction == "Credit")
        if any(not row.is_posted for row in entries):
            review_rows.update(row.source_row for row in entries)
    return booking_credits, review_rows


def _foundation_payable_labels(project_rows: list[Activity], receivable_credits: set[int]) -> dict[int, str]:
    """Classify the due and paid sides of a loan's Workday payable journal."""
    journals = defaultdict(list)
    labels = {}
    for row in project_rows:
        due = (row.account, row.direction) == ("2402", "Credit")
        paid = row.account in AP_PAID_ACCOUNTS and row.direction == "Debit"
        if (row.source.casefold() != "manual journal eib" or not (due or paid)
                or row.source_row in receivable_credits):
            continue
        # Line Memo is free text. The numeric project and journal establish
        # identity; month wording and the spelling of the loan name can vary.
        words = set(re.findall(r"[a-z0-9]+", row.description.casefold()))
        payable_memo = "csmf" in words and bool(words & {"pay", "payable", "paid", "payment"})
        if payable_memo and row.journal:
            journals[(row.day, row.journal.casefold())].append(row)
        elif (due or payable_memo) and row.amount:
            labels[row.source_row] = AP_REVIEW_PREFIX + row.account

    for entries in journals.values():
        balanced = (any(row.account == "2402" and row.amount for row in entries)
                    and sum(row.adjusted_amount for row in entries) == 0)
        for row in entries:
            if not balanced:
                labels[row.source_row] = AP_REVIEW_PREFIX + row.account
            elif row.account == "2402":
                labels[row.source_row] = AP_DUE_LABEL
            else:
                labels[row.source_row] = AP_PAID_PREFIX + row.account
    return labels


def _catch_up_tag(row: Activity, ap_label: str, ar_credits: set[int], ar_review_rows: set[int]) -> str | None:
    if ap_label.startswith(AP_REVIEW_PREFIX) or (ap_label and not row.is_posted):
        return CATCH_UP_AP_REVIEW
    if ap_label.startswith(AP_PAID_PREFIX):
        return row.account
    if row.source_row in ar_review_rows:
        return CATCH_UP_AR_REVIEW
    if not row.is_posted:
        return None
    if row.source_row in ar_credits or row.section == "loan_activity":
        return CATCH_UP_AR
    if (row.account in AP_COLLECTION_ACCOUNTS and row.direction == "Credit"
            and row.source.casefold() == "manual journal"
            and re.match(r"^unisa\s+pmt\b", row.description, re.IGNORECASE)):
        return AP_COLLECTION_ACCOUNTS[row.account]
    return None


def _catch_up_sum(book: Workbook, project: str, category: str, entries: list[tuple[int, Decimal]]) -> str:
    loan_sheet = quote_sheetname(f"{LOANS[project]} - {project}")
    if not entries:
        # H9 is the blank spacer above the loan activity.
        return f"SUM({loan_sheet}!$H$9)"
    spans: list[tuple[int, int]] = []
    for row, _ in entries:
        if spans and spans[-1][1] + 1 == row:
            spans[-1] = (spans[-1][0], row)
        else:
            spans.append((row, row))
    terms = [f"{loan_sheet}!$H${first}" + (f":$H${last}" if first != last else "")
             for first, last in spans]

    # Chunk unusually long lists of references to stay within Excel's formula limit.
    level = 0
    chunk_size = 100
    while len(terms) > chunk_size:
        names = []
        for index in range(0, len(terms), chunk_size):
            name = f"CatchUp_{project}_{category}_{level}_{index // chunk_size}"
            subtotal = ",".join(terms[index:index + chunk_size])
            book.defined_names.add(DefinedName(name, attr_text=f"SUM({subtotal})"))
            names.append(name)
        terms = names
        level += 1
    return f"SUM({','.join(terms)})"


def _write_catch_up_amounts(sheet: Worksheet, catch_up_rows: CatchUpRows) -> None:
    for row, project in enumerate(RECON_LOAN_ORDER, FIRST_LOAN_ROW):
        project_rows = catch_up_rows[project]
        ap_entries = [project_rows.get(account, []) for account in AP_PAID_ACCOUNTS]
        if CATCH_UP_AP_REVIEW in project_rows or any(sum(amount for _, amount in rows) < 0 for rows in ap_entries):
            for column in ("F", "G", "H", "I"):
                sheet[f"{column}{row}"] = "Review"
        else:
            for column, account, entries in zip("FGH", AP_PAID_ACCOUNTS, ap_entries):
                amount = _catch_up_sum(sheet.parent, project, account, entries)
                sheet[f"{column}{row}"] = f"=ROUND({amount},2)"
            sheet[f"I{row}"] = f"=ROUND(SUM(F{row}:H{row}),2)"

        ar_entries = project_rows.get(CATCH_UP_AR, [])
        if CATCH_UP_AR_REVIEW in project_rows or sum(amount for _, amount in ar_entries) > 0:
            sheet[f"M{row}"] = "Review"
        else:
            amount = _catch_up_sum(sheet.parent, project, CATCH_UP_AR, ar_entries)
            sheet[f"M{row}"] = f"=ROUND(-{amount},2)"

    for column in "FGHIM":
        cells = f"{column}{FIRST_LOAN_ROW}:{column}{SUMMARY_TOTAL_ROW - 1}"
        has_review = any(cell.value == "Review" for (cell,) in sheet[cells])
        sheet[f"{column}{SUMMARY_TOTAL_ROW}"] = "Review" if has_review else f"=SUM({cells})"


def _date_filter(
    loan_sheet: str, first: int, last: int, before: str, *, from_report_month: bool = False,
) -> str:
    dates = f"{loan_sheet}!C{first}:C{last}"
    start = f',{dates},">="&{REPORT_MONTH_START}' if from_report_month else ""
    return f'{start},{dates},"<"&{before}'


def _label_filters(loan_sheet: str, first: int, last: int, criteria: tuple[str, ...]) -> str:
    return "".join(f',{loan_sheet}!A{first}:A{last},"{criterion}"' for criterion in criteria)


def _activity_range(first: int, last: int) -> tuple[int, int]:
    # An empty section starts on its subtotal. Use the blank row that follows it.
    return (first, last) if last >= first else (first + 1, first + 1)


def _adjusted_period_activity(
    loan_sheet: str, bounds: tuple[int, int], *, criteria: tuple[str, ...] = (), month_only: bool = False,
) -> str:
    first, last = _activity_range(*bounds)
    amounts = f"{loan_sheet}!H{first}:H{last}"
    filter_by_label = _label_filters(loan_sheet, first, last, criteria)
    dates = _date_filter(loan_sheet, first, last, NEXT_REPORT_MONTH, from_report_month=month_only)
    return f"SUMIFS({amounts}{filter_by_label}{dates})"


def _foundation_payable_formulas(loan_sheet: str, totals: dict[str, int]) -> tuple[str, str]:
    end = totals["loan"] - 1
    amounts = f"{loan_sheet}!H10:H{end}"
    labels = f"{loan_sheet}!A10:A{end}"

    def sum_labeled(label: str) -> str:
        return f'SUMIFS({amounts},{labels},"{label}")'

    # Payment Total and Interest on loans Total each include the transfer debit.
    due = [sum_labeled(AP_DUE_LABEL)]
    due.extend(f"{loan_sheet}!H{totals[section]}" for section in ("payment", "5909R"))
    paid = ",".join(sum_labeled(label) for label in
                    (RECORD_AP_LABEL, AP_PAID_PREFIX + "5909R", AP_PAID_PREFIX + "8309R"))
    review = "+".join(f'COUNTIFS({labels},"{AP_REVIEW_PREFIX}{account}")'
                      for account in ("2402", *AP_PAID_ACCOUNTS))
    return (
        f'=IF({review}>0,"Review",ROUND(SUM({",".join(due)}),2))',
        f'=IF({review}>0,"Review",ROUND(SUM({paid}),2))',
    )


def _raw_principal_balance(
    loan_sheet: str, detail_rows: dict[str, tuple[int, int]], *, before: str = "",
) -> str:
    # The 1621 sections are separated by other ledgers on the loan tab.
    terms = [f"{loan_sheet}!F7"]
    for section in PRINCIPAL_SECTIONS:
        first, last = _activity_range(*detail_rows[section])
        amounts = f"{loan_sheet}!F{first}:F{last}"
        directions = f"{loan_sheet}!G{first}:G{last}"
        # Payment and Record AR both display 2881 offsets alongside 1621 principal.
        principal_only = _label_filters(loan_sheet, first, last, PRINCIPAL_LABEL_CRITERIA.get(section, ()))
        cutoff = _date_filter(loan_sheet, first, last, before) if before else ""
        terms.append(f'+SUMIFS({amounts},{directions},"Debit"{principal_only}{cutoff})'
                     f'-SUMIFS({amounts},{directions},"Credit"{principal_only}{cutoff})')
    return "".join(terms)


def _adjusted_activity(loan_sheet: str, bounds: tuple[int, int], criteria: tuple[str, ...]) -> str:
    first, last = _activity_range(*bounds)
    filters = _label_filters(loan_sheet, first, last, criteria)
    return f"SUMIFS({loan_sheet}!H{first}:H{last}{filters})"


def _current_recon_sheet(
    sheet: Worksheet, activity: LoanActivity, subtotal_rows: dict[str, dict[str, int]],
    detail_rows: dict[str, dict[str, tuple[int, int]]], *, period_month: date | None = None, catch_up: bool = False,
) -> None:
    """Write either the reporting-month summary or the full uploaded FY summary."""
    period_view = period_month is not None
    scope = f"FY{activity.fiscal_year}"
    gl_column = 6 if period_view else 5
    variance_column = gl_column + 1
    gl_letter = get_column_letter(gl_column)
    variance_letter = get_column_letter(variance_column)
    notes_left = get_column_letter(variance_column + 1)
    notes_right = "M" if period_view else "L"
    pending_title = f"A17:{notes_right}17"
    pending_amount_columns = (4, gl_column, variance_column)
    pending_scope = "through the report month" if period_view else "across all uploaded FY periods"
    sheet.sheet_view.showGridLines = False
    sheet["A1"] = "Donor Restricted Student Loans - Administered by School"
    sheet.freeze_panes = "D6"
    labels = {
        "A5": "Loan", "B5": "Unisa\nAcct", "C5": "Project", "D5": "Beginning\nBalance",
        "A13": "Totals", "A17": "Pending Items", "A18": "Loan", "B18": "Unisa\nAcct", "C18": "Project",
        "D18": "Expected Ending\nPrincipal", f"{gl_letter}18": "GL Principal\n(1621)",
        f"{variance_letter}18": "Variance", f"{notes_left}18": "Notes / Outstanding Items",
        "A26": "Totals",
        "A28": (f"Pending Items compares raw and adjusted 1621 principal {pending_scope}. "
                "Missing openings contribute $0.00."),
        "A30": "Reconciliation Dates", "A31": "Completed By:", "A32": "Completed Date:",
        "A33": "Reviewed By:", "A34": "Reviewed Date:",
    }
    if period_view:
        report_year, period, _ = fiscal_scope(period_month)
        has_matching_year = report_year == activity.fiscal_year
        sheet["A2"] = "Reconciliation month"
        sheet["D2"] = period_month
        sheet["D2"].number_format = "mmmm yyyy"
        if not has_matching_year:
            sheet["H2"] = f"{period} (FY{report_year}) is outside uploaded {scope}."
        elif period not in activity.periods:
            label = "included loan" if catch_up else "uploaded"
            sheet["H2"] = f"No {label} activity for {period}."
        else:
            sheet["H2"] = f"Included period: {period}"
        labels.update({
            "A4": "Loan Balance", "F4": "AP", "K4": "AR",
            "F5": f"{period}\nPayments", "G5": "Interest", "H5": "Late Charges",
            "I5": "Total Due to\nFoundation", "K5": "Adjustments/\nReclass",
            "L5": f"{period}\nLoan Activity (Net)", "M5": "Total Due From\nFoundation",
            "A15": "Beginning Balance = FY opening + 1621 debits - credits dated before the reconciliation month.",
            "A16": ("Monthly drafts use activity for the reporting month. Catch-up drafts use outstanding FY amounts in F:I and M. "
                    "K and L show reporting-month activity."),
        })
        summary_merges = ("A2:C2", "A4:D4", "F4:I4", "K4:M4")
        summary_amount_columns = (4, 6, 7, 8, 9, 11, 12, 13)
        summary_fills = (("A4:D4", "E2EFDA"), ("F4:I13", "D9D9D9"), ("K4:M13", "FCE4D6"))
        total_columns = ("I", "M")
        summary_borders = ("A6:D12", "F6:I12", "K6:M12")
        widths = {"E": 3, "F": 18, "G": 18, "H": 18, "I": 20, "J": 3, "K": 18, "L": 20, "M": 20}
        last_column = "M"
    else:
        has_matching_year = True
        sheet["A2"] = f"{scope} — All uploaded activity"
        sheet["H2"] = "Included periods: " + ", ".join(activity.periods)
        labels.update({
            "N3": "AP", "Q3": "AR", "A4": "Loan Information", "J4": "Interest and Fees",
            "N4": "Total Due to\nFoundation", "O4": "Total Paid to\nFoundation",
            "P4": "Net AP", "Q4": "Total Due from\nFoundation", "R4": "Total Paid from\nFoundation", "S4": "Net AR",
            "E5": "Adjustments/\nReclass", "F5": f"{scope}\nLoan Activity (Net)",
            "G5": f"{scope}\nPayments", "H5": "Net Change\nin Principal",
            "J5": "Interest", "K5": "Late Charges", "L5": "Total\nInterest and Fees",
            "A15": "Beginning Balance = FY opening + all uploaded 1621 debits - credits.",
            "A16": "Net AP and Net AR add the signed due and paid amounts. Review flagged AP journal lines. Prior-year activity is footnoted.",
        })
        summary_merges = ("A2:G2", "N3:P3", "Q3:S3", "A4:H4", "J4:L4", "N4:N5", "O4:O5",
                          "P4:P5", "Q4:Q5", "R4:R5", "S4:S5")
        summary_amount_columns = (4, 5, 6, 7, 8, 10, 11, 12, 14, 15, 16, 17, 18, 19)
        summary_fills = (("A4:H4", "E2EFDA"), ("J4:L4", "DDEBF7"), ("N4:P13", "D9D9D9"), ("Q4:S13", "FCE4D6"))
        total_columns = ("P", "S")
        summary_borders = ("A6:H12", "J6:L12")
        widths = {"E": 18, "F": 18, "G": 18, "H": 18, "I": 3, "J": 18, "K": 18, "L": 18,
                  "M": 3, "N": 20, "O": 20, "P": 18, "Q": 20, "R": 20, "S": 18}
        last_column = "S"
    for cell, label in labels.items():
        sheet[cell] = label
    for region in (f"A1:{last_column}1", f"H2:{last_column}2", *summary_merges,
                   "A13:C13", f"A15:{last_column}15", f"A16:{last_column}16", pending_title,
                   f"{notes_left}18:{notes_right}18", "A26:C26", f"A28:{last_column}28", "A30:D30"):
        sheet.merge_cells(region)

    for row, project in enumerate(RECON_LOAN_ORDER, FIRST_LOAN_ROW):
        loan_sheet = f"'{LOANS[project]} - {project}'"
        totals = subtotal_rows[project]
        detail = detail_rows[project]
        sheet.cell(row, 1, LOANS[project].upper())
        sheet.cell(row, 2, RECON_UNISA_ACCOUNTS[project])
        sheet.cell(row, 3, project)
        pending = row + 13
        sheet.merge_cells(f"{notes_left}{pending}:{notes_right}{pending}")
        sheet.cell(pending, 1, f"=A{row}")
        sheet.cell(pending, 2, f'=IF(B{row}="","",B{row})')
        sheet.cell(pending, 3, f"=C{row}")
        if not has_matching_year:
            # An opening balance from another FY cannot support this period.
            continue
        # Beginning balance uses raw amounts, independent of edits to Adjusted Amount.
        opening = f"{loan_sheet}!F7"
        beginning = _raw_principal_balance(loan_sheet, detail, before=REPORT_MONTH_START if period_view else "")
        sheet.cell(row, 4, f'=IF({opening}="",0,{beginning})')
        if period_view:
            for column, section in ((6, "payment"), (7, "5909R"), (8, "8309R"), (11, "1621")):
                criteria = PERIOD_LABEL_CRITERIA.get(section, ())
                amount = _adjusted_period_activity(loan_sheet, detail[section], month_only=True, criteria=criteria)
                sheet.cell(row, column, f"={amount}")
            sheet.cell(row, 9, f"=ROUND(SUM(F{row}:H{row}),2)")
            loan_activity = _adjusted_period_activity(
                loan_sheet, detail["record_ar"], criteria=PRINCIPAL_LABEL_CRITERIA["record_ar"], month_only=True,
            )
            # In the period AR block, a net disbursement increases the amount due from the Foundation.
            sheet.cell(row, 12, f"=-{loan_activity}")
            sheet.cell(row, 13, f"=ROUND(SUM(K{row}:L{row}),2)")
            expected = _raw_principal_balance(loan_sheet, detail, before=NEXT_REPORT_MONTH)
            adjusted_activity = ",".join(
                _adjusted_period_activity(loan_sheet, detail[section], criteria=PRINCIPAL_LABEL_CRITERIA.get(section, ()))
                for section in PRINCIPAL_SECTIONS
            )
        else:
            sheet.cell(row, 5, f"={loan_sheet}!H{totals['1621']}")
            for column, section in ((10, "5909R"), (11, "8309R")):
                amount = _adjusted_activity(loan_sheet, detail[section], COLLECTION_LABEL_CRITERIA[section])
                sheet.cell(row, column, f"={amount}")
            payments = _adjusted_activity(loan_sheet, detail["payment"], PRINCIPAL_LABEL_CRITERIA["payment"])
            loan_activity = _adjusted_activity(loan_sheet, detail["record_ar"], PRINCIPAL_LABEL_CRITERIA["record_ar"])
            sheet.cell(row, 6, f"={loan_activity}")
            sheet.cell(row, 7, f"={payments}")
            # All three columns already carry the confirmed Adjusted Amount signs.
            sheet.cell(row, 8, f"=SUM(E{row}:G{row})")
            sheet.cell(row, 12, f"=SUM(J{row}:K{row})")
            due, paid = _foundation_payable_formulas(loan_sheet, totals)
            sheet.cell(row, 14, due)
            sheet.cell(row, 15, paid)
            expected = beginning
            adjusted_activity = f"{payments},{loan_activity},{loan_sheet}!H{totals['1621']}"
            # Net SIS disbursements are positive here. CashNet receipts reduce the AR balance.
            sheet.cell(row, 17, f"=ROUND(-F{row},2)")
            first_ar, last_ar = _activity_range(*detail["1382"])
            amounts = f"{loan_sheet}!H{first_ar}:H{last_ar}"
            sources = f"{loan_sheet}!D{first_ar}:D{last_ar}"
            sheet.cell(row, 18, f'=ROUND(-SUMIF({sources},"CashNet",{amounts}),2)')
        adjusted_opening = f"{loan_sheet}!H7"
        sheet.cell(pending, 4, f'=IF({opening}="",0,ROUND({expected},2))')
        sheet.cell(pending, gl_column,
                   f'=IF({adjusted_opening}="",0,ROUND(-SUM({adjusted_opening},{adjusted_activity}),2))')
        sheet.cell(pending, variance_column, f'=ROUND(D{pending}-{gl_letter}{pending},2)')

    if has_matching_year:
        numeric_totals = summary_amount_columns if period_view else (4, 5, 6, 7, 8, 10, 11, 12, 17, 18)
        for column in numeric_totals:
            letter = get_column_letter(column)
            sheet.cell(SUMMARY_TOTAL_ROW, column, f"=SUM({letter}{FIRST_LOAN_ROW}:{letter}{SUMMARY_TOTAL_ROW - 1})")
        sheet["D26"] = "=SUM(D19:D25)"
        sheet[f"{gl_letter}26"] = f"=SUM({gl_letter}19:{gl_letter}25)"
        sheet[f"{variance_letter}26"] = f"=ROUND(D26-{gl_letter}26,2)"
    if not period_view:
        for column in ("N", "O"):
            cells = f"{column}{FIRST_LOAN_ROW}:{column}{SUMMARY_TOTAL_ROW - 1}"
            sheet[f"{column}{SUMMARY_TOTAL_ROW}"] = f'=IF(COUNT({cells})=ROWS({cells}),SUM({cells}),"Review")'
        for row in range(FIRST_LOAN_ROW, SUMMARY_TOTAL_ROW + 1):
            ap = f"N{row}:O{row}"
            sheet[f"P{row}"] = f'=IF(COUNT({ap})=2,ROUND(SUM({ap}),2),"Review")'
            sheet[f"S{row}"] = f"=ROUND(SUM(Q{row}:R{row}),2)"
    for row in range(31, 35):
        sheet.merge_cells(f"A{row}:B{row}")
        sheet.merge_cells(f"C{row}:D{row}")
    for cell in ("C32", "C34"):
        sheet[cell].number_format = "mm/dd/yyyy"

    apply_default_font(sheet)
    for row in sheet.iter_rows():
        for cell in row:
            cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.row_dimensions[row[0].row].height = 27
    for column, width in {"A": 17, "B": 9, "C": 13, "D": 18, **widths}.items():
        sheet.column_dimensions[column].width = width
    for first, last, columns in ((FIRST_LOAN_ROW, SUMMARY_TOTAL_ROW, summary_amount_columns),
                                 (19, 26, pending_amount_columns)):
        for row in range(first, last + 1):
            for column in columns:
                sheet.cell(row, column).number_format = CURRENCY_FORMAT
                sheet.cell(row, column).alignment = Alignment(horizontal="right", vertical="center")
    for row in range(19, 27):
        sheet.cell(row, variance_column).number_format = VARIANCE_FORMAT
    for region, color in (*summary_fills, (pending_title, "FFF2CC"), ("A30:D30", "FFF2CC")):
        for row in sheet[region]:
            for cell in row:
                cell.fill = PatternFill("solid", fgColor=color)
    for column, color in zip(total_columns, ("C5C5C5", "F8CBAD")):
        for row in range(FIRST_LOAN_ROW, SUMMARY_TOTAL_ROW + 1):
            sheet[f"{column}{row}"].fill = PatternFill("solid", fgColor=color)
    for row_number in (4, 5, 17, 18, 30):
        for cell in sheet[row_number]:
            if cell.value is not None:
                cell.font = Font(name="Aptos", size=12, bold=True)
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
    for cell in (("H2",) if period_view else ("N3", "Q3")):
        sheet[cell].alignment = Alignment(horizontal="center", vertical="center", wrap_text=period_view)
    for row_number, columns in ((SUMMARY_TOTAL_ROW, (1, *summary_amount_columns)),
                                (26, (1, *pending_amount_columns))):
        for column in columns:
            cell = sheet.cell(row_number, column)
            cell.font = Font(name="Aptos", size=12, bold=True)
            cell.border = Border(bottom=Side(style="double", color="595959"))
    for region in (f"{notes_left}19:{notes_right}25", "C31:D34"):
        for row in sheet[region]:
            for cell in row:
                cell.fill = PatternFill("solid", fgColor="FFF2CC")
    for region in ("D19:D25", f"{gl_letter}19:{variance_letter}25", *summary_borders):
        for row in sheet[region]:
            for cell in row:
                cell.border = Border(bottom=Side(style="hair", color="BFBFBF"))
    for cell in ("A15", "A16", "A28"):
        sheet[cell].font = Font(name="Aptos", size=11, italic=True, color="595959")
    sheet["A1"].font = Font(name="Aptos", size=18, bold=True, color="21314D")
    sheet["A1"].alignment = Alignment(horizontal="center", vertical="center")
    sheet.row_dimensions[1].height = 34
    sheet.row_dimensions[2].height = max(30, 18 * ceil(len(sheet["H2"].value) / 75))
    sheet.row_dimensions[5].height = 64
    sheet.row_dimensions[18].height = 48
    sheet.print_area = f"A1:{last_column}34"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 1


def _append(sheet, values) -> int:
    if sheet.max_row >= 1_048_576:
        raise ValueError("A CSMF worksheet exceeds Excel's row limit. Upload a shorter range.")
    values = list(values) or [None]
    sheet.append([float(value) if isinstance(value, Decimal) else value for value in values])
    for cell in sheet[sheet.max_row]:
        if isinstance(cell.value, str):
            cell.data_type = "s"
    return sheet.max_row


def _journal_template_header(sheet: Worksheet) -> None:
    green, orange, blue, purple, gray, black = (
        "FF00B050", "FFED7D31", "FF0070C0", "FF7030A0", "FFA5A5A5", "FF000000",
    )
    instructions = (
        ("Banner Index", "Grant, Proj, or Oper (only one, cannot be all)", green),
        ("Banner Fund", "Additional Worktag", orange),
        ("Banner Account", "Ledger Account (balance sheet account) -OR- SC or RC "
                           "(one or the other) plus the Ledger Account of that SC or RC", blue),
        ("Amount", "Debit or Credit (only one, cannot be both)", purple),
        ("Gray Fields", "(will be blank for most JEs)", gray),
    )
    for row, (label, description, color) in enumerate(instructions, 1):
        _append(sheet, [label, "=", description])
        sheet.merge_cells(start_row=row, start_column=3, end_row=row, end_column=13)
        for cell, horizontal in zip(sheet[row][:3], ("left", "center", "left")):
            cell.font = Font(name="Trebuchet MS", size=10, color=color)
            cell.alignment = Alignment(horizontal=horizontal, wrap_text=True if row == 3 else None)
        sheet.cell(row, 2).number_format = JOURNAL_AMOUNT_FORMAT
        sheet.cell(row, 3).number_format = JOURNAL_AMOUNT_FORMAT
    sheet["C3"].alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
    sheet.row_dimensions[4].height = 13.9
    header_colors = (blue, purple, purple, black, gray, blue, blue,
                     green, green, green, gray, gray, orange)
    for column, (label, color) in enumerate(zip(JOURNAL_HEADERS, header_colors), 1):
        cell = sheet.cell(7, column, label)
        cell.font = Font(name="Trebuchet MS", size=10, bold=True, color=color)
        cell.alignment = Alignment(horizontal="center")
    sheet["B7"].number_format = JOURNAL_AMOUNT_FORMAT
    sheet["C7"].number_format = JOURNAL_AMOUNT_FORMAT


def _payable_draft_sheet(sheet: Worksheet, period: Worksheet) -> None:
    _journal_template_header(sheet)
    period_ref = quote_sheetname(period.title)
    for period_row, project in enumerate(RECON_LOAN_ORDER, FIRST_LOAN_ROW):
        memo = f'="{LOANS[project]} CSMF Payable "&TEXT({period_ref}!{REPORT_MONTH_START},"mmm")'
        for account, column in zip(AP_PAID_ACCOUNTS, "FGH"):
            debit = _append(sheet, [account, None, None, None, None, None,
                                    PAYABLE_REVENUE_CATEGORIES.get(account), None, project])
            sheet.cell(debit, 2, f"={period_ref}!{column}{period_row}")
            sheet.cell(debit, 4, memo)
        credit = _append(sheet, ["2402", None, None, None, None, None, None, None, project])
        sheet.cell(credit, 3, f"={period_ref}!I{period_row}")
        sheet.cell(credit, 4, memo)

    widths = (16.140625, 11.5703125, 12.28515625, 31, 14.140625, 7.5703125, 7.7109375,
              10.28515625, 9.140625, 9.7109375, 7.7109375, 14.28515625, 23.5703125)
    _finish_journal_sheet(sheet, 39, widths, has_review=period[f"I{SUMMARY_TOTAL_ROW}"].value == "Review")
    sheet.sheet_view.zoomScale = 130
    sheet.freeze_panes = "A8"


def _receivable_draft_sheet(sheet: Worksheet, period: Worksheet) -> None:
    _journal_template_header(sheet)
    period_ref = quote_sheetname(period.title)
    memo_month = f'TEXT({period_ref}!{REPORT_MONTH_START},"mmm")'
    for period_row, project in enumerate(RECON_LOAN_ORDER, FIRST_LOAN_ROW):
        loan = LOANS[project]
        memo_name = "Board" if project == "694513" else loan
        amount = f"={period_ref}!M{period_row}"
        debit = _append(sheet, ["1382", None, None, None, None, None, None, None, project])
        sheet.cell(debit, 2, amount)
        sheet.cell(debit, 4, f'="Req {memo_name} funds for new loans - "&{memo_month}')
        credit = _append(sheet, ["2402", None, None, None, None, None, None, None, project])
        sheet.cell(credit, 3, amount)
        sheet.cell(credit, 4, f'="+{memo_name} loan adminstr\'d for CSMF - "&{memo_month}')
    widths = (14.28515625, 11.42578125, 15.5703125, 32.28515625, 9.7109375, 5, 5,
              7, 7, 7, 6, 9.7109375, 19.7109375)
    _finish_journal_sheet(sheet, 26, widths, has_review=period[f"M{SUMMARY_TOTAL_ROW}"].value == "Review")
    sheet.freeze_panes = "A8"
    sheet["M26"].number_format = "mm-dd-yy"


def _finish_journal_sheet(sheet: Worksheet, total: int, widths: tuple[float, ...], *, has_review: bool) -> None:
    sheet.cell(total, 1, "Totals:")
    for column, letter in ((2, "B"), (3, "C")):
        sheet.cell(total, column, "Review" if has_review else f"=SUM({letter}8:{letter}{total - 1})")
    sheet.cell(total, 12, "Date:")
    for column, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(column)].width = width
    body_font = Font(name="Trebuchet MS", size=10)
    for row in sheet.iter_rows(min_row=8, max_row=total):
        for cell in row:
            cell.font = body_font
            if cell.column in (1, 2, 3, 7, 9) or cell.row == total:
                cell.alignment = Alignment(horizontal="center")
            if cell.column in (2, 3):
                cell.number_format = JOURNAL_AMOUNT_FORMAT
            if cell.row == total:
                cell.fill = PatternFill("solid", fgColor="FFFFF2CC")


def _journal_lines_sheet(book: Workbook, source: SourceData) -> None:
    sheet = book.create_sheet("Journal Lines")
    sheet.sheet_state = "hidden"
    headers = [*source.headers, "Import Status"]
    _append(sheet, headers)
    width = len(source.headers)
    for number, values in source.rows:
        _append(sheet, [*(values + [None] * width)[:width], source.dispositions.get(number, "")])
    apply_default_font(sheet)
    style_header_row(sheet)
    format_table_columns(sheet, headers=headers)
    sheet.sheet_view.showGridLines = False
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def build_workbook(
    activity: LoanActivity, balances: OpeningBalances, *, app_version: str,
    cancellation: CancellationToken | None = None, catch_up: bool = False,
) -> Workbook:
    if catch_up:
        period_month = activity.latest_upload_date.replace(day=1)
    else:
        run_date = datetime.now(timezone.utc).date()
        period_month = run_date.replace(day=1)
        if run_date.day <= 10:
            period_month = (period_month - timedelta(days=1)).replace(day=1)
    _, upload_period, _ = fiscal_scope(activity.latest_upload_date)
    period_label = f"Activity through {upload_period}"
    book = Workbook()
    payable = book.active
    payable.title = PAYABLE_SHEET_NAME
    receivable = book.create_sheet(RECEIVABLE_SHEET_NAME)
    period = book.create_sheet(PERIOD_SHEET_NAME)
    current = book.create_sheet("Current FY Activity")
    book.properties.title = "CSMF Recon"
    book.properties.description = f"Mines Bursar Automation {app_version}; source-value review, not a completed reconciliation."
    opening = dict(balances.values)
    subtotal_rows = {}
    detail_rows = {}
    catch_up_rows: CatchUpRows | None = {} if catch_up else None
    for project in RECON_LOAN_ORDER:
        loan = LOANS[project]
        if cancellation:
            cancellation.check()
        loan_rows = [row for row in activity.rows if row.project == project]
        sheet = book.create_sheet(f"{loan} - {project}")
        sheet.sheet_view.showGridLines = False
        sheet.freeze_panes = "A7"
        _append(sheet, ["Find Journal Lines"])
        _append(sheet, [])
        _append(sheet, ["Fiscal Year", "Period", "Project", "Loan"])
        _append(sheet, [f"FY{activity.fiscal_year}", period_label, project, loan])
        _append(sheet, [])
        _append(sheet, HEADERS)
        adjusted_opening = -opening[project] if opening[project] is not None else None
        _append(sheet, ["Beginning Balance of the FY", None, None, "Trial Balance", None,
                        opening[project], "Debit" if opening[project] is not None else None, adjusted_opening])
        _append(sheet, ["Beginning Balance Total", None, None, None, None, None, None, None])
        sheet["H8"] = '=IF(COUNT(H7)=0,"",SUM(H7:H7))'
        _append(sheet, [])
        totals = {8: SUBTOTAL_FILL}
        subtotal_rows[project] = {"opening": 8}
        project_rows = [row for row in loan_rows if not row.prior_year_activity]
        footnote_rows = [row for row in loan_rows if row.prior_year_activity]
        receivable_credits, receivable_review_rows = _foundation_receivable_credits(project_rows)
        payable_labels = _foundation_payable_labels(project_rows, receivable_credits)
        displayed_rows = defaultdict(list)
        for row in project_rows:
            label = payable_labels.get(row.source_row, row.label)
            section = row.section
            if label == AP_PAID_PREFIX + "2881":
                section, label = "payment", RECORD_AP_LABEL
            elif row.source_row in receivable_credits:
                section, label = "record_ar", RECORD_AR_PREFIX + row.account
            elif section == "loan_activity":
                section = "record_ar"
            displayed_rows[section].append((row, label))
        sections = LOAN_DETAIL_SECTIONS + (("other",) if displayed_rows["other"] else ())
        section_titles = SECTIONS | {
            "record_ar": RECORD_AR_LABEL,
            "other": "Other ledger activity — review",
        }
        detail_rows[project] = {}
        if catch_up_rows is not None:
            catch_up_rows[project] = {}
        headings = []
        group_totals = {}
        for section in sections:
            headings.extend(_append(sheet, [label]) for label in SECTION_HEADINGS.get(section, ()))
            first = sheet.max_row + 1
            for row, label in displayed_rows[section]:
                if cancellation:
                    cancellation.check()
                output_row = _append(sheet, [label, row.journal, row.day, row.source, row.description,
                                             row.amount, row.direction, row.adjusted_amount])
                if catch_up_rows is not None:
                    tag = _catch_up_tag(row, payable_labels.get(row.source_row, ""), receivable_credits,
                                        receivable_review_rows)
                    if tag is not None:
                        catch_up_rows[project].setdefault(tag, []).append((output_row, row.adjusted_amount))
            last = sheet.max_row
            detail_rows[project][section] = (first, last)
            total_label = "1382 Totals" if section == "1382" else f"{section_titles[section]} Total"
            total_row = _append(sheet, [total_label])
            sum_first, sum_last = _activity_range(first, last)
            sheet.cell(total_row, 8, f"=SUM(H{sum_first}:H{sum_last})")
            fill = SECTION_SUBTOTAL_FILLS.get(section, SUBTOTAL_FILL)
            totals[total_row] = fill
            subtotal_rows[project][section] = total_row
            if section in GROUP_SUBTOTALS:
                _append(sheet, [])
                group_label, group_sections = GROUP_SUBTOTALS[section]
                terms = ",".join(f"H{subtotal_rows[project][key]}" for key in group_sections)
                group_total = _append(sheet, [group_label])
                sheet.cell(group_total, 8, f"=ROUND(SUM({terms}),2)")
                group_totals[group_total] = fill
            _append(sheet, [])
        loan_total = _append(sheet, ["Loan Total"])
        # Reference subtotals only so detail rows are not counted a second time.
        sheet.cell(loan_total, 8, f"=SUM({','.join(f'H{number}' for number in totals)})")
        totals[loan_total] = SUBTOTAL_FILL
        subtotal_rows[project]["loan"] = loan_total
        footnote_headings = []
        for account, marker, caption in PRIOR_YEAR_FOOTNOTES:
            account_rows = [row for row in footnote_rows if row.account == account]
            if not account_rows:
                continue
            if not footnote_headings:
                headings.append(_append(sheet, ["Prior FY Loan Activity"]))
            else:
                _append(sheet, [])
            footnote_headings.append(_append(sheet, [caption]))
            for row in account_rows:
                if cancellation:
                    cancellation.check()
                _append(sheet, [f"{row.label}{marker}", row.journal, row.day, row.source, row.description,
                                row.amount, row.direction, row.adjusted_amount])
        apply_default_font(sheet)
        style_header_row(sheet, row_number=3)
        style_header_row(sheet, row_number=6)
        sheet["A1"].font = Font(name="Aptos", size=18, bold=True, color="21314D")
        sheet.merge_cells("A1:H1")
        for column, width in {"A": 38, "B": 26, "C": 19, "D": 27, "E": 60, "F": 20, "G": 17, "H": 22}.items():
            sheet.column_dimensions[column].width = width
        for row in sheet.iter_rows(min_row=7):
            row[2].number_format = "yyyy-mm-dd"
            for column in (5, 7):
                row[column].number_format = CURRENCY_FORMAT
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
            description = str(row[4].value or "")
            sheet.row_dimensions[row[0].row].height = max(22, 16 * ceil(max(len(description), 1) / 55))
        for number, fill in (totals | group_totals).items():
            for cell in sheet[number]:
                cell.fill = fill
                cell.font = Font(name="Aptos", size=12, bold=True)
            sheet.row_dimensions[number].height = 34
        for number in (*group_totals, subtotal_rows[project]["record_ar"]):
            sheet.cell(number, 8).number_format = VARIANCE_FORMAT
        for heading in headings:
            sheet.merge_cells(start_row=heading, start_column=1, end_row=heading, end_column=8)
            style_header_row(sheet, row_number=heading)
            cell = sheet.cell(heading, 1)
            cell.alignment = Alignment(horizontal="left", vertical="center")
            color = LOAN_HEADING_COLORS.get(cell.value)
            if color:
                cell.fill = PatternFill("solid", fgColor=color)
        for footnote_heading in footnote_headings:
            sheet.merge_cells(start_row=footnote_heading, start_column=1, end_row=footnote_heading, end_column=8)
            cell = sheet.cell(footnote_heading, 1)
            cell.font = Font(name="Aptos", size=12, italic=True, color="595959")
            cell.alignment = Alignment(horizontal="left", vertical="top", wrap_text=True)
            sheet.row_dimensions[footnote_heading].height = 28
        sheet.row_dimensions[1].height = 32
        for cell in sheet[4]:
            cell.alignment = Alignment(vertical="top", wrap_text=True)
        sheet.row_dimensions[4].height = 34
        sheet.row_dimensions[6].height = 32
        sheet.print_title_rows = "1:6"
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.orientation = "landscape"
        sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
        sheet.page_setup.fitToWidth = 1
        sheet.page_setup.fitToHeight = 0
    if cancellation:
        cancellation.check()
    _current_recon_sheet(period, activity, subtotal_rows, detail_rows, period_month=period_month, catch_up=catch_up)
    _current_recon_sheet(current, activity, subtotal_rows, detail_rows)
    if catch_up_rows is not None:
        _write_catch_up_amounts(period, catch_up_rows)
    _payable_draft_sheet(payable, period)
    _receivable_draft_sheet(receivable, period)
    _journal_lines_sheet(book, activity.source)
    snapshot = book.create_sheet("Opening Balances")
    snapshot.sheet_state = "hidden"
    _append(snapshot, ["Fiscal Year", "Project", "Loan", "Opening Balance", "Last Uploaded/Updated", "Source"])
    for project, balance in balances.projects:
        _append(snapshot, [balances.fiscal_year, project, LOANS[project], balance.amount,
                           balance.updated_at, balance.source_name])
    apply_default_font(snapshot)
    style_header_row(snapshot)
    format_table_columns(snapshot, headers=[cell.value for cell in snapshot[1]], currency_headers={"Opening Balance"})
    snapshot.column_dimensions["E"].width = 32
    snapshot.sheet_view.showGridLines = False
    snapshot.freeze_panes = "A2"
    return book
