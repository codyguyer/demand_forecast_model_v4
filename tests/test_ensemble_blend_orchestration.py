"""--ensemble-blend wiring: off by default, runs between stage 3 and the publish stabilizer,
the blended library is what gets stabilized and loaded, non-12-month runs skip it, and the
run_v4 wrapper forwards it (full) or runs it itself (phase3)."""

from __future__ import annotations

import inspect
import io
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import ops_lib  # noqa: E402
import run_v4  # noqa: E402

import scripts.run_full_pipeline_sql as pipeline  # noqa: E402


class PipelineWiringTests(unittest.TestCase):
    def test_flag_is_off_by_default(self):
        with patch.object(sys, "argv", ["run_full_pipeline_sql.py"]):
            args = pipeline.parse_args()
        self.assertEqual(args.ensemble_blend, "off")
        self.assertEqual(pipeline._ensemble_blend_mode(args), "off")
        pipeline._validate_ensemble_blend(args)

    def test_namespace_without_the_flag_is_treated_as_off(self):
        self.assertEqual(pipeline._ensemble_blend_mode(Namespace(forecast_target_table="prod")), "off")

    def test_on_for_a_12_month_run_whatever_the_target(self):
        for target in ("prod", "test"):
            ns = Namespace(ensemble_blend="on", forecast_horizon=12, forecast_target_table=target)
            self.assertEqual(pipeline._ensemble_blend_mode(ns), "on")

    def test_planning_horizon_skips_the_blend(self):
        ns = Namespace(ensemble_blend="on", forecast_horizon=24, forecast_target_table="test")
        self.assertEqual(pipeline._ensemble_blend_mode(ns), "skipped_non_12_month")
        pipeline._validate_ensemble_blend(ns)  # a skipped run needs no lightgbm

    def test_missing_lightgbm_stops_the_run_up_front(self):
        ns = Namespace(ensemble_blend="on", forecast_horizon=12, forecast_target_table="prod")
        with patch("importlib.util.find_spec", return_value=None):
            with self.assertRaises(ValueError):
                pipeline._validate_ensemble_blend(ns)

    def test_stage_reads_stage3_library_and_stitched_history(self):
        run_dir = Path("outputs") / "X_run_forecasts"
        blend_dir = Path("outputs") / "RUN_X_ensemble_blend"
        cmd = pipeline._build_ensemble_blend_cmd(run_dir, blend_dir)
        self.assertEqual(cmd[1:3], ["-m", "scripts.forecast.run_ensemble_blend"])
        self.assertEqual(cmd[cmd.index("--forecast-library") + 1], str(run_dir / "forecast_library.parquet"))
        self.assertEqual(cmd[cmd.index("--actuals") + 1], str(run_dir / "all_products_actuals_and_bookings_revised.xlsx"))
        self.assertEqual(cmd[cmd.index("--out-dir") + 1], str(blend_dir))
        self.assertEqual(cmd[cmd.index("--library-out") + 1], str(run_dir / "forecast_library_ensemble.parquet"))
        self.assertNotIn("--long-horizon", cmd)  # a 24-month library must stop the run, not be half-blended

    def test_order_is_stage3_then_blend_then_stabilizer_then_load(self):
        src = inspect.getsource(pipeline.main)
        stage3 = src.index('"scripts.forecast.run_forecasts"')
        blend = src.index("_build_ensemble_blend_cmd(forecast_run_dir, blend_dir)")
        swap = src.index("forecast_parquet = forecast_run_dir / ENSEMBLE_BLEND_LIBRARY")
        stab = src.index('"scripts.forecast.run_publish_stabilizer"')
        stab_in = src.index('"--forecast-parquet-in"')
        load = src.index('"scripts.sql.load_forecast_only_to_sql"')
        self.assertLess(stage3, blend)
        self.assertLess(blend, swap)
        self.assertLess(swap, stab)
        self.assertLess(stab, load)
        # the stabilizer and the loader both read the variable the blend swapped
        self.assertIn("str(forecast_parquet)", src[stab_in:stab_in + 80])
        self.assertIn("str(forecast_parquet)", src[load:load + 250])
        # validated up front, before any stage runs
        self.assertLess(src.index("_validate_ensemble_blend(args)"), src.index("generate_run_id()"))

    def test_input_gate_record_says_whether_the_run_was_blended(self):
        src = inspect.getsource(pipeline._input_gate_notes)
        self.assertIn('"ensemble_blend": _ensemble_blend_mode(args)', src)


