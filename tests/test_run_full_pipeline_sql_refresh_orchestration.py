from __future__ import annotations

import io
import subprocess
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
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
        "skip_coverage_screen": False,
        "coverage_policy": "warn",
        "coverage_config": None,
        "max_missing_sku_pairs": None,
        "skip_actuals_refresh": False,
        # prod-only FVA stage (input_refresh_fva, added 2026-09-14) sits between actuals and
        # budget; the stage-order assertions below predate it, so keep it off by default.
        "skip_fva_refresh": True,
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
        "salesforce_merge_all_years": False,
        # attributes the dev pipeline reads at main() level or in stage closures;
        # the fake _run_stage never executes the forecast stages, but main() does
        # consult forecast_target_table / skip_upload_csv_export after stage 3.
        "forecast_target_table": "test",
        "skip_upload_csv_export": True,
        "skip_xlsx_publish": False,
        "publish_xlsx": None,
        "model_config": None,
        "blend_weight_damping": None,
        "persist_blend_weights": False,
        "prior_blend_weights_file": None,
        "prior_recommended_file": None,
        "selection_hysteresis_pct": None,
        "salesforce_skip_merge": False,
        "salesforce_skip_summary": False,
        "salesforce_skip_closed_opps_combine": False,
        # The stage-order tests above predate input_pipeline_format (248f9ce added the
        # stage but not these attributes, so the suite errored on origin/main); keep
        # that stage off by default so their expected sequences still hold.
        "skip_pipeline_format_check": True,
        "pipeline_format_policy": "warn",
        # Same reasoning for input_closed_opps_freshness (2026-10-02); its own tests
        # below switch it on.
        "skip_closed_opps_check": True,
        "closed_opps_policy": "fail",
        # input_catalog_sync (2026-10-22) sits before actuals; the stage-order tests
        # above predate it, so it is off by default and TestCatalogSyncStage switches it on.
        "skip_catalog_sync": True,
        "skip_spike_screen": False,
        # stats_marketing_gap_review (2026-12-15) runs after the publish; off here so the
        # stage-order tests keep their sequences. tests/test_stats_marketing_gap.py covers it.
        "skip_gap_review": True,
        "spike_policy": "hold",
        "spike_watchlist": None,
        "stabilizer": "off",
        "stabilizer_ignore_prior": False,
    }
    base.update(overrides)
    return Namespace(**base)


