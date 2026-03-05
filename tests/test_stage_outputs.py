from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from src.demand_forecast.stage_outputs import (
    build_forecast_output_filename,
    load_multi_sku_handoff_parquet,
    write_forecast_library_excel,
    write_multi_sku_excel,
    write_order_summary_excel,
)


class TestStageOutputs(unittest.TestCase):
    def test_build_forecast_output_filename(self) -> None:
        out = build_forecast_output_filename("stats_model_forecasts.xlsx", pd.Timestamp("2026-03-01"))
        self.assertEqual(out.name, "stats_model_forecasts_2026-Mar.xlsx")

    def test_write_order_and_forecast_excels(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            order_df = pd.DataFrame({"Product": ["100"], "Division": ["D100"], "Status": ["OK"]})
            order_path = write_order_summary_excel(order_df, base / "order.xlsx")
            self.assertTrue(order_path.exists())

            fc_df = pd.DataFrame({"product_id": ["100"], "bu_id": ["D100"], "forecast_month": ["01/01/2026"]})
            forecast_path = write_forecast_library_excel(fc_df, base / "forecast.xlsx")
            self.assertTrue(forecast_path.exists())
            with pd.ExcelFile(forecast_path) as xls:
                self.assertIn("Forecast_Library", xls.sheet_names)

    def test_multi_handoff_parquet_loader_and_writer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pq = base / "multi_sku_parquet"
            pq.mkdir()
            pd.DataFrame({"Product": ["100"], "Division": ["D100"], "Chosen_Model": ["SARIMA"]}).to_parquet(
                pq / "model_summary.parquet",
                index=False,
            )
            pd.DataFrame({"Product": ["100"], "Division": ["D100"], "Recommended_Model": ["SARIMA"]}).to_parquet(
                pq / "recommended_model_summary.parquet",
                index=False,
            )
            pd.DataFrame(
                {
                    "Product": ["100"],
                    "Division": ["D100"],
                    "Model": ["SARIMA"],
                    "Regressor_Corr_Pearson": [None],
                    "Regressor_Corr_Spearman": [None],
                }
            ).to_parquet(
                pq / "model_rankings.parquet",
                index=False,
            )
            pd.DataFrame({"Product": ["100"], "Division": ["D100"], "Model": ["SARIMA"], "Date": ["2026-01-01"]}).to_parquet(
                pq / "holdout_forecast_actuals.parquet",
                index=False,
            )
            pd.DataFrame({"Product": ["100"], "Division": ["D100"], "Model": ["SARIMA"], "Date": ["2026-01-01"]}).to_parquet(
                pq / "holdout_forecast_actuals_detail.parquet",
                index=False,
            )
            pd.DataFrame({"Product": ["100"], "Division": ["D100"], "Reason": ["No order"]}).to_parquet(
                pq / "skipped_products.parquet",
                index=False,
            )
            loaded = load_multi_sku_handoff_parquet(pq)
            self.assertEqual(len(loaded["model_summary"]), 1)

            out_xlsx = base / "multi_sku_engine.xlsx"
            write_multi_sku_excel(
                df_results=loaded["model_summary"],
                df_recommended=loaded["recommended_model_summary"],
                df_rankings=loaded["model_rankings"],
                holdout_ts=loaded["holdout_forecast_actuals"],
                holdout_ts_detail=loaded["holdout_forecast_actuals_detail"],
                skipped_no_order=[],
                output_path=out_xlsx,
            )
            self.assertTrue(out_xlsx.exists())
            with pd.ExcelFile(out_xlsx) as xls:
                self.assertIn("Model_Summary", xls.sheet_names)
                self.assertIn("recommended_model_summary", xls.sheet_names)
                rankings = pd.read_excel(out_xlsx, sheet_name="Model_Rankings")
                self.assertIn("Regressor_Corr_Pearson", rankings.columns)
                self.assertIn("Regressor_Corr_Spearman", rankings.columns)


if __name__ == "__main__":
    unittest.main()
