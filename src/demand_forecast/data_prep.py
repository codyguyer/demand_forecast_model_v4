from __future__ import annotations

from pathlib import Path
from typing import List, Optional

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

