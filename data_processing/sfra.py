"""Prepare SFRA population files and calculate workflow expiration days."""
from __future__ import annotations

import csv
from dataclasses import dataclass, field
from datetime import date, datetime
from io import StringIO
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

import pandas as pd

from data_processing.shared.cwid_upload import CWID
from shared.workflow_errors import WorkflowUserError


_HEADER = ("ID", "Last Name")
# Previously reviewed TEST exports may still have the original eight-digit hex suffix.
_TEST_NAME = re.compile(r"GJRPSIM_TEST_([0-9]{8}_[0-9]{6})(?:_[0-9a-f]{8})?\.csv")


def sfra_expiration_days(start: date, end: date) -> int:
    """Count both calendar dates for the shared SFRA expiration duration."""
    if type(start) is not date or type(end) is not date:
        raise WorkflowUserError("Enter calendar dates for the SFRA start and expiration.")
    if end < start:
        raise WorkflowUserError("The SFRA expiration date cannot precede the start date.")
    return (end - start).days + 1


@dataclass(frozen=True)
class GjrpsimCsv:
    """Use one snapshot for both the upload and subsequent membership check."""

    name: str
    content: bytes = field(repr=False)
    ids: tuple[str, ...] = field(repr=False)

    @property
    def banner_name(self) -> str:
        """Fit both 30-character Banner fields while keeping second precision."""
        match = _TEST_NAME.fullmatch(self.name)
        if not match:
            raise WorkflowUserError("Only a timestamped TEST filename can be sent to Banner.")
        return f"GJRPSIM_{match[1]}.csv"


def _check_student(cwid: str, name: str, seen: set[str]) -> None:
    # Keep the original text, including leading zeros. Never repair IDs.
    if not isinstance(cwid, str) or not CWID.fullmatch(cwid):
        raise WorkflowUserError("Invalid or missing CWID in the SFRA population.")
    if cwid in seen:
        raise WorkflowUserError("Duplicate CWID in the SFRA population.")
    if not isinstance(name, str) or any(char in name for char in "\r\n\0"):
        raise WorkflowUserError("Invalid last name in the SFRA population.")
    seen.add(cwid)


def read_test_csv(path: Path) -> GjrpsimCsv:
    """Require the TEST export filename and exact CSV format before upload."""
    match = _TEST_NAME.fullmatch(path.name)
    if not match:
        raise WorkflowUserError("Select a timestamped GJRPSIM_TEST CSV exported by the app.")
    try:
        datetime.strptime(match[1], "%Y%m%d_%H%M%S")
    except ValueError:
        raise WorkflowUserError("Invalid timestamp in the GJRPSIM_TEST filename.") from None
    try:
        if path.is_symlink() or not path.is_file():
            raise WorkflowUserError("Select the original GJRPSIM_TEST CSV file.")
        content = path.read_bytes()
    except OSError:
        raise WorkflowUserError("Could not read the selected GJRPSIM_TEST CSV.") from None

    ids = []
    seen = set()
    try:
        text = content.decode("utf-8")
        rows = csv.reader(StringIO(text, newline=""), strict=True)
        header = next(rows, None)
        if header != list(_HEADER):
            raise WorkflowUserError("Expected the GJRPSIM CSV header ID,Last Name.")
        # The reader alone accepts nonstandard quoting and mixed line endings.
        canonical = StringIO(newline="")
        writer = csv.writer(canonical, lineterminator="\r\n")
        writer.writerow(_HEADER)
        for row in rows:
            if len(row) != 2 or row == header:
                raise WorkflowUserError("Expected one ID and last name per GJRPSIM CSV row.")
            _check_student(row[0], row[1], seen)
            ids.append(row[0])
            writer.writerow(row)
    except (UnicodeDecodeError, csv.Error):
        raise WorkflowUserError("The GJRPSIM file is not a valid UTF-8 CSV.") from None
    if not ids:
        raise WorkflowUserError("The GJRPSIM CSV contains no students.")
    if canonical.getvalue() != text:
        raise WorkflowUserError("Use the original GJRPSIM CSV with CRLF line endings and unchanged quoting.")
    return GjrpsimCsv(path.name, content, tuple(ids))


def write_gjrpsim_csv(students: pd.DataFrame, directory: Path, environment: str) -> Path:
    """Publish a timestamped CSV without replacing another run."""
    if environment not in {"TEST", "PROD"}:
        raise WorkflowUserError("Choose TEST or PROD for the SFRA export.")
    if not directory.is_absolute() or not directory.is_dir():
        raise WorkflowUserError("Choose an existing folder for the GJRPSIM CSV.")
    if not students.columns.is_unique or not {"id", "last_name"}.issubset(students.columns):
        raise WorkflowUserError("Check the SFRA report columns. No CSV was saved.")
    if students.empty:
        raise WorkflowUserError("No eligible students. No CSV was saved.")

    output = directory / f"GJRPSIM_{environment}_{datetime.now():%Y%m%d_%H%M%S}.csv"
    with TemporaryDirectory(prefix=".sfra-", dir=directory) as staging:
        staged = Path(staging) / "population.tmp"
        with staged.open("x", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream, lineterminator="\r\n")
            writer.writerow(_HEADER)
            seen = set()
            for cwid, name in students[["id", "last_name"]].itertuples(index=False, name=None):
                if pd.isna(name):
                    name = ""
                _check_student(cwid, name, seen)
                writer.writerow((cwid, name))

        try:
            if os.name == "nt":
                staged.rename(output)  # Windows refuses to rename over an existing file.
            else:
                os.link(staged, output)
        except FileExistsError:
            raise WorkflowUserError(
                "A GJRPSIM export already exists for this second in the selected folder. No file was replaced."
            ) from None
    return output
