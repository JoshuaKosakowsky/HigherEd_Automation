"""Choose the larger population sample once, then draw without replacement."""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from decimal import Decimal

import pandas as pd

from .annual import annual_targets
from .config import PopulationTestingConfig


@dataclass(frozen=True)
class SamplePlan:
    targets: dict[str, int]
    percentage_total: int | None
    fixed_total: int | None

    @property
    def requested(self) -> int:
        return max(self.percentage_total or 0, self.fixed_total or 0)

    @property
    def method(self) -> str:
        if self.percentage_total == self.fixed_total:
            return "Equal targets"
        return "Percentage" if self.percentage_total == self.requested else "Fixed count"


def _proportional_counts(sizes: dict[str, int], seats: int) -> dict[str, int]:
    """Distribute an exact total by largest remainder, breaking ties by bucket ID."""
    available = sum(sizes.values())
    if seats > available:
        raise ValueError(f"The sample needs {seats:,} standard students but only {available:,} are available.")
    quotas = {key: divmod(size * seats, available) for key, size in sizes.items()}
    result = {key: whole for key, (whole, _) in quotas.items()}
    remaining = seats - sum(result.values())
    for key in sorted(quotas, key=lambda k: (-quotas[k][1], k))[:remaining]:
        result[key] += 1
    return result


def plan_sample(df: pd.DataFrame, config: PopulationTestingConfig) -> SamplePlan:
    """Compare total students, including the one backup allocation in a fixed count."""
    if df.empty:
        raise ValueError("No students are available for testing.")
    count = config.students_per_environment
    fixed = None if count is None else 2 * count * len(config.staff_names)
    fraction = None if config.sample_fraction is None else Decimal(str(config.sample_fraction))
    if config.tax_year is not None:
        # The annual population is already deduplicated. Residency pairs may
        # round the winning target up by one after online students are included.
        percentage = None if fraction is None else math.ceil(len(df) * fraction)
        targets = annual_targets(df, max(percentage or 0, fixed or 0))
        return SamplePlan(targets, percentage, fixed)

    online = df["IS_GRAD_ONLINE"]
    online_count = int(online.sum())
    sizes = df.loc[~online].groupby("BUCKET_ID").size().to_dict()
    percentage = None
    targets = {}
    if fraction is not None:
        # Preserve semester rounding per standard group, including small groups.
        targets = {key: math.ceil(size * fraction) for key, size in sizes.items()}
        percentage = online_count + sum(targets.values())
    if fixed is not None and fixed > (percentage or 0):
        targets = _proportional_counts(sizes, max(0, fixed - online_count))
    if online_count:
        targets["B000"] = online_count
    return SamplePlan(targets, percentage, fixed)


def _stable_seed(bucket_id: str, base_seed: int) -> int:
    value = f"{base_seed}:{bucket_id}"
    digest = hashlib.sha256(value.encode("utf-8")).digest()
    return int.from_bytes(digest[:4], "big")


def select_testing_sample(
    bucketed_df: pd.DataFrame, *, random_seed: int, bucket_targets: dict[str, int],
) -> pd.DataFrame:
    """Select every Graduate Online student and draw each ordinary quota once."""
    result = bucketed_df.copy()
    online = result["IS_GRAD_ONLINE"]
    result["SELECTED_FOR_TESTING"] = online
    for bucket_id, group in result.loc[~online].groupby("BUCKET_ID", sort=True):
        indexes = group.sample(
            n=bucket_targets[bucket_id],
            random_state=_stable_seed(str(bucket_id), random_seed),
        ).index
        result.loc[indexes, "SELECTED_FOR_TESTING"] = True
    return result
