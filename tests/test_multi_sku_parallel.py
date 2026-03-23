from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

import scripts.forecast.run_multi_sku_engine as multi


class TestMultiSkuParallelHelpers(unittest.TestCase):
    def test_compute_regressor_correlations_happy_path(self) -> None:
        idx = pd.date_range("2024-01-01", periods=12, freq="MS")
        y = pd.Series(np.arange(12, dtype=float), index=idx)
        x = pd.Series(np.arange(12, dtype=float), index=idx)
        pearson, spearman = multi._compute_regressor_correlations(y, x)
        self.assertAlmostEqual(pearson, 1.0, places=6)
        self.assertAlmostEqual(spearman, 1.0, places=6)

    def test_compute_regressor_correlations_returns_nan_for_short_or_constant(self) -> None:
        short_idx = pd.date_range("2024-01-01", periods=7, freq="MS")
        y_short = pd.Series(np.arange(7, dtype=float), index=short_idx)
        x_short = pd.Series(np.arange(7, dtype=float), index=short_idx)
        p_short, s_short = multi._compute_regressor_correlations(y_short, x_short)
        self.assertTrue(np.isnan(p_short))
        self.assertTrue(np.isnan(s_short))

        idx = pd.date_range("2024-01-01", periods=12, freq="MS")
        y = pd.Series(np.arange(12, dtype=float), index=idx)
        x_const = pd.Series(np.ones(12), index=idx)
        p_const, s_const = multi._compute_regressor_correlations(y, x_const)
        self.assertTrue(np.isnan(p_const))
        self.assertTrue(np.isnan(s_const))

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

    def test_evaluate_single_model_sets_correlation_keys_on_failure_paths(self) -> None:
        idx = pd.date_range("2024-01-01", periods=10, freq="MS")
        y = pd.Series(np.arange(10, dtype=float), index=idx)
        x = pd.Series(np.arange(10, dtype=float), index=idx)
        metrics = multi.evaluate_single_model(
            y=y,
            exog=x,
            model_name="SARIMAX_Bookings_l1",
            horizon=6,
            order=(1, 1, 1),
            seasonal_order=(0, 1, 1, 12),
            exog_invalid=True,
        )
        self.assertIn("Regressor_corr_pearson", metrics)
        self.assertIn("Regressor_corr_spearman", metrics)
        self.assertTrue(np.isnan(metrics["Regressor_corr_pearson"]))
        self.assertTrue(np.isnan(metrics["Regressor_corr_spearman"]))

        baseline_metrics = multi.evaluate_single_model(
            y=y,
            exog=None,
            model_name="SARIMA_baseline",
            horizon=6,
            order=(1, 1, 1),
            seasonal_order=(0, 1, 1, 12),
        )
        self.assertIn("Regressor_corr_pearson", baseline_metrics)
        self.assertIn("Regressor_corr_spearman", baseline_metrics)
        self.assertTrue(np.isnan(baseline_metrics["Regressor_corr_pearson"]))
        self.assertTrue(np.isnan(baseline_metrics["Regressor_corr_spearman"]))

    def test_evaluate_single_model_sets_correlation_keys_for_valid_sarimax(self) -> None:
        idx = pd.date_range("2024-01-01", periods=24, freq="MS")
        y = pd.Series(np.arange(24, dtype=float), index=idx)
        x = pd.Series(np.arange(24, dtype=float), index=idx)

        class _Forecast:
            def __init__(self, index):
                self.predicted_mean = pd.Series(np.zeros(len(index), dtype=float), index=index)

        class _FakeResult:
            def __init__(self):
                self.params = pd.Series([0.1])
                self.pvalues = pd.Series([0.05])
                self.aic = 1.0
                self.bic = 2.0
                self.resid = pd.Series(np.random.default_rng(0).standard_normal(30))

            def get_forecast(self, steps, exog=None):
                return _Forecast(exog.index if exog is not None else pd.RangeIndex(steps))

        with patch.object(multi, "fit_sarimax", return_value=_FakeResult()), patch.object(
            multi, "rolling_origin_cv_precomputed", return_value=1.23
        ):
            metrics = multi.evaluate_single_model(
                y=y,
                exog=x,
                model_name="SARIMAX_Open_Opportunities_l1",
                horizon=6,
                order=(1, 1, 1),
                seasonal_order=(0, 1, 1, 12),
                exog_invalid=False,
            )
        self.assertIn("Regressor_corr_pearson", metrics)
        self.assertIn("Regressor_corr_spearman", metrics)
        self.assertAlmostEqual(metrics["Regressor_corr_pearson"], 1.0, places=6)
        self.assertAlmostEqual(metrics["Regressor_corr_spearman"], 1.0, places=6)


if __name__ == "__main__":
    unittest.main()
