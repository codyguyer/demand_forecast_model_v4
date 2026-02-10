from __future__ import annotations

import unittest
from unittest.mock import patch

import pandas as pd

import scripts.forecast.run_multi_sku_engine as multi
from src.demand_forecast.exog import (
    build_feature_frame,
    filter_summary_product,
    month_start,
    normalize_key,
    parse_close_date,
    parse_snapshot_month,
)


class TestMultiExogWiring(unittest.TestCase):
    def test_shared_exog_functions_are_bound(self) -> None:
        self.assertIs(multi.month_start, month_start)
        self.assertIs(multi.parse_snapshot_month, parse_snapshot_month)
        self.assertIs(multi.parse_close_date, parse_close_date)
        self.assertIs(multi.normalize_key, normalize_key)
        self.assertIs(multi.filter_summary_product, filter_summary_product)
        self.assertIs(multi.build_feature_frame, build_feature_frame)

    def test_pipeline_history_wrapper_passes_pipeline_files(self) -> None:
        expected = pd.DataFrame({"ok": [1]})
        with patch.object(multi, "_load_pipeline_history_shared", return_value=expected) as mocked:
            out = multi.load_pipeline_history("224", "D100", sf_codes=["A"], pipeline_all=pd.DataFrame())
        self.assertIs(out, expected)
        self.assertTrue(mocked.called)
        kwargs = mocked.call_args.kwargs
        self.assertIn("pipeline_files", kwargs)
        self.assertEqual(kwargs["pipeline_files"], multi.PIPELINE_FILES)


if __name__ == "__main__":
    unittest.main()
