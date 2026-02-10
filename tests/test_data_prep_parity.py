from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal, assert_series_equal

from src.demand_forecast.data_prep import (
    aggregate_monthly_duplicates,
    coerce_month_start,
    merge_summary_regressors,
    normalize_code,
)


def legacy_normalize_code(value: object) -> str:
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


def legacy_aggregate_monthly_duplicates(
    df: pd.DataFrame,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    sum_cols=None,
) -> pd.DataFrame:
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

    return (
        df.groupby(group_cols, dropna=False, as_index=False)
        .agg(agg_dict)
        .sort_values(group_cols)
    )


def legacy_merge_summary_regressors(
    df_all: pd.DataFrame,
    summary_full: pd.DataFrame,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
) -> pd.DataFrame:
    if summary_full.empty:
        return df_all

    summary = summary_full.copy()
    summary["Product_norm"] = summary["group_key"].apply(legacy_normalize_code)
    summary["Division_str"] = summary["BU"].astype(str).apply(legacy_normalize_code)

    summary_cols = [
        col
        for col in summary.columns
        if col not in {"group_key", "BU", "Product_norm", "Division_str", date_col}
    ]
    merge_cols = ["Product_norm", "Division_str", date_col] + summary_cols
    summary = summary[merge_cols]

    df_all = df_all.copy()
    df_all["Product_norm"] = df_all[product_col].apply(legacy_normalize_code)
    df_all["Division_str"] = df_all[division_col].astype(str).apply(legacy_normalize_code)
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

    return df_all.drop(columns=["Product_norm", "Division_str"], errors="ignore")


class TestDataPrepParity(unittest.TestCase):
    def test_normalize_code_parity(self) -> None:
        cases = [None, np.nan, 101, 101.0, 101.25, "  d100 ", "842.0", True, "abc"]
        for value in cases:
            self.assertEqual(normalize_code(value), legacy_normalize_code(value))

    def test_coerce_month_start_parity(self) -> None:
        raw = pd.Series(["2026-02-18", "2026-02", "2/1/2026", None, "bad-date"])
        expected = pd.to_datetime(raw, errors="coerce").dt.to_period("M").dt.to_timestamp()
        actual = coerce_month_start(raw)
        assert_series_equal(actual, expected)

    def test_aggregate_monthly_duplicates_parity(self) -> None:
        df = pd.DataFrame(
            {
                "Product": ["224", "224", "842"],
                "Division": ["D100", "D100", "D200"],
                "Month": ["2026-01-15", "2026-01-20", "2026-01-01"],
                "Actuals": [10, 3, 7],
                "Bookings": [1, 2, 4],
                "Open_Opportunities": [50, 999, 80],
            }
        )
        expected = legacy_aggregate_monthly_duplicates(df)
        actual = aggregate_monthly_duplicates(df)
        assert_frame_equal(actual.reset_index(drop=True), expected.reset_index(drop=True))

    def test_merge_summary_regressors_parity(self) -> None:
        df_all = pd.DataFrame(
            {
                "Product": ["224", "842", "999"],
                "Division": ["D100", "D200", "D300"],
                "Month": pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-01"]),
                "Actuals": [10, 20, 30],
                "Open_Opportunities": [1, 2, 3],
            }
        )
        summary = pd.DataFrame(
            {
                "group_key": ["224.0", "842"],
                "BU": ["D100", "D200"],
                "Month": pd.to_datetime(["2026-01-15", "2026-01-01"]).to_period("M").to_timestamp(),
                "Open_Opportunities": [55, 88],
                "New_Opportunities": [5, 8],
            }
        )
        expected = legacy_merge_summary_regressors(df_all, summary)
        actual = merge_summary_regressors(df_all, summary)
        assert_frame_equal(actual.reset_index(drop=True), expected.reset_index(drop=True))


if __name__ == "__main__":
    unittest.main()

