from __future__ import annotations

import unittest

import numpy as np
import pandas as pd
from pandas.testing import assert_series_equal
from sklearn.metrics import mean_absolute_error, mean_squared_error

from src.demand_forecast.metrics import (
    assign_recency_weights,
    compute_wape,
    month_diff,
    rolling_origin_cv_sba,
    safe_mae,
    safe_mae_finite,
    safe_nanmean,
    safe_rmse,
    sba_forecast_value,
    weighted_mae,
)


def legacy_safe_mae(y_true, y_pred):
    y_true = np.asarray(y_true)
    y_pred = np.asarray(y_pred)
    mask = (~np.isnan(y_true)) & (~np.isnan(y_pred))
    if mask.sum() == 0:
        return np.nan
    return mean_absolute_error(y_true[mask], y_pred[mask])


def legacy_safe_mae_finite(y_true, y_pred):
    y_true = pd.Series(y_true).astype(float)
    y_pred = pd.Series(y_pred).astype(float)
    mask = np.isfinite(y_true.values) & np.isfinite(y_pred.values)
    if not mask.any():
        return np.nan
    return float(np.mean(np.abs(y_true.values[mask] - y_pred.values[mask])))


def legacy_safe_rmse(y_true, y_pred):
    y_true = np.asarray(y_true, dtype="float64")
    y_pred = np.asarray(y_pred, dtype="float64")
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    if mask.sum() == 0:
        return np.nan
    return np.sqrt(mean_squared_error(y_true[mask], y_pred[mask]))


def legacy_month_diff(later: pd.Timestamp, earlier: pd.Timestamp) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def legacy_safe_nanmean(values):
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return np.nan
    if np.isnan(arr).all():
        return np.nan
    return float(np.nanmean(arr))


def legacy_compute_wape(actual, forecast, eps: float = 1e-9) -> float:
    actual = np.asarray(actual, dtype=float)
    forecast = np.asarray(forecast, dtype=float)
    mask = np.isfinite(actual) & np.isfinite(forecast)
    if not mask.any():
        return np.nan
    denom = np.sum(np.abs(actual[mask]))
    if denom <= eps:
        return np.nan
    return float(np.sum(np.abs(actual[mask] - forecast[mask])) / denom)


def legacy_assign_recency_weights(dates: pd.Series) -> pd.Series:
    dates = pd.to_datetime(pd.Series(dates), errors="coerce").dt.to_period("M").dt.to_timestamp()
    if dates.isna().all():
        return pd.Series(np.nan, index=dates.index)

    max_date = dates.max()
    months_back = dates.apply(lambda d: legacy_month_diff(max_date, d))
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


def legacy_weighted_mae(y_true, y_pred, dates) -> float:
    y_true = pd.Series(y_true).astype(float)
    y_pred = pd.Series(y_pred).astype(float)
    weights = legacy_assign_recency_weights(pd.Series(dates)).fillna(0.0)
    mask = np.isfinite(y_true.values) & np.isfinite(y_pred.values) & np.isfinite(weights.values)
    if not mask.any():
        return np.nan
    abs_err = np.abs(y_pred.values[mask] - y_true.values[mask])
    return float(np.sum(weights.values[mask] * abs_err))


def legacy_sba_forecast_value(y_train: pd.Series, alpha: float = 0.1) -> float:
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


def legacy_rolling_origin_cv_sba(y: pd.Series, alpha: float = 0.1, horizon: int = 1, min_obs: int = 24) -> float:
    y = pd.Series(y).astype(float).dropna()
    n = len(y)
    if n < min_obs + horizon:
        return np.nan

    errors = []
    for origin in range(min_obs, n - horizon + 1):
        y_train = y.iloc[:origin]
        y_test = y.iloc[origin:origin + horizon]
        forecast_value = legacy_sba_forecast_value(y_train, alpha=alpha)
        preds = np.repeat(forecast_value, len(y_test))
        err = legacy_safe_mae(y_test.values, preds)
        if not np.isnan(err):
            errors.append(err)

    if not errors:
        return np.nan
    return float(np.mean(errors))


class TestMetricsParity(unittest.TestCase):
    def test_safe_mae_parity(self) -> None:
        y_true = [1.0, np.nan, 3.0, 4.0]
        y_pred = [1.2, 9.0, np.nan, 3.0]
        self.assertAlmostEqual(safe_mae(y_true, y_pred), legacy_safe_mae(y_true, y_pred))

    def test_safe_mae_finite_parity(self) -> None:
        y_true = [1.0, np.nan, np.inf, 4.0]
        y_pred = [1.2, 9.0, 3.0, np.inf]
        self.assertAlmostEqual(safe_mae_finite(y_true, y_pred), legacy_safe_mae_finite(y_true, y_pred))

    def test_safe_rmse_parity(self) -> None:
        y_true = [2.0, np.nan, 5.0]
        y_pred = [1.0, 9.0, 4.0]
        self.assertAlmostEqual(safe_rmse(y_true, y_pred), legacy_safe_rmse(y_true, y_pred))

    def test_month_diff_and_nanmean_parity(self) -> None:
        later = pd.Timestamp("2026-03-01")
        earlier = pd.Timestamp("2025-12-01")
        self.assertEqual(month_diff(later, earlier), legacy_month_diff(later, earlier))
        values = [1.0, np.nan, 3.0]
        self.assertAlmostEqual(safe_nanmean(values), legacy_safe_nanmean(values))

    def test_compute_wape_parity(self) -> None:
        actual = [10.0, 20.0, 30.0]
        forecast = [8.0, 19.0, 35.0]
        self.assertAlmostEqual(compute_wape(actual, forecast), legacy_compute_wape(actual, forecast))

    def test_recency_weights_and_weighted_mae_parity(self) -> None:
        dates = pd.Series(pd.to_datetime(["2025-07-01", "2025-10-01", "2025-12-01"]))
        expected_w = legacy_assign_recency_weights(dates)
        actual_w = assign_recency_weights(dates)
        assert_series_equal(actual_w, expected_w)

        y_true = [100.0, 110.0, 120.0]
        y_pred = [95.0, 108.0, 125.0]
        self.assertAlmostEqual(weighted_mae(y_true, y_pred, dates), legacy_weighted_mae(y_true, y_pred, dates))

    def test_sba_functions_parity(self) -> None:
        y = pd.Series([0, 2, 0, 0, 4, 0, 3, 0, 0, 1, 0, 0, 5, 0, 0, 2, 0, 0, 0, 3, 0, 1, 0, 0, 2, 0, 4, 0, 1, 0])
        self.assertAlmostEqual(sba_forecast_value(y, alpha=0.1), legacy_sba_forecast_value(y, alpha=0.1))
        self.assertAlmostEqual(
            rolling_origin_cv_sba(y, alpha=0.1, horizon=1, min_obs=24),
            legacy_rolling_origin_cv_sba(y, alpha=0.1, horizon=1, min_obs=24),
        )


if __name__ == "__main__":
    unittest.main()

