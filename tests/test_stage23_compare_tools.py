from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

from scripts.analysis.export_sql_snapshot_for_compare import export_sql_snapshot
from scripts.analysis.run_branch_stage23_compare import (
    _build_forecast_diff,
    _build_model_switches,
    _compare_stage23_outputs,
    _copy_snapshot_inputs,
    _run_stage23_compare,
)


class TestStage23CompareTools(unittest.TestCase):
    def test_export_sql_snapshot_writes_expected_artifacts(self) -> None:
        actuals = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Month": [pd.Timestamp("2026-01-01")],
                "Actuals": [10.0],
                "Bookings": [12.0],
            }
        )
        summary = pd.DataFrame(
            {
                "Month": [pd.Timestamp("2026-01-01")],
                "group_key": ["224"],
                "BU": ["D100"],
                "Open_Opportunities": [5.0],
            }
        )
        orders = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Chosen_Order": ["(1,1,0)"],
                "Chosen_Seasonal_Order": ["(0,1,1,12)"],
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot_dir = Path(tmp) / "snapshot"
            source_repo = Path(tmp) / "repo"
            (source_repo / "data" / "raw").mkdir(parents=True)
            product_catalog = source_repo / "data" / "raw" / "product_catalog_master.xlsx"
            pd.DataFrame({"group_key": ["224"], "business_unit_code": ["D100"]}).to_excel(
                product_catalog, index=False
            )

            manifest = export_sql_snapshot(
                actuals_df=actuals,
                summary_df=summary,
                orders_df=orders,
                output_dir=snapshot_dir,
                model_run_id="RUN_ABC",
                server="server-a",
                database="db-a",
                source_repo=source_repo,
            )

            self.assertEqual(manifest["model_run_id"], "RUN_ABC")
            self.assertTrue((snapshot_dir / "all_products_actuals_and_bookings.xlsx").exists())
            self.assertTrue((snapshot_dir / "order_search_summary.xlsx").exists())
            self.assertTrue((snapshot_dir / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx").exists())
            self.assertTrue((snapshot_dir / "product_catalog_master.xlsx").exists())
            payload = json.loads((snapshot_dir / "snapshot_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["model_run_id"], "RUN_ABC")
            self.assertEqual(payload["files"]["actuals"]["rows"], 1)

    def test_copy_snapshot_inputs_places_files_in_expected_locations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snapshot_dir = Path(tmp) / "snapshot"
            target_repo = Path(tmp) / "repo"
            (snapshot_dir / "salesforce").mkdir(parents=True)
            (target_repo / "data" / "raw").mkdir(parents=True)
            (target_repo / "data" / "processed" / "salesforce").mkdir(parents=True)
            (snapshot_dir / "all_products_actuals_and_bookings.xlsx").write_bytes(b"a")
            (snapshot_dir / "order_search_summary.xlsx").write_bytes(b"b")
            (snapshot_dir / "product_catalog_master.xlsx").write_bytes(b"c")
            (snapshot_dir / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx").write_bytes(b"d")

            _copy_snapshot_inputs(snapshot_dir, target_repo)

            self.assertTrue((target_repo / "data" / "raw" / "all_products_actuals_and_bookings.xlsx").exists())
            self.assertTrue((target_repo / "data" / "processed" / "order_search_summary.xlsx").exists())
            self.assertTrue((target_repo / "data" / "raw" / "product_catalog_master.xlsx").exists())
            self.assertTrue(
                (target_repo / "data" / "processed" / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx").exists()
            )

    def test_build_forecast_diff_and_model_switches(self) -> None:
        prod_forecasts = pd.DataFrame(
            {
                "product_id": ["224", "224"],
                "bu_id": ["D100", "D100"],
                "forecast_month": [pd.Timestamp("2026-04-01"), pd.Timestamp("2026-05-01")],
                "model_type": ["STAT", "STAT"],
                "forecast_value": [100.0, 105.0],
                "recommended_model": ["SARIMA", "SARIMA"],
                "model_status": ["OK", "OK"],
            }
        )
        fix_forecasts = pd.DataFrame(
            {
                "product_id": ["224", "224"],
                "bu_id": ["D100", "D100"],
                "forecast_month": [pd.Timestamp("2026-04-01"), pd.Timestamp("2026-05-01")],
                "model_type": ["STAT", "STAT"],
                "forecast_value": [110.0, 95.0],
                "recommended_model": ["ML_GBR", "SARIMA"],
                "model_status": ["OK", "OK"],
            }
        )
        prod_rec = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Recommended_Model": ["SARIMA"],
            }
        )
        fix_rec = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Recommended_Model": ["ML_GBR"],
            }
        )

        diff_df, rollup, summary = _build_forecast_diff(prod_forecasts, fix_forecasts)
        switches = _build_model_switches(prod_rec, fix_rec)

        self.assertEqual(len(diff_df), 2)
        self.assertEqual(float(diff_df.loc[0, "forecast_abs_diff"]), 10.0)
        self.assertEqual(len(rollup), 1)
        self.assertEqual(summary["rows_compared"], 2)
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches.loc[0, "recommended_model_prod"], "SARIMA")
        self.assertEqual(switches.loc[0, "recommended_model_fix"], "ML_GBR")

    def test_compare_stage23_outputs_writes_review_pack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            out_dir.mkdir(parents=True)
            prod_multi = Path(tmp) / "prod_multi.xlsx"
            fix_multi = Path(tmp) / "fix_multi.xlsx"
            prod_forecast = Path(tmp) / "prod_forecast.parquet"
            fix_forecast = Path(tmp) / "fix_forecast.parquet"

            rec_prod = pd.DataFrame({"Product": ["224"], "Division": ["D100"], "Recommended_Model": ["SARIMA"]})
            rec_fix = pd.DataFrame({"Product": ["224"], "Division": ["D100"], "Recommended_Model": ["ML_GBR"]})
            with pd.ExcelWriter(prod_multi) as writer:
                pd.DataFrame({"Product": ["224"], "Division": ["D100"], "Chosen_Model": ["SARIMA"]}).to_excel(
                    writer, index=False, sheet_name="Model_Summary"
                )
                rec_prod.to_excel(writer, index=False, sheet_name="recommended_model_summary")
            with pd.ExcelWriter(fix_multi) as writer:
                pd.DataFrame({"Product": ["224"], "Division": ["D100"], "Chosen_Model": ["ML_GBR"]}).to_excel(
                    writer, index=False, sheet_name="Model_Summary"
                )
                rec_fix.to_excel(writer, index=False, sheet_name="recommended_model_summary")

            pd.DataFrame(
                {
                    "product_id": ["224"],
                    "bu_id": ["D100"],
                    "forecast_month": [pd.Timestamp("2026-04-01")],
                    "model_type": ["STAT"],
                    "forecast_value": [100.0],
                    "recommended_model": ["SARIMA"],
                    "model_status": ["OK"],
                }
            ).to_parquet(prod_forecast, index=False)
            pd.DataFrame(
                {
                    "product_id": ["224"],
                    "bu_id": ["D100"],
                    "forecast_month": [pd.Timestamp("2026-04-01")],
                    "model_type": ["STAT"],
                    "forecast_value": [120.0],
                    "recommended_model": ["ML_GBR"],
                    "model_status": ["OK"],
                }
            ).to_parquet(fix_forecast, index=False)

            _compare_stage23_outputs(
                prod_multi=prod_multi,
                fix_multi=fix_multi,
                prod_forecast=prod_forecast,
                fix_forecast=fix_forecast,
                output_dir=out_dir,
                metadata={"sku_pairs": "224:D100"},
            )

            self.assertTrue((out_dir / "multi_sku_compare.json").exists())
            self.assertTrue((out_dir / "forecast_compare_summary.json").exists())
            self.assertTrue((out_dir / "forecast_value_diffs.csv").exists())
            self.assertTrue((out_dir / "sku_rollup_diffs.csv").exists())
            self.assertTrue((out_dir / "model_switches.csv").exists())

    def test_run_stage23_compare_invokes_only_stage_2_and_3(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prod_repo = Path(tmp) / "prod"
            fix_repo = Path(tmp) / "fix"
            snapshot_dir = Path(tmp) / "snapshot"
            output_dir = Path(tmp) / "out"
            for repo in [prod_repo, fix_repo]:
                (repo / "outputs").mkdir(parents=True)
            snapshot_dir.mkdir(parents=True)
            output_dir.mkdir(parents=True)

            prod_env = Path(tmp) / "prod_env"
            fix_env = Path(tmp) / "fix_env"

            with patch("scripts.analysis.run_branch_stage23_compare._create_disposable_worktree", side_effect=[prod_env, fix_env]), \
                 patch("scripts.analysis.run_branch_stage23_compare._copy_snapshot_inputs"), \
                 patch("scripts.analysis.run_branch_stage23_compare._run_stage") as mocked_run_stage, \
                 patch("scripts.analysis.run_branch_stage23_compare._latest_stage_dir", side_effect=[
                     prod_env / "outputs" / "multi",
                     prod_env / "outputs" / "forecast",
                     fix_env / "outputs" / "multi",
                     fix_env / "outputs" / "forecast",
                 ]), \
                 patch("scripts.analysis.run_branch_stage23_compare._resolve_stage23_outputs", side_effect=[
                     {"multi_workbook": prod_env / "multi.xlsx", "forecast_parquet": prod_env / "forecast.parquet"},
                     {"multi_workbook": fix_env / "multi.xlsx", "forecast_parquet": fix_env / "forecast.parquet"},
                 ]), \
                 patch("scripts.analysis.run_branch_stage23_compare._compare_stage23_outputs") as mocked_compare, \
                 patch("scripts.analysis.run_branch_stage23_compare._cleanup_worktree"):
                result = _run_stage23_compare(
                    prod_repo=prod_repo,
                    candidate_repo=fix_repo,
                    snapshot_dir=snapshot_dir,
                    output_dir=output_dir,
                    sku_pairs="224:D100",
                    max_workers=1,
                )

            self.assertEqual(result["sku_pairs"], "224:D100")
            self.assertTrue(mocked_compare.called)
            stage_calls = [call.args[1] for call in mocked_run_stage.call_args_list]
            self.assertEqual(
                stage_calls,
                ["run_multi_sku_engine", "run_forecasts", "run_multi_sku_engine", "run_forecasts"],
            )


if __name__ == "__main__":
    unittest.main()
