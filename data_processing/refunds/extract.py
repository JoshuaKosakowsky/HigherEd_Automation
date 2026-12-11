from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
from typing import Protocol
from time import perf_counter, sleep

from shared.cancellation import CancellationToken
from shared.insights.client import InsightsAPIError
from shared.progress import ProgressReporter
from shared.workflow_errors import WorkflowUserError

import pandas as pd

from .terms import validate_term


CWID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,30}$")
QUERY_DIRECTORY = Path(__file__).resolve().parents[2] / "query" / "AR" / "refunds"
TEMPLATE_TOKENS = {
    "__STUDENT_ADDRESS_SQL__",
    "__NON_ALLOWABLE_DETAIL_CODES_SQL__",
    "__REFUND_SCOPE_SQL__",
    "__BATCH_COUNT__",
    "__BATCH_INDEX__",
    "__RUN_DATE__",
    "__TARGET_TERM_OVERRIDE__",
    "__CWID_FILTER__",
    "__PIDM_FILTER__",
    "__IDENTITY_PIDM_FILTER__",
    "__TRANSACTION_FILTER__",
}
MAX_SUBDIVISION_DEPTH = 64
QUERY_RETRY_DELAYS = (2.0, 5.0)
TRANSIENT_HTTP_STATUSES = {429, 502, 503, 504}
PARTITION_COLUMNS = {
    "extract_partition_row_count", "extract_pidm_min", "extract_pidm_max",
    "extract_tran_min", "extract_tran_max",
}


class RefundExtractError(WorkflowUserError):
    """A safe-to-display extraction error; no account identifiers are included."""


class TruncatedRefundExtractError(RefundExtractError):
    def __init__(self, label: str, location: str, expected: int, received: int) -> None:
        self.expected = expected
        self.received = received
        super().__init__(
            f"Insights truncated {label} {location}: expected {expected:,} rows "
            f"but received {received:,}. No incomplete result was accepted. "
            "For manual downloads, export the complete result; for SQL runs, "
            "review the extraction log or contact the automation administrator."
        )


class SQLClient(Protocol):
    def run_sql(self, sql: str) -> pd.DataFrame: ...


@dataclass(frozen=True)
class ExtractSettings:
    target_term: str
    batch_count: int
    extract_directory: Path
    cwid: str | None = None
    resume: bool = False
    run_date: date = field(default_factory=date.today)

    def __post_init__(self) -> None:
        validate_term(self.target_term)
        if self.batch_count <= 0:
            raise ValueError("Batch count must be a positive integer.")
        if self.cwid is not None and not CWID_PATTERN.fullmatch(self.cwid.strip()):
            raise ValueError("CWID may contain only letters, digits, underscores, and hyphens.")


def _range_filter(column: str, bounds: tuple[int | None, int | None]) -> str:
    low, high = bounds
    if any(value is not None and type(value) is not int for value in bounds):
        raise ValueError("Extraction ranges must use integer boundaries.")
    if low is not None and high is not None and low > high:
        raise ValueError("Extraction range boundaries are reversed.")
    parts = []
    if low is not None:
        parts.append(f"{column} >= {low}")
    if high is not None:
        parts.append(f"{column} <= {high}")
    return " AND ".join(parts) or "TRUE"


def _without_sql_header(sql: str) -> str:
    return re.sub(r"\A\s*/\*.*?\*/\s*", "", sql, count=1, flags=re.DOTALL)


def _scope_sql(settings: ExtractSettings, pidm_range: tuple[int | None, int | None]) -> str:
    # Settings validate literals before native SQL is sent to Insights.
    scope = (QUERY_DIRECTORY / "refund_scope.sql").read_text(encoding="utf-8")
    return (
        _without_sql_header(scope)
        .replace("__RUN_DATE__", f"DATE '{settings.run_date.isoformat()}'")
        .replace("__TARGET_TERM_OVERRIDE__", f"'{settings.target_term}'")
        .replace("__CWID_FILTER__", f"'{settings.cwid.strip()}'" if settings.cwid else "NULL")
        .replace("__PIDM_FILTER__", _range_filter("t.tbraccd_pidm", pidm_range))
        .replace("__IDENTITY_PIDM_FILTER__", _range_filter("i.spriden_pidm", pidm_range))
    )


