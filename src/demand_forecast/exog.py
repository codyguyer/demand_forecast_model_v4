from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from .data_prep import normalize_code
from .metrics import month_diff, safe_nanmean
from .pipeline_zero_line import apply_to_quantity as _zero_line_quantity
from .pipeline_zero_line import resolve_policy as _resolve_zero_line_policy
from .probability_scale import FRACTION_MAX as PROBABILITY_FRACTION_MAX
from .probability_scale import normalize_to_fraction

LOGGER = logging.getLogger(__name__)

SUMMARY_FEATURE_COLS = [
    "Sum_Total_Price",
    "Sum_Quantity",
    "Open_Opportunities",
    "New_Opportunities",
    "Median_Months_Since_Last_Activity",
    "Open_Not_Modified_90_Days",
    "Early_Open_Opportunities",
    "Late_Open_Opportunities",
    "Open_Expected_Close_0_1_Months",
    "Open_Expected_Close_2_3_Months",
    "Open_Expected_Close_4_6_Months",
    "Open_Expected_Close_7_12_Months",
    "Open_Expected_Close_13_Plus_Months",
    "Open_Top_Decile_Count",
    "Open_Top_Decile_Close_0_3_Months",
    "Pct_Open_Not_Modified_90_Days",
    "Early_to_Late_Ratio",
    "Closed_Won_Count_24m",
    "Closed_Lost_Count_24m",
    "Median_Days_To_Close_Won_24m",
    "Mean_Days_To_Close_Won_24m",
    "Won_Close_0_3_Count_24m",
    "Won_Close_4_6_Count_24m",
    "Won_Close_7_12_Count_24m",
    "Won_Close_13_Plus_Count_24m",
    "Closed_Win_Rate_24m",
    "Pct_Won_Close_0_3_24m",
    "Pct_Won_Close_4_6_24m",
    "Pct_Won_Close_7_12_24m",
    "Pct_Won_Close_13_Plus_24m",
]


def month_start(series: pd.Series) -> pd.Series:
    dt = pd.to_datetime(series, errors="coerce")
    return dt.dt.to_period("M").dt.to_timestamp()


def parse_snapshot_month(series: pd.Series) -> pd.Series:
    raw = series.astype(str).str.strip()
    dt = pd.to_datetime(raw, format="%Y-%m", errors="coerce")
    if dt.isna().any():
        mask = dt.isna()
        dt2 = pd.to_datetime(raw[mask], errors="coerce")
        dt.loc[mask] = dt2
    return dt.dt.to_period("M").dt.to_timestamp()


def parse_close_date(series: pd.Series) -> pd.Series:
    raw = series.astype(str).str.strip()
    dt = pd.to_datetime(raw, format="%m/%d/%Y", errors="coerce")
    if dt.isna().any():
        mask = dt.isna()
        dt2 = pd.to_datetime(raw[mask], errors="coerce")
        dt.loc[mask] = dt2
    return dt.dt.to_period("M").dt.to_timestamp()


def normalize_key(product: object, division: object) -> Tuple[str, str]:
    prod = normalize_code(product).strip()
    div = normalize_code(division).strip()
    return prod, div


def load_sf_product_reference(paths: List[Path]) -> pd.DataFrame:
    for path in paths:
        if path.exists():
            df = pd.read_csv(path)
            required = {"business_unit_code", "group_key", "salesforce_product_name"}
            if not required.issubset(set(df.columns)):
                raise RuntimeError(
                    "sf_product_reference_key.csv missing required columns: "
                    f"{', '.join(sorted(required))}."
                )
            df["business_unit_code"] = df["business_unit_code"].astype(str)
            df["group_key"] = df["group_key"].apply(normalize_code)
            df["salesforce_product_name"] = df["salesforce_product_name"].apply(normalize_code)
            df = df[df["group_key"] != ""]
            return df
    return pd.DataFrame()


def filter_summary_product(df: pd.DataFrame, product_id: str, division: str) -> pd.DataFrame:
    if df.empty:
        return df
    product_key = normalize_code(product_id)
    division_key = str(division)
    product_mask = df["group_key"].apply(normalize_code) == product_key
    division_mask = df["BU"].astype(str) == division_key
    return df[product_mask & division_mask].copy()


