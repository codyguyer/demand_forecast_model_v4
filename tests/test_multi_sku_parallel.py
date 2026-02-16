from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import scripts.forecast.run_multi_sku_engine as multi


class TestMultiSkuParallelHelpers(unittest.TestCase):
    def test_resolve_worker_count_caps_to_task_count(self) -> None:
        workers = multi._resolve_worker_count(max_workers=99, task_count=4, n_obs=60)
        self.assertEqual(workers, 4)

    def test_build_sarimax_tasks_detects_missing_columns(self) -> None:
        idx = pd.date_range("2024-01-01", periods=12, freq="MS")
        df_sku = pd.DataFrame({"Actuals": np.arange(12)}, index=idx)
        y = pd.Series(np.arange(12, dtype=float), index=idx)
        tasks, ran, skipped = multi._build_sarimax_tasks(
            df_sku=df_sku,
            y=y,
            order=(1, 1, 1),
            seasonal_order=(0, 1, 1, 12),
            test_horizon=6,
            prod="100",
            div="D100",
        )
        self.assertEqual(tasks, [])
        self.assertEqual(ran, [])
        self.assertTrue(any("SARIMAX_NewOpp(no_col)" == item for item in skipped))

    def test_execute_task_uses_evaluate_single_model_contract(self) -> None:
        idx = pd.date_range("2024-01-01", periods=12, freq="MS")
        y = pd.Series(np.arange(12, dtype=float), index=idx)
        exog = pd.Series(np.arange(12, dtype=float), index=idx)
        task = {
            "idx": 0,
            "reg_name": "Bookings",
            "lag": 1,
            "family_label": "SARIMAX_Bookings",
            "kwargs": {
                "y": y,
                "exog": exog,
                "model_name": "SARIMAX_Bookings_l1",
                "horizon": 6,
                "order": (1, 1, 1),
                "seasonal_order": (0, 1, 1, 12),
                "sku": "100",
                "bu": "D100",
                "exog_clean_full": exog,
                "rocv_spec": None,
                "exog_invalid": False,
                "return_holdout": True,
            },
        }
        fake_metrics = {"Model": "SARIMAX_Bookings_l1", "Test_MAE": 1.0, "Test_RMSE": 1.0, "ROCV_MAE": 1.0, "AIC": 1.0, "BIC": 1.0}
        fake_holdout = pd.DataFrame({"Product": ["100"], "Division": ["D100"]})
        with patch.object(multi, "evaluate_single_model", return_value=(fake_metrics, fake_holdout)):
            result = multi._execute_sarimax_task(task)
        self.assertEqual(result["metrics_row"]["Model"], "SARIMAX_Bookings_l1")
        self.assertFalse(result["holdout_df"].empty)


if __name__ == "__main__":
    unittest.main()
