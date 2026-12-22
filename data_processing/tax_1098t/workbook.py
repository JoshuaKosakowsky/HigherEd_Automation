"""A comparison for each requested row and one transaction trail per distinct CWID."""

from __future__ import annotations

from datetime import date

from openpyxl import Workbook
from openpyxl.styles import Alignment, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

from data_processing.shared.xlsx_output_format import write_table_sheet
from data_processing.tax_1098t.review import BOXES, EXPLAINED, MATCH, REVIEW, Review
from shared.cancellation import CancellationToken
from shared.workflow_errors import WorkflowUserError

STATUS_COLORS = {
    MATCH: "E2F0D9", EXPLAINED: "DDEBF7", REVIEW: "FCE4D6",
    "Difference": "FCE4D6", "Unavailable": "FFF2CC",
}


def _sheet(book: Workbook, title: str, name: str, headers: list[str], rows: list,
           amounts: set[str], frozen: str) -> Worksheet:
    if len(rows) >= 1_048_576:
        raise WorkflowUserError("Excel sheet size exceeded. Use smaller CWID lists. No workbook was saved.")
    write_table_sheet(book, sheet_name=title, table_name=name, headers=headers,
                      rows=rows, currency_headers=amounts)
    sheet = book[title]
    sheet.freeze_panes = frozen
    for index, heading in enumerate(headers, 1):
        column = sheet.column_dimensions[get_column_letter(index)]
        column.width = max(column.width, len(heading) + 5, 18 if heading in amounts else 14)
        if heading == "Review Notes":
            column.width = 55
    for row in sheet.iter_rows(min_row=2):
        for heading, cell in zip(headers, row):
            # Banner text, including values beginning with '=', is never executable.
            if cell.data_type in {"f", "e"}:
                cell.data_type = "s"
            if heading.endswith("Status") and cell.value in STATUS_COLORS:
                cell.fill = PatternFill("solid", fgColor=STATUS_COLORS[cell.value])
            if heading == "Review Notes":
                cell.alignment = Alignment(wrap_text=True)
            if isinstance(cell.value, date):
                cell.number_format = "mm/dd/yyyy"
    return sheet


def _link_box(summary: Worksheet, box: int, first_column: int, detail_count: int) -> None:
    # Prefix both sides to prevent numeric coercion of 001 and 1. EXACT
    # also distinguishes letter case, even after the detail tab is sorted.
    # Row 2 is an empty range on a header-only detail sheet.
    last = max(2, detail_count + 1)
    ids = f"'Box {box}'!$A$2:$A${last}"
    amounts = f"'Box {box}'!$F$2:$F${last}"
    for total, reported, difference in summary.iter_rows(
        min_row=2, min_col=first_column, max_col=first_column + 2,
    ):
        # Only replace verified numbers. Unavailable amounts must stay blank.
        if total.value is not None:
            total.value = f'=ROUND(SUMPRODUCT(--EXACT("ID-"&$A{total.row},"ID-"&{ids}),{amounts}),2)'
        if difference.value is not None:
            difference.value = f"=ROUND({total.coordinate}-{reported.coordinate},2)"


def review_workbook(requests: dict[int, str], results: dict[str, Review], year: int,
                    environment: str, run_date: date,
                    cancellation: CancellationToken | None = None) -> Workbook:
    book = Workbook()
    book.remove(book.active)
    headers = ["CWID", "Overall Status", "Review Notes", "Tax Year", "Insights", "Source Row"]
    amounts = {"Box 1 Carryover"}
    for box in BOXES:
        labels = [f"Box {box} {title}" for title in ("TSAAREV", "TSATAXN", "Difference")]
        amounts.update(labels)
        headers.extend([*labels, f"Box {box} Status"])
        if box == 1:
            headers.extend(["Box 1 Carryover", "Carryover Status"])
    headers.extend(["Grad Student", "Half-Time Enrollment", "TSATAXN Rows",
                    "Void Indicator", "Test Mode Indicator", "Run Date"])
    rows = []
    for source_row, cwid in requests.items():
        review = results[cwid]
        values = [cwid, review.status, review.notes, year, environment, source_row]
        for box in BOXES:
            comparison = review.boxes[box]
            values.extend([comparison.calculated, comparison.reported, comparison.difference, comparison.status])
            if box == 1:
                values.extend([review.carryover, review.carry_status])
        values.extend([review.grad, review.half_time, review.tax_rows, review.void, review.test_mode, run_date])
        rows.append(values)
    summary = _sheet(book, "Reconciliation", "TaxReview", headers, rows, amounts, "C2")

    for box in BOXES:
        if cancellation:
            cancellation.check()
        amount = "Charge" if box in (1, 4) else "Payment"
        detail_headers = ["CWID", "Transaction No.", "Transaction Date", "Term", "Detail Code",
                          amount, "Aid Year", "Receipt", "Inclusion Reason"]
        rows = [[cwid, d.number, d.day, d.term, d.code, d.amount, d.aid, d.receipt, d.reason]
                for cwid, review in results.items() for d in review.details if d.box == box]
        _sheet(book, f"Box {box}", f"TaxBox{box}", detail_headers, rows, {amount}, "B2")
        _link_box(summary, box, headers.index(f"Box {box} TSAAREV") + 1, len(rows))
    return book
