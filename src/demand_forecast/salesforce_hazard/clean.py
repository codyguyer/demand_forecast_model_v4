"""Cleaning helpers for Salesforce pipeline snapshots."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import pandas as pd
import yaml

from ..pipeline_zero_line import POLICY_EXCLUDE, frame_zero_line_mask, resolve_policy

LOGGER = logging.getLogger(__name__)

NUMERIC_COLUMNS = [
    "quantity",
    "total_price",
    "factored_revenue",
    "factored_quantity",
    "probability",
]

DATE_COLUMNS = [
    "month",
    "close_date_expected",
    "created_date",
    "last_modified_date",
    "last_stage_change_date",
    "demand_planning_last_modified",
    "demand_planning_need_by_date",
]


def load_columns_config(path: Path | str) -> Dict[str, object]:
    config_path = Path(path)
    with config_path.open("r", encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    if not isinstance(config, dict):
        raise ValueError(f"Invalid columns config at {config_path}")
    return config


def _parse_yy_m(series: pd.Series) -> pd.Series:
    if series.empty:
        return pd.to_datetime(series, errors="coerce")
    text = series.astype(str).str.strip()
    text = text.where(~series.isna(), None)
    text = text.replace({"": None})
    text = text.str.replace(r"^(\d{2})/(\d{1})$", r"\1/0\2", regex=True)
    return pd.to_datetime(text, format="%y/%m", errors="coerce")


def _normalize_text(series: pd.Series) -> pd.Series:
    if series.empty:
        return series
    text = series.astype(str)
    text = text.where(~series.isna(), None)
    text = text.str.strip()
    text = text.str.replace(r"\s+", " ", regex=True)
    return text


def _coerce_numeric(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    for col in columns:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def _coerce_dates(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    for col in columns:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")
    return df


def rename_columns(df: pd.DataFrame, config: Dict[str, object]) -> pd.DataFrame:
    mapping = config.get("columns", {})
    if not isinstance(mapping, dict):
        raise ValueError("columns.yaml missing 'columns' mapping")
    rename_map = {raw: canonical for raw, canonical in mapping.items() if raw in df.columns}
    df = df.rename(columns=rename_map)

    null_if_missing = config.get("null_if_missing", [])
    if not isinstance(null_if_missing, list):
        raise ValueError("columns.yaml 'null_if_missing' must be a list")
    for canonical in null_if_missing:
        if canonical not in df.columns:
            df[canonical] = pd.NA
    return df


def apply_zero_line_rule(df: pd.DataFrame, zero_line_policy: Optional[str] = None) -> pd.DataFrame:
    """0%/$0 rule (2026-11-23): such a line contributes 0 units.

    The row is kept (it still counts as an opportunity line and keeps its stage,
    dates and labels); only ``quantity`` is set to 0 so every unit sum and the
    expected-units scoring downstream see 0. ``zero_prob_zero_price`` flags it.
    """
    mask = frame_zero_line_mask(df, probability_col="probability", total_price_col="total_price")
    df["zero_prob_zero_price"] = mask
    if mask.any() and resolve_policy(zero_line_policy) == POLICY_EXCLUDE and "quantity" in df.columns:
        df.loc[mask, "quantity"] = 0.0
        LOGGER.info("Zero-line rule: %d line(s) with 0%% probability and $0 price set to 0 units", int(mask.sum()))
    return df


def clean_snapshots(
    df: pd.DataFrame, config_path: Path | str, zero_line_policy: Optional[str] = None
) -> pd.DataFrame:
    config = load_columns_config(config_path)
    df = df.copy()
    df = rename_columns(df, config)

    object_cols: List[str] = [
        col for col in df.columns if df[col].dtype == object or pd.api.types.is_string_dtype(df[col])
    ]
    for col in object_cols:
        df[col] = _normalize_text(df[col])

    if "created_date" in df.columns:
        created_series = df["created_date"]
        created_text = created_series.astype(str).str.strip()
        created_text = created_text.where(~created_series.isna(), None)
        created_text = created_text.replace({"": None})
        is_yy_m = created_text.dropna().str.match(r"^\d{2}/\d{1,2}$")
        if not is_yy_m.empty and is_yy_m.all():
            df["created_date"] = _parse_yy_m(created_series)
        else:
            df["created_date"] = pd.to_datetime(created_series, errors="coerce")

    if "month" in df.columns:
        month_series = df["month"]
        month_text = month_series.astype(str).str.strip()
        month_text = month_text.where(~month_series.isna(), None)
        month_text = month_text.replace({"": None})
        is_yy_m = month_text.dropna().str.match(r"^\d{2}/\d{1,2}$")
        if not is_yy_m.empty and is_yy_m.all():
            df["month"] = _parse_yy_m(month_series)
        else:
            df["month"] = pd.to_datetime(month_series, errors="coerce")

    df = _coerce_dates(df, [col for col in DATE_COLUMNS if col != "month"])
    df = _coerce_numeric(df, NUMERIC_COLUMNS)
    df = apply_zero_line_rule(df, zero_line_policy)

    if "month" in df.columns:
        snapshot_month = pd.to_datetime(df["month"], errors="coerce")
        df["snapshot_month"] = snapshot_month.dt.to_period("M").dt.to_timestamp()
    else:
        df["snapshot_month"] = pd.NaT

    df["expected_close_date_clean"] = pd.to_datetime(
        df.get("close_date_expected"), errors="coerce"
    )

    snapshot_year = df["snapshot_month"].dt.year
    expected_year = df["expected_close_date_clean"].dt.year
    df["expected_close_outlier_year"] = (expected_year > (snapshot_year + 5)).fillna(False)

    created_date = df.get("created_date")
    if created_date is not None:
        df["expected_close_before_created"] = (
            df["expected_close_date_clean"] < created_date
        ).fillna(False)
    else:
        df["expected_close_before_created"] = False

    LOGGER.info("Cleaned snapshot rows: %d", len(df))
    return df
