from __future__ import annotations

import unittest

import pandas as pd

from scripts.forecast.run_order_selector import (
    _evaluate_sku_group,
    _resolve_max_workers,
    run_order_search_for_all_products,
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


if __name__ == "__main__":
    unittest.main()
