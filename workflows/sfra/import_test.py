"""Upload and reconcile a timestamped SFRA file in Banner TEST, or verify it read-only."""

from __future__ import annotations

import argparse
from functools import partial
from pathlib import Path
from time import monotonic

from playwright.sync_api import Page

from banner.trailhead import return_to_test_home
from data_processing.sfra import GjrpsimCsv, read_test_csv
from shared.workflow_errors import WorkflowUserError
from workflows.sfra import gjajflu, gjrpsim, preview, schedule_test
from workflows.sfra.reconcile import verify_membership


def _require_empty(population: preview.Population) -> None:
    if population.count:
        raise WorkflowUserError(
            f"Found {population.count:,} existing TEST records. This command never clears or appends."
        )


def _compare(population: preview.Population, source: GjrpsimCsv) -> int:
    count = verify_membership(population, source.ids)
    print(f"Exact CWID match for all {count:,} CSV rows. No missing or extra records.", flush=True)
    return count


def reconcile_job(page: Page, operator: str, source: GjrpsimCsv) -> int:
    """Requery while the asynchronous job runs. Never repeat a submission."""
    deadline = monotonic() + 120
    while True:
        return_to_test_home(page)
        result = preview.lookup_population(page, operator=operator)
        if result.count >= len(source.ids) or monotonic() >= deadline:
            return _compare(result, source)
        page = result.frame.page
        print(f"Waiting for TEST import. Currently {result.count:,} records.", flush=True)
        page.wait_for_timeout(3_000)


def run(
    page: Page, *, source: GjrpsimCsv, submit: bool, review_schedule: bool = False,
    operator: str | None = None,
) -> int:
    if submit and review_schedule:
        raise WorkflowUserError("Schedule review requires a separate read-only comparison after import.")
    before = preview.lookup_population(page) if operator is None else preview.lookup_population(page, operator=operator)
    if not submit:
        count = _compare(before, source)
        if review_schedule:
            page = before.frame.page
            return_to_test_home(page)
            schedule_test.prepare_review(page, operator=before.operator)
        return count
    _require_empty(before)
    operator = before.operator
    page = before.frame.page
    return_to_test_home(page)
    print(f"Uploading {source.banner_name} in TEST for {len(source.ids):,} rows.", flush=True)
    uploaded = gjajflu.upload(page, operator, source)
    # A shared selection can change between the upload and the job.
    return_to_test_home(uploaded.page)
    current = preview.lookup_population(uploaded.page, operator=operator)
    _require_empty(current)
    return_to_test_home(current.frame.page)
    job = gjrpsim.prepare_job(current.frame.page, source)
    gjrpsim.submit_job(job, source)
    return reconcile_job(job.page, operator, source)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("csv", type=Path, help="Original timestamped GJRPSIM_TEST CSV")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--submit", action="store_true", help="Upload to GJAJFLU and submit GJRPSIM once.")
    mode.add_argument("--review-schedule", action="store_true",
                      help="After an exact read-only match, prepare the TEST schedule without submitting.")
    args = parser.parse_args()
    try:
        source = read_test_csv(args.csv)
    except WorkflowUserError as error:
        print(f"Stopped. {error}")
        return 1
    description = "TEST upload and import." if args.submit else "Read-only TEST comparison."
    if args.review_schedule:
        description = "TEST comparison and schedule review only."
    action = partial(run, source=source, submit=args.submit, review_schedule=args.review_schedule)
    return preview.run_test_session(action, description)


if __name__ == "__main__":
    raise SystemExit(main())
