from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.demand_forecast.exog import build_feature_frame, build_future_frame


class TestExogFutureFrame(unittest.TestCase):
    def test_build_feature_frame_excludes_same_month_targets_by_default(self) -> None:
        actuals = pd.DataFrame(
            {
                "Month": pd.date_range("2024-01-01", periods=18, freq="MS"),
                "Actuals": np.linspace(100, 180, 18),
            }
        )
        snapshots = [pd.Timestamp("2024-12-01"), pd.Timestamp("2025-01-01"), pd.Timestamp("2025-02-01")]
        rows = []
        for snap in snapshots:
            for h in range(0, 4):
                tgt = (snap + pd.DateOffset(months=h)).to_period("M").to_timestamp()
                rows.append(
                    {
                        "snapshot_month": snap,
                        "target_month": tgt,
                        "pipeline_qty": 10.0 + h,
                        "pipeline_factored_qty": 9.0 + h,
                        "pipeline_factored_revenue": 90.0 + h,
                        "pipeline_stage_weighted_qty": 8.0 + h,
                        "pipeline_stage_weighted_revenue": 80.0 + h,
                        "slippage_months": 0.0,
                    }
                )
        pipeline = pd.DataFrame(rows)

        training = build_feature_frame(
            actuals,
            pipeline,
            max_horizon=3,
            feature_mode="quantity",
        )

        self.assertFalse(training.empty)
        self.assertTrue((training["months_ahead"] >= 1).all())
        self.assertNotIn(0, set(training["months_ahead"].tolist()))

    def test_build_future_frame_generates_horizon_rows(self) -> None:
        actuals = pd.DataFrame(
            {
                "Month": pd.date_range("2024-01-01", periods=18, freq="MS"),
                "Actuals": np.linspace(100, 180, 18),
            }
        )
        snapshots = [pd.Timestamp("2024-12-01"), pd.Timestamp("2025-01-01"), pd.Timestamp("2025-02-01")]
        rows = []
        for snap in snapshots:
            for h in range(0, 4):
                tgt = (snap + pd.DateOffset(months=h)).to_period("M").to_timestamp()
                rows.append(
                    {
                        "snapshot_month": snap,
                        "target_month": tgt,
                        "pipeline_qty": 10.0 + h,
                        "pipeline_factored_qty": 9.0 + h,
                        "pipeline_factored_revenue": 90.0 + h,
                        "pipeline_stage_weighted_qty": 8.0 + h,
                        "pipeline_stage_weighted_revenue": 80.0 + h,
                        "slippage_months": 0.0,
                    }
                )
        pipeline = pd.DataFrame(rows)
        summary = pd.DataFrame(
            {
                "Month": snapshots,
                "Sum_Quantity": [100.0, 100.0, 100.0],
                "Sum_Total_Price": [1000.0, 1000.0, 1000.0],
                "Open_Opportunities": [50.0, 50.0, 50.0],
                "New_Opportunities": [10.0, 10.0, 10.0],
            }
        )

        training = build_feature_frame(actuals, pipeline, max_horizon=3, feature_mode="quantity", summary_df=summary)
        future = build_future_frame(
            actuals=actuals,
            pipeline=pipeline,
            feature_mode="quantity",
            forecast_horizon=3,
            summary_df=summary,
        )

        self.assertEqual(len(future), 3)
        self.assertTrue((future["months_ahead"] >= 0).all())
        self.assertTrue((future["target_month"] > snapshots[-1] - pd.DateOffset(months=1)).all())
        for col in [
            "months_ahead",
            "target_month_num",
            "pipeline_primary",
            "pipeline_stage_weighted_primary",
            "delta_pipeline",
            "pct_delta_pipeline",
            "pipeline_coverage",
            "pipeline_slip_adjusted_primary",
            "pipeline_due_1m",
            "pipeline_due_2m",
            "pipeline_due_3m",
            "pipeline_stage_weighted_due_1m",
            "pipeline_stage_weighted_due_2m",
            "pipeline_stage_weighted_due_3m",
            "pipeline_slip_adjusted_due_1m",
            "pipeline_slip_adjusted_due_2m",
            "pipeline_slip_adjusted_due_3m",
            "slippage_months",
            "summary_primary",
            "summary_primary_coverage",
        ]:
            self.assertIn(col, future.columns)
            self.assertIn(col, training.columns)


if __name__ == "__main__":
    unittest.main()