class TestStabilizerArgs(unittest.TestCase):
    def test_stabilizer_on_requires_the_validated_model_config(self):
        with patch.object(pipeline, "parse_args", return_value=_args(stabilizer="on", model_config="legacy")):
            with self.assertRaises(ValueError):
                pipeline.main()

    def test_ignore_prior_without_stabilizer_is_refused(self):
        with patch.object(pipeline, "parse_args", return_value=_args(stabilizer_ignore_prior=True)):
            with self.assertRaises(ValueError):
                pipeline.main()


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
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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

    def test_scheduled_changes_stage_runs_first(self) -> None:
        seen: list[str] = []

        def record(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            seen.append(stage_name)

        with patch.object(pipeline, "parse_args", return_value=_args()):
            with patch.object(pipeline, "_run", return_value=None):
                with patch.object(pipeline, "_run_stage", side_effect=record):
                    with patch.object(pipeline, "_assert_contract_rows", return_value=None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("health_summary.json"), Path("health_stage_table.csv")),
                                ):
                                    pipeline.main()
        self.assertEqual(seen[0], "scheduled_changes")
        self.assertLess(seen.index("scheduled_changes"), seen.index("input_refresh_essbase"))

    def test_default_run_executes_refresh_stages_before_stage1(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args())
        self.assertGreaterEqual(len(stage_calls), 9)
        self.assertEqual(stage_calls[0], "input_refresh_essbase")
        self.assertEqual(stage_calls[1], "input_coverage_screen")
        self.assertEqual(stage_calls[2], "input_refresh_actuals")
        self.assertEqual(stage_calls[3], "input_refresh_budget")
        self.assertEqual(stage_calls[4], "input_refresh_shipments")
        self.assertEqual(stage_calls[5], "input_refresh_forecasts")
        self.assertEqual(stage_calls[6], "input_refresh_salesforce")
        self.assertEqual(stage_calls[7], "input_coverage_sql")
        self.assertEqual(stage_calls[8], "order_selector")
        self.assertIn("scripts.ingest.refresh_essbase_inputs", " ".join(commands[0]))
        self.assertIn("scripts.preflight.check_essbase_coverage", " ".join(commands[1]))
        self.assertIn("--phase pre_load", " ".join(commands[1]))
        self.assertIn("--policy warn", " ".join(commands[1]))
        self.assertIn("scripts.ingest.build_actuals_bookings_from_raw", " ".join(commands[2]))
        self.assertIn("scripts.sql.load_actuals_only_to_sql", " ".join(commands[3]))
        self.assertIn("scripts.sql.load_budget_only_to_sql", " ".join(commands[4]))
        self.assertIn("scripts.sql.load_shipments_only_to_sql", " ".join(commands[5]))
        self.assertIn("scripts.sql.load_forecasts_only_to_sql", " ".join(commands[6]))
        self.assertIn("scripts.sql.refresh_salesforce_pipeline_to_sql", " ".join(commands[7]))
        self.assertIn("scripts.preflight.check_essbase_coverage", " ".join(commands[8]))
        self.assertIn("--phase post_load", " ".join(commands[8]))
        post = " ".join(commands[8])
        self.assertIn("--budget-snapshot-month", post)
        self.assertIn("--forecasts-snapshot-month", post)
        self.assertIn("--shipments-snapshot-month", post)

    def test_skip_input_refresh_skips_refresh_but_not_coverage(self) -> None:
        # --skip-input-refresh must not bypass the coverage gate (Codex finding 1):
        # only --skip-coverage-screen disables the screens.
        stage_calls, commands = self._run_main_with_fakes(_args(skip_input_refresh=True))
        self.assertEqual(stage_calls[:3], ["input_coverage_screen", "input_coverage_sql", "order_selector"])
        self.assertEqual(len(commands), 2)
        self.assertTrue(all("check_essbase_coverage" in " ".join(c) for c in commands))
        stage_calls, commands = self._run_main_with_fakes(_args(skip_input_refresh=True, skip_coverage_screen=True))
        self.assertEqual(stage_calls[0], "order_selector")
        self.assertFalse(commands)

    def test_granular_skip_allows_only_salesforce_refresh(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(
            _args(skip_essbase_refresh=True, skip_actuals_refresh=True, skip_budget_refresh=True, skip_shipments_refresh=True, skip_forecasts_refresh=True)
        )
        self.assertGreaterEqual(len(stage_calls), 5)
        self.assertEqual(stage_calls[0], "input_coverage_screen")  # screens the workbooks as they are on disk
        self.assertEqual(stage_calls[1], "input_refresh_salesforce")
        self.assertEqual(stage_calls[2], "input_coverage_sql")
        self.assertEqual(stage_calls[3], "order_selector")
        self.assertEqual(len(commands), 3)
        self.assertIn("scripts.sql.refresh_salesforce_pipeline_to_sql", " ".join(commands[1]))

    def test_skip_budget_refresh_keeps_essbase_actuals_and_salesforce(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_budget_refresh=True))
        self.assertEqual(
            stage_calls[:8],
            ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_shipments", "input_refresh_forecasts", "input_refresh_salesforce", "input_coverage_sql", "order_selector"],
        )
        joined = [" ".join(cmd) for cmd in commands]
        self.assertTrue(any("scripts.ingest.refresh_essbase_inputs" in cmd for cmd in joined))
        self.assertFalse(any("scripts.sql.load_budget_only_to_sql" in cmd for cmd in joined))

    def test_skip_shipments_refresh_keeps_other_refresh_stages(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_shipments_refresh=True))
        self.assertEqual(
            stage_calls[:8],
            ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget", "input_refresh_forecasts", "input_refresh_salesforce", "input_coverage_sql", "order_selector"],
        )
        joined = [" ".join(cmd) for cmd in commands]
        self.assertFalse(any("scripts.sql.load_shipments_only_to_sql" in cmd for cmd in joined))

    def test_skip_forecasts_refresh_keeps_other_refresh_stages(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_forecasts_refresh=True))
        self.assertEqual(
            stage_calls[:8],
            ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_salesforce", "input_coverage_sql", "order_selector"],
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
        actuals_cmd = " ".join(commands[3])
        budget_cmd = " ".join(commands[4])
        shipments_cmd = " ".join(commands[5])
        forecasts_cmd = " ".join(commands[6])
        sf_cmd = " ".join(commands[7])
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
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals"])

    def test_salesforce_refresh_failure_stops_pipeline_before_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_salesforce(cmd: list[str]) -> None:
            if "scripts.sql.refresh_salesforce_pipeline_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_forecasts", "input_refresh_salesforce"])

    def test_budget_refresh_failure_stops_pipeline_before_shipments_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_budget(cmd: list[str]) -> None:
            if "scripts.sql.load_budget_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget"])

    def test_shipments_refresh_failure_stops_pipeline_before_forecasts_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_shipments(cmd: list[str]) -> None:
            if "scripts.sql.load_shipments_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
            ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments"],
        )

    def test_forecasts_refresh_failure_stops_pipeline_before_salesforce_and_stage1(self) -> None:
        args = _args()
        stage_calls: list[str] = []

        def fail_on_forecasts(cmd: list[str]) -> None:
            if "scripts.sql.load_forecasts_only_to_sql" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
            ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_forecasts"],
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
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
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
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_coverage_screen", "input_refresh_actuals", "input_refresh_budget", "input_refresh_shipments", "input_refresh_forecasts", "input_refresh_salesforce"])


    def test_coverage_screen_failure_stops_pipeline_before_any_sql_load(self) -> None:
        args = _args(coverage_policy="fail")
        stage_calls: list[str] = []

        def fail_on_coverage(cmd: list[str]) -> None:
            if "scripts.preflight.check_essbase_coverage" in " ".join(cmd):
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            _ = subset_key_count
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=fail_on_coverage):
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
        self.assertEqual(stage_calls, ["input_refresh_essbase", "input_coverage_screen"])

    def test_skip_coverage_screen_removes_both_coverage_stages(self) -> None:
        stage_calls, commands = self._run_main_with_fakes(_args(skip_coverage_screen=True))
        self.assertNotIn("input_coverage_screen", stage_calls)
        self.assertNotIn("input_coverage_sql", stage_calls)
        self.assertEqual(stage_calls[:2], ["input_refresh_essbase", "input_refresh_actuals"])
        self.assertFalse(any("check_essbase_coverage" in " ".join(c) for c in commands))

    def test_coverage_policy_and_config_are_forwarded(self) -> None:
        _, commands = self._run_main_with_fakes(_args(coverage_policy="fail", coverage_config="config/x.yaml"))
        screen = " ".join(commands[1])
        self.assertIn("--policy fail", screen)
        self.assertIn("--config config/x.yaml", screen)
        self.assertIn("input_coverage_screen", screen)
        self.assertNotIn("--snapshot-month", screen)
        post = [" ".join(c) for c in commands if "--phase post_load" in " ".join(c)]
        self.assertEqual(len(post), 1)
        self.assertIn("input_coverage_sql", post[0])