def _policy_sql(filename: str, label: str, annotate: bool) -> str:
    source = (QUERY_DIRECTORY / filename).read_text(encoding="utf-8").strip()
    if annotate:
        return f"/* BEGIN GENERATED {label} */\n{source}\n/* END GENERATED {label} */"
    return _without_sql_header(source)


def render_non_allowable_policy_sql(sql: str, *, annotate: bool = True) -> str:
    """Expand the maintained Banner snapshot in templates or generated SQL."""
    policy = _policy_sql("refund_non_allowable_detail_codes.sql", "NON-ALLOWABLE CODES", annotate)
    # Mark generated copies so one command can refresh the runnable SQL too.
    pattern = (
        r"(?P<indent>^[ \t]*)(?:__NON_ALLOWABLE_DETAIL_CODES_SQL__|"
        r"/\* BEGIN GENERATED NON-ALLOWABLE CODES \*/.*?"
        r"/\* END GENERATED NON-ALLOWABLE CODES \*/)"
    )

    def replace_policy(match: re.Match[str]) -> str:
        return "\n".join(match["indent"] + line for line in policy.splitlines())

    return re.sub(pattern, replace_policy, sql, flags=re.MULTILINE | re.DOTALL)


def render_manual_extract_sql(template: str) -> str:
    """Generate standalone website SQL from the same scope used by API batches."""
    scope = (
        (QUERY_DIRECTORY / "refund_scope.sql").read_text(encoding="utf-8")
        .replace("__RUN_DATE__", "CURRENT_DATE")
        .replace("__TARGET_TERM_OVERRIDE__", "NULL")
        .replace("__CWID_FILTER__", "NULL")
        .replace("__BATCH_COUNT__", "1")
        .replace("__BATCH_INDEX__", "0")
        .replace("__PIDM_FILTER__", "TRUE")
        .replace("__IDENTITY_PIDM_FILTER__", "TRUE")
    )
    header = (
        "/* MANUAL WEBSITE EXPORT: download the complete result as XLSX or CSV.\n"
        "Use identical run_date, target_term_override and cwid_filter in both exports.\n"
        "Defaults: today's term, entire candidate population. Never commit a CWID.\n"
        "Generated from the extract template, refund_scope.sql and shared refund policies.\n"
        "Regenerate with: python -m data_processing.refunds.extract */\n"
    )
    # The template's API-only introduction is misleading in a runnable export.
    body = _without_sql_header(template)
    return render_student_address_sql(render_non_allowable_policy_sql(
        header + body.replace("__REFUND_SCOPE_SQL__", scope).replace("__TRANSACTION_FILTER__", "TRUE")
    ))


def render_student_address_sql(sql: str, *, annotate: bool = True) -> str:
    """Keep the extract and standalone report on the same address-selection rule."""
    source = _policy_sql("refund_student_addresses.sql", "STUDENT ADDRESSES", annotate)
    return re.sub(
        r"__STUDENT_ADDRESS_SQL__|/\* BEGIN GENERATED STUDENT ADDRESSES \*/.*?"
        r"/\* END GENERATED STUDENT ADDRESSES \*/",
        lambda _: source, sql, flags=re.DOTALL,
    )


