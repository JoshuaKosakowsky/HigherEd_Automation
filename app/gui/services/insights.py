"""Small GUI adapter for department-configured Insights connections."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pandas as pd

from app.gui.models import WorkflowContext, WorkflowResult
from app.gui.services.access import (
    AccessConfigurationError, get_current_login, load_access_configuration,
)
from data_processing.sfra import write_gjrpsim_csv
from shared.insights.auth import InsightsAuthenticationError
from shared.insights.all_date_activity import extract_all_date_activity
from shared.insights.banner_activity import (
    BannerActivityParameters, BannerDetailCodeParameters, extract_banner_activity,
)
from shared.insights.browser_auth import InsightsBrowserAuthenticationError
from shared.insights.client import InsightsAPIError, InsightsClient
from shared.insights.config import InsightsConfigurationError, load_department_profiles
from shared.insights.query_catalog import InsightsQuery, get_query
from shared.insights.paged_report import extract_ordered_report, extract_paged_report
from shared.insights.report_results import (
    InsightsReportResultError, checked_report_result, prepare_excel_dates as _prepare_excel_dates,
)
from shared.insights.session_auth import (
    InsightsSessionError, build_authenticated_client, clear_cached_session,
)
from shared.insights.session_cache import DailyInsightsSessionCache, InsightsCredentialError
from shared.mines_paths import get_shared_gui_access_path
from shared.progress import ProgressReporter
from shared.workflow_errors import WorkflowUserError
from shared.workflow_logging import report_log_context


CONNECTION_SQL = Path(__file__).resolve().parents[3] / "query/insights_testing/connection_check.sql"
EXCEL_MAX_DATA_ROWS = 1_048_575


def _login_required() -> str:
    raise InsightsSessionError("Sign-in is required. Click Connect and sign in.")


def _read_report(
    client: InsightsClient, query: InsightsQuery, sql: str, progress: ProgressReporter | None,
) -> pd.DataFrame:
    """Use native completeness checks when available, adding them for plain SQL."""
    count = query.result_count_column
    if count is None:
        return extract_ordered_report(client, sql, order_by=query.page_order, progress=progress)
    if query.paged_report:
        result = extract_paged_report(client, sql, count_column=count, progress=progress)
        return checked_report_result(result, count)

    result = client.run_sql(sql) if query.term_variable else client.run_sql_file(query.sql_path)
    try:
        return checked_report_result(result, count)
    except InsightsReportResultError as error:
        if error.reason != "incomplete":
            raise
        # Restart at row one so every page uses the same ordering for ties.
        return extract_ordered_report(
            client, sql, order_by=query.page_order, count_column=count,
            expected_rows=error.expected_rows, progress=progress,
        )


def _export_query(dataframe: pd.DataFrame, output_path: Path) -> None:
    """Write a complete workbook at the selected location without replacing a file."""
    if output_path.suffix.lower() != ".xlsx" or not output_path.is_absolute():
        raise InsightsConfigurationError("Choose an absolute .xlsx output path.")
    if not output_path.parent.is_dir():
        raise InsightsConfigurationError("The selected output folder does not exist.")
    if output_path.exists():
        raise InsightsConfigurationError("That workbook already exists. Choose a new filename.")
    if len(dataframe) > EXCEL_MAX_DATA_ROWS:
        raise InsightsConfigurationError(
            "The query returned too many rows for one Excel sheet. Narrow the query before exporting."
        )
    export = _prepare_excel_dates(dataframe)

    temporary_path = None
    created_destination = False
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".insights-query-", suffix=".xlsx", dir=output_path.parent,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        export.to_excel(temporary_path, index=False)
        # Exclusive creation protects an existing workbook if the destination
        # appeared while the query or Excel writer was running.
        with output_path.open("xb") as destination:
            created_destination = True
            with temporary_path.open("rb") as source:
                shutil.copyfileobj(source, destination)
    except Exception:
        if created_destination:
            output_path.unlink(missing_ok=True)
        raise
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def run_insights_connection(context: WorkflowContext) -> WorkflowResult:
    """Keep credentials/results out of the GUI's general traceback logger."""
    try:
        if context.mode is None:
            raise InsightsConfigurationError("Choose TEST or PROD explicitly.")
        profile = load_department_profiles()[context.mode.value]
        if profile is None:
            return WorkflowResult(False, "This environment is not configured for the department yet.")
        settings = profile.settings
        action = context.parameters.get("action")
        if action not in {"connect", "reconnect", "check", "logout", "query_export"}:
            raise InsightsConfigurationError("Unknown connection action.")
        if action == "logout":
            removed = clear_cached_session(settings)
            return WorkflowResult(True, (
                f"{settings.environment}: cached API session revoked and removed."
                if removed else f"{settings.environment}: no cached session was found."
            ) + " Your MyMines browser sign-in is separate.")
        if action == "check":
            cached = DailyInsightsSessionCache(settings).load()
            if not cached or not cached.matches(settings) or not cached.is_valid():
                _login_required()
        output_path = None
        gjrpsim_directory = None
        if action == "query_export":
            selected_query = context.parameters.get("query_id")
            if not isinstance(selected_query, str):
                raise InsightsConfigurationError("Select an available Insights query.")
            try:
                query = get_query(selected_query)
            except ValueError:
                raise InsightsConfigurationError("Select an available Insights query.") from None
            if query.administrator_only:
                policy = load_access_configuration(get_shared_gui_access_path())
                if not policy.is_administrator(get_current_login()):
                    raise InsightsConfigurationError("Only an administrator can run this report in the app.")
            term_code = context.parameters.get("term_code")
            if term_code is not None and not isinstance(term_code, str):
                raise InsightsConfigurationError("Enter a valid Banner term.")
            try:
                activity = None
                detail_codes = None
                if query.requires_activity_parameters:
                    activity = BannerActivityParameters.from_inputs(
                        context.parameters.get("start_date"),
                        context.parameters.get("end_date"),
                        context.parameters.get("detail_codes"),
                    )
                if query.default_detail_codes:
                    if context.parameters.get("start_date") is not None or context.parameters.get("end_date") is not None:
                        raise ValueError("This all-date report does not take feed dates.")
                    detail_codes = BannerDetailCodeParameters.from_inputs(
                        context.parameters.get("detail_codes", ", ".join(query.default_detail_codes)),
                    )
                rendered_sql = query.render_sql(
                    term_code, activity=activity, detail_codes=detail_codes,
                    hold_cutoff=context.parameters.get("hold_cutoff"),
                )
            except ValueError as error:
                raise InsightsConfigurationError(str(error)) from None
            if "gjrpsim_directory" in context.parameters:
                if query.query_id != "sfra_eligible_students" or "output_path" in context.parameters:
                    raise InsightsConfigurationError("Choose the SFRA report and a single CSV destination.")
                if settings.environment != context.mode.value:
                    raise InsightsConfigurationError("The SFRA connection does not match the selected environment.")
                folder = context.parameters["gjrpsim_directory"]
                if not isinstance(folder, (str, Path)) or not Path(folder).is_absolute() or not Path(folder).is_dir():
                    raise InsightsConfigurationError("Choose an existing folder for the GJRPSIM CSV.")
                gjrpsim_directory = Path(folder)
            else:
                selected_path = context.parameters.get("output_path")
                if not isinstance(selected_path, (str, Path)):
                    raise InsightsConfigurationError("Choose an Excel output file.")
                output_path = Path(selected_path)
                if output_path.suffix.lower() != ".xlsx" or not output_path.is_absolute():
                    raise InsightsConfigurationError("Choose an absolute .xlsx output path.")
                if output_path.exists():
                    raise InsightsConfigurationError("That workbook already exists. Choose a new filename.")
        client, method = build_authenticated_client(
            settings,
            browser="chrome",
            force_login=action == "reconnect",
            acquire_session=_login_required if action == "check" else None,
            experience_url=profile.experience_url,
            use_saved_mines_login=True,
        )
        report_name = query.title if action == "query_export" else "Insights connection check"
        with client, report_log_context(report_name):
            if action == "query_export":
                if activity is not None:
                    result = extract_banner_activity(
                        client, activity, sql_template=query.sql_path.read_text(encoding="utf-8"),
                    )
                elif detail_codes is not None:
                    result = extract_all_date_activity(
                        client, detail_codes, sql_template=query.sql_path.read_text(encoding='utf-8'),
                    )
                else:
                    result = _read_report(client, query, rendered_sql, context.progress)
                if query.include_environment:
                    result.insert(0, "Environment", settings.environment)
                if gjrpsim_directory is not None:
                    if result.empty:
                        return WorkflowResult(True, f"{settings.environment}: no eligible students. No CSV created.")
                    try:
                        csv_path = write_gjrpsim_csv(result, gjrpsim_directory, settings.environment)
                    except FileExistsError:
                        return WorkflowResult(False, "GJRPSIM filename already exists. No file was replaced.")
                    except (OSError, ValueError):
                        return WorkflowResult(False, "Could not save the GJRPSIM CSV. Check the selected folder.")
                    return WorkflowResult(
                        True, f"{settings.environment}: saved {len(result):,} students locally. "
                        f"No Banner changes. CSV: {csv_path}", output_path=csv_path,
                    )
                _export_query(result, output_path)
                return WorkflowResult(
                    True,
                    f"{settings.environment}: exported {len(result):,} rows from {query.title}. "
                    f"Workbook: {output_path}",
                    output_path=output_path,
                )
            principal = client.get_current_user()
            result = client.run_sql_file(CONNECTION_SQL)
            if principal.id is None or result.shape != (1, 1) or result.iloc[0, 0] != 1:
                raise InsightsAPIError("The connection check did not return the expected result.")
        return WorkflowResult(True, (
            f"{settings.environment} verified — account ID {principal.id}; {method}. "
            "SELECT 1 succeeded. No student data queried or saved. "
            "Sign-in may be needed tomorrow or earlier if the server expires your session."
        ))
    except (
        AccessConfigurationError, WorkflowUserError,
        InsightsAuthenticationError, InsightsBrowserAuthenticationError,
        InsightsAPIError, InsightsConfigurationError, InsightsSessionError,
        InsightsCredentialError,
    ) as error:
        return WorkflowResult(False, str(error))
    except (OSError, ValueError, ImportError):
        return WorkflowResult(
            False,
            "The Excel export could not be saved. Check the destination, close any open workbook, and try again."
        )
    except Exception:
        # Intentional auth boundary: never log an unexpected exception that
        # could contain a credential-bearing browser URL or response body.
        return WorkflowResult(False, "Connection could not be completed. No technical authentication details were logged. Try again or contact the application owner.")