def normalize_probability_fraction(
    probability: pd.Series,
    group_by: Optional[pd.Series] = None,
) -> pd.Series:
    """Return Salesforce Probability on a 0-1 fraction scale, whatever the export used.

    The pipeline export normally stores Probability as a fraction (0.35 = 35%), and the
    Factored columns confirm it: Factored Revenue = Total Price * Probability holds
    exactly on every line we have. A minority of monthly exports come out on a 0-100
    percent scale instead -- the June 2026 D100 file is the known case (5,557 of 6,039
    rows) -- and those rows would otherwise land 100x larger than their neighbours in
    the stage-weighted features.

    Scale detection lives in :mod:`demand_forecast.probability_scale` so the run gate
    and this normalizer can never disagree about what counts as a percent-scale export.

    Individual values still outside 0-1 after that (a line keyed at 170% or 251% in
    Salesforce; the gate lists them as advisories) are capped to the valid range: a
    probability above 100% is never real, and left as-is it counted that opportunity
    1.7-2.5x in the stage-weighted features (e.g. 4-000-0550 D100, May-Jun 2026).
    """
    normalized = normalize_to_fraction(probability, group_by)

    stray = normalized.dropna()
    stray = stray[(stray < 0.0) | (stray > PROBABILITY_FRACTION_MAX)]
    if not stray.empty:
        LOGGER.warning(
            "[WARN] %d Salesforce Probability value(s) are outside 0-1 after scale "
            "normalization (min=%.4f, max=%.4f); capping them to 0-1.",
            len(stray),
            float(stray.min()),
            float(stray.max()),
        )
        normalized = normalized.clip(lower=0.0, upper=PROBABILITY_FRACTION_MAX)

    return normalized