def render_extract_sql(
    template: str, settings: ExtractSettings, batch_index: int, *,
    pidm_range: tuple[int | None, int | None] = (None, None),
    transaction_range: tuple[int | None, int | None] = (None, None),
) -> str:
    """Render one validated extraction batch from a repository SQL template."""
    if not 0 <= batch_index < settings.batch_count:
        raise ValueError("Batch index is outside the configured batch count.")
    rendered = (
        _without_sql_header(template)
        .replace("__REFUND_SCOPE_SQL__", _scope_sql(settings, pidm_range))
        .replace("__BATCH_COUNT__", str(settings.batch_count))
        .replace("__BATCH_INDEX__", str(batch_index))
        .replace("__PIDM_FILTER__", _range_filter("t.tbraccd_pidm", pidm_range))
        .replace("__IDENTITY_PIDM_FILTER__", _range_filter("i.spriden_pidm", pidm_range))
        .replace("__TRANSACTION_FILTER__", _range_filter("t.tbraccd_tran_number", transaction_range))
    )
    # Source headers document the files. The API only needs their SQL bodies.
    rendered = render_non_allowable_policy_sql(rendered, annotate=False)
    rendered = render_student_address_sql(rendered, annotate=False)
    unresolved = sorted(token for token in TEMPLATE_TOKENS if token in rendered)
    if unresolved:
        raise ValueError(f"Unresolved SQL template tokens: {', '.join(unresolved)}")
    return rendered


def _read_cached(path: Path) -> pd.DataFrame:
    return pd.read_csv(
        path,
        dtype={
            "term_code": "string",
            "aidy_code": "string",
            "detail_code": "string",
            "priority": "string",
            "category_code": "string",
            "title_iv_ind": "string",
            "non_allowable_charge_ind": "string",
            "cwid": "string",
            "plus_auth_aidy_code": "string",
            "plus_to_student": "string",
            "sponsor_names": "string",
            "sponsor_ids": "string",
            "contract_numbers": "string",
            "sponsor_attachment_term": "string",
            "student_address_type": "string",
            "student_address_line1": "string",
            "student_address_line2": "string",
            "student_address_line3": "string",
            "student_address_city": "string",
            "student_address_state": "string",
            "student_address_zip": "string",
            "student_address_nation": "string",
            "student_address_review": "string",
        },
    )


