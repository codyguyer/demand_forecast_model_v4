"""Missing Bookings must load as NULL, never as 0.

Regression for 2026-10-01: a shifted Bookings grid left every Bookings value
missing, and a plain groupby sum wrote 0 over all history in ODS.
"""

from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from scripts.sql.load_actuals_only_to_sql import prep_rows


def _frame(bookings):
    return pd.DataFrame(
        {
            "Product": ["204"] * len(bookings),
            "Division": ["D100"] * len(bookings),
            "Month": ["2026-01-01"] * len(bookings),
            "Actuals": [10.0] * len(bookings),
            "Bookings": bookings,
        }
    )


class TestBookingsNull(unittest.TestCase):
    def test_all_missing_bookings_load_as_null(self):
        _, rows = prep_rows(_frame([np.nan, np.nan]), "src.xlsx", "batch")
        self.assertEqual(len(rows), 1)
        actuals, bookings = rows[0][0], rows[0][1]
        self.assertEqual(actuals, 20.0)
        self.assertIsNone(bookings)

    def test_partially_missing_bookings_sum_the_present_values(self):
        _, rows = prep_rows(_frame([np.nan, 5.0, 7.0]), "src.xlsx", "batch")
        self.assertEqual(rows[0][1], 12.0)

    def test_real_zero_bookings_stay_zero(self):
        _, rows = prep_rows(_frame([0.0]), "src.xlsx", "batch")
        self.assertEqual(rows[0][1], 0.0)

    def test_no_bookings_column_loads_null(self):
        df = _frame([1.0]).drop(columns=["Bookings"])
        _, rows = prep_rows(df, "src.xlsx", "batch")
        self.assertIsNone(rows[0][1])


if __name__ == "__main__":
    unittest.main()
