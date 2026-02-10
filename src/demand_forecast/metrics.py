from __future__ import annotations

from typing import List, Optional, Union

import numpy as np
import pandas as pd
from sklearn.metrics import mean_absolute_error, mean_squared_error


def month_diff(later: pd.Timestamp, earlier: pd.Timestamp) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def safe_nanmean(values: List[Optional[Union[float, int]]]) -> float:
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return np.nan
    if np.isnan(arr).all():
        return np.nan
    return float(np.nanmean(arr))


def safe_mae(y_true, y_pred) -> float:
    """Legacy-compatible MAE that ignores NaN pairs."""
    y_true = np.asarray(y_true)
    y_pred = np.asarray(y_pred)
    mask = (~np.isnan(y_true)) & (~np.isnan(y_pred))
    if mask.sum() == 0:
        return np.nan
    return float(mean_absolute_error(y_true[mask], y_pred[mask]))


def safe_mae_finite(y_true, y_pred) -> float:
    """MAE that ignores NaN and inf pairs."""
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    if mask.sum() == 0:
        return np.nan
    return float(np.mean(np.abs(y_true[mask] - y_pred[mask])))


def safe_rmse(y_true, y_pred) -> float:
    y_true = np.asarray(y_true, dtype="float64")
    y_pred = np.asarray(y_pred, dtype="float64")
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    if mask.sum() == 0:
        return np.nan
    return float(np.sqrt(mean_squared_error(y_true[mask], y_pred[mask])))


def compute_wape(actual, forecast, eps: float = 1e-9) -> float:
    actual = np.asarray(actual, dtype=float)
    forecast = np.asarray(forecast, dtype=float)
    mask = np.isfinite(actual) & np.isfinite(forecast)
    if not mask.any():
        return np.nan
    denom = np.sum(np.abs(actual[mask]))
    if denom <= eps:
        return np.nan
    return float(np.sum(np.abs(actual[mask] - forecast[mask])) / denom)


def assign_recency_weights(dates: pd.Series) -> pd.Series:
    """
    Weights:
    - most recent 3 months = 55%
    - months 4-6 = 30%
    - months 7-12 = 15%
    """
    dates = pd.to_datetime(pd.Series(dates), errors="coerce").dt.to_period("M").dt.to_timestamp()
    if dates.isna().all():
        return pd.Series(np.nan, index=dates.index)

    max_date = dates.max()
    months_back = dates.apply(lambda d: month_diff(max_date, d))
    buckets = pd.Series(index=dates.index, dtype="object")
    buckets[months_back <= 2] = "recent"
    buckets[(months_back >= 3) & (months_back <= 5)] = "mid"
    buckets[months_back >= 6] = "old"

    base_weights = {"recent": 0.55, "mid": 0.30, "old": 0.15}
    counts = buckets.value_counts()
    present = {k: v for k, v in base_weights.items() if counts.get(k, 0) > 0}
    total = sum(present.values())
    if total <= 0:
        return pd.Series(np.nan, index=dates.index)

    normalized = {k: v / total for k, v in present.items()}
    weights = pd.Series(index=dates.index, dtype="float64")
    for bucket, weight in normalized.items():
        count = counts.get(bucket, 0)
        if count:
            weights[buckets == bucket] = weight / float(count)
    return weights


def weighted_mae(y_true, y_pred, dates) -> float:
    y_true = pd.Series(y_true).astype(float)
    y_pred = pd.Series(y_pred).astype(float)
    weights = assign_recency_weights(pd.Series(dates)).fillna(0.0)
    mask = np.isfinite(y_true.values) & np.isfinite(y_pred.values) & np.isfinite(weights.values)
    if not mask.any():
        return np.nan
    abs_err = np.abs(y_pred.values[mask] - y_true.values[mask])
    return float(np.sum(weights.values[mask] * abs_err))


def sba_forecast_value(y_train: pd.Series, alpha: float = 0.1) -> float:
    y = pd.Series(y_train).astype(float).dropna()
    if y.empty:
        return np.nan

    z = None
    p = None
    q = 0.0
    for demand in y.values:
        q += 1.0
        if demand > 0:
            if z is None:
                z = float(demand)
                p = float(q)
            else:
                z = z + alpha * (float(demand) - z)
                p = p + alpha * (q - p)
            q = 0.0

    if z is None or p is None or p == 0:
        return 0.0
    return float((1.0 - alpha / 2.0) * (z / p))


def rolling_origin_cv_sba(
    y: pd.Series,
    alpha: float = 0.1,
    horizon: int = 1,
    min_obs: int = 24,
) -> float:
    y = pd.Series(y).astype(float).dropna()
    n = len(y)
    if n < min_obs + horizon:
        return np.nan

    errors = []
    for origin in range(min_obs, n - horizon + 1):
        y_train = y.iloc[:origin]
        y_test = y.iloc[origin:origin + horizon]
        forecast_value = sba_forecast_value(y_train, alpha=alpha)
        preds = np.repeat(forecast_value, len(y_test))
        err = safe_mae(y_test.values, preds)
        if not np.isnan(err):
            errors.append(err)

    if not errors:
        return np.nan
    return float(np.mean(errors))

