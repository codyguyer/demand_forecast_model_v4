from __future__ import annotations

import tempfile
import unittest
import zipfile
from pathlib import Path

import joblib
import numpy as np
import pandas as pd

from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.sandbox_calibration import (
    build_project_flow_history,
    calibrate_exam_proc_forecast,
    get_exam_proc_d100_scope,
)
from src.demand_forecast.salesforce_hazard.sandbox_timing import build_timing_review
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.labels import build_hazard_rows
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.sandbox_io import load_daily_snapshot_zip
from src.demand_forecast.salesforce_hazard.score import score_latest_snapshot


REPO_ROOT = Path(__file__).resolve().parents[1]
COLUMNS_CONFIG = REPO_ROOT / "config" / "salesforce_hazard_columns.yaml"


class _StubCalibrator:
    def predict_proba(self, x):
        rows = len(x)
        probs = [0.7, 0.6, 0.2][:rows]
        return np.array([[1 - p, p] for p in probs], dtype=float)


class TestSalesforceHazardSandbox(unittest.TestCase):
    def test_load_daily_snapshot_zip_parses_bu_and_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = Path(tmp) / "Open Pipeline History.zip"
            csv_text = (
                '"Opportunity ID","Opportunity Name","Account Name","Created Date","Close Date","Product Code","Quantity","Total Price"\n'
                '"OPP-1","Opp One","Acct One","2025-01-01","2025-06-01","SKU-1","2","100"\n'
            )
            with zipfile.ZipFile(zip_path, "w") as archive:
                archive.writestr("Sales Ops_Open Pipe_AH-2025-03-09-01-00-07.csv", csv_text)

            df = load_daily_snapshot_zip(zip_path)
            self.assertEqual(len(df), 1)
            self.assertEqual(df.loc[0, "Business Unit"], "D300")
            self.assertEqual(df.loc[0, "Month"], "2025-03-09")

    def test_add_keys_prefers_opportunity_id(self) -> None:
        df = pd.DataFrame(
            {
                "opportunity_id": ["SFDC-123"],
                "account_name": ["Acct"],
                "opportunity_name": ["Deal"],
                "created_date": ["2025-01-01"],
            }
        )
        keyed = add_keys(df, kind="snapshot")
        self.assertEqual(keyed.loc[0, "opp_key"], "SFDC-123")

    def test_add_keys_normalizes_18char_salesforce_id_to_15char(self) -> None:
        """Snapshot exports use 18-char Salesforce IDs while closed-opps use 15-char.
        The first 15 chars are canonical; ``add_keys`` must truncate so the two sides match."""
        df = pd.DataFrame(
            {
                "opportunity_id": ["006QK000009RhWkYAK"],
                "account_name": ["Acct"],
                "opportunity_name": ["Deal"],
                "created_date": ["2025-01-01"],
            }
        )
        keyed = add_keys(df, kind="snapshot")
        self.assertEqual(keyed.loc[0, "opp_key"], "006QK000009RhWk")

    def test_build_panel_tolerates_nat_snapshot_months_in_rate_attachment(self) -> None:
        snapshots = pd.DataFrame(
            {
                "opp_key": ["OPP-1", "OPP-2", "OPP-3"],
                "product_code": ["SKU-1", "SKU-1", "SKU-1"],
                "snapshot_month": [
                    pd.Timestamp("2025-04-01"),
                    pd.NaT,
                    pd.Timestamp("2025-05-01"),
                ],
                "opportunity_owner": ["Owner A", "Owner A", "Owner A"],
                "expected_close_date_clean": [pd.Timestamp("2025-06-01")] * 3,
            }
        )
        closed = pd.DataFrame(
            {
                "opportunity_owner": ["Owner A", "Owner A"],
                "product_code": ["SKU-1", "SKU-1"],
                "close_date_actual": [pd.Timestamp("2025-01-15"), pd.Timestamp("2025-03-15")],
                "is_won": [True, False],
            }
        )

        panel = build_panel(snapshots, df_closed=closed)

        self.assertEqual(len(panel), 3)
        self.assertIn("owner_historical_win_rate", panel.columns)

    def test_build_panel_uses_latest_daily_state_in_month(self) -> None:
        df = pd.DataFrame(
            {
                "Month": ["2025-03-01", "2025-03-31"],
                "Business Unit": ["D100", "D100"],
                "Opportunity ID": ["OPP-1", "OPP-1"],
                "Account Name": ["Acct", "Acct"],
                "Opportunity Name": ["Deal", "Deal"],
                "Created Date": ["2025-01-01", "2025-01-01"],
                "Close Date": ["2025-06-01", "2025-07-01"],
                "Product Code": ["SKU-1", "SKU-1"],
                "Quantity": ["2", "5"],
                "Total Price": ["100", "300"],
                "Stage": ["1-A", "4-B"],
                "Probability": ["10", "50"],
            }
        )
        cleaned = clean_snapshots(df, COLUMNS_CONFIG)
        keyed = add_keys(cleaned, kind="snapshot")
        panel = build_panel(keyed)
        self.assertEqual(len(panel), 1)
        self.assertEqual(panel.loc[0, "quantity"], 5)
        self.assertEqual(panel.loc[0, "total_price"], 300)
        self.assertEqual(panel.loc[0, "stage"], "4-B")

    def test_build_panel_computes_historical_rates_as_of_snapshot_month(self) -> None:
        snapshots = pd.DataFrame(
            {
                "opp_key": ["OPP-1", "OPP-1"],
                "product_code": ["SKU-1", "SKU-1"],
                "snapshot_month": [pd.Timestamp("2025-02-01"), pd.Timestamp("2025-04-01")],
                "opportunity_owner": ["Owner A", "Owner A"],
                "expected_close_date_clean": [pd.Timestamp("2025-05-01"), pd.Timestamp("2025-05-01")],
            }
        )
        closed = pd.DataFrame(
            {
                "opportunity_owner": ["Owner A", "Owner A"],
                "product_code": ["SKU-1", "SKU-1"],
                "close_date_actual": [pd.Timestamp("2025-01-15"), pd.Timestamp("2025-03-15")],
                "is_won": [True, False],
            }
        )

        panel = build_panel(snapshots, df_closed=closed).sort_values("snapshot_month").reset_index(drop=True)

        self.assertEqual(panel.loc[0, "owner_historical_win_rate"], 1.0)
        self.assertEqual(panel.loc[0, "product_close_rate"], 1.0)
        self.assertEqual(panel.loc[1, "owner_historical_win_rate"], 0.5)
        self.assertEqual(panel.loc[1, "product_close_rate"], 0.5)

    def test_score_outputs_residual_probability_and_measure_type(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "model.pkl"
            output_dir = Path(tmp) / "outputs"
            df_panel = pd.DataFrame(
                {
                    "opportunity_id": ["OPP-1"],
                    "opp_key": ["OPP-1"],
                    "product_code": ["SKU-1"],
                    "snapshot_month": [pd.Timestamp("2025-03-01")],
                    "business_unit": ["D100"],
                    "account_name": ["Acct"],
                    "opportunity_name": ["Deal"],
                    "quantity": [4],
                    "total_price": [500],
                    "horizon": [1],
                }
            )
            df_uom = pd.DataFrame(
                {
                    "salesforce_product_name": ["SKU-1"],
                    "Units": ["quantity"],
                }
            )
            joblib.dump(
                {
                    "pipeline": None,
                    "model": None,
                    "preprocessor": None,
                    "calibrator": _StubCalibrator(),
                    "calibration_input": "raw",
                    "numeric_cols": ["horizon", "quantity", "total_price"],
                    "categorical_cols": ["product_code", "business_unit"],
                },
                model_path,
            )

            results = score_latest_snapshot(df_panel, df_uom, model_path=model_path, output_dir=output_dir)
            scored = results["line_scores"]
            self.assertIn("p_not_won_within_horizon", scored.columns)
            self.assertIn("p_close_lost_or_not_won", scored.columns)
            self.assertIn("expected_units_m1", scored.columns)
            self.assertAlmostEqual(scored.loc[0, "p_close_won_m1"], 0.7, places=6)
            self.assertAlmostEqual(scored.loc[0, "p_close_won_total"], 1.0, places=6)
            self.assertEqual(scored.loc[0, "measure_type"], "units")
            self.assertEqual(scored.loc[0, "base_amount"], 4)
            self.assertAlmostEqual(scored.loc[0, "expected_units_m1"], 2.8, places=6)

    def test_won_mode_keeps_nonwins_as_negative_rows(self) -> None:
        panel = pd.DataFrame(
            {
                "opp_key_day": ["won-1", "lost-1"],
                "opp_key_month": ["won-1", "lost-1"],
                "opp_key_fallback_day": ["won-1", "lost-1"],
                "opp_key_fallback_month": ["won-1", "lost-1"],
                "snapshot_month": [pd.Timestamp("2025-03-01"), pd.Timestamp("2025-03-01")],
            }
        )
        closed = pd.DataFrame(
            {
                "opp_key_day": ["won-1", "lost-1"],
                "opp_key_month": ["won-1", "lost-1"],
                "opp_key_fallback_day": ["won-1", "lost-1"],
                "opp_key_fallback_month": ["won-1", "lost-1"],
                "close_date_expected": ["2025-04-15", "2025-04-20"],
                "stage": ["8-PO In House", "Closed Lost"],
            }
        )
        df_train = build_hazard_rows(panel, closed, horizons=[1], mode="won")
        self.assertEqual(len(df_train), 2)
        self.assertEqual(int(df_train["y"].sum()), 1)

    def test_build_hazard_rows_does_not_use_month_level_fallback_matches(self) -> None:
        panel = pd.DataFrame(
            {
                "opp_key_day": ["snap-only"],
                "opp_key_month": ["shared-month-key"],
                "opp_key_fallback_day": ["snap-only"],
                "opp_key_fallback_month": ["shared-fallback-month"],
                "snapshot_month": [pd.Timestamp("2025-03-01")],
            }
        )
        closed = pd.DataFrame(
            {
                "opp_key_day": ["close-a", "close-b"],
                "opp_key_month": ["shared-month-key", "shared-month-key"],
                "opp_key_fallback_day": ["close-a", "close-b"],
                "opp_key_fallback_month": ["shared-fallback-month", "shared-fallback-month"],
                "close_date_expected": ["2025-04-15", "2025-04-20"],
                "stage": ["8-PO In House", "Closed Lost"],
            }
        )

        df_train = build_hazard_rows(panel, closed, horizons=[1], mode="won")

        self.assertEqual(len(df_train), 1)
        self.assertEqual(int(df_train.loc[0, "y"]), 0)

    def test_build_hazard_rows_keeps_fallback_day_matching(self) -> None:
        panel = pd.DataFrame(
            {
                "opp_key_day": ["snap-only"],
                "opp_key_month": ["month-a"],
                "opp_key_fallback_day": ["fallback-day-key"],
                "opp_key_fallback_month": ["fallback-month-a"],
                "snapshot_month": [pd.Timestamp("2025-03-01")],
            }
        )
        closed = pd.DataFrame(
            {
                "opp_key_day": ["close-a"],
                "opp_key_month": ["month-b"],
                "opp_key_fallback_day": ["fallback-day-key"],
                "opp_key_fallback_month": ["fallback-month-b"],
                "close_date_expected": ["2025-04-15"],
                "stage": ["8-PO In House"],
            }
        )

        df_train = build_hazard_rows(panel, closed, horizons=[1], mode="won")

        self.assertEqual(len(df_train), 1)
        self.assertEqual(int(df_train.loc[0, "y"]), 1)

    def test_get_exam_proc_d100_scope_uses_project_flow_and_uom(self) -> None:
        project_flow = pd.DataFrame(
            {
                "matched_product_code": ["224", "225", "999"],
                "project_volume": [10, 20, 30],
                "flow_volume": [5, 10, 15],
            }
        )
        uom = pd.DataFrame(
            {
                "business_unit_code": ["D100", "D100", "D200"],
                "group_key": ["224", "225", "999"],
                "Units": ["quantity", "quantity", "quantity"],
            }
        )
        scoped = get_exam_proc_d100_scope(project_flow, uom, business_unit="D100")
        self.assertEqual(scoped, ["224", "225"])

    def test_build_project_flow_history_computes_project_share(self) -> None:
        project_flow = pd.DataFrame(
            {
                "month_start": [pd.Timestamp("2025-01-01")],
                "matched_product_code": ["224"],
                "project_volume": [40.0],
                "flow_volume": [60.0],
            }
        )
        actuals = pd.DataFrame(
            {
                "Product": ["224"],
                "Division": ["D100"],
                "Month": [pd.Timestamp("2025-01-01")],
                "Actuals": [120.0],
            }
        )
        history = build_project_flow_history(project_flow, actuals, ["224"], business_unit="D100")
        self.assertEqual(len(history), 1)
        self.assertAlmostEqual(history.loc[0, "project_share"], 0.4, places=6)
        self.assertEqual(history.loc[0, "observed_project_volume"], 40.0)

    def test_calibrate_exam_proc_forecast_uses_trailing_baseline(self) -> None:
        forecast_agg = pd.DataFrame(
            {
                "business_unit": ["D100"],
                "product_code": ["224"],
                "forecast_month": [pd.Timestamp("2026-04-01")],
                "measure_type": ["units"],
                "expected_value": [12.0],
            }
        )
        line_scores = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2026-03-01")],
                "product_code": ["224"],
            }
        )
        history = pd.DataFrame(
            {
                "month_start": [pd.Timestamp("2025-12-01"), pd.Timestamp("2026-01-01"), pd.Timestamp("2026-02-01")],
                "product_code": ["224", "224", "224"],
                "business_unit": ["D100", "D100", "D100"],
                "actuals": [100.0, 100.0, 100.0],
                "project_volume": [30.0, 42.0, 48.0],
                "flow_volume": [70.0, 58.0, 52.0],
                "project_share": [0.3, 0.42, 0.48],
                "observed_project_volume": [30.0, 42.0, 48.0],
            }
        )
        calibrated, review = calibrate_exam_proc_forecast(forecast_agg, line_scores, history, business_unit="D100")
        self.assertEqual(len(calibrated), 1)
        self.assertGreater(calibrated.loc[0, "final_allocated_volume"], calibrated.loc[0, "raw_hazard_expected_volume"])
        self.assertEqual(len(review), 1)

    def test_build_timing_review_filters_and_sorts_rows(self) -> None:
        line_scores = pd.DataFrame(
            {
                "snapshot_month": [pd.Timestamp("2026-03-01"), pd.Timestamp("2026-03-01")],
                "business_unit": ["D100", "D100"],
                "product_code": ["224", "224"],
                "account_name": ["Acct A", "Acct B"],
                "opportunity_name": ["Deal A", "Deal B"],
                "opportunity_owner": ["Owner A", "Owner B"],
                "opportunity_id": ["OPP-1", "OPP-2"],
                "opp_key": ["OPP-1", "OPP-2"],
                "quantity": [10, 20],
                "expected_close_date_clean": [pd.Timestamp("2026-04-15"), pd.Timestamp("2026-05-15")],
                "p_close_won_total": [0.6, 0.2],
                "p_close_lost_or_not_won": [0.4, 0.8],
                "expected_units_m1": [5.0, 2.0],
                "expected_units_m2": [1.0, 3.0],
                "top_close_month_1": ["2026-04", "2026-05"],
                "top_close_pct_1": [0.5, 0.15],
            }
        )
        review = build_timing_review(line_scores, product_code="224", business_unit="D100", horizons=[1, 2])
        self.assertEqual(len(review), 2)
        self.assertEqual(review.loc[0, "opportunity_id"], "OPP-1")
        self.assertAlmostEqual(review.loc[0, "expected_units_total"], 6.0, places=6)
        self.assertEqual(review.loc[0, "open_expected_close_month"], "2026-04")


if __name__ == "__main__":
    unittest.main()
