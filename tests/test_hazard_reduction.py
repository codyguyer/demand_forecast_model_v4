from __future__ import annotations

import unittest

import pandas as pd

from src.demand_forecast.salesforce_hazard.reduction import (
    predict_close_month_argmax,
    predict_close_month_expected,
)


def _row(snapshot: str, **probs: float) -> dict:
    base = {f"p_close_won_m{h}": 0.0 for h in range(1, 13)}
    base.update(probs)
    base["snapshot_month"] = pd.Timestamp(snapshot)
    return base


class TestPredictCloseMonthArgmax(unittest.TestCase):
    def test_picks_horizon_of_highest_probability(self) -> None:
        df = pd.DataFrame([_row("2025-01-01", p_close_won_m3=0.5)])

        result = predict_close_month_argmax(df)

        self.assertEqual(result.iloc[0], pd.Period("2025-04", freq="M"))

    def test_returns_nat_when_all_probabilities_are_zero(self) -> None:
        df = pd.DataFrame([_row("2025-01-01")])

        result = predict_close_month_argmax(df)

        self.assertTrue(pd.isna(result.iloc[0]))

    def test_handles_multiple_rows_independently(self) -> None:
        df = pd.DataFrame([
            _row("2025-01-01", p_close_won_m2=0.4),
            _row("2025-06-01", p_close_won_m6=0.3),
        ])

        result = predict_close_month_argmax(df)

        self.assertEqual(result.iloc[0], pd.Period("2025-03", freq="M"))
        self.assertEqual(result.iloc[1], pd.Period("2025-12", freq="M"))


class TestPredictCloseMonthExpected(unittest.TestCase):
    def test_returns_snapshot_plus_one_when_mass_is_at_m1(self) -> None:
        df = pd.DataFrame([_row("2025-01-01", p_close_won_m1=0.9)])

        result = predict_close_month_expected(df)

        self.assertEqual(result.iloc[0], pd.Period("2025-02", freq="M"))

    def test_returns_midpoint_when_mass_is_split_at_extremes(self) -> None:
        df = pd.DataFrame([_row("2025-01-01", p_close_won_m1=0.5, p_close_won_m11=0.5)])

        result = predict_close_month_expected(df)

        self.assertEqual(result.iloc[0], pd.Period("2025-07", freq="M"))

    def test_returns_nat_when_all_probabilities_are_zero(self) -> None:
        df = pd.DataFrame([_row("2025-01-01")])

        result = predict_close_month_expected(df)

        self.assertTrue(pd.isna(result.iloc[0]))


if __name__ == "__main__":
    unittest.main()
