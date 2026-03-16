"""Build discrete-time hazard labels for pipeline snapshots."""

from __future__ import annotations

import logging
from typing import Iterable, Literal

import pandas as pd

LOGGER = logging.getLogger(__name__)

WON_STAGE = "8-PO In House"


def _pick_close_date(df_closed: pd.DataFrame) -> pd.Series:
    for col in ("close_date_actual", "Close Date", "close_date", "close_date_expected"):
        if col in df_closed.columns:
            return pd.to_datetime(df_closed[col], errors="coerce")
    return pd.to_datetime(pd.Series([pd.NaT] * len(df_closed)), errors="coerce")


def _derive_is_won(df_closed: pd.DataFrame) -> pd.Series:
    for col in ("is_won", "Closed_Won", "closed_won"):
        if col in df_closed.columns:
            return df_closed[col].astype(bool)
    for col in ("Stage", "stage"):
        if col in df_closed.columns:
            return df_closed[col].astype(str).str.strip().eq(WON_STAGE)
    return pd.Series([False] * len(df_closed))


def _prepare_closed(df_closed: pd.DataFrame) -> pd.DataFrame:
    df = df_closed.copy()
    df["actual_close_date"] = _pick_close_date(df)
    df["is_won"] = _derive_is_won(df)
    if "opp_key_day" not in df.columns and "opp_key" in df.columns:
        df["opp_key_day"] = df["opp_key"]
    if "opp_key_month" not in df.columns:
        df["opp_key_month"] = pd.NA
    keep_cols = [
        "opp_key_day",
        "opp_key_month",
        "opp_key_fallback_day",
        "opp_key_fallback_month",
        "actual_close_date",
        "is_won",
    ]
    for col in keep_cols:
        if col not in df.columns:
            df[col] = pd.NA
    df = df.dropna(subset=["opp_key_day", "opp_key_fallback_day"], how="all")
    df = df[keep_cols]
    if df.empty:
        return df
    grouped = (
        df.groupby("opp_key_day", as_index=False)
        .agg(
            actual_close_date=("actual_close_date", "min"),
            is_won=("is_won", "max"),
            opp_key_month=("opp_key_month", "first"),
            opp_key_fallback_day=("opp_key_fallback_day", "first"),
            opp_key_fallback_month=("opp_key_fallback_month", "first"),
        )
    )
    grouped["actual_close_month"] = grouped["actual_close_date"].dt.to_period("M")
    return grouped


