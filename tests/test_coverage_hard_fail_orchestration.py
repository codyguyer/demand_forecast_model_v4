"""A coverage hard fail must stop the pipeline even under --coverage-policy warn.

2026-10-01: under the default policy=warn the screen exited 0 on a shifted Bookings
grid (274/276 roster pairs missing) and the run loaded Bookings = 0 and published.
A hard_fail_missing_share breach now exits 1 even under warn; this proves the
orchestrator stops before the actuals load, the models and the publish.
"""

from __future__ import annotations

import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

import scripts.run_full_pipeline_sql as pipeline
from tests.test_run_full_pipeline_sql_refresh_orchestration import _args


class TestCoverageHardFailUnderWarn(unittest.TestCase):
    def test_hard_fail_under_warn_policy_stops_before_any_sql_load(self) -> None:
        args = _args(coverage_policy="warn")
        stage_calls: list[str] = []
        commands: list[str] = []

        def hard_fail_on_coverage(cmd: list[str]) -> None:
            joined = " ".join(cmd)
            commands.append(joined)
            if "scripts.preflight.check_essbase_coverage" in joined:
                self.assertIn("--policy warn", joined)
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            if stage_name == "scheduled_changes":
                return  # covered by test_run_full_pipeline_sql_refresh_orchestration
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args), \
                patch.object(pipeline, "_run", side_effect=hard_fail_on_coverage), \
                patch.object(pipeline, "_run_stage", side_effect=fake_run_stage), \
                patch.object(pipeline, "_assert_contract_rows", return_value=None), \
                patch.object(pipeline, "parse_sku_pairs_count", return_value=0), \
                patch.object(pipeline, "_query_row_count", return_value=1), \
                patch.object(
                    pipeline,
                    "write_pipeline_health",
                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                ):
            with self.assertRaises(subprocess.CalledProcessError):
                pipeline.main()

        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_coverage_screen"])
        self.assertFalse(
            any("load_actuals_only_to_sql" in c or "export_forecast_upload_csv" in c for c in commands)
        )


if __name__ == "__main__":
    unittest.main()
