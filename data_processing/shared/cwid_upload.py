"""Column A intake shared by the administrator Insights reviews."""

from __future__ import annotations

import re
from pathlib import Path
from zipfile import BadZipFile

from openpyxl import load_workbook

from data_processing.shared.cwid import clean_cwid

CWID = re.compile(r"[A-Za-z0-9_-]{1,30}")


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


def cwid_values(ids: list[str]) -> str:
    """Native Insights has no bind parameters. Only allow literal-safe IDs."""
    if not ids or not all(CWID.fullmatch(cwid) for cwid in ids):
        raise ValueError("Invalid CWID in lookup.")
    return ", ".join(f"('{cwid}')" for cwid in ids)