class TestFvaRefreshStage(unittest.TestCase):
    """Prod-only FVA stage: runs right after actuals unless --skip-fva-refresh."""

    def _stages(self, **overrides) -> list[str]:
        stage_calls: list[str] = []

        def fake_run_stage(_a, _r, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)

        args = _args(**overrides)
        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=lambda cmd: None):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", lambda *a, **k: None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("h.json"), Path("h.csv")),
                                ):
                                    pipeline.main()
        return stage_calls

    def test_fva_stage_runs_after_actuals_by_default(self) -> None:
        stages = self._stages(skip_fva_refresh=False)
        self.assertIn("input_refresh_fva", stages)
        self.assertEqual(stages.index("input_refresh_fva"), stages.index("input_refresh_actuals") + 1)
        self.assertLess(stages.index("input_refresh_fva"), stages.index("input_refresh_budget"))

    def test_skip_fva_refresh_removes_only_that_stage(self) -> None:
        stages = self._stages(skip_fva_refresh=True)
        self.assertNotIn("input_refresh_fva", stages)
        self.assertIn("input_refresh_actuals", stages)
        self.assertIn("input_refresh_budget", stages)

    def test_skip_actuals_refresh_also_skips_fva(self) -> None:
        stages = self._stages(skip_fva_refresh=False, skip_actuals_refresh=True)
        self.assertNotIn("input_refresh_fva", stages)


