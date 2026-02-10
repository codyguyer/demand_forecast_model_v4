from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from pandas.testing import assert_frame_equal, assert_series_equal

from src.demand_forecast.data_prep import normalize_code
from src.demand_forecast.exog import (
    filter_pipeline_product,
    filter_summary_product,
    load_pipeline_history,
    month_start,
    normalize_key,
    parse_close_date,
    parse_snapshot_month,
)


def legacy_month_start(series: pd.Series) -> pd.Series:
    dt = pd.to_datetime(series, errors="coerce")
    return dt.dt.to_period("M").dt.to_timestamp()


def legacy_parse_snapshot_month(series: pd.Series) -> pd.Series:
    raw = series.astype(str).str.strip()
    dt = pd.to_datetime(raw, format="%Y-%m", errors="coerce")
    if dt.isna().any():
        mask = dt.isna()
        dt2 = pd.to_datetime(raw[mask], errors="coerce")
        dt.loc[mask] = dt2
    return dt.dt.to_period("M").dt.to_timestamp()


def legacy_parse_close_date(series: pd.Series) -> pd.Series:
    raw = series.astype(str).str.strip()
    dt = pd.to_datetime(raw, format="%m/%d/%Y", errors="coerce")
    if dt.isna().any():
        mask = dt.isna()
        dt2 = pd.to_datetime(raw[mask], errors="coerce")
        dt.loc[mask] = dt2
    return dt.dt.to_period("M").dt.to_timestamp()


def legacy_filter_summary_product(df: pd.DataFrame, product_id: str, division: str) -> pd.DataFrame:
    if df.empty:
        return df
    product_key = normalize_code(product_id)
    division_key = str(division)
    product_mask = df["group_key"].apply(normalize_code) == product_key
    division_mask = df["BU"].astype(str) == division_key
    return df[product_mask & division_mask].copy()


def legacy_filter_pipeline_product(
    df: pd.DataFrame, product_id: str, sf_codes=None
) -> pd.DataFrame:
    product_mask = pd.Series([False] * len(df), index=df.index)
    codes = {normalize_code(product_id)}
    if sf_codes:
        codes.update(normalize_code(code) for code in sf_codes if normalize_code(code))

    if "Product Code" in df.columns:
        product_codes = (
            df["Product_Code_num"]
            if "Product_Code_num" in df.columns
            else pd.to_numeric(df["Product Code"], errors="coerce")
        )
        numeric_codes = []
        for code in codes:
            if code.replace(".", "", 1).isdigit():
                numeric_codes.append(float(code))
        if numeric_codes:
            product_mask |= product_codes.isin(numeric_codes)
        product_norm = (
            df["Product_Code_norm"]
            if "Product_Code_norm" in df.columns
            else df["Product Code"].apply(normalize_code)
        )
        product_mask |= product_norm.isin(codes)
    if "Current OSC Product Name" in df.columns:
        name_norm = (
            df["Current_OSC_Product_Name_norm"]
            if "Current_OSC_Product_Name_norm" in df.columns
            else df["Current OSC Product Name"].apply(normalize_code)
        )
        product_mask |= name_norm.isin(codes)
    return df[product_mask].copy()


