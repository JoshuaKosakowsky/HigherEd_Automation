"""Read-only, population-limited 1098-T queries against one Insights connection."""

from __future__ import annotations

import re
from collections import defaultdict
from pathlib import Path

import pandas as pd

from data_processing.shared.cwid_upload import cwid_values
from data_processing.tax_1098t.review import Review, review_rows
from shared.cancellation import CancellationToken
from shared.insights.client import InsightsClient
from shared.insights.report_results import InsightsReportResultError, checked_report_result
from shared.progress import ProgressReporter
from shared.workflow_errors import WorkflowUserError

SQL = Path(__file__).resolve().parents[2] / "query/AR/tax_1098t"
BATCH_SIZE = 100
SCHEMA_ERROR = (
    "The 1098-T schema could not be verified. Run validate_1098t_schema.sql in this "
    "Insights environment and check the listed columns and permissions. No workbook was saved."
)
OPTIONAL_FLAGS = {"ttbtaxn_void_ind", "ttbtaxn_test_mode_ind"}


def validate_tax_year(year: int) -> None:
    # The SQL date window also needs January 1 of the following year.
    if type(year) is not int or not 1900 <= year <= 9998:
        raise ValueError("Choose a four-digit tax year.")


def _relation(tables: set[str], name: str) -> str | None:
    # Prefer the app's Banner owner. Never pick between multiple other owners.
    candidates = [table for table in tables if table.endswith("." + name)]
    preferred = "taismgr." + name
    if preferred in candidates:
        return preferred
    return candidates[0] if len(candidates) == 1 else None


def _template(inventory: pd.DataFrame, year: int) -> tuple[str, bool]:
    if inventory.empty or inventory.attrs.get("rows_truncated") or not inventory.columns.is_unique:
        raise WorkflowUserError(SCHEMA_ERROR)
    try:
        inventory = checked_report_result(inventory, "inventory_rows")
    except InsightsReportResultError:
        raise WorkflowUserError(SCHEMA_ERROR) from None

    # The inventory lists every expected column for each owner, including absent ones.
    found = defaultdict(set)
    missing = defaultdict(set)
    for row in inventory.itertuples(index=False):
        if not re.fullmatch(r"[a-z_][a-z0-9_]*", row.table_schema):
            continue
        table = f"{row.table_schema}.{row.table_name}"
        if row.validation_status == "FOUND":
            found[table].add(row.column_name)
        elif row.column_name not in OPTIONAL_FLAGS:
            missing[table].add(row.column_name)

    complete = set(found) - set(missing)
    for table in ("saturn.spriden", "taismgr.tbraccd", "taismgr.tbbdetc"):
        if table not in complete:
            labels = ", ".join(sorted(missing[table])).upper() or table
            raise WorkflowUserError(f"Missing {labels}. {SCHEMA_ERROR}")
    tax = _relation(complete, "ttbtaxn")
    if not tax:
        raise WorkflowUserError(f"Missing or ambiguous TTBTAXN source. {SCHEMA_ERROR}")
    carry = _relation(complete, "ttvxrcn")
    if carry:
        carry_query = (SQL / "carryover.sql").read_text(encoding="utf-8").replace("__CARRY_TABLE__", carry)
    else:
        # Do not equate an unavailable Banner view with a zero carryover.
        carry_query = "SELECT cwid, 0 AS carry_rows, NULL AS unreported FROM accounts WHERE 1 = 0"
    template = (SQL / "reconcile.sql").read_text(encoding="utf-8")
    for marker, field in (("__VOID__", "void_ind"), ("__TEST_MODE__", "test_mode_ind")):
        column = f"ttbtaxn_{field}"
        expression = f"CAST(t.{column} AS text)" if column in found[tax] else "CAST(NULL AS text)"
        template = template.replace(marker, expression)
    template = template.replace("__TAX_TABLE__", tax).replace("__CARRY_QUERY__", carry_query)
    return template.replace("__YEAR__", str(year)).replace("__NEXT__", str(year + 1)), bool(carry)


def lookup(client: InsightsClient, requests: dict[int, str], year: int, progress: ProgressReporter,
           cancellation: CancellationToken | None = None) -> tuple[dict[str, Review], bool]:
    validate_tax_year(year)
    ids = list(dict.fromkeys(requests.values()))
    if cancellation:
        cancellation.check()
    progress.report("Checking Banner tax and transaction fields")
    inventory = client.run_sql((SQL / "validate_1098t_schema.sql").read_text(encoding="utf-8"))
    if cancellation:
        cancellation.check()
    template, carry_available = _template(inventory, year)
    results = {}

    def fetch(batch: list[str]) -> None:
        if cancellation:
            cancellation.check()
        progress.report("Reconciling 1098-T boxes", completed=len(results), total=len(ids))
        frame = client.run_sql(template.replace("__CWID_VALUES__", cwid_values(batch)))
        if cancellation:
            cancellation.check()
        if frame.empty or not frame.columns.is_unique:
            raise ValueError("Missing 1098-T results.")
        capped = frame.attrs.get("rows_truncated")
        if not capped:
            try:
                frame = checked_report_result(frame, "result_rows")
            except InsightsReportResultError as error:
                if error.reason != "incomplete":
                    raise
                capped = True
        if capped:
            if len(batch) == 1:
                raise WorkflowUserError("Insights truncated a single account. No workbook was saved.")
            mid = len(batch) // 2
            fetch(batch[:mid])
            fetch(batch[mid:])
            return
        grouped = defaultdict(list)
        for row in frame.itertuples(index=False):
            grouped[row.cwid].append(row)
        if set(grouped) != set(batch):
            raise ValueError("Missing or unexpected CWIDs.")
        for cwid in batch:
            results[cwid] = review_rows(grouped[cwid], carry_available=carry_available)

    for start in range(0, len(ids), BATCH_SIZE):
        fetch(ids[start:start + BATCH_SIZE])
    progress.report("Reconciled accounts", completed=len(ids), total=len(ids))
    return results, carry_available
