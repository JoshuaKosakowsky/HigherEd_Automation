"""Run the combined SFRA TEST workflow in the GUI's background worker."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
from pathlib import Path
from typing import Any, Mapping

from app.gui.models import SfraAction, WorkflowContext, WorkflowMode, WorkflowResult
from app.gui.services.access import get_current_login, load_access_configuration
from data_processing.sfra import sfra_expiration_days
from shared.insights.config import InsightsConfigurationError
from shared.insights.query_catalog import get_query
from shared.mines_paths import get_shared_gui_access_path
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import preview, review_test


def _options(parameters: Mapping[str, Any]) -> dict[str, Any]:
    """Derive all submission flags from one choice. Never forward hidden form fields."""
    action = SfraAction(parameters.get("action"))
    if set(parameters).difference(action.fields):
        raise ValueError("Review the inputs for the selected SFRA action.")
    directory = parameters.get("directory")
    if not isinstance(directory, Path) or not directory.is_absolute() or not directory.is_dir():
        raise ValueError("Choose an existing restricted output folder.")
    try:
        last_add = date.fromisoformat(parameters.get("last_add_date", ""))
    except (ValueError, TypeError):
        raise ValueError("Choose the last day to add classes.") from None
    options = dict(directory=directory, last_add_date=last_add,
                   operator_only=action != SfraAction.INSIGHTS, submit_self_test=action.schedules)
    if action == SfraAction.INSIGHTS:
        terms = parameters.get("terms")
        cutoff = parameters.get("hold_cutoff")
        get_query("sfra_eligible_students").render_sql(terms, hold_cutoff=cutoff)
        options.update(terms=terms, hold_cutoff=cutoff, previous_csv=parameters.get("previous_csv"))
    if action == SfraAction.RESUME:
        if not isinstance(parameters.get("prepared_csv"), Path):
            raise ValueError("Select your reviewed TEST CSV before scheduling.")
        options["prepared_csv"] = parameters["prepared_csv"]
    if parameters.get("after_completed"):
        try:
            slot = datetime.fromisoformat(parameters["after_completed"])
            if slot.utcoffset() not in (timedelta(hours=-7), timedelta(hours=-6)):
                raise ValueError
        except (TypeError, ValueError):
            raise ValueError("Enter the earlier schedule with its Mountain offset (-07:00 or -06:00).") from None
        options["after_completed"] = slot
    return options


def review_days(parameters: Mapping[str, Any]) -> int:
    """Validate the selected route before confirmation and show the shared duration."""
    options = _options(parameters)
    days = sfra_expiration_days(date.today(), options["last_add_date"])
    if days > 365:
        raise ValueError("Choose a TEST duration of 1 to 365 days including today.")
    return days


def _result(review: review_test.Review) -> WorkflowResult:
    if review.runs is not None:
        status = "awaiting signature" if review.runs.awaiting_signature else "accepted"
        message = f"TEST schedule executed. Workflow Runs verified one request, {status}, with zero errors."
    elif review.prepared:
        message = f"Prepared {review.prepared:,} for TEST review. No schedule submitted."
    else:
        message = "No eligible TEST accounts. No import, publication or schedule."
    message += f"\nCandidates {review.candidates:,} · Excluded {len(review.excluded):,} · Prepared {review.prepared:,}"
    if review.exclusion_log:
        message += f"\nReview active AB exclusions in the restricted folder under {review.exclusion_log.name}."
    return WorkflowResult(True, message, output_path=review.upload or review.exclusion_log)


def run_sfra(context: WorkflowContext) -> WorkflowResult:
    if context.mode is not WorkflowMode.TEST:
        raise ValueError("SFRA Holds is available only in TEST.")
    policy = load_access_configuration(get_shared_gui_access_path())
    if not policy.is_administrator(get_current_login()):
        raise ValueError("Only an administrator can run SFRA Holds.")
    options = _options(context.parameters)
    report = context.progress.report
    report("Opening Trailhead TEST with the saved Chrome profile. Complete any sign-in or MFA prompts.")
    try:
        with preview.test_session() as page:
            review = review_test.run(page, **options, report=report)
            if review.prepared and not options["submit_self_test"]:
                report(f"Review {review.prepared:,} in Chrome. Close the schedule tab without submitting to finish.")
                preview.wait_for_close(review.review_page or page)
            return _result(review)
    except WorkflowUserError as error:
        # GLAEXTR is opened several times. Record which step stopped without
        # carrying the underlying Playwright traceback into the GUI log.
        if update := context.progress.snapshot:
            logging.getLogger("highered_automation.gui").info("SFRA TEST stopped during %s", update.stage)
        raise WorkflowUserError(str(error)) from None
    except InsightsConfigurationError:
        raise WorkflowUserError("Check the department's Trailhead and Insights TEST configuration.") from None
    except Exception:
        # Playwright, file and authentication failures may contain private data.
        raise WorkflowUserError(
            "SFRA stopped. Check the automation Chrome profile, Banner TEST and Workflow Runs "
            "before retrying. Do not repeat an unconfirmed import or schedule."
        ) from None
