from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from pandas.testing import assert_frame_equal

import scripts.forecast.run_forecasts as forecasts
from src.demand_forecast.data_prep import (
    merge_summary_regressors as shared_merge_summary_regressors,
)


class TestForecastsDataPrepWiring(unittest.TestCase):
    def test_load_summary_report_delegates_to_shared(self) -> None:
        sample = pd.DataFrame({"group_key": ["224"], "BU": ["D100"], "Month": [pd.Timestamp("2026-01-01")]})
        with patch.object(forecasts, "_load_summary_report_shared", return_value=sample) as mocked:
            out = forecasts.load_summary_report(Path("dummy.xlsx"))
        self.assertIs(out, sample)
        mocked.assert_called_once()

    def test_merge_summary_regressors_delegates_with_expected_columns(self) -> None:
        df_all = pd.DataFrame({"Product": ["224"], "Division": ["D100"], "Month": [pd.Timestamp("2026-01-01")]})
        summary = pd.DataFrame({"group_key": ["224"], "BU": ["D100"], "Month": [pd.Timestamp("2026-01-01")]})
        expected = pd.DataFrame({"ok": [1]})
        with patch.object(forecasts, "_merge_summary_regressors_shared", return_value=expected) as mocked:
            out = forecasts.merge_summary_regressors(df_all, summary)
        self.assertIs(out, expected)
        kwargs = mocked.call_args.kwargs
        self.assertEqual(kwargs["product_col"], "Product")
        self.assertEqual(kwargs["division_col"], "Division")
        self.assertEqual(kwargs["date_col"], "Month")

    def test_merge_summary_regressors_parity_with_shared(self) -> None:
        df_all = pd.DataFrame(
            {
                "Product": ["224", "842"],
                "Division": ["D100", "D200"],
                "Month": pd.to_datetime(["2026-01-01", "2026-01-01"]),
                "Actuals": [10, 20],
            }
        )
        summary = pd.DataFrame(
            {
                "group_key": ["224.0", "842"],
                "BU": ["D100", "D200"],
                "Month": pd.to_datetime(["2026-01-10", "2026-01-05"]).to_period("M").to_timestamp(),
                "Open_Opportunities": [50, 80],
            }
        )
        expected = shared_merge_summary_regressors(
            df_all,
            summary,
            product_col="Product",
            division_col="Division",
            date_col="Month",
        )
        actual = forecasts.merge_summary_regressors(df_all, summary)
        assert_frame_equal(actual.reset_index(drop=True), expected.reset_index(drop=True))


if __name__ == "__main__":
    unittest.main()
