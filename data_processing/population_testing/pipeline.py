from pathlib import Path
from shared.progress import ProgressReporter
from data_processing.shared.workbook_output import validate_output

from .assignment import (
    assign_testing_environments,
    assign_testing_staff,
)
from .buckets import assign_population_buckets
from .annual import PER_ENVIRONMENT, annual_population, annual_targets, validate_annual
from .clean import clean_population
from .config import PopulationTestingConfig
from .export import export_population_workbook
from .ingest import read_population_workbook
from .sampling import select_testing_sample
from .validate import validate_population_results


def run_population_testing_pipeline(
    config: PopulationTestingConfig,
    *, progress_reporter: ProgressReporter | None = None,
) -> Path:
    """
    Run the complete population-testing workflow.
    """
    stages = (
        "Reading population workbook", "Cleaning population", "Assigning population groups",
        "Selecting testing samples", "Assigning testing staff", "Assigning TEST/PROD environments",
        "Validating population results", "Writing population workbook",
    )

    def stage(index: int) -> None:
        if progress_reporter:
            progress_reporter.report(f"Step {index + 1} of {len(stages)}: {stages[index]}")

    year = config.tax_year
    if year is not None:
        validate_output(config.output_file, (config.input_file,))
    stage(0)
    raw_df = read_population_workbook(
        config.input_file,
        sheet_name=config.sheet_name,
    )

    stage(1)
    targets = None
    if year is None:
        clean_df = clean_population(raw_df)
        stage(2)
        bucketed_df = assign_population_buckets(clean_df)
    else:
        bucketed_df = annual_population(raw_df, year)
        stage(2)
        targets = annual_targets(bucketed_df, len(config.staff_names))

    stage(3)
    sampled_df = select_testing_sample(
        bucketed_df,
        sample_fraction=config.sample_fraction,
        random_seed=config.random_seed,
        bucket_targets=targets,
    )

    stage(4)
    assigned_df = assign_testing_staff(
        sampled_df,
        staff_names=config.staff_names,
        random_seed=config.random_seed,
        backup_limit=2 * PER_ENVIRONMENT if year is not None else None,
    )

    stage(5)
    environment_df = assign_testing_environments(
        assigned_df,
        staff_names=config.staff_names,
        random_seed=config.random_seed,
        backup_test_only=year is None,
    )

    stage(6)
    if year is not None and targets is not None:
        validation_df = validate_annual(environment_df, targets, config.staff_names, year)
    else:
        validation_df = validate_population_results(
            environment_df,
            sample_fraction=config.sample_fraction,
            staff_names=config.staff_names,
        )

    stage(7)
    return export_population_workbook(
        environment_df,
        validation_df=validation_df,
        output_file=config.output_file,
        staff_names=config.staff_names,
        annual=year is not None,
    )
