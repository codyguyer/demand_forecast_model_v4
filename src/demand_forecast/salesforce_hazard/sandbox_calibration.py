"""Sandbox-only calibration helpers for exam/procedure Salesforce hazard forecasts."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.paths import REPO_ROOT

LOGGER = logging.getLogger(__name__)

DEFAULT_ACTUALS_FILE = REPO_ROOT / "data" / "raw" / "all_products_actuals_and_bookings.xlsx"
EXAM_PROC_REPORT_FAMILIES = ("exam_tables", "procedure_tables")


def _connect_sql():
    import pyodbc

    cfg = load_sql_defaults()
    if not cfg.server:
        raise ValueError("SQL server is not configured for sandbox calibration reads.")
    conn_str = (
        f"Driver={{{cfg.driver}}};"
        f"Server={cfg.server};"
        f"Database={cfg.database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def load_project_flow_monthly_sql(
    report_families: Iterable[str] = EXAM_PROC_REPORT_FAMILIES,
    metric_type: str = "units",
) -> pd.DataFrame:
    families = [str(value).strip() for value in report_families if str(value).strip()]
    if not families:
        raise ValueError("At least one report_family is required.")
    placeholders = ",".join("?" for _ in families)
    sql = f"""
    SELECT
        month_start,
        report_family,
        metric_type,
        matched_product_code,
        SUM(COALESCE(project_volume, 0)) AS project_volume,
        SUM(COALESCE(flow_volume, 0)) AS flow_volume
    FROM dbo.fact_project_flow_monthly
    WHERE report_family IN ({placeholders})
      AND metric_type = ?
      AND matched_product_code IS NOT NULL
    GROUP BY month_start, report_family, metric_type, matched_product_code
    """
    params = families + [metric_type]
    with _connect_sql() as conn:
        df = pd.read_sql_query(sql, conn, params=params)
    if df.empty:
        LOGGER.warning("No project/flow monthly rows found for report families: %s", families)
        return df
    df["month_start"] = pd.to_datetime(df["month_start"], errors="coerce")
    df["matched_product_code"] = df["matched_product_code"].astype(str).str.strip()
    df["project_volume"] = pd.to_numeric(df["project_volume"], errors="coerce").fillna(0.0)
    df["flow_volume"] = pd.to_numeric(df["flow_volume"], errors="coerce").fillna(0.0)
    LOGGER.info("Loaded sandbox project/flow monthly rows: %d", len(df))
    return df


def load_actuals_monthly(path: Path | str = DEFAULT_ACTUALS_FILE) -> pd.DataFrame:
    file_path = Path(path)
    if not file_path.exists():
        raise FileNotFoundError(f"Actuals workbook not found: {file_path}")
    df = pd.read_excel(file_path)
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    required = {"Product", "Division", "Month", "Actuals"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Actuals workbook missing required columns: {', '.join(sorted(missing))}")
    df = df[["Product", "Division", "Month", "Actuals"]].copy()
    df["Product"] = df["Product"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    df["Division"] = df["Division"].astype(str).str.strip().str.upper()
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["Actuals"] = pd.to_numeric(df["Actuals"], errors="coerce").fillna(0.0)
    return df


def get_exam_proc_d100_scope(
    project_flow_df: pd.DataFrame,
    uom_df: pd.DataFrame,
    business_unit: str = "D100",
) -> list[str]:
    if project_flow_df.empty or uom_df.empty:
        return []
    uom = uom_df.copy()
    uom["business_unit_code"] = uom["business_unit_code"].astype(str).str.strip().str.upper()
    uom["group_key"] = uom["group_key"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    uom["Units"] = uom["Units"].astype(str).str.strip().str.casefold()
    valid_uom = uom[
        uom["business_unit_code"].eq(business_unit)
        & uom["Units"].str.contains("quantity|unit", regex=True, na=False)
    ]
    valid_products = set(valid_uom["group_key"])
    pf_products = set(project_flow_df["matched_product_code"].astype(str).str.strip())
    scoped = sorted(valid_products & pf_products)
    LOGGER.info("Scoped %d D100 exam/procedure quantity products.", len(scoped))
    return scoped


def build_project_flow_history(
    project_flow_df: pd.DataFrame,
    actuals_df: pd.DataFrame,
    scoped_products: Iterable[str],
    business_unit: str = "D100",
) -> pd.DataFrame:
    products = {str(value).strip() for value in scoped_products if str(value).strip()}
    pf = project_flow_df.copy()
    pf = pf[pf["matched_product_code"].astype(str).isin(products)].copy()
    pf["product_code"] = pf["matched_product_code"].astype(str).str.strip()
    pf = (
        pf.groupby(["month_start", "product_code"], as_index=False)
        .agg(
            project_volume=("project_volume", "sum"),
            flow_volume=("flow_volume", "sum"),
        )
    )
    pf["project_share"] = np.where(
        (pf["project_volume"] + pf["flow_volume"]) > 0,
        pf["project_volume"] / (pf["project_volume"] + pf["flow_volume"]),
        0.0,
    )
    actuals = actuals_df.copy()
    actuals = actuals[
        actuals["Division"].eq(business_unit) & actuals["Product"].astype(str).isin(products)
    ].copy()
    actuals = actuals.rename(
        columns={"Product": "product_code", "Division": "business_unit", "Month": "month_start", "Actuals": "actuals"}
    )
    history = actuals.merge(pf, on=["month_start", "product_code"], how="left")
    history["business_unit"] = business_unit
    history["project_volume"] = pd.to_numeric(history["project_volume"], errors="coerce").fillna(0.0)
    history["flow_volume"] = pd.to_numeric(history["flow_volume"], errors="coerce").fillna(0.0)
    history["project_share"] = pd.to_numeric(history["project_share"], errors="coerce").fillna(0.0)
    history["observed_project_volume"] = history["project_volume"]
    history["actuals"] = pd.to_numeric(history["actuals"], errors="coerce").fillna(0.0)
    return history.sort_values(["product_code", "month_start"]).reset_index(drop=True)


def _trailing_product_baseline(history: pd.DataFrame, as_of_month: pd.Timestamp) -> pd.DataFrame:
    hist = history[history["month_start"] < as_of_month].copy()
    if hist.empty:
        return pd.DataFrame(columns=["product_code", "calibrated_project_volume", "project_share_baseline"])
    records = []
    for product_code, group in hist.groupby("product_code", dropna=False):
        group = group.sort_values("month_start").tail(6)
        share_values = pd.to_numeric(group["project_share"], errors="coerce").dropna()
        project_values = pd.to_numeric(group["observed_project_volume"], errors="coerce").dropna()
        actual_values = pd.to_numeric(group["actuals"], errors="coerce").dropna()
        share_baseline = float(share_values.mean()) if not share_values.empty else 0.0
        project_baseline = float(project_values.mean()) if not project_values.empty else 0.0
        actual_baseline = float(actual_values.mean()) if not actual_values.empty else 0.0
        calibrated = max(project_baseline, actual_baseline * share_baseline)
        records.append(
            {
                "product_code": str(product_code),
                "project_share_baseline": share_baseline,
                "observed_project_volume_baseline": project_baseline,
                "actuals_baseline": actual_baseline,
                "calibrated_project_volume": calibrated,
            }
        )
    return pd.DataFrame(records)


def calibrate_exam_proc_forecast(
    forecast_agg: pd.DataFrame,
    line_scores: pd.DataFrame,
    history: pd.DataFrame,
    business_unit: str = "D100",
) -> tuple[pd.DataFrame, pd.DataFrame]:
    agg = forecast_agg.copy()
    lines = line_scores.copy()
    if agg.empty:
        return agg, pd.DataFrame()
    agg["product_code"] = agg["product_code"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    agg["forecast_month"] = pd.to_datetime(agg["forecast_month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    lines["product_code"] = lines["product_code"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    latest_snapshot = pd.to_datetime(lines["snapshot_month"], errors="coerce").max()
    if pd.isna(latest_snapshot):
        raise ValueError("Line scores do not contain a valid snapshot_month.")

    baseline = _trailing_product_baseline(history, as_of_month=pd.Timestamp(latest_snapshot))
    raw = (
        agg[agg["business_unit"].astype(str).eq(business_unit)].copy()
        .rename(columns={"expected_value": "raw_hazard_expected_volume", "forecast_month": "month_start"})
    )
    calibrated = raw.merge(baseline, on="product_code", how="left")
    calibrated["calibration_source"] = np.where(
        calibrated["calibrated_project_volume"].notna(),
        "project_flow_history",
        "none",
    )
    calibrated["calibrated_project_volume"] = pd.to_numeric(
        calibrated["calibrated_project_volume"], errors="coerce"
    ).fillna(0.0)
    calibrated["raw_hazard_expected_volume"] = pd.to_numeric(
        calibrated["raw_hazard_expected_volume"], errors="coerce"
    ).fillna(0.0)
    product_total = calibrated.groupby("product_code")["raw_hazard_expected_volume"].transform("sum")
    product_count = calibrated.groupby("product_code")["raw_hazard_expected_volume"].transform("size")
    calibrated["raw_hazard_weight"] = np.where(
        product_total.gt(0),
        calibrated["raw_hazard_expected_volume"] / product_total,
        1.0 / product_count.where(product_count.gt(0), 1.0),
    )
    calibrated["final_allocated_volume"] = (
        calibrated["calibrated_project_volume"] * calibrated["raw_hazard_weight"]
    )
    calibrated = calibrated.merge(
        history[["month_start", "product_code", "business_unit", "actuals", "project_volume", "flow_volume", "project_share"]],
        on=["month_start", "product_code", "business_unit"],
        how="left",
    )
    calibrated["actuals"] = pd.to_numeric(calibrated["actuals"], errors="coerce").fillna(0.0)
    calibrated["project_volume"] = pd.to_numeric(calibrated["project_volume"], errors="coerce").fillna(0.0)
    calibrated["flow_volume"] = pd.to_numeric(calibrated["flow_volume"], errors="coerce").fillna(0.0)
    calibrated["project_share"] = pd.to_numeric(calibrated["project_share"], errors="coerce").fillna(
        calibrated["project_share_baseline"].fillna(0.0)
    )

    review = calibrated[
        [
            "month_start",
            "product_code",
            "business_unit",
            "actuals",
            "project_volume",
            "flow_volume",
            "project_share",
            "raw_hazard_expected_volume",
            "calibrated_project_volume",
            "raw_hazard_weight",
            "final_allocated_volume",
            "calibration_source",
            "project_share_baseline",
            "observed_project_volume_baseline",
            "actuals_baseline",
        ]
    ].copy()
    return calibrated, review
