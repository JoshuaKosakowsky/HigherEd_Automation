"""Prepare SFRA in TEST. Stop at schedule review unless explicitly submitting a self-test."""

from __future__ import annotations

import argparse
import csv
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from functools import partial
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import pandas as pd
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import Page

from banner.trailhead import return_to_test_home, verify_test_page
from data_processing.sfra import read_test_csv, sfra_expiration_days, write_gjrpsim_csv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import bpa_test, candidates, clear_test, import_test, preview, schedule_test, soahold
from workflows.sfra.reconcile import verify_membership
from workflows.sfra.workflow_runs import RunCounts


@dataclass(frozen=True)
class Review:
    candidates: int
    excluded: tuple[str, ...] = field(repr=False)
    exclusion_log: Path | None = field(repr=False)
    upload: Path | None = field(repr=False)
    prepared: int
    runs: RunCounts | None = None
    review_page: Page | None = field(default=None, repr=False, compare=False)


def _log_exclusions(directory: Path, excluded: tuple[str, ...]) -> Path | None:
    if not excluded:
        return None
    # Only the operator's restricted destination receives identifiers.
    with NamedTemporaryFile(
        mode="w", encoding="utf-8", newline="", prefix="SFRA_TEST_exclusions_",
        suffix=".csv", dir=directory, delete=False,
    ) as stream:
        writer = csv.writer(stream)
        writer.writerow(("ID", "Reason"))
        writer.writerows((cwid, "AB To Date later than today") for cwid in excluded)
        return Path(stream.name)


def _operator_fixture(page: Page, today: date, *, require_member: bool = False) -> tuple[str, pd.DataFrame]:
    population = preview.lookup_population(page)
    if not re.fullmatch(r"M[0-9]{8}", population.operator):
        raise WorkflowUserError("Expected the signed-in Banner TEST operator's eight-digit ID.")
    cwid = population.operator[1:]
    if population.count or require_member:
        verify_membership(population, (cwid,))
    page = population.frame.page
    return_to_test_home(page)
    holds = soahold.lookup_ab_holds(page, cwid=cwid, as_of=today)
    return_to_test_home(page)
    return population.operator, pd.DataFrame([{"id": cwid, "last_name": "", "active_ab": holds.active_count > 0}])


def _validate_mode(
    operator_only: bool, submit_self_test: bool, prepared_csv: Path | None, after_completed: datetime | None,
) -> None:
    if type(operator_only) is not bool or type(submit_self_test) is not bool:
        raise WorkflowUserError("Use explicit boolean values for operator and submission options.")
    if submit_self_test and not operator_only:
        raise WorkflowUserError("Only --operator-only can use --submit-self-test.")
    if not submit_self_test and (prepared_csv is not None or after_completed is not None):
        raise WorkflowUserError("--prepared-csv and --after-completed require --submit-self-test.")