class RunV4WrapperTests(unittest.TestCase):
    def setUp(self) -> None:
        self.out = Path(tempfile.mkdtemp())
        self.run_dir = self.out / "20270104T150000Z_run_forecasts"
        self.run_dir.mkdir()
        p = patch.object(run_v4, "OUTPUTS_DIR", self.out)
        p.start()
        self.addCleanup(p.stop)
        self.calls: list[list[str]] = []

    def _run(self, argv, blend_writes=True, blend_rc=0):
        def fake_run_stage(cmd, workflow, dry_run):
            self.calls.append(cmd)
            rc = 0
            if "scripts.forecast.run_ensemble_blend" in cmd:
                rc = blend_rc
                if blend_writes and rc == 0:
                    Path(cmd[cmd.index("--library-out") + 1]).write_bytes(b"x")
            return ops_lib.ProcResult(returncode=rc, seconds=0.1, log_path=Path("x.log"), tail=[])

        with patch.object(run_v4, "_run_stage", side_effect=fake_run_stage), \
                patch.object(run_v4, "_scheduled_changes_gate", return_value=0), \
                patch.object(run_v4, "_latest_output_dir", return_value=self.run_dir), \
                patch.object(ops_lib, "assert_no_excel"), \
                patch.object(ops_lib, "scrape_pipeline_signals", return_value={
                    "publish_held": False, "completed": True, "gate_breaches": [], "contracts": [],
                    "run_id": "RUN_X", "not_published": False, "export_skipped": False}):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return run_v4.main(argv)

    def _loader(self):
        return next(c for c in self.calls if "scripts.sql.load_forecast_only_to_sql" in c)

    def test_phase3_default_loads_the_stage3_library(self):
        rc = self._run(["--mode", "phase3", "--run-id", "RUN_X", "--forecast-target-table", "test"])
        self.assertEqual(rc, 0)
        self.assertFalse(any("scripts.forecast.run_ensemble_blend" in c for c in self.calls))
        loader = self._loader()
        self.assertEqual(loader[loader.index("--forecast-parquet-file") + 1],
                         str(self.run_dir / "forecast_library.parquet"))

    def test_phase3_blend_on_runs_the_stage_and_loads_the_blended_library(self):
        rc = self._run(["--mode", "phase3", "--run-id", "RUN_X", "--forecast-target-table", "test",
                        "--ensemble-blend", "on"])
        self.assertEqual(rc, 0)
        names = [next((t for t in c if t.startswith("scripts.")), "") for c in self.calls]
        self.assertEqual(names, ["scripts.forecast.run_forecasts", "scripts.forecast.run_ensemble_blend",
                                 "scripts.sql.load_forecast_only_to_sql"])
        blend = self.calls[1]
        self.assertEqual(blend[blend.index("--forecast-library") + 1], str(self.run_dir / "forecast_library.parquet"))
        self.assertEqual(blend[blend.index("--out-dir") + 1], str(self.out / "RUN_X_ensemble_blend"))
        loader = self._loader()
        self.assertEqual(loader[loader.index("--forecast-parquet-file") + 1],
                         str(self.run_dir / "forecast_library_ensemble.parquet"))
        self.assertNotIn("--ensemble-blend", self.calls[0])  # never leaks into the stage-3 engine

    def test_phase3_blend_failure_stops_before_the_load(self):
        rc = self._run(["--mode", "phase3", "--run-id", "RUN_X", "--forecast-target-table", "test",
                        "--ensemble-blend", "on"], blend_rc=1)
        self.assertEqual(rc, 1)
        self.assertFalse(any("scripts.sql.load_forecast_only_to_sql" in c for c in self.calls))

    def test_phase3_missing_blended_file_stops_before_the_load(self):
        rc = self._run(["--mode", "phase3", "--run-id", "RUN_X", "--forecast-target-table", "test",
                        "--ensemble-blend", "on"], blend_writes=False)
        self.assertEqual(rc, 1)
        self.assertFalse(any("scripts.sql.load_forecast_only_to_sql" in c for c in self.calls))

    def test_phase3_planning_horizon_skips_the_blend(self):
        for extra in (["--forecast-horizon", "24"], ["--forecast-horizon=24"]):
            self.calls.clear()
            rc = self._run(["--mode", "phase3", "--run-id", "RUN_X", "--forecast-target-table", "test",
                            "--ensemble-blend", "on", *extra])
            self.assertEqual(rc, 0)
            self.assertFalse(any("scripts.forecast.run_ensemble_blend" in c for c in self.calls))
            loader = self._loader()
            self.assertEqual(loader[loader.index("--forecast-parquet-file") + 1],
                             str(self.run_dir / "forecast_library.parquet"))

    def test_full_forwards_the_flag_to_the_pipeline_only_when_on(self):
        self._run(["--mode", "full", "--skip-essbase-refresh", "--ensemble-blend", "on"])
        cmd = self.calls[0]
        self.assertEqual(cmd[cmd.index("--ensemble-blend") + 1], "on")
        self.calls.clear()
        self._run(["--mode", "full", "--skip-essbase-refresh"])
        self.assertNotIn("--ensemble-blend", self.calls[0])


