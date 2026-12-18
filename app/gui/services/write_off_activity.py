"""Administrator-only, read-only Insights lookup for write-off review."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from app.gui.models import WorkflowContext, WorkflowMode, WorkflowResult
from app.gui.services.access import get_current_login, load_access_configuration
from data_processing.shared.workbook_output import save_new_workbook, validate_output
from data_processing.write_off_activity import activity_workbook, lookup_activity, read_cwids
from shared.cancellation import WorkflowCancelled
from shared.insights.config import load_department_profiles
from shared.insights.session_auth import build_authenticated_client
from shared.mines_paths import get_shared_gui_access_path
from shared.workflow_errors import WorkflowUserError


def run_write_off_activity(context: WorkflowContext) -> WorkflowResult:
    policy = load_access_configuration(get_shared_gui_access_path())
    if not policy.is_administrator(get_current_login()):
        raise ValueError("Only an administrator can run Write-Off Activity Review.")
    if not isinstance(context.mode, WorkflowMode):
        raise ValueError("Choose TEST or PROD Insights.")
    if context.cancellation:
        context.cancellation.check()

    source = Path(context.parameters["cwid_file"])
    output = Path(context.parameters["output_file"])
    validate_output(output, (source,))
    context.progress.report("Reading CWIDs from column A")
    requests = read_cwids(source)
    if context.cancellation:
        context.cancellation.check()

    environment = context.mode.value
    context.progress.report(f"Connecting to {environment} Insights. Complete browser sign-in if prompted.")
    # Errors from authentication or the API can contain URLs, SQL and account IDs.
    try:
        profile = load_department_profiles()[environment]
        if profile is None:
            raise ValueError("Missing profile.")
        client, _ = build_authenticated_client(
            profile.settings, browser="chrome", experience_url=profile.experience_url,
            use_saved_mines_login=True,
        )
        with client:
            results = lookup_activity(client, requests, context.progress, context.cancellation)
    except WorkflowCancelled:
        raise
    except Exception:
        raise WorkflowUserError(
            f"Could not verify a complete {environment} lookup. Check Insights access and "
            "the activity schema, including TBRACCD_TRANS_DATE. No workbook was saved."
        ) from None

    if context.cancellation:
        context.cancellation.check()
    context.progress.report("Saving activity review")
    book = activity_workbook(requests, results, environment, date.today())
    save_new_workbook(book, output, cancellation=context.cancellation)
    exceptions = sum(activity.status != "Date found" for activity in results.values())
    return WorkflowResult(
        True, f"Saved {len(requests):,} rows for {len(results):,} distinct CWIDs. "
        f"Lookup exceptions for {exceptions:,} CWIDs. Review eligibility separately.", output,
    )