def legacy_load_pipeline_history(
    product_id: str,
    division: str,
    sf_codes=None,
    pipeline_all: pd.DataFrame | None = None,
    pipeline_preprocessed: bool = False,
) -> pd.DataFrame:
    frames = []
    slip_frames = []

    if pipeline_all is None:
        sources = []
    elif "_source_file" in pipeline_all.columns:
        sources = [
            pipeline_all[pipeline_all["_source_file"] == source].copy()
            for source in pipeline_all["_source_file"].dropna().unique()
        ]
    else:
        sources = [pipeline_all.copy()]

    for df in sources:
        if "Business Unit" in df.columns:
            df = df[df["Business Unit"] == division]
        df = legacy_filter_pipeline_product(df, product_id, sf_codes=sf_codes)
        if df.empty:
            continue
        if not pipeline_preprocessed:
            if "snapshot_month" not in df.columns and "Month" in df.columns:
                df["snapshot_month"] = legacy_parse_snapshot_month(df["Month"])
            if "target_month" not in df.columns and "Close Date" in df.columns:
                df["target_month"] = legacy_parse_close_date(df["Close Date"])
            if "Probability" in df.columns:
                df["Probability"] = pd.to_numeric(df["Probability"], errors="coerce")
            if "Total Price" in df.columns:
                df["Total Price"] = pd.to_numeric(df["Total Price"], errors="coerce")
            if "Factored Quantity" in df.columns:
                df["Factored Quantity"] = pd.to_numeric(df["Factored Quantity"], errors="coerce")
            if "Factored Revenue" in df.columns:
                df["Factored Revenue"] = pd.to_numeric(df["Factored Revenue"], errors="coerce")
            if "Quantity" in df.columns:
                df["Quantity"] = pd.to_numeric(df["Quantity"], errors="coerce")
            if "Quantity W/ Decimal" in df.columns:
                df["Quantity W/ Decimal"] = pd.to_numeric(df["Quantity W/ Decimal"], errors="coerce")

        if "target_month" in df.columns:
            df = df.dropna(subset=["target_month"])
        else:
            continue

        if "Quantity" in df.columns and df["Quantity"].notna().any():
            quantity_col = "Quantity"
        elif "Quantity W/ Decimal" in df.columns and df["Quantity W/ Decimal"].notna().any():
            quantity_col = "Quantity W/ Decimal"
        else:
            quantity_col = "Quantity" if "Quantity" in df.columns else "Quantity W/ Decimal"

        if "Probability" in df.columns:
            prob = df["Probability"] / 100.0
            df["stage_weighted_qty"] = df[quantity_col] * prob
            if "Total Price" in df.columns:
                df["stage_weighted_revenue"] = df["Total Price"] * prob
            elif "Factored Revenue" in df.columns:
                df["stage_weighted_revenue"] = df["Factored Revenue"]
            else:
                df["stage_weighted_revenue"] = np.nan
        else:
            df["stage_weighted_qty"] = np.nan
            df["stage_weighted_revenue"] = np.nan

        agg = (
            df.groupby(["snapshot_month", "target_month"], dropna=False)
            .agg(
                pipeline_qty=(quantity_col, "sum"),
                pipeline_factored_qty=("Factored Quantity", "sum"),
                pipeline_factored_revenue=("Factored Revenue", "sum"),
                pipeline_stage_weighted_qty=("stage_weighted_qty", "sum"),
                pipeline_stage_weighted_revenue=("stage_weighted_revenue", "sum"),
            )
            .reset_index()
        )
        frames.append(agg)

        if "Opportunity Name" in df.columns and "Account Name" in df.columns:
            slip_df = df[
                ["snapshot_month", "target_month", "Opportunity Name", "Account Name"]
            ].copy()
            slip_df["opp_key"] = (
                slip_df["Account Name"].astype(str).str.strip()
                + "||"
                + slip_df["Opportunity Name"].astype(str).str.strip()
            )
            slip_frames.append(slip_df)

    if not frames:
        return pd.DataFrame()

    pipeline_history = pd.concat(frames, ignore_index=True)

    slippage_months_by_snapshot = {}
    if slip_frames:
        slip_all = pd.concat(slip_frames, ignore_index=True)
        slip_all = slip_all.dropna(subset=["snapshot_month", "target_month", "opp_key"])
        slip_all = slip_all.sort_values(["opp_key", "snapshot_month"])
        slip_all["prior_target_month"] = slip_all.groupby("opp_key")["target_month"].shift(1)
        prior = slip_all["prior_target_month"]
        curr = slip_all["target_month"]
        slip_months = (curr.dt.year - prior.dt.year) * 12 + (curr.dt.month - prior.dt.month)
        slip_all["slip_months"] = slip_months.where(prior.notna(), np.nan)
        slip_stats = slip_all.groupby("snapshot_month")["slip_months"].median()
        slippage_months_by_snapshot = slip_stats.to_dict()

    if slippage_months_by_snapshot:
        pipeline_history["slippage_months"] = pipeline_history["snapshot_month"].map(
            slippage_months_by_snapshot
        )
    else:
        pipeline_history["slippage_months"] = np.nan

    return pipeline_history


class TestExogParity(unittest.TestCase):
    def test_month_parsers_parity(self) -> None:
        raw = pd.Series(["2026-02-15", "2026-02", "bad"])
        assert_series_equal(month_start(raw), legacy_month_start(raw))
        assert_series_equal(parse_snapshot_month(raw), legacy_parse_snapshot_month(raw))

        close = pd.Series(["02/15/2026", "2026-02-20", "bad"])
        assert_series_equal(parse_close_date(close), legacy_parse_close_date(close))

    def test_key_and_filters_parity(self) -> None:
        self.assertEqual(normalize_key("224.0", "d100"), ("224", "D100"))

        summary = pd.DataFrame(
            {
                "group_key": ["224", "842"],
                "BU": ["D100", "D200"],
                "Month": pd.to_datetime(["2026-01-01", "2026-01-01"]),
            }
        )
        expected_summary = legacy_filter_summary_product(summary, "224", "D100")
        actual_summary = filter_summary_product(summary, "224", "D100")
        assert_frame_equal(actual_summary.reset_index(drop=True), expected_summary.reset_index(drop=True))

        pipeline = pd.DataFrame(
            {
                "Product Code": [224, 842, 224],
                "Current OSC Product Name": ["A", "B", "C"],
                "Business Unit": ["D100", "D100", "D200"],
            }
        )
        expected_pipe = legacy_filter_pipeline_product(pipeline, "224")
        actual_pipe = filter_pipeline_product(pipeline, "224")
        assert_frame_equal(actual_pipe.reset_index(drop=True), expected_pipe.reset_index(drop=True))

    def test_load_pipeline_history_parity_basic(self) -> None:
        pipeline_all = pd.DataFrame(
            {
                "_source_file": ["f1", "f1", "f1"],
                "Business Unit": ["D100", "D100", "D100"],
                "Product Code": [224, 224, 224],
                "Month": ["2026-01", "2026-01", "2026-02"],
                "Close Date": ["03/01/2026", "04/01/2026", "04/01/2026"],
                "Quantity": [10, 5, 12],
                "Factored Quantity": [8, 4, 10],
                "Factored Revenue": [100, 50, 120],
                "Probability": [50, 100, 50],
                "Total Price": [90, 45, 110],
                "Opportunity Name": ["Opp1", "Opp2", "Opp1"],
                "Account Name": ["Acct", "Acct", "Acct"],
            }
        )
        expected = legacy_load_pipeline_history(
            "224",
            "D100",
            pipeline_all=pipeline_all,
            pipeline_preprocessed=False,
        )
        actual = load_pipeline_history(
            "224",
            "D100",
            pipeline_all=pipeline_all,
            pipeline_preprocessed=False,
        )
        assert_frame_equal(actual.reset_index(drop=True), expected.reset_index(drop=True))
        self.assertIn("slippage_months", actual.columns)


if __name__ == "__main__":
    unittest.main()
