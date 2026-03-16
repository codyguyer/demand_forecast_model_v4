from __future__ import annotations

import subprocess
import unittest
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import scripts.run_full_pipeline_sql as pipeline


def _args(**overrides) -> Namespace:
    base = {
        "server": "TEST_SERVER",
        "database": "Forecast_Database",
        "driver": "ODBC Driver 17 for SQL Server",
        "data_source": "sql",
        "fallback_policy": "never",
        "max_workers": None,
        "run_id": "RUN_TEST_001",
        "gate_policy": "off",
        "max_skip_rate": None,
        "max_stage_runtime_seconds": None,
        "sku_pairs": "",
        "skip_input_refresh": False,
        "skip_essbase_refresh": False,
        "skip_actuals_refresh": False,
        "skip_budget_refresh": False,
        "skip_shipments_refresh": False,
        "skip_forecasts_refresh": False,
        "skip_salesforce_refresh": False,
        "actuals_mode": "upsert_all",
        "actuals_as_of_date": None,
        "budget_file": None,
        "budget_snapshot_month": None,
        "shipments_file": None,
        "shipments_snapshot_month": None,
        "forecasts_file": None,
        "forecasts_snapshot_month": None,
        "salesforce_merge_years": None,
        "salesforce_skip_merge": False,
        "salesforce_skip_summary": False,
        "salesforce_skip_closed_opps_combine": False,
    }
    base.update(overrides)
    return Namespace(**base)


