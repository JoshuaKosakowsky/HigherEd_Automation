"""Calendar-year 1098-T population rules for issue #52."""
from __future__ import annotations

import pandas as pd

from data_processing.shared.cwid_upload import CWID
from .buckets import RESIDENCY_GROUPS
from .clean import graduate_online, prepare_population

BUCKETS = {
    "B000": "Graduate Online",
    "B001": "Graduate Nonres",
    "B002": "Graduate Res",
    "B003": "Undergrad Nonres",
    "B004": "Undergrad Res",
}


def _reject_rows(df: pd.DataFrame, mask: pd.Series, reason: str) -> None:
    if mask.any():
        rows = df.loc[mask, "__SOURCE_ROW__"].head(12).tolist()
        raise ValueError(f"{reason} Check Excel rows {rows}.")


def annual_population(raw: pd.DataFrame, year: int) -> pd.DataFrame:
    """Use the latest Spring, Summer or Fall record for each CWID in the year."""
    df = prepare_population(raw)
    terms = df["Term"].astype("string").str.strip().str.replace(r"\.0$", "", regex=True)
    _reject_rows(df, ~terms.str.fullmatch(r"\d{6}", na=False), "Invalid Banner term.")
    annual_terms = [f"{year}{suffix}" for suffix in ("10", "55", "80")]
    df = df.loc[terms.isin(annual_terms)].copy()
    if df.empty:
        raise ValueError(f"No Spring, Summer or Fall rows found for {year}.")
    df["Term"] = terms.loc[df.index]
    _reject_rows(df, ~df["CWID"].str.fullmatch(CWID, na=False), "Missing or invalid CWID.")
    df = df.loc[df["Term"].eq(df.groupby("CWID")["Term"].transform("max"))].copy()

    # Repeated copies of the same enrollment are harmless. Never select an
    # arbitrary program or residency from two conflicting latest records.
    df["Student Residency"] = df["Student Residency"].str.upper()
    level = "Primary Student Level Desc"
    fields = ["CWID", level, "Primary Program", "Student Residency"]
    variants = df.drop_duplicates(fields)
    _reject_rows(variants, variants.duplicated("CWID", keep=False), "Conflicting latest enrollments.")
    df = variants.sort_values("CWID").reset_index(drop=True)
    online = graduate_online(df)
    df["IS_GRAD_ONLINE"] = online
    df["RESIDENCY_BUCKET"] = df["Student Residency"].map(RESIDENCY_GROUPS)
    df.loc[online, "RESIDENCY_BUCKET"] = "ALL"
    _reject_rows(df, df["RESIDENCY_BUCKET"].isna(), "Expected residency R, L or N.")
    _reject_rows(df, ~online & ~df[level].isin(["Graduate", "Undergraduate"]),
                 "Expected Graduate or Undergraduate.")
    df["BUCKET_ID"] = "B000"
    for code, student_level, residency in (
        ("B001", "Graduate", "N"), ("B002", "Graduate", "RL"),
        ("B003", "Undergraduate", "N"), ("B004", "Undergraduate", "RL"),
    ):
        df.loc[df[level].eq(student_level) & df["RESIDENCY_BUCKET"].eq(residency), "BUCKET_ID"] = code
    df["BUCKET_NAME"] = df["BUCKET_ID"].map(BUCKETS)
    df["BUCKET_SHEET"] = df["BUCKET_NAME"]
    return df


def annual_targets(df: pd.DataFrame, minimum: int) -> dict[str, int]:
    """Fit the closest feasible graduate total within two equal residency quotas."""
    counts = df["BUCKET_ID"].value_counts().reindex(BUCKETS, fill_value=0)
    online, grad_n, grad_r, under_n, under_r = map(int, counts)
    # Round the ordinary sample up to a pair so no online student is dropped.
    per_side = max(0, (minimum - online + 1) // 2)
    if min(grad_n + under_n, grad_r + under_r) < per_side:
        raise ValueError(
            f"1098-T testing needs {per_side} residents (R/L) and {per_side} nonresidents "
            f"after including {online} Graduate Online. Available: {grad_r + under_r} residents "
            f"and {grad_n + under_n} nonresidents. Check the annual export and staff list."
        )

    # Each side must use enough graduates to cover any undergraduate shortage.
    low_n, high_n = max(0, per_side - under_n), min(per_side, grad_n)
    low_r, high_r = max(0, per_side - under_r), min(per_side, grad_r)
    total = online + 2 * per_side
    desired_grad = round(total * (online + grad_n + grad_r) / len(df)) - online
    grad = min(high_n + high_r, max(low_n + low_r, desired_grad))
    # Stay as close as possible to a 50/50 split within each level too.
    nonres = min(high_n, grad - low_r, max(low_n, grad - high_r, grad // 2))
    resident = grad - nonres
    return {
        "B000": online, "B001": nonres, "B002": resident,
        "B003": per_side - nonres, "B004": per_side - resident,
    }
