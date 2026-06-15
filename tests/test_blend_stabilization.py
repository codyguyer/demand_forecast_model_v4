from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

import scripts.forecast.run_forecasts as rf


def _holdout_frame(n_horizons: int = 12) -> pd.DataFrame:
    """Two families (SARIMA good, ETS worse), one row per horizon per model."""
    rows = []
    base = pd.Timestamp("2025-01-01")
    for h in range(1, n_horizons + 1):
        date = base + pd.DateOffset(months=h - 1)
        actual = 100.0
        rows.append({"Product": "224", "Division": "D100", "Model": "SARIMA_baseline",
                     "Date": date, "Actual": actual, "Forecast": actual + 5.0})
        rows.append({"Product": "224", "Division": "D100", "Model": "ETS_baseline",
                     "Date": date, "Actual": actual, "Forecast": actual + 20.0})
    return pd.DataFrame(rows)


class TestBucketWeights(unittest.TestCase):
    def test_bucket_mode_uniform_weights_within_bucket(self) -> None:
        holdout = _holdout_frame()
        wbh, overall, rows = rf._compute_holdout_weights(
            holdout, "224", "D100", tau=0.10, weight_mode="bucket"
        )
        self.assertTrue(wbh)
        # All horizons within a bucket share the identical weight dict.
        self.assertEqual(wbh[1], wbh[2])
        self.assertEqual(wbh[2], wbh[3])
        self.assertEqual(wbh[4], wbh[5])
        self.assertEqual(wbh[7], wbh[12])
        # SARIMA (better) should dominate.
        self.assertGreater(wbh[1]["SARIMA"], wbh[1]["ETS"])
        sources = {r["Weight_Source"] for r in rows}
        self.assertTrue(all(s.startswith("holdout_bucket_h") for s in sources))

    def test_horizon_mode_unchanged_legacy_source(self) -> None:
        holdout = _holdout_frame()
        wbh, overall, rows = rf._compute_holdout_weights(
            holdout, "224", "D100", tau=0.10, weight_mode="horizon"
        )
        self.assertEqual(len(wbh), 12)
        sources = {r["Weight_Source"] for r in rows}
        self.assertEqual(sources, {"holdout_horizon"})

    def test_higher_tau_softens_weights(self) -> None:
        holdout = _holdout_frame()
        sharp, _, _ = rf._compute_holdout_weights(holdout, "224", "D100", tau=0.10)
        soft, _, _ = rf._compute_holdout_weights(holdout, "224", "D100", tau=0.30)
        self.assertGreater(sharp[1]["SARIMA"], soft[1]["SARIMA"])
        self.assertLess(sharp[1]["ETS"], soft[1]["ETS"])


class TestSeasonalBounds(unittest.TestCase):
    def _history(self) -> pd.Series:
        idx = pd.date_range("2022-01-01", "2025-05-01", freq="MS")
        values = np.full(len(idx), 100.0)
        # Make Novembers consistently ~50.
        values[idx.month == 11] = 50.0
        return pd.Series(values, index=idx)

    def test_seasonal_bounds_tighten_upper_for_low_month(self) -> None:
        y = self._history()
        legacy = rf._blend_forecast_bounds(y)
        seasonal = rf._seasonal_blend_bounds(y, pd.Timestamp("2025-11-01"), legacy)
        # Nov same-month max = 50 -> upper capped at 200, far below legacy ref*10.
        self.assertLessEqual(seasonal[1], 50.0 * rf.SEASONAL_BOUND_UPPER_MULTIPLIER)
        self.assertLess(seasonal[1], legacy[1])
        # Lower bound only raised, never below legacy.
        self.assertGreaterEqual(seasonal[0], legacy[0])

    def test_seasonal_bounds_never_widen_legacy(self) -> None:
        y = self._history()
        legacy = rf._blend_forecast_bounds(y)
        seasonal = rf._seasonal_blend_bounds(y, pd.Timestamp("2025-07-01"), legacy)
        self.assertGreaterEqual(seasonal[0], legacy[0])
        self.assertLessEqual(seasonal[1], legacy[1])

    def test_insufficient_same_month_obs_returns_legacy(self) -> None:
        idx = pd.date_range("2025-01-01", periods=10, freq="MS")
        y = pd.Series(100.0, index=idx)
        legacy = rf._blend_forecast_bounds(y)
        seasonal = rf._seasonal_blend_bounds(y, pd.Timestamp("2025-11-01"), legacy)
        self.assertEqual(seasonal, legacy)


class TestBlendFlagsParsing(unittest.TestCase):
    def test_defaults_match_legacy(self) -> None:
        from unittest.mock import patch
        with patch("sys.argv", ["run_forecasts.py"]):
            args = rf._parse_args()
        self.assertEqual(args.blend_tau, rf.BLEND_SOFTMAX_TAU)
        self.assertEqual(args.blend_weight_mode, "horizon")
        self.assertEqual(args.blend_bounds, "legacy")


if __name__ == "__main__":
    unittest.main()
