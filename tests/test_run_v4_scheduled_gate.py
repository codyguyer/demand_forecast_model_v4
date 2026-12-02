"""run_v4.py phase path: the scheduled-change gate (apply before phase1, refuse mismatched phase2/3)."""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import ops_lib  # noqa: E402
import run_v4  # noqa: E402

SIG_A = {"applied": []}
SIG_B = {"applied": [{"change_id": "2026-12_228_229_cutover", "load_batch_id": "b1", "spec_hash": "h"}]}


class GateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.out = Path(tempfile.mkdtemp())
        p = patch.object(run_v4, "OUTPUTS_DIR", self.out)
        p.start()
        self.addCleanup(p.stop)
        self.calls = []

    def _fake(self, returncode, writes=None):
        def fake_run_stage(cmd, workflow, dry_run):
            self.calls.append(cmd)
            if writes is not None and "--state-json" in cmd:
                Path(cmd[cmd.index("--state-json") + 1]).write_text(json.dumps(writes), encoding="utf-8")
            return ops_lib.ProcResult(returncode=returncode, seconds=0.1, log_path=Path("x.log"), tail="")
        return fake_run_stage

    def _gate(self, mode, rc=0, writes=None, dry=False, target="prod", passthrough=()):
        with patch.object(run_v4, "_run_stage", side_effect=self._fake(rc, writes)):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return run_v4._scheduled_changes_gate(mode, "RUN_X", dry, target, list(passthrough))

    def _record(self, sig, replay=False):
        run_v4._phase_state_file("RUN_X").write_text(
            json.dumps(dict(sig, intent={"target": "prod", "replay": replay, "applied_by_phase1": not replay})))

    def test_phase1_prod_applies_and_records_state(self):
        self.assertEqual(self._gate("phase1", 0, SIG_B), 0)
        self.assertIn("--apply", self.calls[0])
        rec = json.loads(run_v4._phase_state_file("RUN_X").read_text())
        self.assertEqual(rec["applied"], SIG_B["applied"])
        self.assertEqual(rec["intent"], {"target": "prod", "replay": False, "applied_by_phase1": True})

    def test_phase1_without_prod_target_only_checks(self):
        self.assertEqual(self._gate("phase1", 0, SIG_A, target=None), 0)
        self.assertIn("--check", self.calls[0])
        self.assertNotIn("--apply", self.calls[0])
        self.assertEqual(self._gate("phase1", 0, SIG_A, target="test"), 0)
        self.assertNotIn("--apply", self.calls[1])

    def test_phase1_replay_never_applies(self):
        self.assertEqual(self._gate("phase1", 0, SIG_A, passthrough=["--as-of-month", "2026-12"]), 0)
        self.assertNotIn("--apply", self.calls[0])
        self.assertEqual(self._gate("phase1", 0, SIG_A, passthrough=["--simulate-scheduled-change=x"]), 0)
        self.assertNotIn("--apply", self.calls[1])

    def test_phase1_check_with_due_unapplied_stops(self):
        self.assertEqual(self._gate("phase1", 3, SIG_A, target="test"), 1)

    def test_phase1_apply_failure_stops(self):
        self.assertEqual(self._gate("phase1", 2), 1)

    def test_phase2_without_phase1_state_refuses(self):
        self.assertEqual(self._gate("phase2", 0, SIG_A), 1)
        self.assertEqual(self.calls, [])

    def test_phase2_check_errors_refuse(self):
        self._record(SIG_A)
        self.assertEqual(self._gate("phase2", 3, SIG_A), 1)   # due but unapplied
        self.assertEqual(self._gate("phase3", 2, SIG_A), 1)   # check errored

    def test_phase3_matching_state_passes(self):
        self._record(SIG_B)
        self.assertEqual(self._gate("phase3", 0, SIG_B), 0)
        self.assertIn("--check", self.calls[0])

    def test_change_applied_after_phase1_refuses(self):
        self._record(SIG_A)                                               # phase1 ran before Dec 1
        self.assertEqual(self._gate("phase2", 0, SIG_B), 1)               # applied since then

    def test_prod_phase3_refuses_replay_phase1(self):
        self._record(SIG_A, replay=True)
        self.assertEqual(self._gate("phase3", 0, SIG_A, target="prod"), 1)
        self.assertEqual(self._gate("phase3", 0, SIG_A, target="test"), 0)

    def test_dry_run_skips(self):
        self.assertEqual(self._gate("phase2", 3, SIG_A, dry=True), 0)
        self.assertEqual(self.calls, [])