def filter_pipeline_product(
    df: pd.DataFrame, product_id: str, sf_codes: Optional[List[str]] = None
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


def load_pipeline_history(
    product_id: str,
    division: str,
    sf_codes: Optional[List[str]] = None,
    pipeline_all: Optional[pd.DataFrame] = None,
    pipeline_preprocessed: bool = False,
    pipeline_files: Optional[List[Path]] = None,
    zero_line_policy: Optional[str] = None,
) -> pd.DataFrame:
    """Per (snapshot_month, target_month) pipeline aggregates for one product.

    ``pipeline_qty`` is the UNFACTORED unit sum. Under the default
    ``zero_line_policy='exclude'`` a line with Probability == 0 AND Total Price == 0
    contributes 0 to it (business rule 2026-11-23, see
    :mod:`demand_forecast.pipeline_zero_line`); the factored / stage-weighted
    columns are unchanged either way.
    """
    zero_line_policy = _resolve_zero_line_policy(zero_line_policy)
    frames = []
    slip_frames = []

    if pipeline_all is None:
        sources: List[pd.DataFrame] = []
        for path in (pipeline_files or []):
            sources.append(pd.read_excel(path))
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
        df = filter_pipeline_product(df, product_id, sf_codes=sf_codes)
        if df.empty:
            continue
        if not pipeline_preprocessed:
            if "snapshot_month" not in df.columns and "Month" in df.columns:
                df["snapshot_month"] = parse_snapshot_month(df["Month"])
            if "target_month" not in df.columns and "Close Date" in df.columns:
                df["target_month"] = parse_close_date(df["Close Date"])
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
                df["Quantity W/ Decimal"] = pd.to_numeric(
                    df["Quantity W/ Decimal"], errors="coerce"
                )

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

        if "Probability" in df.columns and "Total Price" in df.columns:
            # Raw Probability (0 is 0 on any scale), before normalization.
            df["unfactored_qty"] = _zero_line_quantity(
                df[quantity_col], df["Probability"], df["Total Price"], zero_line_policy
            )
        else:
            df["unfactored_qty"] = df[quantity_col]

        if "Probability" in df.columns:
            prob = normalize_probability_fraction(
                df["Probability"],
                df["snapshot_month"] if "snapshot_month" in df.columns else None,
            )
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
                pipeline_qty=("unfactored_qty", "sum"),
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
                [
                    "snapshot_month",
                    "target_month",
                    "Opportunity Name",
                    "Account Name",
                ]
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


def build_feature_frame(
    actuals: pd.DataFrame,
    pipeline: pd.DataFrame,
    max_horizon: int,
    feature_mode: str,
    summary_df: Optional[pd.DataFrame] = None,
    min_months_ahead: int = 1,
) -> pd.DataFrame:
    actuals_series = actuals.set_index("Month")["Actuals"].sort_index()
    actuals_lookup = actuals_series.to_dict()
    all_actual_months = actuals_series.index
    if all_actual_months.empty:
        return pd.DataFrame()

    snapshots = (
        pipeline["snapshot_month"].dropna().sort_values().unique().tolist()
        if not pipeline.empty
        else []
    )
    if not snapshots:
        return pd.DataFrame()

    pipeline_keyed = pipeline.set_index(["snapshot_month", "target_month"])
    summary_features: Dict[pd.Timestamp, Dict[str, float]] = {}
    summary_cols = SUMMARY_FEATURE_COLS
    if summary_df is not None and not summary_df.empty:
        for _, row in summary_df.iterrows():
            key = pd.Timestamp(row["Month"])
            summary_features[key] = {col: row.get(col, np.nan) for col in summary_cols}

    snapshot_metrics = {}
    snapshot_ts_list = [pd.Timestamp(s) for s in snapshots]
    for snapshot_ts in snapshot_ts_list:
        snap_rows = pipeline[pipeline["snapshot_month"] == snapshot_ts].copy()
        snap_rows = snap_rows[snap_rows["target_month"] >= snapshot_ts]
        if snap_rows.empty:
            snapshot_metrics[snapshot_ts] = {}
            continue

        if feature_mode == "quantity":
            snap_rows["pipeline_primary"] = snap_rows["pipeline_factored_qty"]
            snap_rows["pipeline_stage_weighted_primary"] = snap_rows["pipeline_stage_weighted_qty"]
        else:
            snap_rows["pipeline_primary"] = snap_rows["pipeline_factored_revenue"]
            snap_rows["pipeline_stage_weighted_primary"] = snap_rows["pipeline_stage_weighted_revenue"]

        slip_months = snap_rows["slippage_months"].median()
        slip_months = int(round(slip_months)) if pd.notna(slip_months) else 0
        if slip_months:
            snap_rows["slip_target_month"] = snap_rows["target_month"] + pd.DateOffset(months=slip_months)
        else:
            snap_rows["slip_target_month"] = snap_rows["target_month"]

        slip_target_sum = snap_rows.groupby("slip_target_month")["pipeline_primary"].sum().to_dict()
        metrics = {"slippage_months": slip_months, "pipeline_slip_adjusted_primary": slip_target_sum}
        for win in [1, 2, 3]:
            cutoff = snapshot_ts + pd.DateOffset(months=win)
            due_mask = snap_rows["target_month"] <= cutoff
            slip_mask = snap_rows["slip_target_month"] <= cutoff
            metrics[f"pipeline_due_{win}m"] = float(snap_rows.loc[due_mask, "pipeline_primary"].sum())
            metrics[f"pipeline_stage_weighted_due_{win}m"] = float(
                snap_rows.loc[due_mask, "pipeline_stage_weighted_primary"].sum()
            )
            metrics[f"pipeline_slip_adjusted_due_{win}m"] = float(
                snap_rows.loc[slip_mask, "pipeline_primary"].sum()
            )
        snapshot_metrics[snapshot_ts] = metrics

    rows = []
    first_month = all_actual_months.min()
    for snapshot_ts in snapshot_ts_list:
        snapshot_for_lags = snapshot_ts - pd.DateOffset(months=1)
        snap_metrics = snapshot_metrics.get(snapshot_ts, {})
        slip_primary_map = snap_metrics.get("pipeline_slip_adjusted_primary", {})
        summary_row = summary_features.get(snapshot_ts, {})

        lag_months = [snapshot_for_lags - pd.DateOffset(months=i) for i in range(0, 12)]
        lag_values = [np.nan if actuals_lookup.get(m) is None else actuals_lookup.get(m) for m in lag_months]
        lag_1 = lag_values[0]
        lag_2 = lag_values[1] if len(lag_values) > 1 else np.nan
        lag_3 = lag_values[2] if len(lag_values) > 2 else np.nan

        roll_mean_3 = safe_nanmean(lag_values[:3])
        roll_mean_6 = safe_nanmean(lag_values[:6])
        roll_mean_12 = safe_nanmean(lag_values[:12])
        avg_actuals_12 = roll_mean_12

        summary_primary = summary_row.get("Sum_Quantity") if feature_mode == "quantity" else summary_row.get("Sum_Total_Price")
        if summary_primary is None:
            summary_primary = np.nan
        summary_primary_coverage = summary_primary / avg_actuals_12 if avg_actuals_12 and not np.isnan(avg_actuals_12) else np.nan
        summary_payload = {f"summary_{key}": summary_row.get(key, np.nan) for key in summary_cols}

        trend_idx = month_diff(snapshot_for_lags, first_month)

        try:
            snap_slice = pipeline_keyed.xs(snapshot_ts, level=0)
        except KeyError:
            snap_slice = pd.DataFrame()
        snap_qty = snap_slice["pipeline_qty"].to_dict() if not snap_slice.empty else {}
        snap_factored_qty = snap_slice["pipeline_factored_qty"].to_dict() if not snap_slice.empty else {}
        snap_factored_revenue = snap_slice["pipeline_factored_revenue"].to_dict() if not snap_slice.empty else {}
        snap_stage_weighted_qty = snap_slice["pipeline_stage_weighted_qty"].to_dict() if not snap_slice.empty else {}
        snap_stage_weighted_revenue = snap_slice["pipeline_stage_weighted_revenue"].to_dict() if not snap_slice.empty else {}

        prior_snapshot = snapshot_ts - pd.DateOffset(months=1)
        try:
            prior_slice = pipeline_keyed.xs(prior_snapshot, level=0)
        except KeyError:
            prior_slice = pd.DataFrame()
        prior_factored_qty = prior_slice["pipeline_factored_qty"].to_dict() if not prior_slice.empty else {}
        prior_factored_revenue = prior_slice["pipeline_factored_revenue"].to_dict() if not prior_slice.empty else {}

        for target_month in all_actual_months:
            if target_month < snapshot_ts:
                continue
            months_ahead = month_diff(target_month, snapshot_ts)
            if months_ahead < min_months_ahead:
                continue
            if months_ahead > max_horizon:
                continue

            pipeline_qty = float(snap_qty.get(target_month, 0.0))
            pipeline_factored_qty = float(snap_factored_qty.get(target_month, 0.0))
            pipeline_factored_revenue = float(snap_factored_revenue.get(target_month, 0.0))
            pipeline_stage_weighted_qty = float(snap_stage_weighted_qty.get(target_month, 0.0))
            pipeline_stage_weighted_revenue = float(snap_stage_weighted_revenue.get(target_month, 0.0))

            pipeline_primary = pipeline_factored_qty if feature_mode == "quantity" else pipeline_factored_revenue
            pipeline_stage_weighted_primary = pipeline_stage_weighted_qty if feature_mode == "quantity" else pipeline_stage_weighted_revenue
            prior_primary = float(
                prior_factored_qty.get(target_month, 0.0)
                if feature_mode == "quantity"
                else prior_factored_revenue.get(target_month, 0.0)
            )
            delta_pipeline = pipeline_primary - prior_primary
            pct_delta_pipeline = delta_pipeline / prior_primary if prior_primary not in (0.0, np.nan) else np.nan
            pipeline_coverage = pipeline_primary / avg_actuals_12 if avg_actuals_12 and not np.isnan(avg_actuals_12) else np.nan
            target_actual = actuals_series.get(target_month)
            if pd.isna(target_actual):
                continue

            rows.append(
                {
                    "snapshot_month": snapshot_ts,
                    "target_month": target_month,
                    "months_ahead": months_ahead,
                    "target_month_num": target_month.month,
                    "lag_1": lag_1,
                    "lag_2": lag_2,
                    "lag_3": lag_3,
                    "roll_mean_3": roll_mean_3,
                    "roll_mean_6": roll_mean_6,
                    "roll_mean_12": roll_mean_12,
                    "trend_idx": trend_idx,
                    "pipeline_qty": pipeline_qty,
                    "pipeline_factored_qty": pipeline_factored_qty,
                    "pipeline_factored_revenue": pipeline_factored_revenue,
                    "pipeline_stage_weighted_qty": pipeline_stage_weighted_qty,
                    "pipeline_stage_weighted_revenue": pipeline_stage_weighted_revenue,
                    "pipeline_primary": pipeline_primary,
                    "pipeline_stage_weighted_primary": pipeline_stage_weighted_primary,
                    "prior_pipeline_primary": prior_primary,
                    "delta_pipeline": delta_pipeline,
                    "pct_delta_pipeline": pct_delta_pipeline,
                    "pipeline_coverage": pipeline_coverage,
                    "pipeline_slip_adjusted_primary": float(slip_primary_map.get(target_month, 0.0)),
                    "pipeline_due_1m": snap_metrics.get("pipeline_due_1m", np.nan),
                    "pipeline_due_2m": snap_metrics.get("pipeline_due_2m", np.nan),
                    "pipeline_due_3m": snap_metrics.get("pipeline_due_3m", np.nan),
                    "pipeline_stage_weighted_due_1m": snap_metrics.get("pipeline_stage_weighted_due_1m", np.nan),
                    "pipeline_stage_weighted_due_2m": snap_metrics.get("pipeline_stage_weighted_due_2m", np.nan),
                    "pipeline_stage_weighted_due_3m": snap_metrics.get("pipeline_stage_weighted_due_3m", np.nan),
                    "pipeline_slip_adjusted_due_1m": snap_metrics.get("pipeline_slip_adjusted_due_1m", np.nan),
                    "pipeline_slip_adjusted_due_2m": snap_metrics.get("pipeline_slip_adjusted_due_2m", np.nan),
                    "pipeline_slip_adjusted_due_3m": snap_metrics.get("pipeline_slip_adjusted_due_3m", np.nan),
                    "slippage_months": snap_metrics.get("slippage_months", np.nan),
                    "summary_primary": summary_primary,
                    "summary_primary_coverage": summary_primary_coverage,
                    **summary_payload,
                    "actuals": target_actual,
                }
            )

    return pd.DataFrame(rows)


def build_future_frame(
    actuals: pd.DataFrame,
    pipeline: pd.DataFrame,
    feature_mode: str,
    forecast_horizon: int = 12,
    summary_df: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    """
    Build inference rows for pipeline-ML forecasting at the latest snapshot.

    Output columns intentionally mirror build_feature_frame() payload so
    train/predict code can use the same feature contract.
    """
    actuals_series = actuals.set_index("Month")["Actuals"].sort_index()
    if actuals_series.empty or forecast_horizon <= 0:
        return pd.DataFrame()

    snapshots = (
        pipeline["snapshot_month"].dropna().sort_values().unique().tolist()
        if not pipeline.empty
        else []
    )
    if not snapshots:
        return pd.DataFrame()
    latest_snapshot = pd.Timestamp(snapshots[-1]).to_period("M").to_timestamp()

    pipeline_keyed = pipeline.set_index(["snapshot_month", "target_month"])
    summary_features: Dict[pd.Timestamp, Dict[str, float]] = {}
    if summary_df is not None and not summary_df.empty:
        for _, row in summary_df.iterrows():
            key = pd.Timestamp(row["Month"]).to_period("M").to_timestamp()
            summary_features[key] = {col: row.get(col, np.nan) for col in SUMMARY_FEATURE_COLS}

    snap_rows = pipeline[pipeline["snapshot_month"] == latest_snapshot].copy()
    snap_rows = snap_rows[snap_rows["target_month"] >= latest_snapshot]
    if snap_rows.empty:
        return pd.DataFrame()

    if feature_mode == "quantity":
        snap_rows["pipeline_primary"] = snap_rows["pipeline_factored_qty"]
        snap_rows["pipeline_stage_weighted_primary"] = snap_rows["pipeline_stage_weighted_qty"]
    else:
        snap_rows["pipeline_primary"] = snap_rows["pipeline_factored_revenue"]
        snap_rows["pipeline_stage_weighted_primary"] = snap_rows["pipeline_stage_weighted_revenue"]

    slip_months = snap_rows["slippage_months"].median()
    slip_months = int(round(slip_months)) if pd.notna(slip_months) else 0
    if slip_months:
        snap_rows["slip_target_month"] = snap_rows["target_month"] + pd.DateOffset(months=slip_months)
    else:
        snap_rows["slip_target_month"] = snap_rows["target_month"]

    slip_target_sum = snap_rows.groupby("slip_target_month")["pipeline_primary"].sum().to_dict()
    snap_metrics: Dict[str, object] = {"slippage_months": slip_months}
    for win in [1, 2, 3]:
        cutoff = latest_snapshot + pd.DateOffset(months=win)
        due_mask = snap_rows["target_month"] <= cutoff
        slip_mask = snap_rows["slip_target_month"] <= cutoff
        snap_metrics[f"pipeline_due_{win}m"] = float(snap_rows.loc[due_mask, "pipeline_primary"].sum())
        snap_metrics[f"pipeline_stage_weighted_due_{win}m"] = float(
            snap_rows.loc[due_mask, "pipeline_stage_weighted_primary"].sum()
        )
        snap_metrics[f"pipeline_slip_adjusted_due_{win}m"] = float(
            snap_rows.loc[slip_mask, "pipeline_primary"].sum()
        )

    summary_row = summary_features.get(latest_snapshot, {})
    actuals_lookup = actuals_series.to_dict()
    first_month = actuals_series.index.min()
    snapshot_for_lags = latest_snapshot - pd.DateOffset(months=1)

    lag_months = [snapshot_for_lags - pd.DateOffset(months=i) for i in range(0, 12)]
    lag_values = [np.nan if actuals_lookup.get(m) is None else actuals_lookup.get(m) for m in lag_months]
    lag_1 = lag_values[0]
    lag_2 = lag_values[1] if len(lag_values) > 1 else np.nan
    lag_3 = lag_values[2] if len(lag_values) > 2 else np.nan
    roll_mean_3 = safe_nanmean(lag_values[:3])
    roll_mean_6 = safe_nanmean(lag_values[:6])
    roll_mean_12 = safe_nanmean(lag_values[:12])
    avg_actuals_12 = roll_mean_12
    trend_idx = month_diff(snapshot_for_lags, first_month)

    summary_primary = summary_row.get("Sum_Quantity") if feature_mode == "quantity" else summary_row.get("Sum_Total_Price")
    if summary_primary is None:
        summary_primary = np.nan
    summary_primary_coverage = (
        summary_primary / avg_actuals_12 if avg_actuals_12 and not np.isnan(avg_actuals_12) else np.nan
    )
    summary_payload = {f"summary_{key}": summary_row.get(key, np.nan) for key in SUMMARY_FEATURE_COLS}

    try:
        snap_slice = pipeline_keyed.xs(latest_snapshot, level=0)
    except KeyError:
        snap_slice = pd.DataFrame()
    snap_qty = snap_slice["pipeline_qty"].to_dict() if not snap_slice.empty else {}
    snap_factored_qty = snap_slice["pipeline_factored_qty"].to_dict() if not snap_slice.empty else {}
    snap_factored_revenue = snap_slice["pipeline_factored_revenue"].to_dict() if not snap_slice.empty else {}
    snap_stage_weighted_qty = snap_slice["pipeline_stage_weighted_qty"].to_dict() if not snap_slice.empty else {}
    snap_stage_weighted_revenue = snap_slice["pipeline_stage_weighted_revenue"].to_dict() if not snap_slice.empty else {}

    prior_snapshot = latest_snapshot - pd.DateOffset(months=1)
    try:
        prior_slice = pipeline_keyed.xs(prior_snapshot, level=0)
    except KeyError:
        prior_slice = pd.DataFrame()
    prior_factored_qty = prior_slice["pipeline_factored_qty"].to_dict() if not prior_slice.empty else {}
    prior_factored_revenue = prior_slice["pipeline_factored_revenue"].to_dict() if not prior_slice.empty else {}

    rows = []
    base_target = snapshot_for_lags + pd.DateOffset(months=1)
    for step in range(1, forecast_horizon + 1):
        target_month = (base_target + pd.DateOffset(months=step - 1)).to_period("M").to_timestamp()
        months_ahead = month_diff(target_month, latest_snapshot)
        if months_ahead < 0:
            continue
        pipeline_qty = float(snap_qty.get(target_month, 0.0))
        pipeline_factored_qty = float(snap_factored_qty.get(target_month, 0.0))
        pipeline_factored_revenue = float(snap_factored_revenue.get(target_month, 0.0))
        pipeline_stage_weighted_qty = float(snap_stage_weighted_qty.get(target_month, 0.0))
        pipeline_stage_weighted_revenue = float(snap_stage_weighted_revenue.get(target_month, 0.0))
        pipeline_primary = pipeline_factored_qty if feature_mode == "quantity" else pipeline_factored_revenue
        pipeline_stage_weighted_primary = (
            pipeline_stage_weighted_qty if feature_mode == "quantity" else pipeline_stage_weighted_revenue
        )
        prior_primary = float(
            prior_factored_qty.get(target_month, 0.0)
            if feature_mode == "quantity"
            else prior_factored_revenue.get(target_month, 0.0)
        )
        delta_pipeline = pipeline_primary - prior_primary
        pct_delta_pipeline = delta_pipeline / prior_primary if prior_primary not in (0.0, np.nan) else np.nan
        pipeline_coverage = (
            pipeline_primary / avg_actuals_12 if avg_actuals_12 and not np.isnan(avg_actuals_12) else np.nan
        )
        rows.append(
            {
                "snapshot_month": latest_snapshot,
                "target_month": target_month,
                "months_ahead": months_ahead,
                "target_month_num": target_month.month,
                "lag_1": lag_1,
                "lag_2": lag_2,
                "lag_3": lag_3,
                "roll_mean_3": roll_mean_3,
                "roll_mean_6": roll_mean_6,
                "roll_mean_12": roll_mean_12,
                "trend_idx": trend_idx,
                "pipeline_qty": pipeline_qty,
                "pipeline_factored_qty": pipeline_factored_qty,
                "pipeline_factored_revenue": pipeline_factored_revenue,
                "pipeline_stage_weighted_qty": pipeline_stage_weighted_qty,
                "pipeline_stage_weighted_revenue": pipeline_stage_weighted_revenue,
                "pipeline_primary": pipeline_primary,
                "pipeline_stage_weighted_primary": pipeline_stage_weighted_primary,
                "prior_pipeline_primary": prior_primary,
                "delta_pipeline": delta_pipeline,
                "pct_delta_pipeline": pct_delta_pipeline,
                "pipeline_coverage": pipeline_coverage,
                "pipeline_slip_adjusted_primary": float(slip_target_sum.get(target_month, 0.0)),
                "pipeline_due_1m": snap_metrics.get("pipeline_due_1m", np.nan),
                "pipeline_due_2m": snap_metrics.get("pipeline_due_2m", np.nan),
                "pipeline_due_3m": snap_metrics.get("pipeline_due_3m", np.nan),
                "pipeline_stage_weighted_due_1m": snap_metrics.get("pipeline_stage_weighted_due_1m", np.nan),
                "pipeline_stage_weighted_due_2m": snap_metrics.get("pipeline_stage_weighted_due_2m", np.nan),
                "pipeline_stage_weighted_due_3m": snap_metrics.get("pipeline_stage_weighted_due_3m", np.nan),
                "pipeline_slip_adjusted_due_1m": snap_metrics.get("pipeline_slip_adjusted_due_1m", np.nan),
                "pipeline_slip_adjusted_due_2m": snap_metrics.get("pipeline_slip_adjusted_due_2m", np.nan),
                "pipeline_slip_adjusted_due_3m": snap_metrics.get("pipeline_slip_adjusted_due_3m", np.nan),
                "slippage_months": snap_metrics.get("slippage_months", np.nan),
                "summary_primary": summary_primary,
                "summary_primary_coverage": summary_primary_coverage,
                **summary_payload,
            }
        )

    return pd.DataFrame(rows)
