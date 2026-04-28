"""Build a snapshot panel with push features."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Iterable

import numpy as np
import pandas as pd

from .keys import normalize_series

LOGGER = logging.getLogger(__name__)
SUM_TOTAL_PRICE_ON_DEDUPE = True


def _month_index(series: pd.Series) -> pd.Series:
    return series.dt.year * 12 + series.dt.month


def _ensure_line_key(df: pd.DataFrame) -> pd.DataFrame:
    if "line_key" in df.columns:
        return df
    df = df.copy()
    if "product_code" not in df.columns or "opp_key" not in df.columns:
        df["line_key"] = pd.NA
        return df
    product_norm = normalize_series(df["product_code"])
    opp_key = df["opp_key"]
    raw = opp_key.astype(str) + "|" + product_norm
    raw = raw.where(opp_key.notna() & product_norm.ne(""), None)
    df["line_key"] = raw.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    return df


def _derive_is_won(df_closed: pd.DataFrame) -> pd.Series:
    for col in ("is_won", "Closed_Won", "closed_won"):
        if col in df_closed.columns:
            return df_closed[col].astype(bool)
    for col in ("Stage", "stage"):
        if col in df_closed.columns:
            return df_closed[col].astype(str).str.strip().eq("8-PO In House")
    return pd.Series([False] * len(df_closed))


def _pick_closed_date(df_closed: pd.DataFrame) -> pd.Series:
    for col in ("close_date_actual", "Close Date", "close_date", "close_date_expected"):
        if col in df_closed.columns:
            return pd.to_datetime(df_closed[col], errors="coerce")
    return pd.to_datetime(pd.Series([pd.NaT] * len(df_closed)), errors="coerce")


def _attach_point_in_time_rate(
    snapshots: pd.DataFrame,
    closed: pd.DataFrame,
    snapshot_col: str,
    closed_col: str,
    output_col: str,
) -> pd.DataFrame:
    result = snapshots.copy()
    result[output_col] = pd.NA
    if snapshot_col not in result.columns or closed_col not in closed.columns:
        return result

    snapshot_keys = normalize_series(result[snapshot_col])
    closed_keys = normalize_series(closed[closed_col])
    close_dates = _pick_closed_date(closed)
    close_month = close_dates.dt.to_period("M").dt.to_timestamp()
    closed_prepped = pd.DataFrame(
        {
            "rate_key": closed_keys,
            "close_month": close_month,
            "is_won": closed["is_won"].astype(float),
        }
    )
    closed_prepped = closed_prepped.dropna(subset=["close_month"])
    closed_prepped = closed_prepped[closed_prepped["rate_key"].ne("")]
    if closed_prepped.empty:
        return result

    monthly = (
        closed_prepped.groupby(["rate_key", "close_month"], as_index=False)
        .agg(wins=("is_won", "sum"), total=("is_won", "size"))
        .sort_values(["rate_key", "close_month"])
    )
    monthly["wins_cum"] = monthly.groupby("rate_key")["wins"].cumsum()
    monthly["total_cum"] = monthly.groupby("rate_key")["total"].cumsum()

    # Per-rate_key searchsorted: for each snapshot row, find the latest close_month
    # strictly before snapshot_month and take its cumulative win rate. This replaces
    # pd.merge_asof, which in pandas 3.0 requires the left key to be monotonic
    # globally even when ``by`` is supplied — a constraint NaT values break.
    snapshot_month_dt = pd.to_datetime(result["snapshot_month"], errors="coerce")
    rates = np.full(len(result), np.nan, dtype=float)

    monthly_by_key: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for key, group in monthly.groupby("rate_key", sort=False):
        cm = pd.to_datetime(group["close_month"]).to_numpy(dtype="datetime64[ns]")
        wc = group["wins_cum"].to_numpy(dtype=float)
        tc = group["total_cum"].to_numpy(dtype=float)
        order = np.argsort(cm, kind="stable")
        monthly_by_key[key] = (cm[order], wc[order], tc[order])

    snap_dt_arr = snapshot_month_dt.to_numpy(dtype="datetime64[ns]")
    snap_key_arr = snapshot_keys.to_numpy()
    for i in range(len(result)):
        key = snap_key_arr[i]
        snap_t = snap_dt_arr[i]
        if not isinstance(key, str) or not key or pd.isna(snap_t):
            continue
        bucket = monthly_by_key.get(key)
        if bucket is None:
            continue
        cm_arr, wc_arr, tc_arr = bucket
        idx = np.searchsorted(cm_arr, snap_t, side="left") - 1
        if idx < 0:
            continue
        denom = tc_arr[idx]
        if denom > 0:
            rates[i] = wc_arr[idx] / denom

    result[output_col] = rates
    return result


def _dedupe_monthly(df: pd.DataFrame) -> pd.DataFrame:
    required = {"opp_key", "product_code", "snapshot_month"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Missing required columns for panel: {', '.join(sorted(missing))}")

    df = df.copy()
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"], errors="coerce")

    sum_cols = [col for col in ["quantity", "factored_quantity", "factored_revenue"] if col in df.columns]

    group_sizes = df.groupby(["opp_key", "product_code", "snapshot_month"]).size()
    dup_groups = group_sizes[group_sizes > 1]
    if not dup_groups.empty:
        LOGGER.info("Duplicate groups detected: %d", len(dup_groups))
        if "total_price" in df.columns:
            price_checks = (
                df.groupby(["opp_key", "product_code", "snapshot_month"])["total_price"]
                .agg(["sum", "max"])
                .reset_index()
            )
            mismatch = price_checks[price_checks["sum"] != price_checks["max"]]
            if not mismatch.empty:
                if SUM_TOTAL_PRICE_ON_DEDUPE:
                    LOGGER.warning(
                        "Duplicate groups with total_price sum != max (will sum): %d",
                        len(mismatch),
                    )
                else:
                    if len(mismatch) >= 10:
                        LOGGER.warning(
                            "Duplicate groups with total_price sum != max: %d", len(mismatch)
                        )
                    else:
                        LOGGER.info(
                            "Duplicate groups with total_price sum != max: %d", len(mismatch)
                        )
                review_keys = mismatch[["opp_key", "product_code", "snapshot_month"]]
                review = df.merge(
                    review_keys,
                    on=["opp_key", "product_code", "snapshot_month"],
                    how="inner",
                )
                review = review.reset_index().rename(columns={"index": "idx"})
                keep_cols = [
                    "opp_key",
                    "product_code",
                    "snapshot_month",
                    "idx",
                    "total_price",
                    "quantity",
                    "last_modified_date",
                ]
                for col in keep_cols:
                    if col not in review.columns:
                        review[col] = pd.NA
                review = review[keep_cols]
                review_path = Path("outputs/duplicate_groups_for_review.csv")
                review_path.parent.mkdir(parents=True, exist_ok=True)
                review.to_csv(review_path, index=False)
                LOGGER.info("Wrote duplicate review CSV to %s", review_path)

    def aggregate(group: pd.DataFrame) -> pd.Series:
        if "month" in group.columns:
            snapshot_dates = pd.to_datetime(group["month"], errors="coerce")
            if snapshot_dates.notna().any():
                group = group.loc[snapshot_dates == snapshot_dates.max()].copy()
        result = {}
        for col in sum_cols:
            result[col] = pd.to_numeric(group[col], errors="coerce").sum()
        if "total_price" in group.columns:
            if SUM_TOTAL_PRICE_ON_DEDUPE:
                result["total_price"] = pd.to_numeric(group["total_price"], errors="coerce").sum()
            else:
                result["total_price"] = pd.to_numeric(group["total_price"], errors="coerce").max()
        if "business_unit" in group.columns:
            bu = group["business_unit"].dropna()
            result["business_unit"] = bu.iloc[0] if not bu.empty else pd.NA
        if "last_modified_date" in group.columns:
            last_modified = pd.to_datetime(group["last_modified_date"], errors="coerce")
            if last_modified.notna().any():
                idx = last_modified.idxmax()
                result["last_modified_date"] = last_modified.max()
            else:
                idx = group.index[0]
                result["last_modified_date"] = pd.NaT
        else:
            idx = group.index[0]
        if "expected_close_date_clean" in group.columns:
            result["expected_close_date_clean"] = group.loc[idx, "expected_close_date_clean"]
        if "stage" in group.columns:
            result["stage"] = group.loc[idx, "stage"]
        if "created_date" in group.columns:
            result["created_date"] = group.loc[idx, "created_date"]
        if "account_name" in group.columns:
            result["account_name"] = group.loc[idx, "account_name"]
        if "opportunity_name" in group.columns:
            result["opportunity_name"] = group.loc[idx, "opportunity_name"]
        if "opportunity_owner" in group.columns:
            result["opportunity_owner"] = group.loc[idx, "opportunity_owner"]
        if "opportunity_id" in group.columns:
            result["opportunity_id"] = group.loc[idx, "opportunity_id"]
        if "opp_key_day" in group.columns:
            result["opp_key_day"] = group.loc[idx, "opp_key_day"]
        if "opp_key_month" in group.columns:
            result["opp_key_month"] = group.loc[idx, "opp_key_month"]
        if "opp_key_fallback_day" in group.columns:
            result["opp_key_fallback_day"] = group.loc[idx, "opp_key_fallback_day"]
        if "opp_key_fallback_month" in group.columns:
            result["opp_key_fallback_month"] = group.loc[idx, "opp_key_fallback_month"]
        return pd.Series(result)

    grouped = (
        df.groupby(["opp_key", "product_code", "snapshot_month"], dropna=False, group_keys=False)
        .apply(aggregate, include_groups=False)
        .reset_index()
    )
    return grouped


def _compute_push_features(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    expected_close = df.get("expected_close_date_clean", pd.Series(pd.NaT, index=df.index))
    df["expected_close_month"] = pd.to_datetime(expected_close, errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["months_to_expected_close"] = (
        _month_index(df["expected_close_month"]) - _month_index(df["snapshot_month"])
    )

    df = _ensure_line_key(df)

    df = df.sort_values(["line_key", "snapshot_month"])
    df["pushed"] = False
    df["push_size_months"] = 0
    df["pushes_last_3"] = 0
    df["pushes_last_6"] = 0

    for line_key, group in df.groupby("line_key"):
        if not line_key or group.empty:
            continue
        group = group.sort_values("snapshot_month").copy()
        exp_month = group["expected_close_month"]
        prev_exp = exp_month.shift(1)
        pushed = exp_month > prev_exp
        push_size = (_month_index(exp_month) - _month_index(prev_exp)).where(pushed, 0)

        month_idx = _month_index(group["snapshot_month"])
        pushed_flags = pushed.fillna(False).astype(int)
        push_last_3 = []
        push_last_6 = []
        for idx, current in enumerate(month_idx):
            if pd.isna(current):
                push_last_3.append(0)
                push_last_6.append(0)
                continue
            window_3 = month_idx >= (current - 2)
            window_6 = month_idx >= (current - 5)
            push_last_3.append(int(pushed_flags[window_3].sum()))
            push_last_6.append(int(pushed_flags[window_6].sum()))

        df.loc[group.index, "pushed"] = pushed.fillna(False).values
        df.loc[group.index, "push_size_months"] = push_size.fillna(0).astype(int).values
        df.loc[group.index, "pushes_last_3"] = push_last_3
        df.loc[group.index, "pushes_last_6"] = push_last_6

    return df


def build_panel(df_snapshots: pd.DataFrame, df_closed: pd.DataFrame | None = None) -> pd.DataFrame:
    if df_snapshots.empty:
        LOGGER.info("No snapshot rows provided for panel build.")
        return df_snapshots.copy()

    deduped = _dedupe_monthly(df_snapshots)
    deduped = _ensure_line_key(deduped)

    if "snapshot_month" in deduped.columns:
        deduped["snapshot_month"] = pd.to_datetime(deduped["snapshot_month"], errors="coerce")
    if "created_date" in deduped.columns:
        created = pd.to_datetime(deduped["created_date"], errors="coerce")
        deduped["months_in_pipeline"] = (
            _month_index(deduped["snapshot_month"]) - _month_index(created)
        )

    if "stage" in deduped.columns and "snapshot_month" in deduped.columns:
        deduped = deduped.sort_values(["line_key", "snapshot_month"])
        deduped["stage_prev"] = deduped.groupby("line_key")["stage"].shift(1)
        month_idx = _month_index(deduped["snapshot_month"])
        stage_change = deduped["stage"] != deduped["stage_prev"]
        last_change = month_idx.where(stage_change).groupby(deduped["line_key"]).ffill()
        deduped["stage_duration"] = (month_idx - last_change).fillna(0).astype(int)

    if df_closed is not None and not df_closed.empty:
        closed = df_closed.copy()
        closed["is_won"] = _derive_is_won(closed)
        if "opportunity_owner" not in closed.columns and "Opportunity Owner" in closed.columns:
            closed["opportunity_owner"] = closed["Opportunity Owner"]
        if "product_code" not in closed.columns and "Product Code" in closed.columns:
            closed["product_code"] = closed["Product Code"]

        if "opportunity_owner" in closed.columns and "opportunity_owner" in deduped.columns:
            deduped = _attach_point_in_time_rate(
                deduped,
                closed,
                snapshot_col="opportunity_owner",
                closed_col="opportunity_owner",
                output_col="owner_historical_win_rate",
            )

        if "product_code" in closed.columns and "product_code" in deduped.columns:
            deduped = _attach_point_in_time_rate(
                deduped,
                closed,
                snapshot_col="product_code",
                closed_col="product_code",
                output_col="product_close_rate",
            )

    panel = _compute_push_features(deduped)
    LOGGER.info("Panel rows: %d", len(panel))
    return panel
