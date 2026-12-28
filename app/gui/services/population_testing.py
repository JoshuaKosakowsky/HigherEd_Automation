"""GUI adapter for the existing Population Testing pipeline."""

from __future__ import annotations

from pathlib import Path

from data_processing.population_testing.config import PopulationTestingConfig, sample_fraction_from_percent
from data_processing.population_testing.pipeline import run_population_testing_pipeline

from app.gui.models import ANNUAL_1098T, FEE_ASSESSMENT, WorkflowContext, WorkflowResult


def run_population_testing(context: WorkflowContext) -> WorkflowResult:
    """Translate staff-facing form values into the existing pipeline config."""
    input_file = Path(context.parameters["input_file"])
    output_file = Path(context.parameters["output_file"])

    if input_file.resolve() == output_file.resolve():
        raise ValueError(
            "The output workbook must be different from the source workbook."
        )

    testing_type = context.parameters.get("testing_type", FEE_ASSESSMENT)
    if testing_type not in (FEE_ASSESSMENT, ANNUAL_1098T):
        raise ValueError("Choose a valid student testing type.")
    annual = testing_type == ANNUAL_1098T
    if annual and context.parameters.get("tax_year") is None:
        raise ValueError("Choose a calendar tax year for 1098-T testing.")
    percent = context.parameters.get("sample_percent")
    config = PopulationTestingConfig(
        input_file=input_file,
        output_file=output_file,
        sample_fraction=sample_fraction_from_percent(percent),
        students_per_environment=context.parameters.get("students_per_environment"),
        tax_year=context.parameters["tax_year"] if annual else None,
        staff_names=tuple(context.parameters["staff_names"]),
    )
    created_file = run_population_testing_pipeline(config, progress_reporter=context.progress)

    return WorkflowResult(
        success=True,
        message=("The 1098-T testing workbook is ready. Selected CWIDs are on the first sheet."
                 if annual else "The population testing workbook was created successfully."),
        output_path=created_file,
    )