class TestCatalogSyncStage(TestRunFullPipelineSqlRefreshOrchestration):
    """input_catalog_sync publishes the catalog sheet before actuals; only a prod target writes."""

    def _sync(self, **overrides):
        stage_calls, commands = self._run_main_with_fakes(_args(skip_catalog_sync=False, **overrides))
        sync = [c for c in commands if "scripts.sql.sync_product_catalog_to_sql" in " ".join(c)]
        return stage_calls, sync

    def test_runs_before_actuals_and_after_coverage_screen(self) -> None:
        stages, sync = self._sync()
        self.assertEqual(stages.index("input_catalog_sync"), stages.index("input_coverage_screen") + 1)
        self.assertLess(stages.index("input_catalog_sync"), stages.index("input_refresh_actuals"))
        self.assertEqual(len(sync), 1)

    def test_test_target_only_checks(self) -> None:
        _, sync = self._sync(forecast_target_table="test")
        self.assertNotIn("--apply", sync[0])

    def test_prod_target_applies(self) -> None:
        _, sync = self._sync(forecast_target_table="prod")
        self.assertIn("--apply", sync[0])

    def test_skip_flag_and_skip_input_refresh_both_skip_it(self) -> None:
        for overrides in ({"skip_catalog_sync": True}, {"skip_input_refresh": True}):
            stage_calls, commands = self._run_main_with_fakes(_args(**{"skip_catalog_sync": False, **overrides}))
            self.assertNotIn("input_catalog_sync", stage_calls)
            self.assertFalse([c for c in commands if "sync_product_catalog_to_sql" in " ".join(c)])

    def test_failure_stops_before_actuals(self) -> None:
        ran: list[str] = []

        def fail_sync(cmd):
            ran.append(" ".join(cmd))
            if "scripts.sql.sync_product_catalog_to_sql" in ran[-1]:
                raise subprocess.CalledProcessError(2, cmd)
        with self.assertRaises(subprocess.CalledProcessError):
            self._run_main_with_fakes(_args(skip_catalog_sync=False), run_side_effect=fail_sync)
        self.assertFalse(any("load_actuals_only_to_sql" in c or "build_actuals_bookings_from_raw" in c for c in ran))


class TestUploadExportCommand(unittest.TestCase):
    """The final stage forwards the Stats_Model_Forecast.xlsx publish flags."""

    def test_default_forwards_only_sql_args(self) -> None:
        cmd = pipeline._build_upload_export_cmd(_args(), ["--server", "S"])
        self.assertEqual(cmd[1:3], ["-m", "scripts.sql.export_forecast_upload_csv"])
        self.assertEqual(cmd[3:], ["--server", "S"])
        self.assertNotIn("--no-publish-xlsx", cmd)
        self.assertNotIn("--publish-xlsx", cmd)

    def test_skip_xlsx_publish_forwards_no_publish_flag(self) -> None:
        cmd = pipeline._build_upload_export_cmd(_args(skip_xlsx_publish=True), [])
        self.assertIn("--no-publish-xlsx", cmd)

    def test_publish_xlsx_override_is_forwarded(self) -> None:
        cmd = pipeline._build_upload_export_cmd(
            _args(publish_xlsx="C:/tmp/Stats_Model_Forecast.xlsx"), []
        )
        self.assertEqual(cmd[-2:], ["--publish-xlsx", "C:/tmp/Stats_Model_Forecast.xlsx"])

    def test_prod_target_runs_export_stage_with_publish_flags(self) -> None:
        commands: list[list[str]] = []
        stage_calls: list[str] = []

        def fake_run_stage(_a, _r, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name == "export_forecast_upload_csv":
                stage_cmd()

        args = _args(
            skip_input_refresh=True,
            forecast_target_table="prod",
            skip_upload_csv_export=False,
            skip_xlsx_publish=True,
        )
        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=lambda cmd: commands.append(cmd)):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", lambda *a, **k: None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("h.json"), Path("h.csv")),
                                ):
                                    pipeline.main()
        self.assertEqual(stage_calls[-1], "export_forecast_upload_csv")
        export_cmds = [c for c in commands if "scripts.sql.export_forecast_upload_csv" in c]
        self.assertEqual(len(export_cmds), 1)
        self.assertIn("--no-publish-xlsx", export_cmds[0])

    def test_test_target_never_runs_export_stage(self) -> None:
        stage_calls: list[str] = []

        def fake_run_stage(_a, _r, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)

        args = _args(skip_input_refresh=True, forecast_target_table="test", skip_upload_csv_export=False)
        with patch.object(pipeline, "parse_args", return_value=args):
            with patch.object(pipeline, "_run", side_effect=lambda cmd: None):
                with patch.object(pipeline, "_run_stage", side_effect=fake_run_stage):
                    with patch.object(pipeline, "_assert_contract_rows", lambda *a, **k: None):
                        with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                            with patch.object(pipeline, "_query_row_count", return_value=1):
                                with patch.object(
                                    pipeline,
                                    "write_pipeline_health",
                                    return_value=(Path("h.json"), Path("h.csv")),
                                ):
                                    pipeline.main()
        self.assertNotIn("export_forecast_upload_csv", stage_calls)


