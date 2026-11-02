from __future__ import annotations

import unittest

import scripts.sql.load_forecast_only_to_sql as loader


def _row(product: str, bu: str, history) -> tuple:
    row = [None] * len(loader.FORECAST_INSERT_COLUMNS)
    row[0], row[1] = product, bu
    row[loader.FORECAST_INSERT_COLUMNS.index("training_history_months")] = history
    return tuple(row)


class TestHoldoutLineageNewProducts(unittest.TestCase):
    def test_new_failed_short_history_product_is_expected(self) -> None:
        missing = {("228", "D100")}
        expected, blocking = loader._split_holdout_gaps(missing, {("228", "D100")}, {("228", "D100"): 2})
        self.assertEqual(expected, {("228", "D100")})
        self.assertEqual(blocking, set())

    def test_established_product_missing_scoreboard_still_blocks(self) -> None:
        # Model summary says FAILED but the product has years of history: a real break.
        missing = {("224", "D100")}
        expected, blocking = loader._split_holdout_gaps(missing, {("224", "D100")}, {("224", "D100"): 58})
        self.assertEqual(expected, set())
        self.assertEqual(blocking, {("224", "D100")})

    def test_short_history_without_failed_summary_still_blocks(self) -> None:
        missing = {("229", "D100")}
        expected, blocking = loader._split_holdout_gaps(missing, set(), {("229", "D100"): 2})
        self.assertEqual(expected, set())
        self.assertEqual(blocking, {("229", "D100")})

    def test_mixed_gap_splits_per_pair(self) -> None:
        missing = {("228", "D100"), ("LT-1500", "D200")}
        failed = {("228", "D100"), ("LT-1500", "D200")}
        history = {("228", "D100"): 2, ("LT-1500", "D200"): 40}
        expected, blocking = loader._split_holdout_gaps(missing, failed, history)
        self.assertEqual(expected, {("228", "D100")})
        self.assertEqual(blocking, {("LT-1500", "D200")})

    def test_history_threshold_boundary(self) -> None:
        p = ("X", "D100")
        _, blocking = loader._split_holdout_gaps({p}, {p}, {p: loader.MIN_TRAIN_FOR_HOLDOUT})
        self.assertEqual(blocking, {p})
        expected, _ = loader._split_holdout_gaps({p}, {p}, {p: loader.MIN_TRAIN_FOR_HOLDOUT - 1})
        self.assertEqual(expected, {p})

    def test_history_by_pair_takes_max_and_skips_unknown(self) -> None:
        rows = [_row("228", "D100", 1), _row("228", "D100", None), _row("228", "D100", 2), _row("229", "D100", None)]
        self.assertEqual(loader._history_months_by_pair(rows), {("228", "D100"): 2})

    def test_unknown_history_still_blocks(self) -> None:
        p = ("229", "D100")
        history = loader._history_months_by_pair([_row("229", "D100", None)])
        expected, blocking = loader._split_holdout_gaps({p}, {p}, history)
        self.assertEqual(expected, set())
        self.assertEqual(blocking, {p})

    def test_threshold_matches_order_selector(self) -> None:
        import scripts.forecast.run_order_selector as selector

        self.assertEqual(loader.MIN_TRAIN_FOR_HOLDOUT, selector.MIN_TRAIN_FOR_HOLDOUT)


if __name__ == "__main__":
    unittest.main()