class ScopedReloadGuardTests(unittest.TestCase):
    """A single-SKU reload (/forecast-spike-fix) must not put an unblended value into a blended run."""

    def setUp(self) -> None:
        import json

        from scripts.sql import load_forecast_sku_scoped as scoped

        self.scoped = scoped
        self.json = json
        self.dir = Path(tempfile.mkdtemp())

    def _cursor(self, notes):
        test = self

        class Cur:
            def execute(self, sql, *params):
                test.params = params

            def fetchone(self):
                return None if notes is None else (notes,)

        return Cur()

    def test_blend_mode_is_read_from_the_runs_own_gate_record(self):
        on = self.json.dumps({"ensemble_blend": "on"})
        self.assertEqual(self.scoped.run_blend_mode(self._cursor(on), "RUN_X", "prod"), "on")
        self.assertEqual(self.params, ("RUN_X", "input_gates"))
        self.scoped.run_blend_mode(self._cursor(on), "RUN_X", "test")
        self.assertEqual(self.params, ("RUN_X", "input_gates_test"))
        self.assertIsNone(self.scoped.run_blend_mode(self._cursor(None), "RUN_X", "prod"))
        self.assertIsNone(self.scoped.run_blend_mode(self._cursor("not json"), "RUN_X", "prod"))
        self.assertIsNone(self.scoped.run_blend_mode(self._cursor(self.json.dumps({"stabilizer": "on"})), "RUN_X", "prod"))

    def test_unblended_run_is_never_refused(self):
        for mode in (None, "off", "skipped_non_12_month"):
            self.assertIsNone(self.scoped.blend_refusal(mode, self.dir / "forecast_library.parquet", False))

    def test_blended_run_refuses_a_stage3_library_or_workbook(self):
        (self.dir / self.scoped.BLEND_MARKER).write_text("x")  # marker alone is not enough
        for name in ("forecast_library.parquet", "stats_model_forecasts_2027-Jan.xlsx"):
            msg = self.scoped.blend_refusal("on", self.dir / name, False)
            self.assertIn("not a blended library", msg)
            self.assertIsNone(self.scoped.blend_refusal("on", self.dir / name, True))  # deliberate override

    def test_blended_run_accepts_only_a_blended_file_beside_the_marker(self):
        for name in self.scoped.BLENDED_PAYLOAD_NAMES:
            self.assertIsNotNone(self.scoped.blend_refusal("on", self.dir / name, False))  # no marker yet
        (self.dir / self.scoped.BLEND_MARKER).write_text("x")
        for name in self.scoped.BLENDED_PAYLOAD_NAMES:
            self.assertIsNone(self.scoped.blend_refusal("on", self.dir / name, False))

    def test_guard_runs_before_any_write(self):
        src = inspect.getsource(self.scoped.main)
        self.assertLess(src.index("blend_refusal("), src.index("INSERT INTO dbo.etl_load_audit"))
        self.assertLess(src.index("blend_refusal("), src.index("DELETE FROM"))


if __name__ == "__main__":
    unittest.main()
