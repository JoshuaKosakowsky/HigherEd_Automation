"""Workbook checks shared by semester and annual testing."""
from __future__ import annotations

import pandas as pd

from .annual import BUCKETS
from .config import PopulationTestingConfig
from .sampling import SamplePlan


def validate_population_results(
    df: pd.DataFrame, *, config: PopulationTestingConfig, plan: SamplePlan,
) -> pd.DataFrame:
    checks: list[dict[str, str]] = []

    def check(name: str, passed: bool, detail: str) -> None:
        if not passed:
            raise ValueError(f"Validation failed: {name}. {detail}")
        checks.append({"Check": name, "Status": "PASS", "Detail": detail})

    selected = df.loc[df["SELECTED_FOR_TESTING"]]
    check("Every source row has one bucket",
          df["BUCKET_ID"].isin(plan.targets).all() and df["__SOURCE_ROW__"].is_unique,
          f"Population: {len(df):,} rows")
    online = df["IS_GRAD_ONLINE"]
    check("All Graduate Online students selected", df.loc[online, "SELECTED_FOR_TESTING"].all(),
          f"{online.sum():,} Graduate Online")
    details = []
    if plan.percentage_total is not None:
        details.append(f"{config.sample_fraction * 100:g}%: {plan.percentage_total:,}")
    if plan.fixed_total is not None:
        details.append(f"{config.students_per_environment} × 2 × {len(config.staff_names)} "
                       f"allocations: {plan.fixed_total:,}")
    details.append(f"{plan.method} target: {plan.requested:,}")
    details.append(f"Selected: {len(selected):,}")
    expected = max(plan.requested, int(online.sum()))
    if config.tax_year is not None:
        expected += (expected - int(online.sum())) % 2
    check("Sample size", len(selected) == expected, " | ".join(details))
    counts = selected["BUCKET_ID"].value_counts().reindex(plan.targets, fill_value=0)
    check("Bucket sampling targets", counts.to_dict() == plan.targets,
          " | ".join(f"{BUCKETS[key] if config.tax_year else key}: {total:,}"
                     for key, total in plan.targets.items()))

    if config.tax_year is not None:
        check("One row per student",
              df["CWID"].is_unique and df["Term"].str.startswith(str(config.tax_year)).all(),
              f"{config.tax_year} | {len(df):,} unique students")
        residency = selected["RESIDENCY_BUCKET"].value_counts()
        residents, nonresidents = residency.get("RL", 0), residency.get("N", 0)
        check("Residency split excluding online", residents == nonresidents,
              f"R/L: {residents:,} | N: {nonresidents:,}")

    staff = config.staff_names
    check("Assigned to staff and environment", selected["ASSIGNED_TO"].isin(staff).all()
          and selected["TESTING_ENVIRONMENT"].isin(["TEST", "PROD"]).all(),
          f"{len(staff) - 1} testers and one backup pool")
    totals = selected["ASSIGNED_TO"].value_counts().reindex(staff, fill_value=0)
    check("Balanced assignments", totals.max() - totals.min() <= 1,
          f"Minimum: {totals.min()} | Maximum: {totals.max()}")
    for name in staff:
        assignments = selected.loc[selected["ASSIGNED_TO"].eq(name), "TESTING_ENVIRONMENT"]
        test, prod = assignments.eq("TEST").sum(), assignments.eq("PROD").sum()
        valid = min(test, prod) >= (config.students_per_environment or 0) and test - prod in (0, 1)
        check(f"Allocation for {name}", valid, f"TEST: {test} | PROD: {prod}")
    return pd.DataFrame(checks)
