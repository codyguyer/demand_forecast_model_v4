from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.demand_forecast.observability import (
    build_stage_health_row,
    evaluate_stage_gates,
    read_stage_metrics,
    write_pipeline_health,
    write_stage_metrics,
)


class TestObservability(unittest.TestCase):
    def test_stage_metrics_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            run_dir = Path(td)
            out = write_stage_metrics(
                run_dir=run_dir,
                stage_name="run_order_selector",
                runtime_seconds=12.5,
                metrics={"sku_pairs_total": 10, "skipped_sku_count": 2, "row_counts": {"order": 10}},
                artifacts={"parquet": "x.parquet"},
            )
            self.assertTrue(out.exists())
            payload = read_stage_metrics(run_dir)
            self.assertEqual(payload["stage_name"], "run_order_selector")
            self.assertAlmostEqual(payload["runtime_seconds"], 12.5)

    def test_gate_evaluation(self) -> None:
        stage_rows = [
            {
                "stage_name": "run_forecasts",
                "skip_rate": 0.3,
                "runtime_seconds": 50.0,
            }
        ]
        breaches = evaluate_stage_gates(
            stage_rows,
            max_skip_rate=0.1,
            max_runtime_seconds=40.0,
        )
        self.assertEqual(len(breaches), 2)

    def test_build_stage_row_and_pipeline_health_outputs(self) -> None:
        payload = {
            "stage_name": "run_multi_sku_engine",
            "generated_at_utc": "2026-02-16T00:00:00Z",
            "runtime_seconds": 100.0,
            "metrics": {
                "sku_pairs_total": 20,
                "skipped_sku_count": 5,
                "output_rows": 120,
                "input_rows": 500,
                "row_counts": {"model_summary": 120},
                "skip_reasons": {"No order": 5},
                "model_family_utilization": {"SARIMA": 10},
            },
        }
        row = build_stage_health_row("RUN_TEST", payload)
        self.assertAlmostEqual(row["skip_rate"], 0.25)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            json_path, csv_path = write_pipeline_health(
                output_dir=out_dir,
                run_id="RUN_TEST",
                stage_rows=[row],
                breaches=[],
                gate_policy="warn",
            )
            self.assertTrue(json_path.exists())
            self.assertTrue(csv_path.exists())


if __name__ == "__main__":
    unittest.main()
