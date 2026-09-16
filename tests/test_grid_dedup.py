from __future__ import annotations

import unittest

import pandas as pd

from src.demand_forecast.grid_dedup import collapse_duplicate_grid_rows

KEY = ["raw_product", "Division", "Month"]
VAL = ["Bookings"]


def _frame(rows):
    return pd.DataFrame(rows, columns=["raw_product", "Division", "Month", "Bookings"])


class CollapseDuplicateGridRowsTests(unittest.TestCase):
    def test_no_duplicates_is_a_no_op(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", 5.0),
            ("ITEM_B", "D100", "2026-01-01", 7.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 2)
        self.assertFalse(rep.changed)
        self.assertEqual(rep.collapsed_rows, 0)
        self.assertEqual(rep.lines(), [])

    def test_exact_duplicate_block_is_collapsed_to_first(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", 5.0),
            ("ITEM_B", "D100", "2026-01-01", 7.0),
            ("ITEM_A", "D100", "2026-01-01", 5.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 2)
        self.assertEqual(rep.collapsed_rows, 1)
        self.assertEqual(rep.collapsed_keys, 1)
        self.assertEqual(rep.conflict_keys, 0)
        # The surviving ITEM_A row is the FIRST one, and the sum is no longer doubled.
        self.assertEqual(out["Bookings"].sum(), 12.0)
        self.assertEqual(list(out.index), [0, 1])

    def test_triplicate_collapses_to_one(self):
        df = _frame([("ITEM_A", "D100", "2026-01-01", 2.0)] * 3)
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 1)
        self.assertEqual(rep.collapsed_rows, 2)

    def test_differing_values_are_kept_and_reported(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", 5.0),
            ("ITEM_A", "D100", "2026-01-01", 9.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 2, "differing rows must survive for the caller to sum")
        self.assertEqual(rep.collapsed_rows, 0)
        self.assertEqual(rep.conflict_keys, 1)
        self.assertIn("DIFFERING", " ".join(rep.lines()))

    def test_member_casing_and_padding_are_the_same_cell(self):
        df = _frame([
            ("    ITEM_A", "D100", "2026-01-01", 5.0),
            ("item_a", "D100", "2026-01-01", 5.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 1)
        self.assertEqual(rep.collapsed_rows, 1)

    def test_distinct_members_are_never_collapsed(self):
        # Cabinet Mounted LED Light = PROD_LT-1200|ITEM_cbml-l: two different
        # members that legitimately sum into one group_key.
        df = _frame([
            ("PROD_LT-1200", "D200", "2026-01-01", 4.0),
            ("ITEM_cbml-l", "D200", "2026-01-01", 4.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 2)
        self.assertEqual(rep.collapsed_rows, 0)
        self.assertEqual(out["Bookings"].sum(), 8.0)

    def test_different_period_or_bu_is_not_a_duplicate(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", 5.0),
            ("ITEM_A", "D300", "2026-01-01", 5.0),
            ("ITEM_A", "D100", "2026-02-01", 5.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 3)
        self.assertEqual(rep.collapsed_rows, 0)

    def test_nan_values_compare_equal(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", float("nan")),
            ("ITEM_A", "D100", "2026-01-01", float("nan")),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 1)
        self.assertEqual(rep.collapsed_rows, 1)

    def test_nan_versus_number_is_a_conflict(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", float("nan")),
            ("ITEM_A", "D100", "2026-01-01", 3.0),
        ])
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(len(out), 2)
        self.assertEqual(rep.conflict_keys, 1)

    def test_empty_frame(self):
        df = _frame([]).astype({"Bookings": float})
        out, rep = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertTrue(out.empty)
        self.assertFalse(rep.changed)

    def test_missing_column_raises(self):
        df = _frame([("ITEM_A", "D100", "2026-01-01", 1.0)])
        with self.assertRaises(KeyError):
            collapse_duplicate_grid_rows(df, ["nope"], VAL, label="t")

    def test_multi_value_columns_must_all_match(self):
        df = pd.DataFrame(
            [
                ("ITEM_A", "D100", "2026-01-01", 5.0, 1.0),
                ("ITEM_A", "D100", "2026-01-01", 5.0, 2.0),
            ],
            columns=["raw_product", "Division", "Month", "Actuals", "Bookings"],
        )
        out, rep = collapse_duplicate_grid_rows(
            df, KEY, ["Actuals", "Bookings"], label="t"
        )
        self.assertEqual(len(out), 2)
        self.assertEqual(rep.conflict_keys, 1)

    def test_other_columns_and_dtypes_survive(self):
        df = _frame([
            ("ITEM_A", "D100", "2026-01-01", 5.0),
            ("ITEM_A", "D100", "2026-01-01", 5.0),
        ])
        df["source_sheet"] = "qty"
        out, _ = collapse_duplicate_grid_rows(df, KEY, VAL, label="t")
        self.assertEqual(list(out.columns), list(df.columns))
        self.assertEqual(out["source_sheet"].iloc[0], "qty")
        self.assertEqual(out["Bookings"].dtype, df["Bookings"].dtype)


if __name__ == "__main__":
    unittest.main()