class RunPhaseTests(unittest.TestCase):
    """Through run_v4.main(): the gate runs before the engine and its target/replay intent is honoured."""

    def setUp(self) -> None:
        self.out = Path(tempfile.mkdtemp())
        p = patch.object(run_v4, "OUTPUTS_DIR", self.out)
        p.start()
        self.addCleanup(p.stop)

    def _main(self, argv, gate_rc=0, engine_rc=0):
        calls = []

        def fake_run_stage(cmd, workflow, dry_run):
            calls.append(cmd)
            if "--state-json" in cmd:
                Path(cmd[cmd.index("--state-json") + 1]).write_text(json.dumps(SIG_A), encoding="utf-8")
                return ops_lib.ProcResult(gate_rc, [], None, 0.1)
            if workflow.endswith("_engine"):
                return ops_lib.ProcResult(engine_rc, [], None, 0.1)
            return ops_lib.ProcResult(0, [], None, 0.1)

        for suffix in ("_run_order_selector", "_run_multi_sku_engine", "_run_forecasts"):
            (self.out / f"x{suffix}").mkdir(exist_ok=True)
        with patch.object(run_v4, "_run_stage", side_effect=fake_run_stage):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                rc = run_v4.main(argv)
        return rc, calls

    def test_phase1_test_target_checks_before_engine(self):
        rc, calls = self._main(["--mode", "phase1", "--run-id", "RUN_T", "--forecast-target-table", "test"])
        self.assertEqual(rc, 0)
        self.assertIn("scripts.ops.apply_scheduled_changes", calls[0])
        self.assertIn("--check", calls[0])
        self.assertNotIn("--apply", calls[0])
        self.assertTrue(any("run_order_selector" in " ".join(c) for c in calls[1:]))

    def test_phase1_prod_replay_does_not_apply(self):
        rc, calls = self._main(["--mode", "phase1", "--run-id", "RUN_T", "--forecast-target-table", "prod",
                                "--as-of-month", "2026-12"])
        self.assertNotIn("--apply", calls[0])

    def test_abbreviated_replay_flag_does_not_apply(self):
        rc, calls = self._main(["--mode", "phase1", "--run-id", "RUN_T", "--forecast-target-table", "prod",
                                "--as-of", "2026-09"])
        self.assertNotIn("--apply", calls[0])

    def _prod_phase1_record(self):
        run_v4._phase_state_file("RUN_T").write_text(json.dumps(
            dict(SIG_A, intent={"target": "prod", "replay": False, "applied_by_phase1": True})))

    def test_replay_in_phase3_cannot_load_prod(self):
        self._prod_phase1_record()
        rc, calls = self._main(["--mode", "phase3", "--run-id", "RUN_T", "--forecast-target-table", "prod",
                                "--as-of-month", "2026-09"])
        self.assertNotEqual(rc, 0)
        self.assertEqual(calls, [])                          # refused before check, engine or load

    def test_replay_in_phase2_blocks_later_prod_phase3(self):
        self._prod_phase1_record()
        rc2, _ = self._main(["--mode", "phase2", "--run-id", "RUN_T", "--as-of-month", "2026-09"])
        rc3, calls = self._main(["--mode", "phase3", "--run-id", "RUN_T", "--forecast-target-table", "prod"])
        self.assertNotEqual(rc3, 0)
        self.assertFalse(any("--target-table" in c for c in calls))

    def test_failed_normal_phase2_retry_does_not_clear_taint(self):
        self._prod_phase1_record()
        self._main(["--mode", "phase2", "--run-id", "RUN_T", "--as-of-month", "2026-09"])
        rc_retry, _ = self._main(["--mode", "phase2", "--run-id", "RUN_T"], engine_rc=1)   # retry fails
        self.assertNotEqual(rc_retry, 0)
        rc3, calls = self._main(["--mode", "phase3", "--run-id", "RUN_T", "--forecast-target-table", "prod"])
        self.assertNotEqual(rc3, 0)
        self.assertFalse(any("--target-table" in c for c in calls))

    def test_phase1_rerun_does_not_clear_taint(self):
        self._prod_phase1_record()
        self._main(["--mode", "phase2", "--run-id", "RUN_T", "--as-of-month", "2026-09"])
        self._main(["--mode", "phase1", "--run-id", "RUN_T", "--forecast-target-table", "prod"])
        rc3, calls = self._main(["--mode", "phase3", "--run-id", "RUN_T", "--forecast-target-table", "prod"])
        self.assertNotEqual(rc3, 0)
        self.assertFalse(any("--target-table" in c for c in calls))

    def test_tainted_run_can_still_load_test_target(self):
        self._prod_phase1_record()
        self._main(["--mode", "phase2", "--run-id", "RUN_T", "--as-of-month", "2026-09"])
        rc3, calls = self._main(["--mode", "phase3", "--run-id", "RUN_T", "--forecast-target-table", "test"])
        self.assertTrue(any("test" in c and "--target-table" in c for c in calls))

    def test_normal_prod_phases_pass(self):
        self._prod_phase1_record()
        rc2, _ = self._main(["--mode", "phase2", "--run-id", "RUN_T"])
        rc3, calls = self._main(["--mode", "phase3", "--run-id", "RUN_T", "--forecast-target-table", "prod"])
        self.assertTrue(any("--target-table" in c for c in calls))

    def test_phase1_gate_failure_stops_before_engine(self):
        rc, calls = self._main(["--mode", "phase1", "--run-id", "RUN_T"], gate_rc=3)
        self.assertNotEqual(rc, 0)
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