class TestRunFullPipelineSqlRefreshOrchestration(unittest.TestCase):
    def _run_main_with_fakes(
        self,
        args: Namespace,
        *,
        run_side_effect=None,
        assert_contract_side_effect=None,
    ) -> tuple[list[str], list[list[str]]]:
        stage_calls: list[str] = []
        commands: list[list[str]] = []

        def fake_run(cmd: list[str]) -> None:
            commands.append(cmd)
            if run_side_effect:
                run_side_effect(cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        contract_mock = (
            assert_contract_side_effect
            if assert_contract_side_effect is not None
            else (lambda *a, **k: None)
        )

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fake_run):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", side_effect=contract_mock):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    pipeline.main()
        return stage_calls, commands

    def test_default_run_executes_refresh_stages_before_stage1(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args())
        self.assertGreaterEqual(len(stage_calls), 7)
        self.assertEqual(stage_calls[0], "input_refresh_essbase")
        self.assertEqual(stage_calls[1], "input_refresh_actuals")
        self.assertEqual(stage_calls[2], "input_refresh_budget")
        self.assertEqual(stage_calls[3], "input_refresh_shipments")
        self.assertEqual(stage_calls[4], "input_refresh_forecasts")
        self.assertEqual(stage_calls[5], "input_refresh_salesforce")
        self.assertEqual(stage_calls[6], "order_selector")
        self.assertIn("scripts.ingest.refresh_essbase_inputs", " ".join(commands[0]))
        self.assertIn("scripts.ingest.build_actuals_bookings_from_raw", " ".join(commands[1]))
        self.assertIn("scripts.sql.load_actuals_only_to_sql", " ".join(commands[2]))
        self.assertIn("scripts.sql.load_budget_only_to_sql", " ".join(commands[3]))
        self.assertIn("scripts.sql.load_shipments_only_to_sql", " ".join(commands[4]))
        self.assertIn("scripts.sql.load_forecasts_only_to_sql", " ".join(commands[5]))
        self.assertIn("scripts.sql.refresh_salesforce_pipeline_to_sql", " ".join(commands[6]))

    def test_skip_input_refresh_skips_both_refresh_stages(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_input_refresh=True))
        self.assertTrue(stage_calls)
        self.assertEqual(stage_calls[0], "order_selector")
        self.assertFalse(commands)

    def test_granular_skip_allows_only_salesforce_refresh(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(
            _args(skip_essbase_refresh=True, skip_actuals_refresh=True, skip_budget_refresh=True, skip_shipments_refresh=True, skip_forecasts_refresh=True)
        )
        self.assertGreaterEqual(len(stage_calls), 4)
        self.assertEqual(stage_calls[0], "input_refresh_salesforce")
        self.assertEqual(stage_calls[1], "order_selector")
        self.assertEqual(len(commands), 1)
        self.assertIn("scripts.sql.refresh_salesforce_pipeline_to_sql", " ".join(commands[0]))

    def test_skip_budget_refresh_keeps_essbase_actuals_and_salesforce(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_budget_refresh=True))
        self.assertEqual(
            stage_calls[:6],
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_shipments", "input_refresh_forecasts", "input_refresh_salesforce", "order_selector"],
        )
        joined = [" ".join(cmd) for cmd in commands]
        self.assertTrue(any("scripts.ingest.refresh_essbase_inputs" in cmd for cmd in joined))
        self.assertFalse(any("scripts.sql.load_budget_only_to_sql" in cmd for cmd in joined))

    def test_skip_shipments_refresh_keeps_other_refresh_stages(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_shipments_refresh=True))
        self.assertEqual(
            stage_calls[:6],
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget", "input_refresh_forecasts", "input_refresh_salesforce", "order_selector"],
        )
        joined = [" ".join(cmd) for cmd in commands]
        self.assertFalse(any("scripts.sql.load_shipments_only_to_sql" in cmd for cmd in joined))

    def test_skip_forecasts_refresh_keeps_other_refresh_stages(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_forecasts_refresh=True))
        self.assertEqual(
            stage_calls[:6],
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_salesforce", "order_selector"],
        )
        joined = [" ".join(cmd) for cmd in commands]
        self.assertFalse(any("scripts.sql.load_forecasts_only_to_sql" in cmd for cmd in joined))

    def test_refresh_flags_are_passed_through_to_child_commands(self) -> None:
        args = _args(
            actuals_mode="replace_all",
            actuals_as_of_date="2026-03-01",
            budget_file="data/raw/essbase/Budget_raw_data.xlsx",
            budget_snapshot_month="2026-03",
            shipments_file="data/raw/essbase/Shipments (scheduled and unscheduled).xlsx",
            shipments_snapshot_month="2026-03",
            forecasts_file="data/raw/essbase/Forecasts_raw_data.xlsx",
            forecasts_snapshot_month="2026-03",
            salesforce_merge_years=[2025, 2026],
            salesforce_skip_merge=True,
            salesforce_skip_summary=True,
            salesforce_skip_closed_opps_combine=True,
        )
        _, commands = self._run_main_with_fakes(args)
        actuals_cmd = " ".join(commands[2])
        budget_cmd = " ".join(commands[3])
        shipments_cmd = " ".join(commands[4])
        forecasts_cmd = " ".join(commands[5])
        sf_cmd = " ".join(commands[6])
        self.assertIn("--mode replace_all", actuals_cmd)
        self.assertIn("--as-of-date 2026-03-01", actuals_cmd)
        self.assertIn("--budget-file data/raw/essbase/Budget_raw_data.xlsx", budget_cmd)
        self.assertIn("--snapshot-month 2026-03", budget_cmd)
        self.assertIn("--shipments-file data/raw/essbase/Shipments (scheduled and unscheduled).xlsx", shipments_cmd)
        self.assertIn("--snapshot-month 2026-03", shipments_cmd)
        self.assertIn("--forecasts-file data/raw/essbase/Forecasts_raw_data.xlsx", forecasts_cmd)
        self.assertIn("--snapshot-month 2026-03", forecasts_cmd)
        self.assertIn("--merge-years 2025 2026", sf_cmd)
        self.assertIn("--skip-merge", sf_cmd)
        self.assertIn("--skip-summary", sf_cmd)
        self.assertIn("--skip-closed-opps-combine", sf_cmd)

    def test_essbase_refresh_failure_stops_pipeline_before_actuals_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_essbase(cmd: list[str]) -> None:
            if "scripts.ingest.refresh_essbase_inputs" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_essbase):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(subprocess.CalledProcessError):
                                        pipeline.main()
        self.assertEqual(stage_calls, ["input_refresh_essbase"])

    def test_actuals_refresh_failure_stops_pipeline_before_budget_shipments_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_actuals(cmd: list[str]) -> None:
            if "scripts.sql.load_actuals_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_actuals):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(subprocess.CalledProcessError):
                                        pipeline.main()
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_refresh_actuals"])

    def test_salesforce_refresh_failure_stops_pipeline_before_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_salesforce(cmd: list[str]) -> None:
            if "scripts.sql.refresh_salesforce_pipeline_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_salesforce):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(subprocess.CalledProcessError):
                                        pipeline.main()
        self.assertEqual(
            stage_calls,
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_forecasts", "input_refresh_salesforce"],
        )

    def test_budget_refresh_failure_stops_pipeline_before_shipments_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_budget(cmd: list[str]) -> None:
            if "scripts.sql.load_budget_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_budget):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(subprocess.CalledProcessError):
                                        pipeline.main()
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget"])

    def test_shipments_refresh_failure_stops_pipeline_before_forecasts_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_shipments(cmd: list[str]) -> None:
            if "scripts.sql.load_shipments_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_shipments):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(subprocess.CalledProcessError):
                                        pipeline.main()
        self.assertEqual(
            stage_calls,
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments"],
        )

    def test_forecasts_refresh_failure_stops_pipeline_before_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_forecasts(cmd: list[str]) -> None:
            if "scripts.sql.load_forecasts_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_forecasts):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(subprocess.CalledProcessError):
                                        pipeline.main()
        self.assertEqual(
            stage_calls,
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_forecasts"],
        )

    def test_row_contract_failure_stops_before_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_contract(*a, **k):
            object_name = k.get("object_name", "")
            if object_name == "dbo.fact_actuals_monthly":
                raise RuntimeError("contract failed")
            return None

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            stage_calls.append(stage_name)
            if stage_name.startswith("input_refresh_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", return_value=None):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", side_effect=fail_on_contract):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    with self.assertRaises(RuntimeError):
                                        pipeline.main()
        self.assertEqual(
            stage_calls,
            ["input_refresh_essbase", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_forecasts", "input_refresh_salesforce"],
        )


if __name__ == "__main__":
    unittest.main()
