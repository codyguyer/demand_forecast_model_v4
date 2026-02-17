"""Score latest snapshot with a trained hazard model and build forecasts."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Iterable, Tuple

import joblib
import numpy as np
import pandas as pd

LOGGER = logging.getLogger(__name__)

from .push_redistribution import (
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


def score_latest_snapshot(
    df_panel: pd.DataFrame,
    df_uom: pd.DataFrame,
    model_path: Path | str,
    output_dir: Path | str = Path("outputs"),
    apply_push_redistribution_flag: bool = False,
    segment_cols: Iterable[str] = ("business_unit", "product_family"),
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

    latest_month = _latest_snapshot(df_panel)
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
    probs_wide = probs_wide.rename(columns={h: f"p_m{h}" for h in horizons})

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
    for h in horizons:
        df_latest[f"expected_m{h}"] = value * df_latest.get(f"p_m{h}")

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
                    "expected_value": df_latest[f"expected_m{h}"],
                }
            )
        )

    agg_long = pd.concat(agg_records, ignore_index=True)
    df_agg = (
        agg_long.groupby([bu_col, "product_code", "forecast_month", "measure_type"], dropna=False)
        .agg(expected_value=("expected_value", "sum"))
        .reset_index()
    )

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    line_path = output_dir / "hazard_scores_latest.csv"
    agg_path = output_dir / "hazard_forecast_agg.csv"
    df_latest.to_csv(line_path, index=False)
    df_agg.to_csv(agg_path, index=False)

    LOGGER.info("Saved line-level scores to %s", line_path)
    LOGGER.info("Saved aggregate forecast to %s", agg_path)

    return {
        "latest_month": latest_month,
        "line_scores": df_latest,
        "forecast_agg": df_agg,
        "line_scores_path": line_path,
        "forecast_agg_path": agg_path,
    }
