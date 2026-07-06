from __future__ import annotations

from pathlib import Path
from typing import List, Optional

import numpy as np
import pandas as pd


def coerce_month_start(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, errors="coerce").dt.to_period("M").dt.to_timestamp()


def aggregate_monthly_duplicates(
    df: pd.DataFrame,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    sum_cols: Optional[List[str]] = None,
) -> pd.DataFrame:
    """
    Collapse duplicate Product/Division/Month rows by summing additive fields
    and taking first value for all other columns.
    """
    df = df.copy()
    if date_col in df.columns:
        df[date_col] = pd.to_datetime(df[date_col])

    sum_cols = sum_cols or ["Actuals", "Bookings"]
    present_sum_cols = [c for c in sum_cols if c in df.columns]

    group_cols = [c for c in [product_col, division_col, date_col] if c in df.columns]
    agg_dict = {col: "sum" for col in present_sum_cols}
    for col in df.columns:
        if col in group_cols or col in agg_dict:
            continue
        agg_dict[col] = "first"

    aggregated = (
        df.groupby(group_cols, dropna=False, as_index=False)
        .agg(agg_dict)
        .sort_values(group_cols)
    )
    return aggregated


def normalize_code(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip().upper()
    raw = str(value).strip()
    if raw.endswith(".0") and raw.replace(".", "", 1).isdigit():
        raw = raw[:-2]
    return raw.upper()


def load_summary_report(path: Path) -> pd.DataFrame:
    df = pd.read_excel(path, dtype={"group_key": str, "BU": str})
    if "Month" in df.columns:
        df["Month"] = coerce_month_start(df["Month"])
    df["group_key"] = df["group_key"].apply(normalize_code)
    df["BU"] = df["BU"].astype(str)
    return df


def merge_summary_regressors(
    df_all: pd.DataFrame,
    summary_full: pd.DataFrame,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
) -> pd.DataFrame:
    if summary_full.empty:
        return df_all

    summary = summary_full.copy()
    summary["Product_norm"] = summary["group_key"].apply(normalize_code)
    summary["Division_str"] = summary["BU"].astype(str).apply(normalize_code)

    summary_cols = [
        col
        for col in summary.columns
        if col not in {"group_key", "BU", "Product_norm", "Division_str", date_col}
    ]
    merge_cols = ["Product_norm", "Division_str", date_col] + summary_cols
    summary = summary[merge_cols]

    df_all = df_all.copy()
    df_all["Product_norm"] = df_all[product_col].apply(normalize_code)
    df_all["Division_str"] = df_all[division_col].astype(str).apply(normalize_code)
    df_all = df_all.merge(
        summary,
        on=["Product_norm", "Division_str", date_col],
        how="left",
        suffixes=("", "_summary"),
    )

    for col in summary_cols:
        summary_col = f"{col}_summary"
        if summary_col in df_all.columns:
            df_all[col] = df_all[summary_col]
            df_all = df_all.drop(columns=[summary_col])

    df_all = df_all.drop(columns=["Product_norm", "Division_str"], errors="ignore")
    return df_all


# ---------------------------------------------------------------------------
# Pre-launch zero handling
# ---------------------------------------------------------------------------

def find_first_active_date(series: pd.Series) -> Optional[pd.Timestamp]:
    """Return the index label of the first value > 0 (ignoring NaN), or None."""
    for idx, val in series.items():
        if not pd.isna(val) and val > 0:
            return idx
    return None


def mark_prelaunch_actuals_as_missing(
    df: pd.DataFrame,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    actuals_col: str = "Actuals",
    output_excel_path: Optional[str] = None,
    output_sheet: str = "Revised Actuals",
) -> pd.DataFrame:
    """Replace pre-launch zeros in Actuals with NaN per Product+Division.

    Pre-launch is defined as any date before the first positive actual.
    """
    df = df.copy()
    if date_col in df.columns:
        df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
    if actuals_col in df.columns:
        df[actuals_col] = pd.to_numeric(df[actuals_col], errors="coerce")

    def _apply(group: pd.DataFrame) -> pd.DataFrame:
        group = group.sort_values(date_col).copy()
        first_active = find_first_active_date(group.set_index(date_col)[actuals_col])
        if first_active is None or pd.isna(first_active):
            group[actuals_col] = np.nan
            return group
        prelaunch_mask = (group[date_col] < first_active) & (group[actuals_col] == 0)
        group.loc[prelaunch_mask, actuals_col] = np.nan
        return group

    group_cols = [c for c in [product_col, division_col] if c in df.columns]
    if group_cols:
        # Iterate explicitly: pandas 3.0 drops group columns from groupby().apply() results.
        pieces = [_apply(group) for _, group in df.groupby(group_cols, dropna=False)]
        df = pd.concat(pieces, ignore_index=True) if pieces else df
    else:
        df = _apply(df)

    if output_excel_path:
        with pd.ExcelWriter(output_excel_path, engine="openpyxl") as writer:
            df.to_excel(writer, sheet_name=output_sheet, index=False)
        print(f"Wrote revised actuals to {output_excel_path} ({output_sheet}).")

    return df


BOOKINGS_VALID_START = "2023-01-01"


def mask_stale_bookings(
    df: pd.DataFrame,
    date_col: str = "Month",
    bookings_col: str = "Bookings",
    valid_start: str = BOOKINGS_VALID_START,
) -> pd.DataFrame:
    """Set Bookings before `valid_start` to NaN (missing, not zero).

    The 2026-07 staleness scan (scripts/analysis/bookings_2022_staleness_scan.py)
    showed bookings coverage in fact_actuals_monthly effectively begins 2023-01:
    97-99% of active 2022 SKU-months carry a zero booking against positive
    actuals. Leaving those false zeros in place teaches the SARIMAX_Bookings
    exog and ML bookings-lag features a spurious bookings->demand relationship;
    marking them missing lets exog cleaning train those families on real data.
    """
    if df.empty or bookings_col not in df.columns or date_col not in df.columns:
        return df
    df = df.copy()
    months = pd.to_datetime(df[date_col], errors="coerce")
    cutoff = pd.Timestamp(valid_start)
    stale_mask = months.notna() & (months < cutoff)
    if stale_mask.any():
        df.loc[stale_mask, bookings_col] = np.nan
        print(
            f"Masked {int(stale_mask.sum())} pre-{valid_start} {bookings_col} value(s) as missing."
        )
    return df