def run(
    page: Page, *, directory: Path, last_add_date: date, terms: str | None = None,
    hold_cutoff: str | None = None, previous_csv: Path | None = None, operator_only: bool = False,
    submit_self_test: bool = False, prepared_csv: Path | None = None, after_completed: datetime | None = None,
    report: Callable[[str], None] = lambda _: None,
) -> Review:
    """Start on TEST Home. Submission is restricted to the verified operator's own account."""
    _validate_mode(operator_only, submit_self_test, prepared_csv, after_completed)
    verify_test_page(page)
    today = date.today()
    days = sfra_expiration_days(today, last_add_date)
    if days > 365 or not directory.is_absolute() or not directory.is_dir():
        raise WorkflowUserError("Use a restricted output directory and a TEST duration of 1 to 365 days.")
    if operator_only:
        if any(value is not None for value in (terms, hold_cutoff, previous_csv)):
            raise WorkflowUserError("The TEST operator fixture cannot be combined with an Insights population.")
        report("Checking your TEST account in GLAEXTR and SOAHOLD")
        operator, rows = _operator_fixture(page, today, require_member=prepared_csv is not None)
        previous = (operator[1:],)
    else:
        if not terms or not hold_cutoff:
            raise WorkflowUserError("Provide the Banner terms and inclusive AB cutoff for TEST Insights.")
        report("Checking SFRA eligibility and AB holds in TEST Insights")
        rows = candidates.load_candidates(terms=terms, hold_cutoff=hold_cutoff)
        operator = None
        previous = read_test_csv(previous_csv).ids if previous_csv else ()

    excluded = tuple(rows.loc[rows.active_ab, "id"])
    eligible = rows.loc[~rows.active_ab]
    log = _log_exclusions(directory, excluded)
    print(f"TEST candidates {len(rows):,}, excluded {len(excluded):,}, eligible {len(eligible):,}.", flush=True)
    if log:
        print(f"Review excluded IDs and reasons in the restricted folder, file {log.name}.", flush=True)
    if eligible.empty:
        print("No eligible TEST accounts. No clear, import, publication or schedule.", flush=True)
        return Review(len(rows), excluded, log, None, 0)

    path = prepared_csv if prepared_csv is not None else write_gjrpsim_csv(eligible, directory, "TEST")
    source = read_test_csv(path)
    if source.ids != tuple(eligible.id):
        raise WorkflowUserError("The TEST CSV does not match the verified population. Nothing submitted.")
    prior = None
    if submit_self_test:
        report("Checking previous TEST schedules before proceeding")
        prior = schedule_test.check_before_self_test(page, operator=operator, completed_slot=after_completed)
    if prepared_csv is None:
        report("Verifying the existing TEST population in GLAEXTR")
        before = preview.lookup_population(page, operator=operator)
        page, operator = before.frame.page, before.operator
        if before.count:
            if not previous:
                raise WorkflowUserError("Verify the prior TEST CSV before replacing an existing population.")
            report("Clearing the verified TEST population and checking that GLAEXTR is empty")
            clear_test.clear_verified(before, previous)
        return_to_test_home(page)
        report("Uploading through GJAJFLU, running GJRPSIM and reconciling GLAEXTR")
        imported = import_test.run(page, source=source, submit=True, operator=operator)
        if imported != len(source.ids):
            raise WorkflowUserError("Unconfirmed TEST import. Inspect GLAEXTR. Do not repeat the job.")
        return_to_test_home(page)
    else:
        print("Using the verified TEST operator CSV. No clear, upload or import.", flush=True)

    if date.today() != today:
        raise WorkflowUserError("The date changed after import. Review the TEST dates before publication.")
    if prepared_csv is None:
        report("Checking the TEST workflow and publishing any required changes")
        bpa_test.prepare_for_review(page, days=days)
    else:
        report("Checking the published TEST workflow against the reviewed settings")
        bpa_test.prepare_for_review(page, days=days, verify_only=True)
    # The person filter refers to a mutable extract. Check again after publication.
    return_to_test_home(page)
    if submit_self_test:
        if date.today() != today:
            raise WorkflowUserError("The date changed during preparation. No TEST schedule submitted.")
        # submit_self_test rechecks GLAEXTR, SOAHOLD and schedule history.
        report("Scheduling one TEST request and verifying execution. This can take several minutes.")
        runs = schedule_test.submit_self_test(page, cwid=source.ids[0], prior=prior)
        print(
            f"TEST schedule executed. 1 request, {runs.awaiting_signature} awaiting signature, "
            f"{runs.completed_accepted} accepted, 0 errors.", flush=True,
        )
        return Review(len(rows), excluded, log, path, 1, runs)
    report("Rechecking GLAEXTR and preparing the TEST schedule for review")
    final = preview.lookup_population(page, operator=operator)
    verify_membership(final, source.ids)
    if date.today() != today:
        raise WorkflowUserError("The date changed during preparation. Review the existing TEST import.")
    page = final.frame.page
    return_to_test_home(page)
    schedule_test.prepare_review(page, operator=operator)
    print(f"Prepared {final.count:,} in TEST. Submitted 0 workflow requests.", flush=True)
    # The final GLAEXTR lookup can move the preview into a different tab.
    return Review(len(rows), excluded, log, path, final.count, review_page=page)


def _review(page: Page, **options) -> None:
    try:
        run(page, **options)
    except (OSError, PlaywrightError):
        if options.get("submit_self_test"):
            raise WorkflowUserError(
                "TEST self-test interrupted. Check Banner, Schedules and Workflow Runs before retrying."
            ) from None
        raise WorkflowUserError(
            "TEST preparation stopped. Inspect the CSV, Banner job and Designer before retrying. "
            "No schedule submitted."
        ) from None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--directory", type=Path, required=True, help="Existing restricted output folder")
    parser.add_argument("--last-add-date", type=date.fromisoformat, required=True)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--terms", help="Comma-separated Banner terms for TEST Insights")
    source.add_argument("--operator-only", action="store_true", help="Use the signed-in operator alone as a TEST fixture")
    parser.add_argument("--hold-cutoff", help="Inclusive cycle start date for TEST Insights")
    parser.add_argument("--previous-csv", type=Path, help="Expected previous TEST extract for replacement")
    parser.add_argument("--submit-self-test", action="store_true",
                        help="Schedule once for the TEST operator and verify Workflow Runs")
    parser.add_argument("--prepared-csv", type=Path,
                        help="Use an already reviewed operator-only TEST CSV without reimport or publication")
    parser.add_argument("--after-completed", type=datetime.fromisoformat, metavar="ISO_TIMESTAMP",
                        help="Verify an earlier accepted TEST schedule today by start time and Mountain offset")
    args = parser.parse_args()
    try:
        _validate_mode(args.operator_only, args.submit_self_test, args.prepared_csv, args.after_completed)
    except WorkflowUserError as error:
        parser.error(str(error))
    if args.operator_only and (args.previous_csv or args.hold_cutoff):
        parser.error("--operator-only cannot use --previous-csv or --hold-cutoff")
    if args.terms is not None and not args.hold_cutoff:
        parser.error("--terms requires --hold-cutoff")
    description = ("TEST SFRA operator-only submission and verification." if args.submit_self_test
                   else "TEST SFRA import and publication through schedule review only.")
    return preview.run_test_session(partial(_review, **vars(args)), description)


if __name__ == "__main__":
    raise SystemExit(main())
