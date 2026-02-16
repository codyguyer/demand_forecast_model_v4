from __future__ import annotations

import unittest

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


if __name__ == "__main__":
    unittest.main()
