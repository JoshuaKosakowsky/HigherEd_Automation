"""Column A intake, checked Insights results and the write-off activity workbook."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from zipfile import BadZipFile

import pandas as pd
from openpyxl import Workbook, load_workbook

from data_processing.shared.cwid import clean_cwid
from data_processing.shared.source_exports import parse_date, text
from data_processing.shared.xlsx_output_format import write_table_sheet
from shared.cancellation import CancellationToken
from shared.insights.client import InsightsClient
from shared.progress import ProgressReporter

QUERY = Path(__file__).resolve().parents[1] / "query/AR/activity/write_off_activity.sql"
BATCH_SIZE = 500
CWID = re.compile(r"[A-Za-z0-9_-]{1,30}")


@dataclass(frozen=True)
class Activity:
    latest: date | None
    status: str
    number: str
    detail_code: str
    transaction_type: str


def read_cwids(source: Path) -> dict[int, str]:
    """Retain source row numbers and duplicate requests for reconciliation."""
    if source.suffix.lower() not in {".xlsx", ".xlsm"}:
        raise ValueError("Choose an .xlsx or .xlsm workbook.")
    try:
        book = load_workbook(source, read_only=True, data_only=False)
    except (BadZipFile, ValueError, KeyError):
        raise ValueError("Cannot read the CWID workbook. Save a new Excel copy and retry.") from None
    requests = {}
    try:
        if not book.worksheets:
            raise ValueError("The CWID workbook has no worksheet.")
        sheet = book.worksheets[0]
        # Some exports understate the used range. Read through the actual rows.
        sheet.reset_dimensions()
        for row, (cell,) in enumerate(sheet.iter_rows(max_col=1), 1):
            if cell.value is None:
                continue
            if cell.data_type not in {"s", "n"}:
                raise ValueError(f"Paste the CWID as a plain value in A{row}.")
            cwid = clean_cwid(cell.value)
            if cell.data_type == "n":
                # Excel rounds long numeric IDs. Never query a rounded identifier.
                if not cwid.isdecimal() or len(cwid) > 15:
                    raise ValueError(f"Paste the original CWID as text in A{row}.")
                if re.fullmatch(r"0+", cell.number_format):
                    cwid = cwid.zfill(len(cell.number_format))
            if not cwid:
                continue
            if not requests and cwid.casefold() in {"cwid", "id", "student id", "banner id"}:
                continue
            if not CWID.fullmatch(cwid):
                raise ValueError(f"Check A{row}. Use only letters, digits, underscores or hyphens.")
            requests[row] = cwid
    finally:
        book.close()
    if not requests:
        raise ValueError("No CWIDs found in column A of the first worksheet.")
    return requests


def _checked_batch(frame: pd.DataFrame, batch: list[str]) -> dict[str, Activity]:
    # An unmatched CWID has an explicit result too. Never interpret a capped
    # response as an account without transactions.
    if (
        frame.attrs.get("rows_truncated") or len(frame) != len(batch)
        or not frame.columns.is_unique or set(frame["cwid"]) != set(batch)
    ):
        raise ValueError("Incomplete or unexpected activity results.")
    results = {}
    for row in frame.itertuples(index=False):
        latest = None if pd.isna(row.transaction_date) else parse_date(row.transaction_date)
        if (row.lookup_status in {"Date found", "Some dates missing"}) != (latest is not None):
            raise ValueError("Inconsistent transaction date and lookup status.")
        results[row.cwid] = Activity(
            latest, row.lookup_status, text(row.tran_number), text(row.detail_code), text(row.transaction_type)
        )
    return results


def lookup_activity(
    client: InsightsClient, requests: dict[int, str], progress: ProgressReporter,
    cancellation: CancellationToken | None = None,
) -> dict[str, Activity]:
    ids = list(dict.fromkeys(requests.values()))
    template = QUERY.read_text(encoding="utf-8")
    results = {}
    for start in range(0, len(ids), BATCH_SIZE):
        if cancellation:
            cancellation.check()
        progress.report("Checking transaction dates", completed=start, total=len(ids))
        batch = ids[start:start + BATCH_SIZE]
        # Native Insights SQL has no bind parameters. Only allow literal-safe IDs.
        if not all(CWID.fullmatch(cwid) for cwid in batch):
            raise ValueError("Invalid CWID in lookup.")
        values = ", ".join(f"('{cwid}')" for cwid in batch)
        frame = client.run_sql(template.replace("__CWID_VALUES__", values))
        results.update(_checked_batch(frame, batch))
    progress.report("Checked transaction dates", completed=len(ids), total=len(ids))
    return results


def activity_workbook(
    requests: dict[int, str], results: dict[str, Activity], environment: str, run_date: date,
) -> Workbook:
    rows = []
    for row, cwid in requests.items():
        activity = results[cwid]
        days = (run_date - activity.latest).days if activity.latest else None
        rows.append([
            cwid, activity.latest, days, activity.status, activity.transaction_type,
            activity.detail_code, activity.number, row, run_date, environment,
        ])

    book = Workbook()
    book.remove(book.active)
    write_table_sheet(
        book, sheet_name="Latest Activity", table_name="LatestActivity",
        headers=["CWID", "Latest Transaction Date", "Days Since", "Lookup Status", "Type",
                 "Detail Code", "Transaction No.", "Source Row", "Run Date", "Insights"],
        rows=rows, count_headers={"Days Since"},
    )
    sheet = book["Latest Activity"]
    sheet.freeze_panes = "B2"
    for cells in sheet.iter_rows(min_row=2):
        for index in (1, 8):
            cells[index].number_format = "mm/dd/yyyy"
        for cell in cells:
            if cell.data_type in {"f", "e"}:
                cell.data_type = "s"
    for column, width in {"B": 30, "C": 16, "D": 28, "E": 15, "F": 18, "G": 22,
                          "H": 17, "I": 17, "J": 15}.items():
        sheet.column_dimensions[column].width = width
    return book
