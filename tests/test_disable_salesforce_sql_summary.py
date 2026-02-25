from __future__ import annotations

import unittest
from unittest.mock import patch

import pandas as pd

import scripts.forecast.run_forecasts as forecasts
import scripts.forecast.run_multi_sku_engine as multi


class TestDisableSalesforceSqlSummary(unittest.TestCase):
    def test_run_forecasts_skips_salesforce_summary_query_when_disabled(self) -> None:
        actuals = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Month": ["2025-01-01"],
                "Actuals": [10.0],
                "Bookings": [10.0],
            }
        )
        with patch.object(forecasts.pd, "read_sql_query", side_effect=[actuals]) as mocked:
            merged, summary = forecasts._load_sql_actuals_and_summary(object(), include_salesforce=False)
        self.assertEqual(mocked.call_count, 1)
        self.assertFalse(merged.empty)
        self.assertTrue(summary.empty)

    def test_run_multi_sku_skips_salesforce_summary_query_when_disabled(self) -> None:
        actuals = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Month": ["2025-01-01"],
                "Actuals": [10.0],
                "Bookings": [10.0],
            }
        )
        with patch.object(multi.pd, "read_sql_query", side_effect=[actuals]) as mocked:
            merged, summary = multi._load_sql_actuals_and_summary(object(), include_salesforce=False)
        self.assertEqual(mocked.call_count, 1)
        self.assertFalse(merged.empty)
        self.assertTrue(summary.empty)


if __name__ == "__main__":
    unittest.main()
