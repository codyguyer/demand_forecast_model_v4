from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from scripts.forecast.run_multi_sku_engine import (
    COL_DIVISION,
    COL_PRODUCT,
    TRAILING_BIAS_WINDOW,
    _build_sarimax_tasks,
    compute_trailing_bias_metrics,
)


def _sku_frame(n: int = 48, corr_strength: float = 1.0, seed: int = 11) -> tuple[pd.DataFrame, pd.Series]:
    """Synthetic SKU frame with one strongly and one weakly correlated exog column."""
    rng = np.random.default_rng(seed)
    t = np.arange(n)
    y = pd.Series(100.0 + 10.0 * np.sin(2 * np.pi * t / 12.0) + rng.normal(0, 1.0, n))
    strong = y * corr_strength + rng.normal(0, 0.5, n)
    weak = pd.Series(rng.normal(0, 1.0, n))
    df = pd.DataFrame(
        {
            "New_Opportunities_l1": strong,
            "Open_Opportunities_l1": weak,
        }
    )
    return df, y


class TestExogCorrelationGate(unittest.TestCase):
    def test_zero_threshold_is_legacy_no_gating(self) -> None:
        df, y = _sku_frame()
        tasks, _, skipped = _build_sarimax_tasks(
            df_sku=df,
            y=y,
            order=(1, 0, 1),
            seasonal_order=(1, 0, 0, 12),
            test_horizon=12,
            prod="TEST",
            div="D100",
            min_exog_corr=0.0,
        )
        self.assertEqual(len(tasks), 2)
        self.assertFalse(any("low_corr" in s for s in skipped))

    def test_gate_drops_weak_regressor_keeps_strong(self) -> None:
        df, y = _sku_frame()
        tasks, ran, skipped = _build_sarimax_tasks(
            df_sku=df,
            y=y,
            order=(1, 0, 1),
            seasonal_order=(1, 0, 0, 12),
            test_horizon=12,
            prod="TEST",
            div="D100",
            min_exog_corr=0.30,
        )
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["reg_name"], "New_Opportunities")
        self.assertTrue(any("low_corr" in s for s in skipped))

    def test_gate_correlation_uses_train_window_only(self) -> None:
        # Strong correlation exists ONLY inside the holdout tail; the train
        # window is pure noise, so a train-window gate must drop the variant.
        rng = np.random.default_rng(3)
        n, horizon = 48, 12
        y = pd.Series(100.0 + rng.normal(0, 1.0, n))
        exog = pd.Series(rng.normal(0, 1.0, n))
        exog.iloc[-horizon:] = y.iloc[-horizon:] * 5.0
        df = pd.DataFrame({"New_Opportunities_l1": exog})
        tasks, _, skipped = _build_sarimax_tasks(
            df_sku=df,
            y=y,
            order=(1, 0, 1),
            seasonal_order=(1, 0, 0, 12),
            test_horizon=horizon,
            prod="TEST",
            div="D100",
            min_exog_corr=0.30,
        )
        self.assertEqual(len(tasks), 0)
        self.assertTrue(any("low_corr" in s for s in skipped))


class TestTrailingBiasMetrics(unittest.TestCase):
    def _holdout_frame(self) -> pd.DataFrame:
        dates = pd.date_range("2025-06-01", periods=12, freq="MS")
        actual = np.full(12, 100.0)
        forecast = np.full(12, 100.0)
        # Balanced over the full year (net bias 0) but a +20/mo streak in the
        # last 4 months that the trailing window must surface.
        forecast[:4] = 80.0
        forecast[-4:] = 120.0
        return pd.DataFrame(
            {
                COL_PRODUCT: "TEST",
                COL_DIVISION: "D100",
                "Model": "SARIMA",
                "Date": dates,
                "Actual": actual,
                "Forecast": forecast,
            }
        )

    def test_trailing_window_surfaces_recent_streak(self) -> None:
        out = compute_trailing_bias_metrics(self._holdout_frame(), window=TRAILING_BIAS_WINDOW)
        self.assertEqual(len(out), 1)
        row = out.iloc[0]
        self.assertAlmostEqual(row["trailing_bias"], 80.0)
        self.assertAlmostEqual(row["trailing_bias_pct"], 0.20)
        self.assertAlmostEqual(row["trailing_abs_bias_pct"], 0.20)

    def test_empty_frame_returns_empty_with_columns(self) -> None:
        out = compute_trailing_bias_metrics(pd.DataFrame())
        self.assertTrue(out.empty)
        self.assertIn("trailing_abs_bias_pct", out.columns)


if __name__ == "__main__":
    unittest.main()
