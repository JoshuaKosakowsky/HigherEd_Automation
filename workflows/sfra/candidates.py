"""Read TEST SFRA eligibility and flag active AB holds before changing Banner."""

from datetime import date
from numbers import Integral

import pandas as pd

from data_processing.sfra import _check_student
from shared.insights.client import InsightsAPIError
from shared.insights.config import InsightsConfigurationError, load_department_profiles
from shared.insights.paged_report import ROW_COUNT, extract_paged_report
from shared.insights.query_catalog import get_query
from shared.insights.report_results import checked_report_result
from shared.insights.session_auth import InsightsSessionError, build_authenticated_client
from shared.insights.session_cache import InsightsCredentialError
from shared.workflow_errors import WorkflowUserError


def _login_required() -> str:
    # The SFRA session owns the browser profile. Never start a competing browser.
    raise WorkflowUserError("Connect to TEST Insights before preparing the SFRA review.")


def _validate(rows: pd.DataFrame) -> pd.DataFrame:
    if list(rows.columns) != ["id", "last_name", "active_ab"]:
        raise WorkflowUserError("Unexpected TEST SFRA candidate columns.")
    # Apply the CSV checks to the entire result, including any excluded students.
    seen: set[str] = set()
    for cwid, name, flag in rows.itertuples(index=False, name=None):
        _check_student(cwid, "" if pd.api.types.is_scalar(name) and pd.isna(name) else name, seen)
        if not isinstance(flag, Integral) or flag not in (0, 1):
            raise WorkflowUserError("The TEST SFRA active AB check returned an unknown result.")
    rows["active_ab"] = rows["active_ab"].astype(bool)
    return rows


def load_candidates(*, terms: str, hold_cutoff: str) -> pd.DataFrame:
    """Return one row per candidate, including exclusions, from an existing TEST session."""
    query = get_query("sfra_eligible_students")
    if not isinstance(terms, str):
        raise WorkflowUserError("Enter the Banner term codes for the TEST SFRA report.")
    try:
        eligible = query.render_sql(terms, hold_cutoff=hold_cutoff)
        template = query.sql_path.with_name("validate_active_holds.sql").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        raise WorkflowUserError("Could not read the SFRA query files.") from None
    except ValueError as error:
        raise WorkflowUserError(str(error)) from None
    # Use the same workstation date as SOAHOLD, including across all report pages.
    sql = template.replace("{{eligible_students}}", eligible).replace("{{as_of}}", date.today().isoformat())
    try:
        profiles = load_department_profiles()
        test, prod = profiles["TEST"], profiles.get("PROD")
        if (
            test is None or test.settings.environment != "TEST"
            or (prod is not None and test.settings.base_url == prod.settings.base_url)
        ):
            raise WorkflowUserError("A separate TEST Insights connection is required.")
        client, _ = build_authenticated_client(test.settings, acquire_session=_login_required)
        with client:
            rows = checked_report_result(extract_paged_report(client, sql), ROW_COUNT)
    except (InsightsConfigurationError, InsightsCredentialError, InsightsSessionError, InsightsAPIError):
        raise WorkflowUserError("Could not verify a complete SFRA report. Check the TEST Insights connection.") from None
    return _validate(rows)
