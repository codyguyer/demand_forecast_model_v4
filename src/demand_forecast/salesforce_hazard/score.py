"""Score latest snapshot with a trained hazard model and build forecasts."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Iterable, Tuple

import joblib
import numpy as np
import pandas as pd

LOGGER = logging.getLogger(__name__)

from .push_redistribution import (  # noqa: E402
    apply_push_redistribution,
    compute_push_pmf,
)


def _ensure_columns(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    df = df.copy()
    for col in columns:
        if col not in df.columns:
            df[col] = pd.NA
    return df


def _pick_measure_type(df_uom: pd.DataFrame) -> Tuple[pd.DataFrame, str, str]:
    if df_uom.empty:
        return df_uom.copy(), "", ""
    measure_col = "Units" if "Units" in df_uom.columns else ""
    key_col = "salesforce_product_name" if "salesforce_product_name" in df_uom.columns else ""
    if measure_col and key_col:
        return df_uom.copy(), measure_col, key_col
    return df_uom.copy(), "", ""


def _attach_measure_type(df_panel: pd.DataFrame, df_uom: pd.DataFrame) -> pd.DataFrame:
    df = df_panel.copy()
    df_uom, measure_col, key_col = _pick_measure_type(df_uom)
    if not measure_col or not key_col:
        LOGGER.warning("No UOM mapping columns found in sf_product_reference_key; defaulting to dollars.")
        df["measure_type"] = "dollars"
        return df
    def normalize_measure(value: object) -> str:
        if value is None or (isinstance(value, float) and np.isnan(value)):
            return "dollars"
        text = str(value).strip().casefold()
        if not text:
            return "dollars"
        if text in {"unit", "units", "qty", "quantity"}:
            return "units"
        if any(token in text for token in ("unit", "qty", "quantity")):
            return "units"
        return "dollars"

    uom = df_uom[[key_col, measure_col]].rename(
        columns={key_col: "product_code_raw", measure_col: "measure_type_raw"}
    )
    uom["product_code_norm"] = uom["product_code_raw"].astype(str).str.strip().str.casefold()
    uom["measure_type"] = uom["measure_type_raw"].apply(normalize_measure)
    df["product_code_norm"] = df["product_code"].astype(str).str.strip().str.casefold()
    df = df.merge(
        uom[["product_code_norm", "measure_type"]],
        on="product_code_norm",
        how="left",
    )
    df["measure_type"] = df["measure_type"].fillna("dollars")
    df = df.drop(columns=["product_code_norm"])
    return df


def _latest_snapshot(df_panel: pd.DataFrame) -> pd.Timestamp:
    snapshot = pd.to_datetime(df_panel["snapshot_month"], errors="coerce")
    latest = snapshot.max()
    if pd.isna(latest):
        raise ValueError("snapshot_month is missing or unparsable.")
    return latest.to_period("M").to_timestamp()


def _compute_value(df: pd.DataFrame) -> pd.Series:
    """
    Compute forecast base value using UNFACTORED amounts only.
    - Units: quantity
    - Dollars: total_price
    """
    value_units = pd.to_numeric(df.get("quantity"), errors="coerce").fillna(0)
    value_dollars = pd.to_numeric(df.get("total_price"), errors="coerce").fillna(0)
    measure_type = (
        df.get("measure_type", pd.Series("dollars", index=df.index))
        .astype(str)
        .str.lower()
        .str.strip()
    )
    return np.where(measure_type.eq("units"), value_units, value_dollars)


def _normalize_won_probabilities(df: pd.DataFrame, horizons: Iterable[int]) -> pd.DataFrame:
    df = df.copy()
    prob_cols = [f"p_close_won_m{h}" for h in horizons]
    for col in prob_cols:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0).clip(lower=0, upper=1)
    df["p_close_won_total_raw"] = df[prob_cols].sum(axis=1).fillna(0)
    df["p_close_won_total"] = df["p_close_won_total_raw"].clip(lower=0, upper=1)
    df["p_not_won_within_horizon"] = (1.0 - df["p_close_won_total"]).clip(lower=0, upper=1)
    df["p_close_lost_or_not_won"] = df["p_not_won_within_horizon"]
    return df


def _attach_top_months(df: pd.DataFrame, horizons: Iterable[int], top_n: int = 4) -> pd.DataFrame:
    df = df.copy()
    snapshot_month = pd.to_datetime(df["snapshot_month"], errors="coerce")
    for idx, (_, row) in enumerate(df.iterrows()):
        ranked = []
        for horizon in horizons:
            prob = float(row.get(f"p_close_won_m{horizon}", 0) or 0)
            forecast_month = (
                pd.Timestamp(snapshot_month.iloc[idx]) + pd.DateOffset(months=horizon)
                if pd.notna(snapshot_month.iloc[idx])
                else pd.NaT
            )
            ranked.append((prob, forecast_month))
        ranked.sort(key=lambda item: item[0], reverse=True)
        for rank in range(top_n):
            prob, forecast_month = ranked[rank]
            df.at[df.index[idx], f"top_close_month_{rank + 1}"] = (
                forecast_month.to_period("M").strftime("%Y-%m") if pd.notna(forecast_month) else pd.NA
            )
            df.at[df.index[idx], f"top_close_pct_{rank + 1}"] = prob
    return df


def _aggregate_opportunity_scores(df_latest: pd.DataFrame, horizons: Iterable[int]) -> pd.DataFrame:
    group_cols = [
        "opportunity_id",
        "opp_key",
        "business_unit",
        "account_name",
        "opportunity_name",
        "snapshot_month",
        "measure_type",
    ]
    available_group_cols = [col for col in group_cols if col in df_latest.columns]
    weight = pd.to_numeric(df_latest.get("base_amount"), errors="coerce").fillna(0)
    weighted = df_latest.copy()
    weighted["_base_amount_weight"] = weight
    weighted["_weight_denom"] = weight.where(weight.gt(0), 1.0)
    agg_map = {"base_amount": "sum"}
    for horizon in horizons:
        weighted[f"_weighted_p_close_won_m{horizon}"] = (
            pd.to_numeric(weighted.get(f"p_close_won_m{horizon}"), errors="coerce").fillna(0)
            * weighted["_base_amount_weight"]
        )
        agg_map[f"_weighted_p_close_won_m{horizon}"] = "sum"
        agg_map[f"expected_value_m{horizon}"] = "sum"
    agg_map["_weight_denom"] = "sum"
    grouped = weighted.groupby(available_group_cols, dropna=False).agg(agg_map).reset_index()
    denom = grouped["_weight_denom"].where(grouped["_weight_denom"].gt(0), 1.0)
    for horizon in horizons:
        grouped[f"p_close_won_m{horizon}"] = grouped[f"_weighted_p_close_won_m{horizon}"] / denom
    grouped = grouped.drop(
        columns=["_weight_denom"] + [f"_weighted_p_close_won_m{horizon}" for horizon in horizons]
    )
    grouped = _normalize_won_probabilities(grouped, horizons)
    grouped = _attach_top_months(grouped, horizons=horizons)
    return grouped


def score_latest_snapshot(
    df_panel: pd.DataFrame,
    df_uom: pd.DataFrame,
    model_path: Path | str,
    output_dir: Path | str = Path("outputs"),
    apply_push_redistribution_flag: bool = False,
    segment_cols: Iterable[str] = ("business_unit", "product_family"),
    snapshot_month: pd.Timestamp | str | None = None,
) -> Dict[str, object]:
    if df_panel.empty:
        raise ValueError("df_panel is empty.")

    model_bundle = joblib.load(model_path)
    pipeline = model_bundle.get("pipeline")
    model = model_bundle.get("model")
    preprocessor = model_bundle.get("preprocessor")
    calibrator = model_bundle.get("calibrator")
    calibration_input = model_bundle.get("calibration_input", "raw")
    numeric_cols = model_bundle["numeric_cols"]
    categorical_cols = model_bundle["categorical_cols"]

    if snapshot_month is None:
        latest_month = _latest_snapshot(df_panel)
    else:
        latest_month = pd.to_datetime(snapshot_month).to_period("M").to_timestamp()
    df_latest = df_panel[pd.to_datetime(df_panel["snapshot_month"], errors="coerce") == latest_month].copy()

    horizons = list(range(1, 13))
    records = []
    for horizon in horizons:
        df_h = df_latest.copy()
        df_h["horizon"] = horizon
        df_h = _ensure_columns(df_h, list(numeric_cols) + list(categorical_cols))
        X = df_h[list(numeric_cols) + list(categorical_cols)].copy()
        for col in numeric_cols:
            X[col] = pd.to_numeric(X[col], errors="coerce").fillna(0)
        for col in categorical_cols:
            X[col] = X[col].astype(object).where(X[col].notna(), None)
        if calibrator is not None:
            if calibration_input == "transformed":
                X_cal = preprocessor.transform(X)
            else:
                X_cal = X
            y_prob = calibrator.predict_proba(X_cal)[:, 1]
        elif pipeline is not None:
            y_prob = pipeline.predict_proba(X)[:, 1]
        else:
            X_model = preprocessor.transform(X)
            y_prob = model.predict_proba(X_model)[:, 1]
        df_h["p"] = y_prob
        records.append(df_h[["opp_key", "product_code", "snapshot_month", "horizon", "p"]])

    scored = pd.concat(records, ignore_index=True)
    probs_wide = scored.pivot_table(
        index=["opp_key", "product_code", "snapshot_month"],
        columns="horizon",
        values="p",
        aggfunc="first",
    ).reset_index()
    probs_wide = probs_wide.rename(columns={h: f"p_close_won_m{h}" for h in horizons})

    df_latest = df_latest.merge(probs_wide, on=["opp_key", "product_code", "snapshot_month"], how="left")
    df_latest = _attach_measure_type(df_latest, df_uom)
    if apply_push_redistribution_flag:
        pmf = compute_push_pmf(df_panel, segment_cols=segment_cols)
        df_latest = apply_push_redistribution(
            df_latest,
            pmf=pmf,
            segment_cols=segment_cols,
            max_horizon=12,
            overwrite=True,
        )

    value = _compute_value(df_latest)
    df_latest["base_amount"] = value
    for h in horizons:
        df_latest[f"expected_value_m{h}"] = value * df_latest.get(f"p_close_won_m{h}")
        df_latest[f"expected_units_m{h}"] = np.where(
            df_latest["measure_type"].astype(str).str.lower().eq("units"),
            df_latest[f"expected_value_m{h}"],
            np.nan,
        )

    df_latest = _normalize_won_probabilities(df_latest, horizons)
    df_latest = _attach_top_months(df_latest, horizons=horizons)

    bu_col = "business_unit"
    if bu_col not in df_latest.columns:
        df_latest[bu_col] = pd.NA

    agg_records = []
    for h in horizons:
        forecast_month = (
            pd.to_datetime(df_latest["snapshot_month"], errors="coerce")
            + pd.DateOffset(months=h)
        ).dt.to_period("M").dt.to_timestamp()
        agg_records.append(
            pd.DataFrame(
                {
                    bu_col: df_latest[bu_col],
                    "product_code": df_latest["product_code"],
                    "forecast_month": forecast_month,
                    "measure_type": df_latest["measure_type"],
                    "expected_value": df_latest[f"expected_value_m{h}"],
                    "expected_units": np.where(
                        df_latest["measure_type"].astype(str).str.lower().eq("units"),
                        df_latest[f"expected_units_m{h}"],
                        np.nan,
                    ),
                }
            )
        )

    agg_long = pd.concat(agg_records, ignore_index=True)
    df_agg = (
        agg_long.groupby([bu_col, "product_code", "forecast_month", "measure_type"], dropna=False)
        .agg(
            expected_value=("expected_value", "sum"),
            expected_units=("expected_units", "sum"),
        )
        .reset_index()
    )

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    line_path = output_dir / "hazard_scores_latest.csv"
    opp_path = output_dir / "hazard_scores_opportunity_latest.csv"
    agg_path = output_dir / "hazard_forecast_agg.csv"
    df_latest.to_csv(line_path, index=False)
    df_opp = _aggregate_opportunity_scores(df_latest, horizons)
    df_opp.to_csv(opp_path, index=False)
    df_agg.to_csv(agg_path, index=False)

    LOGGER.info("Saved line-level scores to %s", line_path)
    LOGGER.info("Saved opportunity-level scores to %s", opp_path)
    LOGGER.info("Saved aggregate forecast to %s", agg_path)

    return {
        "latest_month": latest_month,
        "line_scores": df_latest,
        "opportunity_scores": df_opp,
        "forecast_agg": df_agg,
        "line_scores_path": line_path,
        "opportunity_scores_path": opp_path,
        "forecast_agg_path": agg_path,
    }
