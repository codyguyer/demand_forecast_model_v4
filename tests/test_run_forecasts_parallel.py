from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import scripts.forecast.run_forecasts as forecasts


class TestRunForecastsParallel(unittest.TestCase):
    def test_resolve_max_workers_caps_to_sku_count(self) -> None:
        workers = forecasts._resolve_max_workers(max_workers=99, sku_count=4, total_rows=10_000)
        self.assertEqual(workers, 4)

    def test_run_sku_task_skips_when_no_actuals(self) -> None:
        idx = pd.date_range("2024-01-01", periods=3, freq="MS")
        df_sku = pd.DataFrame(
            {
                "Actuals": [np.nan, np.nan, np.nan],
                "Bookings": [1.0, 1.0, 1.0],
            },
            index=idx,
        )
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
        }
        result = forecasts._run_sku_forecast_task(task)
        self.assertEqual(result["status"], "skip")
        self.assertIn("no actuals", result["message"].lower())

    def test_run_sku_task_falls_back_when_preferred_model_fails(self) -> None:
        idx = pd.date_range("2025-01-01", periods=14, freq="MS")
        df_sku = pd.DataFrame(
            {
                "Actuals": [10.0, 12.0, 11.0, 13.0, 14.0, 15.0, 13.0, 12.0, 14.0, 16.0, 15.0, 17.0, 18.0, 19.0],
                "Bookings": [1.0] * 14,
            },
            index=idx,
        )
        forecast_rows = pd.DataFrame(
            {
                "forecast_month": pd.to_datetime(["2026-03-01", "2026-04-01", "2026-03-01", "2026-04-01"]),
                "forecast_value": [np.nan, np.nan, 18.5, 18.5],
                "model_group": ["baseline_sarima", "baseline_sarima", "baseline_ets", "baseline_ets"],
                "model_type": ["SARIMA", "SARIMA", "ETS", "ETS"],
                "model_status": ["Failed", "Failed", "ok", "ok"],
                "model_status_reason": ["fit failed", "fit failed", "", ""],
            }
        )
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
            "enable_ml": False,
            "enable_prophet": False,
        }

        with patch.object(forecasts, "generate_forecast_variants", return_value=forecast_rows), patch.object(
            forecasts, "_compute_holdout_weights", return_value=({}, {}, [])
        ):
            result = forecasts._run_sku_forecast_task(task)

        self.assertEqual(result["status"], "ok")
        self.assertIn("fell back to 'baseline_ets'", result["message"])
        flagged = result["fc_df"].loc[result["fc_df"]["recommended_model"]]
        self.assertEqual(set(flagged["model_group"]), {"baseline_ets"})
        self.assertEqual(len(flagged), 2)


if __name__ == "__main__":
    unittest.main()
