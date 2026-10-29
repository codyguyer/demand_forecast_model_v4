from __future__ import annotations

import sys
import unittest
from unittest import mock

import numpy as np
import pandas as pd

import scripts.forecast.run_forecasts as forecasts


class TestForecastHorizonOverride(unittest.TestCase):
    def tearDown(self) -> None:
        forecasts._apply_forecast_horizon(forecasts.FORECAST_HORIZON_DEFAULT)

    def test_parser_defaults_to_production_horizon(self) -> None:
        with mock.patch.object(sys, "argv", ["run_forecasts"]):
            args = forecasts._parse_args()
        self.assertEqual(args.forecast_horizon, 12)
        self.assertEqual(forecasts.FORECAST_HORIZON_DEFAULT, 12)

    def test_parser_accepts_override(self) -> None:
        with mock.patch.object(sys, "argv", ["run_forecasts", "--forecast-horizon", "24"]):
            args = forecasts._parse_args()
        self.assertEqual(args.forecast_horizon, 24)

    def test_apply_sets_module_global(self) -> None:
        self.assertEqual(forecasts._apply_forecast_horizon(24), 24)
        self.assertEqual(forecasts.FORECAST_HORIZON, 24)
        self.assertEqual(forecasts._apply_forecast_horizon(None), 12)
        self.assertEqual(forecasts.FORECAST_HORIZON, 12)

    def test_apply_rejects_out_of_range(self) -> None:
        for bad in (0, -1, forecasts.FORECAST_HORIZON_MAX + 1):
            with self.assertRaises(ValueError):
                forecasts._apply_forecast_horizon(bad)

    def test_worker_applies_task_horizon(self) -> None:
        # Spawned workers re-import the module at the default, so the task must carry the horizon.
        idx = pd.date_range("2024-01-01", periods=3, freq="MS")
        df_sku = pd.DataFrame({"Actuals": [np.nan] * 3, "Bookings": [1.0] * 3}, index=idx)
        task = {
            "idx": 1,
            "total_skus": 1,
            "prod": "100",
            "div": "D100",
            "choice": {"reg_name": None, "reg_lag": None, "model": "SARIMA_baseline"},
            "order": (1, 1, 1),
            "seasonal_order": (0, 1, 1, 12),
            "df_sku": df_sku,
            "summary_product": pd.DataFrame(),
            "pipeline_history": pd.DataFrame(),
            "feature_mode": None,
            "pipeline_reason": "",
            "holdout_ts_all": pd.DataFrame(),
            "output_run_id": "RUN_TEST",
            "forecast_horizon": 24,
        }
        forecasts._run_sku_forecast_task(task)
        self.assertEqual(forecasts.FORECAST_HORIZON, 24)
        task.pop("forecast_horizon")
        forecasts._run_sku_forecast_task(task)
        self.assertEqual(forecasts.FORECAST_HORIZON, 12)


class TestBlendBeyondHoldoutWindow(unittest.TestCase):
    """Horizons past the last holdout horizon reuse its weights instead of the all-horizon mix."""

    def _blend(self, weights_by_horizon, overall):
        months = pd.date_range("2026-10-01", periods=15, freq="MS")
        rows = []
        for h, m in enumerate(months, start=1):
            rows.append({"model_status": "ok", "model_group": "baseline_sarima", "horizon_months_ahead": h,
                         "forecast_month": m, "forecast_value": 100.0})
            rows.append({"model_status": "ok", "model_group": "baseline_ets", "horizon_months_ahead": h,
                         "forecast_month": m, "forecast_value": 200.0})
        history = pd.Series(150.0, index=pd.date_range("2022-01-01", periods=57, freq="MS"))
        fc_df = pd.DataFrame(rows).assign(
            run_id="RUN_TEST", training_start=pd.Timestamp("2022-01-01"), training_end=pd.Timestamp("2026-09-01"))
        blended, weight_rows, _ = forecasts._build_blended_softmax_forecast(
            fc_df, "P", "D100", history, weights_by_horizon, overall, [])
        return blended.set_index("forecast_month")["forecast_value"].tolist(), weight_rows

    def test_h13_plus_keeps_last_holdout_weights(self) -> None:
        bucket = {"SARIMA": 0.8, "ETS": 0.2}  # h1-12 favour SARIMA -> 120
        overall = {"SARIMA": 0.2, "ETS": 0.8}  # overall favours ETS -> 180 (the old h13 step)
        values, weight_rows = self._blend({h: bucket for h in range(1, 13)}, overall)
        self.assertEqual(len(values), 15)
        for v in values:
            self.assertAlmostEqual(v, 120.0)
        sources = {r["Weight_Source"] for r in weight_rows if r["Horizon"] > 12}
        self.assertEqual(sources, {"holdout_last_horizon"})

    def test_short_holdout_window_inside_h12_keeps_overall(self) -> None:
        # Holdout weights only to h6: h7-12 are inside the production horizon -> legacy overall fallback,
        # h13+ (planning runs only) -> the longest available (h6) weights.
        bucket = {"SARIMA": 0.8, "ETS": 0.2}
        overall = {"SARIMA": 0.2, "ETS": 0.8}
        values, _ = self._blend({h: bucket for h in range(1, 7)}, overall)
        for v in values[6:12]:
            self.assertAlmostEqual(v, 180.0)
        for v in values[12:]:
            self.assertAlmostEqual(v, 120.0)

    def test_in_window_gap_still_uses_overall(self) -> None:
        bucket = {"SARIMA": 0.8, "ETS": 0.2}
        overall = {"SARIMA": 0.2, "ETS": 0.8}
        weights = {h: bucket for h in range(1, 13) if h != 5}
        values, _ = self._blend(weights, overall)
        self.assertAlmostEqual(values[4], 180.0)  # h5 inside the window: unchanged legacy fallback
        self.assertAlmostEqual(values[12], 120.0)


class TestPipelineHorizonGuard(unittest.TestCase):
    def _parse(self, *argv: str):
        import scripts.run_full_pipeline_sql as pipeline

        with mock.patch.object(sys, "argv", ["run_full_pipeline_sql", *argv]):
            return pipeline.parse_args()

    def test_default_horizon_is_production(self) -> None:
        self.assertEqual(self._parse().forecast_horizon, 12)

    def test_long_horizon_allowed_for_test_target(self) -> None:
        args = self._parse("--forecast-horizon", "24", "--forecast-target-table", "test")
        self.assertEqual(args.forecast_horizon, 24)

    def test_long_horizon_refused_for_prod_target(self) -> None:
        with mock.patch("sys.stderr"), self.assertRaises(SystemExit):
            self._parse("--forecast-horizon", "24")


if __name__ == "__main__":
    unittest.main()