def build_hazard_rows(
    df_panel: pd.DataFrame,
    df_closed: pd.DataFrame,
    horizons: Iterable[int] = range(1, 13),
    mode: Literal["won", "any"] = "won",
) -> pd.DataFrame:
    if df_panel.empty:
        LOGGER.info("No panel rows provided for label build.")
        return df_panel.copy()

    closed_prepped = _prepare_closed(df_closed)
    # Collision diagnostic for opp_key_month
    if "opp_key_month" in closed_prepped.columns:
        collision = (
            closed_prepped.dropna(subset=["opp_key_month"])
            .groupby("opp_key_month")["opp_key_day"]
            .nunique()
            .reset_index(name="distinct_day_keys")
        )
        collision = collision[collision["distinct_day_keys"] > 1]
        if not collision.empty:
            top = collision.sort_values("distinct_day_keys", ascending=False).head(20)
            LOGGER.warning("opp_key_month collisions (top 20): %s", top.to_dict("records"))

    merged = df_panel.merge(closed_prepped, on="opp_key_day", how="left", suffixes=("", "_closed"))
    if "opp_key_month" not in merged.columns:
        if "opp_key_month_closed" in merged.columns:
            merged["opp_key_month"] = merged["opp_key_month_closed"]
    if "opp_key_month_closed" in merged.columns:
        merged = merged.drop(columns=["opp_key_month_closed"])

    match_day_count = merged["actual_close_month"].notna().sum()
    match_month_additional = 0
    match_fallback_day_additional = 0
    match_fallback_month_additional = 0

    if "opp_key_fallback_day" in merged.columns and "opp_key_fallback_day" in closed_prepped.columns:
        closed_fallback_day = (
            closed_prepped.dropna(subset=["opp_key_fallback_day"])
            .groupby("opp_key_fallback_day", as_index=False)
            .agg(
                actual_close_date=("actual_close_date", "min"),
                is_won=("is_won", "max"),
            )
        )
        closed_fallback_day["actual_close_month"] = closed_fallback_day["actual_close_date"].dt.to_period("M")
        merged_fallback_day = merged.merge(
            closed_fallback_day,
            on="opp_key_fallback_day",
            how="left",
            suffixes=("", "_fd"),
        )
        missing_mask = merged_fallback_day["actual_close_month"].isna() & merged_fallback_day["actual_close_month_fd"].notna()
        match_fallback_day_additional = int(missing_mask.sum())
        if match_fallback_day_additional:
            merged.loc[missing_mask, "actual_close_date"] = merged_fallback_day.loc[
                missing_mask, "actual_close_date_fd"
            ].values
            merged.loc[missing_mask, "actual_close_month"] = merged_fallback_day.loc[
                missing_mask, "actual_close_month_fd"
            ].values
            merged.loc[missing_mask, "is_won"] = merged_fallback_day.loc[
                missing_mask, "is_won_fd"
            ].values

    if "opp_key_month" in merged.columns:
        closed_month = (
            closed_prepped.dropna(subset=["opp_key_month"])
            .groupby("opp_key_month", as_index=False)
            .agg(
                actual_close_date=("actual_close_date", "min"),
                is_won=("is_won", "max"),
            )
        )
        closed_month["actual_close_month"] = closed_month["actual_close_date"].dt.to_period("M")
        merged_month = merged.merge(
            closed_month,
            on="opp_key_month",
            how="left",
            suffixes=("", "_m"),
        )
        missing_mask = merged_month["actual_close_month"].isna() & merged_month["actual_close_month_m"].notna()
        match_month_additional = int(missing_mask.sum())
        if match_month_additional:
            merged.loc[missing_mask, "actual_close_date"] = merged_month.loc[
                missing_mask, "actual_close_date_m"
            ].values
            merged.loc[missing_mask, "actual_close_month"] = merged_month.loc[
                missing_mask, "actual_close_month_m"
            ].values
            merged.loc[missing_mask, "is_won"] = merged_month.loc[
                missing_mask, "is_won_m"
            ].values

    if "opp_key_fallback_month" in merged.columns and "opp_key_fallback_month" in closed_prepped.columns:
        closed_fallback_month = (
            closed_prepped.dropna(subset=["opp_key_fallback_month"])
            .groupby("opp_key_fallback_month", as_index=False)
            .agg(
                actual_close_date=("actual_close_date", "min"),
                is_won=("is_won", "max"),
            )
        )
        closed_fallback_month["actual_close_month"] = closed_fallback_month["actual_close_date"].dt.to_period("M")
        merged_fallback_month = merged.merge(
            closed_fallback_month,
            on="opp_key_fallback_month",
            how="left",
            suffixes=("", "_fm"),
        )
        missing_mask = merged_fallback_month["actual_close_month"].isna() & merged_fallback_month["actual_close_month_fm"].notna()
        match_fallback_month_additional = int(missing_mask.sum())
        if match_fallback_month_additional:
            merged.loc[missing_mask, "actual_close_date"] = merged_fallback_month.loc[
                missing_mask, "actual_close_date_fm"
            ].values
            merged.loc[missing_mask, "actual_close_month"] = merged_fallback_month.loc[
                missing_mask, "actual_close_month_fm"
            ].values
            merged.loc[missing_mask, "is_won"] = merged_fallback_month.loc[
                missing_mask, "is_won_fm"
            ].values

    final_match = merged["actual_close_month"].notna().sum()
    match_rate = final_match / len(merged) if len(merged) else 0
    LOGGER.info("Match day count: %d", match_day_count)
    LOGGER.info("Match fallback day additional count: %d", match_fallback_day_additional)
    LOGGER.info("Match month additional count: %d", match_month_additional)
    LOGGER.info("Match fallback month additional count: %d", match_fallback_month_additional)
    LOGGER.info("Final match rate: %.2f%%", match_rate * 100)

    merged["snapshot_month"] = pd.to_datetime(
        merged.get("snapshot_month"), errors="coerce"
    ).dt.to_period("M")

    if mode not in ("won", "any"):
        raise ValueError("mode must be 'won' or 'any'")

    if "actual_close_month" in merged.columns:
        merged = merged[
            merged["actual_close_month"].isna()
            | (merged["snapshot_month"] < merged["actual_close_month"])
        ]

    records = []
    for horizon in horizons:
        horizon = int(horizon)
        df_h = merged.copy()
        df_h["horizon"] = horizon
        target_month = df_h["snapshot_month"] + horizon
        if mode == "won":
            y_mask = (
                df_h["actual_close_month"].notna()
                & (df_h["actual_close_month"] == target_month)
                & (df_h["is_won"] == True)  # noqa: E712
            )
        else:
            y_mask = (
                df_h["actual_close_month"].notna()
                & (df_h["actual_close_month"] == target_month)
            )
        df_h["y"] = y_mask.astype(int)
        records.append(df_h)

    df_train = pd.concat(records, ignore_index=True)
    LOGGER.info("Hazard training rows: %d", len(df_train))
    return df_train
