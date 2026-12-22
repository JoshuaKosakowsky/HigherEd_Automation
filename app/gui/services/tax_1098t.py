"""Administrator-only 1098-T reconciliation in one selected Insights environment."""

from datetime import date
from pathlib import Path

from openpyxl.utils.exceptions import IllegalCharacterError

from app.gui.models import WorkflowContext, WorkflowMode, WorkflowResult
from app.gui.services.access import get_current_login, load_access_configuration
from data_processing.shared.cwid_upload import read_cwids
from data_processing.shared.workbook_output import save_new_workbook, validate_output
from data_processing.tax_1098t.lookup import lookup, validate_tax_year
from data_processing.tax_1098t.review import EXPLAINED, REVIEW
from data_processing.tax_1098t.workbook import review_workbook
from shared.cancellation import WorkflowCancelled
from shared.insights.config import load_department_profiles
from shared.insights.session_auth import build_authenticated_client
from shared.mines_paths import get_shared_gui_access_path
from shared.workflow_errors import WorkflowUserError


def run_tax_1098t(context: WorkflowContext) -> WorkflowResult:
    policy = load_access_configuration(get_shared_gui_access_path())
    if not policy.is_administrator(get_current_login()):
        raise ValueError("Only an administrator can run 1098-T Reconciliation.")
    if not isinstance(context.mode, WorkflowMode):
        raise ValueError("Choose TEST or PROD Insights.")
    if context.cancellation:
        context.cancellation.check()

    year = context.parameters["tax_year"]
    validate_tax_year(year)
    source = Path(context.parameters["cwid_file"])
    output = Path(context.parameters["output_file"])
    validate_output(output, (source,))
    context.progress.report("Reading CWIDs from column A")
    requests = read_cwids(source)
    if context.cancellation:
        context.cancellation.check()

    environment = context.mode.value
    context.progress.report(f"Connecting to {environment} Insights. Complete browser sign-in if prompted.")
    try:
        profile = load_department_profiles()[environment]
        if profile is None:
            raise WorkflowUserError(f"No {environment} Insights profile is available.")
        client, _ = build_authenticated_client(
            profile.settings, browser="chrome", experience_url=profile.experience_url,
            use_saved_mines_login=True,
        )
        with client:
            results, carry_available = lookup(client, requests, year, context.progress, context.cancellation)
    except (WorkflowCancelled, WorkflowUserError):
        raise
    except Exception:
        # Do not propagate SQL, browser URLs, credentials or account data to logs.
        raise WorkflowUserError(
            f"Could not verify a complete {environment} reconciliation. Check Insights access, "
            "the 1098-T schema and transaction totals. No workbook was saved."
        ) from None

    if context.cancellation:
        context.cancellation.check()
    context.progress.report("Saving reconciliation and box details")
    try:
        book = review_workbook(requests, results, year, environment, date.today(), context.cancellation)
    except IllegalCharacterError:
        # The writer's exception includes the offending Banner value.
        raise WorkflowUserError("Banner returned text that Excel cannot store. No workbook was saved.") from None
    save_new_workbook(book, output, cancellation=context.cancellation)
    review = sum(r.status == REVIEW for r in results.values())
    explained = sum(r.status == EXPLAINED for r in results.values())
    warning = "" if carry_available else " Carryover unavailable. Check TTVXRCN in this environment."
    return WorkflowResult(
        True, f"{year} {environment} | {len(results):,} distinct CWIDs. "
        f"{review:,} need review. {explained:,} explained by carryover.{warning}", output,
    )
