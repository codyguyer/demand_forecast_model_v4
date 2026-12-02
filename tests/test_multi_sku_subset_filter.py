from __future__ import annotations

import unittest

import pandas as pd

import scripts.forecast.run_multi_sku_engine as multi


class TestMultiSkuSubsetFilter(unittest.TestCase):
    def test_parse_sku_pairs_normalizes_values(self) -> None:
        parsed = multi._parse_sku_pairs(" 224 : d100 , 842:D200 ")
        self.assertEqual(parsed, {("224", "D100"), ("842", "D200")})

    def test_parse_sku_pairs_rejects_invalid_token(self) -> None:
        with self.assertRaises(ValueError):
            multi._parse_sku_pairs("224-D100")

    def test_filter_to_sku_pairs_keeps_only_requested_keys(self) -> None:
        df = pd.DataFrame(
            {
                "Product": ["224", "842", "999"],
                "Division": ["D100", "D200", "D300"],
                "Month": pd.to_datetime(["2026-01-01", "2026-01-01", "2026-01-01"]),
                "Actuals": [1, 2, 3],
            }
        )
        filtered = multi._filter_to_sku_pairs(df, {("224", "D100"), ("842", "D200")})
        keys = set(zip(filtered["Product"], filtered["Division"], strict=False))
        self.assertEqual(keys, {("224", "D100"), ("842", "D200")})


if __name__ == "__main__":
    unittest.main()