def _write_atomic(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    frame.to_csv(temporary, index=False)
    temporary.replace(path)


def normalize_refund_columns(frame: pd.DataFrame) -> pd.DataFrame:
    result = frame.copy()
    result.columns = [
        re.sub(r"[^a-z0-9]+", "_", str(column).strip().lower()).strip("_")
        for column in result.columns
    ]
    return result


def _row_count(frame: pd.DataFrame, column: str) -> int:
    if column not in frame:
        raise ValueError(f"Insights result did not return its {column} guard.")
    if frame.empty:
        return 0
    values = pd.to_numeric(frame[column], errors="coerce")
    value = values.iloc[0]
    if pd.isna(value) or value < 0 or value % 1 or not values.eq(value).all():
        raise ValueError(f"Insights result returned an invalid {column} guard.")
    return int(value)


def _validate_complete_result(
    frame: pd.DataFrame,
    label: str,
    batch_index: int | None,
) -> pd.DataFrame:
    result = normalize_refund_columns(frame)
    location = (
        f"batch {batch_index + 1}"
        if batch_index is not None
        else "download"
    )
    if "extract_row_count" not in result.columns:
        raise ValueError(f"{label} {location} did not return its row-count guard.")
    if not result.empty:
        expected = _row_count(result, "extract_row_count")
        if expected != len(result):
            if expected < len(result):
                raise RefundExtractError(f"Insights returned more {label} rows than its count guard.")
            raise TruncatedRefundExtractError(label, location, expected, len(result))
    return result.drop(columns=["extract_row_count"])


def _render_partition_sql(sql: str, label: str) -> str:
    """Add range guards to an already filtered extraction query."""
    transaction_bounds = (
        "MIN(source.tran_number) OVER () AS extract_tran_min,\n"
        "    MAX(source.tran_number) OVER () AS extract_tran_max,\n"
        if label == "transactions" else ""
    )
    order = "source.pidm, source.tran_number" if label == "transactions" else "source.pidm"
    return (
        "WITH refund_extract_source AS MATERIALIZED (\n"
        + sql.rstrip().removesuffix(";")
        + "\n)\nSELECT\n"
        "    COUNT(*) OVER () AS extract_partition_row_count,\n"
        "    MIN(source.pidm) OVER () AS extract_pidm_min,\n"
        "    MAX(source.pidm) OVER () AS extract_pidm_max,\n"
        f"    {transaction_bounds}source.*\n"
        "FROM refund_extract_source source\n"
        f"ORDER BY {order};"
    )


def _wait_for_query_retry(seconds: float, cancellation: CancellationToken | None) -> None:
    deadline = perf_counter() + seconds
    while True:
        if cancellation:
            cancellation.check()
        remaining = deadline - perf_counter()
        if remaining <= 0:
            return
        sleep(min(0.1, remaining))


def _run_partition_query(
    client: SQLClient, sql: str, label: str, location: str,
    *, cancellation: CancellationToken | None,
    progress: Callable[[str], None] | None,
) -> pd.DataFrame:
    # Retry only these read-only extracts, not authentication or arbitrary SQL.
    for attempt in range(len(QUERY_RETRY_DELAYS) + 1):
        if cancellation:
            cancellation.check()
        try:
            return client.run_sql(sql)
        except InsightsAPIError as error:
            if cancellation:
                cancellation.check()
            transient = error.code in {"connection", "timeout"} or (
                error.code == "http" and error.status_code in TRANSIENT_HTTP_STATUSES
            )
            if not transient:
                raise
            reason = f"HTTP {error.status_code}" if error.code == "http" else error.code
            if attempt == len(QUERY_RETRY_DELAYS):
                raise RefundExtractError(
                    f"Insights {reason} failure for {label} batch/partition {location} "
                    f"after {attempt + 1} attempts. No incomplete batch was saved. "
                    "Completed batches remain available for a compatible resumed run."
                ) from None
            delay = QUERY_RETRY_DELAYS[attempt]
            if progress:
                progress(
                    f"Insights {reason} failure for {label} batch/partition {location}; "
                    f"retrying the same query in {delay:g}s "
                    f"(attempt {attempt + 2}/{len(QUERY_RETRY_DELAYS) + 1})."
                )
            _wait_for_query_retry(delay, cancellation)
    raise AssertionError("Query retry loop ended without a result or error.")


def _complete_partition(
    client: SQLClient, template: str, label: str, batch_index: int,
    *, settings: ExtractSettings, depth: int = 0,
    pidm_range: tuple[int | None, int | None] = (None, None),
    transaction_range: tuple[int | None, int | None] = (None, None),
    location: str | None = None, cancellation: CancellationToken | None = None,
    progress: Callable[[str], None] | None = None,
    progress_reporter: ProgressReporter | None = None,
) -> pd.DataFrame:
    """Bisect disjoint integer ranges until each result passes the count guard."""
    location = location or str(batch_index + 1)
    if cancellation:
        cancellation.check()
    sql = render_extract_sql(
        template, settings, batch_index, pidm_range=pidm_range,
        transaction_range=transaction_range,
    )
    started = perf_counter()
    if progress_reporter:
        progress_reporter.report(
            f"Extracting refund {label} — batch/partition {location}",
            completed=batch_index * 2 + (label == "context"), total=settings.batch_count * 2,
        )
    raw = normalize_refund_columns(_run_partition_query(
        client, _render_partition_sql(sql, label), label, location,
        cancellation=cancellation, progress=progress,
    ))
    if progress:
        progress(f"{label.capitalize()} batch {location} query returned {len(raw):,} rows in {perf_counter() - started:.1f}s.")
    if cancellation:
        cancellation.check()
    required = PARTITION_COLUMNS if label == "transactions" else PARTITION_COLUMNS - {
        "extract_tran_min", "extract_tran_max",
    }
    if not required.issubset(raw.columns):
        raise ValueError("Insights result lacks automatic-subdivision count or range guards.")
    expected = _row_count(raw, "extract_partition_row_count")
    source_count = _row_count(raw, "extract_row_count")
    if expected != source_count:
        raise RefundExtractError(
            f"Insights returned conflicting {label} row-count guards. "
            "No incomplete batch was saved."
        )
    frame = raw.drop(columns=list(PARTITION_COLUMNS & set(raw.columns)))
    frame["extract_row_count"] = raw["extract_partition_row_count"]
    try:
        complete = _validate_complete_result(frame, label, batch_index)
    except TruncatedRefundExtractError:
        if progress:
            progress(
                f"{label.capitalize()} batch {location} expected {expected:,} rows "
                f"but received {len(raw):,}; subdividing."
            )
        if depth >= MAX_SUBDIVISION_DEPTH:
            raise RefundExtractError(
                f"Automatic subdivision reached its safety limit for {label} batch {location}. "
                "No incomplete batch was saved. Contact the automation administrator."
            ) from None
        for column, low_name, high_name in (
            ("pidm", "extract_pidm_min", "extract_pidm_max"),
            ("tran_number", "extract_tran_min", "extract_tran_max"),
        ):
            if low_name not in raw:
                continue
            low, high = raw[low_name].iloc[0], raw[high_name].iloc[0]
            if pd.isna(low) or pd.isna(high) or low % 1 or high % 1:
                raise RefundExtractError(
                    f"Insights returned invalid subdivision ranges for {label} batch {location}. "
                    "No incomplete batch was saved."
                ) from None
            if low < high:
                midpoint = (int(low) + int(high)) // 2
                break
        else:
            raise RefundExtractError(
                f"Insights still truncates the smallest {label} partition in batch {location}. "
                "A single account or transaction cannot be subdivided further. "
                "No incomplete batch was saved. Contact the automation administrator."
            ) from None
        bounds = pidm_range if column == "pidm" else transaction_range
        parts = []
        for child, child_bounds in ((1, (bounds[0], midpoint)), (2, (midpoint + 1, bounds[1]))):
            parts.append(_complete_partition(
                client, template, label, batch_index, settings=settings,
                pidm_range=child_bounds if column == "pidm" else pidm_range,
                transaction_range=child_bounds if column == "tran_number" else transaction_range,
                depth=depth + 1, location=f"{location}.{child}", progress=progress,
                cancellation=cancellation,
                progress_reporter=progress_reporter,
            ))
        combined = pd.concat(parts, ignore_index=True)
        if len(combined) != expected:
            raise RefundExtractError(
                f"Recombined {label} batch {location} has {len(combined):,} rows; "
                f"expected {expected:,}. No incomplete batch was saved. "
                "Start a fresh extraction."
            ) from None
        return combined
    if progress:
        progress(f"{label.capitalize()} batch {location} complete: {len(complete):,} rows.")
    return complete


def _manifest_values(settings: ExtractSettings) -> dict[str, object]:
    return {
        "format_version": 9,
        "student_address_policy_sha256": sha256(
            (QUERY_DIRECTORY / "refund_student_addresses.sql").read_bytes()
        ).hexdigest(),
        "non_allowable_policy_sha256": sha256(
            (QUERY_DIRECTORY / "refund_non_allowable_detail_codes.sql").read_bytes()
        ).hexdigest(),
        "target_term": settings.target_term,
        "batch_count": settings.batch_count,
        "cwid": settings.cwid,
        "run_date": settings.run_date.isoformat(),
    }


def _prepare_manifest(settings: ExtractSettings) -> None:
    settings.extract_directory.mkdir(parents=True, exist_ok=True)
    path = settings.extract_directory / "extract_manifest.json"
    expected = _manifest_values(settings)
    if settings.resume and path.exists():
        actual = json.loads(path.read_text(encoding="utf-8"))
        if actual != expected:
            raise ValueError(
                "The existing extract manifest does not match this run. "
                "Use a different --extract-dir or remove --resume."
            )
        return
    path.write_text(json.dumps(expected, indent=2) + "\n", encoding="utf-8")


def extract_refund_data(
    client: SQLClient,
    settings: ExtractSettings,
    *,
    transaction_template_path: Path,
    context_template_path: Path,
    progress: Callable[[str], None] | None = None,
    cancellation: CancellationToken | None = None,
    progress_reporter: ProgressReporter | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Run or resume every flat Insights extraction batch."""
    _prepare_manifest(settings)
    transaction_template = transaction_template_path.read_text(encoding="utf-8")
    context_template = context_template_path.read_text(encoding="utf-8")
    transaction_frames: list[pd.DataFrame] = []
    context_frames: list[pd.DataFrame] = []

    for batch_index in range(settings.batch_count):
        for label, template, frames in (
            ("transactions", transaction_template, transaction_frames),
            ("context", context_template, context_frames),
        ):
            if cancellation:
                cancellation.check()
            path = settings.extract_directory / f"{label}_{batch_index:03d}.csv"
            if settings.resume and path.exists():
                if progress_reporter:
                    progress_reporter.report(f"Reading cached refund {label} batch {batch_index + 1}")
                frame = _read_cached(path)
                source = "cache"
            else:
                if progress:
                    progress(f"Extracting {label} batch {batch_index + 1}/{settings.batch_count}...")
                frame = _complete_partition(
                    client, template, label, batch_index, settings=settings,
                    progress=progress, cancellation=cancellation,
                    progress_reporter=progress_reporter,
                )
                if cancellation:
                    cancellation.check()
                _write_atomic(frame, path)
                source = "Insights"
            frames.append(frame)
            if progress_reporter:
                progress_reporter.report(
                    "Extracting refund data — complete batches",
                    completed=batch_index * 2 + 1 + (label == "context"),
                    total=settings.batch_count * 2,
                )
            if progress:
                progress(
                    f"Loaded {len(frame):,} {label} rows for batch "
                    f"{batch_index + 1}/{settings.batch_count} from {source}."
                )

    transactions = pd.concat(transaction_frames, ignore_index=True) if transaction_frames else pd.DataFrame()
    context = pd.concat(context_frames, ignore_index=True) if context_frames else pd.DataFrame()
    return transactions, context


def read_refund_extracts(settings: ExtractSettings) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Load a complete cached extraction without contacting Insights."""
    manifest_path = settings.extract_directory / "extract_manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"Refund extract manifest was not found: {manifest_path}")
    actual = json.loads(manifest_path.read_text(encoding="utf-8"))
    if actual != _manifest_values(settings):
        raise ValueError("The extract manifest does not match the requested offline run.")
    transaction_frames = []
    context_frames = []
    for batch_index in range(settings.batch_count):
        for label, frames in (("transactions", transaction_frames), ("context", context_frames)):
            path = settings.extract_directory / f"{label}_{batch_index:03d}.csv"
            if not path.exists():
                raise FileNotFoundError(f"Cached refund extract is incomplete: {path}")
            frames.append(_read_cached(path))
    return pd.concat(transaction_frames, ignore_index=True), pd.concat(context_frames, ignore_index=True)


def regenerate_refund_sql() -> None:
    """Refresh checked-in website queries after a scope, template or policy edit."""
    for name in ("transactions", "context"):
        template = (QUERY_DIRECTORY / f"refund_{name}_extract.sql").read_text(encoding="utf-8")
        (QUERY_DIRECTORY / f"refund_{name}_manual.sql").write_text(
            render_manual_extract_sql(template), encoding="utf-8"
        )
    standalone = QUERY_DIRECTORY / "Refunds.sql"
    standalone.write_text(
        render_student_address_sql(render_non_allowable_policy_sql(
            standalone.read_text(encoding="utf-8")
        )), encoding="utf-8"
    )


if __name__ == "__main__":
    regenerate_refund_sql()
