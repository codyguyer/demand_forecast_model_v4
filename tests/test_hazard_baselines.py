from __future__ import annotations

import unittest

import pandas as pd

from src.demand_forecast.salesforce_hazard.baselines import (
    baseline_stage_median,
    baseline_stage_pushed,
    baseline_stated,
    fit_stage_median_lookup,
)


class TestBaselineStated(unittest.TestCase):
    def test_returns_period_of_expected_close_date(self) -> None:
        panel = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2025-01-01")],
                "expected_close_date_clean": [pd.Timestamp("2025-06-15")],
            }
        )

        result = baseline_stated(panel)

        self.assertEqual(result.iloc[0], pd.Period("2025-06", freq="M"))

    def test_returns_nat_when_expected_close_is_missing(self) -> None:
        panel = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2025-01-01")],
                "expected_close_date_clean": [pd.NaT],
            }
        )

        result = baseline_stated(panel)

        self.assertTrue(pd.isna(result.iloc[0]))


class TestFitStageMedianLookup(unittest.TestCase):
    def test_returns_median_lag_per_stage(self) -> None:
        history = pd.DataFrame(
            {
                "stage": ["X", "X", "Y"],
                "snapshot_month": [
                    pd.Timestamp("2024-01-01"),
                    pd.Timestamp("2024-02-01"),
                    pd.Timestamp("2024-01-01"),
                ],
                "actual_close_month": [
                    pd.Period("2024-04", freq="M"),
                    pd.Period("2024-07", freq="M"),
                    pd.Period("2024-03", freq="M"),
                ],
            }
        )

        lookup = fit_stage_median_lookup(history)

        self.assertEqual(lookup["X"], 4)
        self.assertEqual(lookup["Y"], 2)

    def test_ignores_rows_with_no_actual_close(self) -> None:
        history = pd.DataFrame(
            {
                "stage": ["X", "X"],
                "snapshot_month": [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-02-01")],
                "actual_close_month": [pd.Period("2024-05", freq="M"), pd.NaT],
            }
        )

        lookup = fit_stage_median_lookup(history)

        self.assertEqual(lookup["X"], 4)


class TestBaselineStageMedian(unittest.TestCase):
    def test_returns_snapshot_plus_lookup_lag(self) -> None:
        panel = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2025-01-01")],
                "stage": ["X"],
            }
        )

        result = baseline_stage_median(panel, lookup={"X": 3})

        self.assertEqual(result.iloc[0], pd.Period("2025-04", freq="M"))

    def test_returns_nat_when_stage_not_in_lookup(self) -> None:
        panel = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2025-01-01")],
                "stage": ["UNKNOWN"],
            }
        )

        result = baseline_stage_median(panel, lookup={"X": 3})

        self.assertTrue(pd.isna(result.iloc[0]))


class TestBaselineStagePushed(unittest.TestCase):
    def test_adds_one_month_per_recent_push(self) -> None:
        panel = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2025-01-01")],
                "stage": ["X"],
                "pushes_last_6": [2],
            }
        )

        result = baseline_stage_pushed(panel, lookup={"X": 3})

        self.assertEqual(result.iloc[0], pd.Period("2025-06", freq="M"))

    def test_zero_pushes_matches_stage_median(self) -> None:
        panel = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2025-01-01")],
                "stage": ["X"],
                "pushes_last_6": [0],
            }
        )

        result = baseline_stage_pushed(panel, lookup={"X": 3})

        self.assertEqual(result.iloc[0], pd.Period("2025-04", freq="M"))


if __name__ == "__main__":
    unittest.main()