def _run_main(args: Namespace, *, run_stage_side_effect) -> list[list[str]]:
    commands: list[list[str]] = []
    with patch.object(pipeline, "parse_args", return_value=args):
        with patch.object(pipeline, "_run", side_effect=lambda cmd: commands.append(cmd)):
            with patch.object(pipeline, "_run_stage", side_effect=run_stage_side_effect):
                with patch.object(pipeline, "_assert_contract_rows", lambda *a, **k: None):
                    with patch.object(pipeline, "parse_sku_pairs_count", return_value=0):
                        with patch.object(pipeline, "_query_row_count", return_value=1):
                            with patch.object(
                                pipeline,
                                "write_pipeline_health",
                                return_value=(Path("h.json"), Path("h.csv")),
                            ):
                                pipeline.main()
    return commands


class TestForecastSpikeScreenStage(unittest.TestCase):
    """The watch-list spike screen sits between the forecast load and the publish."""

    def _stages(self, **overrides) -> tuple[list[str], list[list[str]]]:
        stage_calls: list[str] = []

        def fake_run_stage(_a, _r, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name == "forecast_spike_screen":
                stage_cmd()

        args = _args(skip_input_refresh=True, skip_coverage_screen=True, **overrides)
        commands = _run_main(args, run_stage_side_effect=fake_run_stage)
        return stage_calls, commands

    def test_runs_after_forecasts_and_before_export(self) -> None:
        stages, _ = self._stages(forecast_target_table="prod", skip_upload_csv_export=False)
        self.assertEqual(
            stages[-3:], ["run_forecasts", "forecast_spike_screen", "export_forecast_upload_csv"]
        )

    def test_prod_command_forwards_policy_watchlist_and_output_dir(self) -> None:
        _, commands = self._stages(
            forecast_target_table="prod",
            spike_policy="hold",
            spike_watchlist="C:/tmp/watch.yaml",
        )
        (cmd,) = [c for c in commands if "scripts.preflight.check_forecast_spikes" in c]
        joined = " ".join(cmd)
        self.assertIn("--run-id RUN_TEST_001", joined)
        self.assertIn("--forecast-table prod", joined)
        self.assertIn("--policy hold", joined)
        self.assertIn("--watchlist C:/tmp/watch.yaml", joined)
        self.assertTrue(cmd[cmd.index("--output-dir") + 1].endswith("RUN_TEST_001_forecast_spike_screen"))

    def test_test_target_reads_test_table_and_never_fails(self) -> None:
        _, commands = self._stages(forecast_target_table="test", spike_policy="hold")
        (cmd,) = [c for c in commands if "scripts.preflight.check_forecast_spikes" in c]
        joined = " ".join(cmd)
        self.assertIn("--forecast-table test", joined)
        self.assertIn("--policy warn", joined)

    def test_skipping_the_screen_also_skips_the_automatic_publish(self) -> None:
        # An unscreened prod forecast is never published automatically.
        stages, _ = self._stages(skip_spike_screen=True, forecast_target_table="prod", skip_upload_csv_export=False)
        self.assertNotIn("forecast_spike_screen", stages)
        self.assertNotIn("export_forecast_upload_csv", stages)

    def test_prod_skip_upload_export_says_it_skipped(self) -> None:
        with self.assertLogs(level="WARNING") as logs:
            stages, _ = self._stages(forecast_target_table="prod", skip_upload_csv_export=True)
        self.assertNotIn("export_forecast_upload_csv", stages)
        self.assertTrue(any("--skip-upload-csv-export is set" in m for m in logs.output))

    def test_excel_data_source_skips_stage(self) -> None:
        stages, _ = self._stages(data_source="excel")
        self.assertNotIn("forecast_spike_screen", stages)

    def _run_with_screen_exit(self, returncode: int):
        stage_calls: list[str] = []

        def fake_run_stage(_a, _r, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name in ("forecast_spike_screen", "export_forecast_upload_csv"):
                stage_cmd()

        def fake_run(cmd):
            if "scripts.preflight.check_forecast_spikes" in cmd and returncode:
                raise subprocess.CalledProcessError(returncode, cmd)

        args = _args(
            skip_input_refresh=True,
            skip_coverage_screen=True,
            forecast_target_table="prod",
            skip_upload_csv_export=False,
        )
        out = io.StringIO()
        patches = [
            patch.object(pipeline, "parse_args", return_value=args),
            patch.object(pipeline, "_run", side_effect=fake_run),
            patch.object(pipeline, "_run_stage", side_effect=fake_run_stage),
            patch.object(pipeline, "_assert_contract_rows", lambda *a, **k: None),
            patch.object(pipeline, "parse_sku_pairs_count", return_value=0),
            patch.object(pipeline, "_query_row_count", return_value=1),
            patch.object(pipeline, "_publish_held_banner", return_value="PUBLISH HELD BANNER"),
            patch.object(pipeline, "write_pipeline_health", return_value=(Path("h.json"), Path("h.csv"))),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with redirect_stdout(out):
            result = pipeline.main()
        return result, stage_calls, out.getvalue()

    def test_held_screen_skips_publish_and_ends_with_banner(self) -> None:
        result, stages, text = self._run_with_screen_exit(3)
        self.assertEqual(result, 3)
        self.assertNotIn("export_forecast_upload_csv", stages)
        self.assertTrue(text.rstrip().endswith("PUBLISH HELD for review"))
        self.assertIn("PUBLISH HELD BANNER", text)

    def test_clean_screen_publishes(self) -> None:
        result, stages, _ = self._run_with_screen_exit(0)
        self.assertEqual(result, 0)
        self.assertEqual(stages[-2:], ["forecast_spike_screen", "export_forecast_upload_csv"])

    def test_screen_crash_other_than_hold_stops_before_export(self) -> None:
        with self.assertRaises(subprocess.CalledProcessError):
            self._run_with_screen_exit(1)



class TestClosedOppsFreshnessStage(unittest.TestCase):
    """input_closed_opps_freshness runs right before the Salesforce load and can stop it."""

    def _run(self, args: Namespace, fail_gate: bool = False) -> tuple[list[str], list[list[str]]]:
        stage_calls: list[str] = []
        commands: list[list[str]] = []

        def fake_run(cmd: list[str]) -> None:
            commands.append(cmd)
            if fail_gate and "scripts.preflight.check_closed_opps_freshness" in cmd:
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return  # ordering covered by test_scheduled_changes_stage_runs_first
            stage_calls.append(stage_name)
            if stage_name.startswith("input_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args),                 patch.object(pipeline, "_run", side_effect=fake_run),                 patch.object(pipeline, "_run_capture_gate",
                             side_effect=lambda cmd, *_a, **_k: fake_run(cmd)),                 patch.object(pipeline, "_run_stage", side_effect=fake_run_stage),                 patch.object(pipeline, "_assert_contract_rows", return_value=None),                 patch.object(pipeline, "parse_sku_pairs_count", return_value=0),                 patch.object(pipeline, "_query_row_count", return_value=1),                 patch.object(pipeline, "write_pipeline_health",
                             return_value=(Path("h.json"), Path("h.csv"))):
            if fail_gate:
                with self.assertRaises(subprocess.CalledProcessError):
                    pipeline.main()
            else:
                pipeline.main()
        return stage_calls, commands

    def test_runs_immediately_before_salesforce_with_fail_policy(self) -> None:
        stages, commands = self._run(_args(skip_closed_opps_check=False))
        i = stages.index("input_closed_opps_freshness")
        self.assertEqual(stages[i + 1], "input_refresh_salesforce")
        gate_cmd = next(c for c in commands if "scripts.preflight.check_closed_opps_freshness" in c)
        self.assertEqual(gate_cmd[-2:], ["--policy", "fail"])

    def test_gate_failure_stops_before_salesforce_load_and_stage1(self) -> None:
        stages, commands = self._run(_args(skip_closed_opps_check=False), fail_gate=True)
        self.assertEqual(stages[-1], "input_closed_opps_freshness")
        self.assertNotIn("input_refresh_salesforce", stages)
        self.assertFalse(any("scripts.sql.refresh_salesforce_pipeline_to_sql" in " ".join(c) for c in commands))

    def test_still_runs_when_a_resume_skips_the_salesforce_load(self) -> None:
        stages, _ = self._run(_args(skip_closed_opps_check=False, skip_salesforce_refresh=True))
        self.assertIn("input_closed_opps_freshness", stages)
        self.assertNotIn("input_refresh_salesforce", stages)

    def test_explicit_skip_flag_removes_it(self) -> None:
        stages, _ = self._run(_args(skip_closed_opps_check=True))
        self.assertNotIn("input_closed_opps_freshness", stages)

    def test_warn_policy_is_forwarded(self) -> None:
        _, commands = self._run(_args(skip_closed_opps_check=False, closed_opps_policy="warn"))
        gate_cmd = next(c for c in commands if "scripts.preflight.check_closed_opps_freshness" in c)
        self.assertEqual(gate_cmd[-2:], ["--policy", "warn"])


class TestPipelineFreshnessGate(unittest.TestCase):
    """input_pipeline_format also requires this cycle month's export (added 2026-11-02)."""

    _run = TestClosedOppsFreshnessStage._run

    def _gate_cmd(self, **overrides) -> list[str]:
        _, commands = self._run(_args(skip_pipeline_format_check=False, **overrides))
        return next(c for c in commands if "scripts.preflight.check_pipeline_export_format" in c)

    def _opt(self, cmd: list[str], flag: str) -> str:
        return cmd[cmd.index(flag) + 1]

    def test_requires_current_month_and_fails_by_default(self) -> None:
        cmd = self._gate_cmd()
        self.assertEqual(self._opt(cmd, "--require-period"), "current")
        self.assertEqual(self._opt(cmd, "--freshness-policy"), "fail")
        self.assertEqual(self._opt(cmd, "--policy"), "warn")  # identity policy untouched

    def test_explicit_policy_is_forwarded(self) -> None:
        cmd = self._gate_cmd(pipeline_freshness_policy="warn")
        self.assertEqual(self._opt(cmd, "--freshness-policy"), "warn")

    def test_as_of_date_pins_the_period(self) -> None:
        cmd = self._gate_cmd(actuals_as_of_date="2026-10-05")
        self.assertEqual(self._opt(cmd, "--require-period"), "2610")

    def test_gate_failure_stops_before_salesforce_load(self) -> None:
        stages: list[str] = []
        args = _args(skip_pipeline_format_check=False)

        def fake_run(cmd: list[str]) -> None:
            if "scripts.preflight.check_pipeline_export_format" in cmd:
                raise subprocess.CalledProcessError(1, cmd)

        def fake_run_stage(_args, _run_id, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return
            stages.append(stage_name)
            if stage_name.startswith("input_"):
                stage_cmd()

        with patch.object(pipeline, "parse_args", return_value=args), \
                patch.object(pipeline, "_run", side_effect=fake_run), \
                patch.object(pipeline, "_run_capture_gate", side_effect=lambda cmd, *_a, **_k: fake_run(cmd)), \
                patch.object(pipeline, "_run_stage", side_effect=fake_run_stage), \
                patch.object(pipeline, "_assert_contract_rows", return_value=None), \
                patch.object(pipeline, "parse_sku_pairs_count", return_value=0), \
                patch.object(pipeline, "_query_row_count", return_value=1), \
                patch.object(pipeline, "write_pipeline_health",
                             return_value=(Path("h.json"), Path("h.csv"))):
            with self.assertRaises(subprocess.CalledProcessError):
                pipeline.main()
        self.assertEqual(stages[-1], "input_pipeline_format")
        self.assertNotIn("input_refresh_salesforce", stages)


if __name__ == "__main__":
    unittest.main()
