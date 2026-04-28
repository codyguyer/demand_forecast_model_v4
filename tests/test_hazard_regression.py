from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.demand_forecast.salesforce_hazard.regression import (
    build_training_set,
    compute_months_to_close,
    fit_regressor,
    predict_months_to_close,
)


class TestComputeMonthsToClose(unittest.TestCase):
    def test_returns_integer_month_difference(self) -> None:
        snapshot = pd.Series([pd.Timestamp("2025-01-01")])
        actual = pd.Series([pd.Period("2025-04", freq="M")])

        result = compute_months_to_close(snapshot, actual)

        self.assertEqual(int(result.iloc[0]), 3)

    def test_returns_nan_when_actual_close_is_missing(self) -> None:
        snapshot = pd.Series([pd.Timestamp("2025-01-01"), pd.Timestamp("2025-01-01")])
        actual = pd.Series([pd.Period("2025-04", freq="M"), pd.NaT], dtype="period[M]")

        result = compute_months_to_close(snapshot, actual)

        self.assertEqual(int(result.iloc[0]), 3)
        self.assertTrue(pd.isna(result.iloc[1]))

    def test_handles_negative_difference_when_actual_before_snapshot(self) -> None:
        # Caller is expected to filter these out; here we just verify the math.
        snapshot = pd.Series([pd.Timestamp("2025-04-01")])
        actual = pd.Series([pd.Period("2025-01", freq="M")])

        result = compute_months_to_close(snapshot, actual)

        self.assertEqual(int(result.iloc[0]), -3)


class TestFitAndPredict(unittest.TestCase):
    def _toy_training_set(self, n_per_stage: int = 30) -> pd.DataFrame:
        # Synthetic linear relationship: stage A -> ~2 mo, stage B -> ~5 mo.
        rng = np.random.default_rng(0)
        rows = []
        for stage, base in [("A", 2.0), ("B", 5.0)]:
            for _ in range(n_per_stage):
                rows.append({"stage": stage, "x_num": rng.normal(), "y": base + rng.normal(scale=0.3)})
        return pd.DataFrame(rows)

    def test_fit_returns_object_that_can_predict_close_to_truth(self) -> None:
        df = self._toy_training_set()
        fitted = fit_regressor(
            df,
            feature_cols=["stage", "x_num"],
            target_col="y",
            families=["ridge"],
        )

        df_score = pd.DataFrame(
            [{"stage": "A", "x_num": 0.0}, {"stage": "B", "x_num": 0.0}]
        )
        pred = predict_months_to_close(fitted, df_score)

        self.assertEqual(int(pred.iloc[0]), 2)
        self.assertEqual(int(pred.iloc[1]), 5)

    def test_predict_returns_integer_series_clipped_to_zero_or_more(self) -> None:
        df = self._toy_training_set()
        fitted = fit_regressor(df, feature_cols=["stage", "x_num"], target_col="y", families=["ridge"])

        df_score = pd.DataFrame([{"stage": "A", "x_num": 100.0}])  # extreme
        pred = predict_months_to_close(fitted, df_score)

        # Predictions are clipped to [0, 24] and rounded to integers.
        self.assertTrue(pred.iloc[0] >= 0)
        self.assertTrue(pred.iloc[0] <= 24)
        self.assertEqual(pred.iloc[0], int(pred.iloc[0]))


class TestBuildTrainingSet(unittest.TestCase):
    def test_attaches_y_and_filters_to_known_close_within_bounds(self) -> None:
        panel = pd.DataFrame(
            {
                "opp_key": ["A", "B", "C", "D"],
                "opp_key_day": ["A", "B", "C", "D"],
                "opp_key_fallback_day": ["A", "B", "C", "D"],
                "snapshot_month": [
                    pd.Timestamp("2025-01-01"),  # closed in Apr -> y=3
                    pd.Timestamp("2025-01-01"),  # not in actuals -> drop
                    pd.Timestamp("2025-01-01"),  # closed in Dec 2024 -> y=-1, drop
                    pd.Timestamp("2025-01-01"),  # closed in 2027-06 -> y=29, drop
                ],
                "stage": ["X", "X", "X", "X"],
            }
        )
        actuals = pd.DataFrame(
            {
                "opp_key": ["A", "C", "D"],
                "opp_key_day": ["A", "C", "D"],
                "opp_key_fallback_day": ["A", "C", "D"],
                "opp_key_fallback_month": [None, None, None],
                "actual_close_month": [
                    pd.Period("2025-04", freq="M"),
                    pd.Period("2024-12", freq="M"),
                    pd.Period("2027-06", freq="M"),
                ],
                "is_won": [True, True, True],
            }
        )

        df_train = build_training_set(panel, actuals)

        self.assertEqual(len(df_train), 1)
        self.assertEqual(df_train.iloc[0]["opp_key"], "A")
        self.assertEqual(int(df_train.iloc[0]["y"]), 3)


if __name__ == "__main__":
    unittest.main()
