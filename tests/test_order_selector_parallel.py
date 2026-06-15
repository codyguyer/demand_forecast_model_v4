from __future__ import annotations

import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from scripts.forecast.run_order_selector import (
    _evaluate_sku_group,
    _resolve_max_workers,
    HOLDOUT_HORIZON,
    MIN_TRAIN_FOR_HOLDOUT,
    run_order_search_for_all_products,
    select_best_model_for_sku,
)


class TestOrderSelectorParallel(unittest.TestCase):
    def test_resolve_max_workers_caps_to_sku_count(self) -> None:
        workers = _resolve_max_workers(max_workers=99, sku_count=3, total_rows=1_000)
        self.assertEqual(workers, 3)

    def test_parallel_path_handles_short_series(self) -> None:
        rows = []
        for product, division in [("100", "D100"), ("200", "D100"), ("300", "D200")]:
            for month in range(1, 6):
                rows.append(
                    {
                        "Product": product,
                        "Division": division,
                        "Month": f"2024-{month:02d}-01",
                        "Actuals": float(month),
                        "Bookings": float(month),
                    }
                )
        df = pd.DataFrame(rows)
        out = run_order_search_for_all_products(
            df,
            product_col="Product",
            division_col="Division",
            date_col="Month",
            target_col="Actuals",
            exog_cols=["Bookings"],
            max_workers=2,
        )
        self.assertEqual(len(out), 3)
        self.assertTrue((out["Status"].str.startswith("Too short")).all())
        self.assertEqual(list(out["Product"]), sorted(out["Product"].tolist()))

    def test_worker_failure_is_isolated(self) -> None:
        bad = pd.DataFrame({"Month": ["2024-01-01"], "Actuals": [1.0]})
        row = _evaluate_sku_group("100", "D100", bad, "Month", "Missing", None)
        self.assertIn("Worker error", row["Status"])

    def test_selection_uses_pre_eval_window_when_history_is_long_enough(self) -> None:
        y = pd.Series(np.arange(MIN_TRAIN_FOR_HOLDOUT + (2 * HOLDOUT_HORIZON) + 2, dtype=float))
        captured_lengths = []

        def fake_evaluate(y_input, exog_input, order, seasonal_order, **kwargs):
            captured_lengths.append(len(y_input))
            return {
                "order": order,
                "seasonal_order": seasonal_order,
                "converged": True,
                "in_sample_MAE": 1.0,
                "rocv_MAE": 1.0,
                "AIC": 1.0,
                "BIC": 1.0,
            }

        with patch("scripts.forecast.run_order_selector.build_order_grid", return_value=[((1, 1, 0), (0, 1, 1, 12))]), \
             patch("scripts.forecast.run_order_selector.evaluate_sarimax_order", side_effect=fake_evaluate), \
             patch("scripts.forecast.run_order_selector.evaluate_holdout_horizon", return_value=5.0) as mocked_holdout:
            _, best = select_best_model_for_sku(y)

        self.assertEqual(captured_lengths, [len(y) - HOLDOUT_HORIZON])
        self.assertTrue(mocked_holdout.called)
        holdout_y = mocked_holdout.call_args.args[0]
        self.assertEqual(len(holdout_y), len(y) - HOLDOUT_HORIZON)
        self.assertEqual(best["holdout_MAE"], 5.0)

    def test_selection_falls_back_to_rocv_only_when_history_cannot_support_two_holdouts(self) -> None:
        y = pd.Series(np.arange(MIN_TRAIN_FOR_HOLDOUT + HOLDOUT_HORIZON + 2, dtype=float))

        with patch("scripts.forecast.run_order_selector.build_order_grid", return_value=[((1, 1, 0), (0, 1, 1, 12))]), \
             patch(
                 "scripts.forecast.run_order_selector.evaluate_sarimax_order",
                 return_value={
                     "order": (1, 1, 0),
                     "seasonal_order": (0, 1, 1, 12),
                     "converged": True,
                     "in_sample_MAE": 1.0,
                     "rocv_MAE": 1.0,
                     "AIC": 1.0,
                     "BIC": 1.0,
                 },
             ), \
             patch("scripts.forecast.run_order_selector.evaluate_holdout_horizon") as mocked_holdout:
            _, best = select_best_model_for_sku(y)

        mocked_holdout.assert_not_called()
        self.assertTrue(pd.isna(best["holdout_MAE"]))


if __name__ == "__main__":
    unittest.main()
