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

    def _gate(self, mode, rc=0, writes=None, dry=False):
        with patch.object(run_v4, "_run_stage", side_effect=self._fake(rc, writes)):
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                return run_v4._scheduled_changes_gate(mode, "RUN_X", dry)

    def test_phase1_applies_and_records_state(self):
        self.assertEqual(self._gate("phase1", 0, SIG_B), 0)
        self.assertIn("--apply", self.calls[0])
        self.assertEqual(json.loads(run_v4._phase_state_file("RUN_X").read_text()), SIG_B)

    def test_phase1_apply_failure_stops(self):
        self.assertEqual(self._gate("phase1", 2), 1)

    def test_phase2_without_phase1_state_refuses(self):
        self.assertEqual(self._gate("phase2", 0, SIG_A), 1)
        self.assertEqual(self.calls, [])

    def test_phase2_check_errors_refuse(self):
        run_v4._phase_state_file("RUN_X").write_text(json.dumps(SIG_A))
        self.assertEqual(self._gate("phase2", 3, SIG_A), 1)   # due but unapplied
        self.assertEqual(self._gate("phase3", 2, SIG_A), 1)   # check errored

    def test_phase3_matching_state_passes(self):
        run_v4._phase_state_file("RUN_X").write_text(json.dumps(SIG_B))
        self.assertEqual(self._gate("phase3", 0, SIG_B), 0)
        self.assertIn("--check", self.calls[0])

    def test_change_applied_after_phase1_refuses(self):
        run_v4._phase_state_file("RUN_X").write_text(json.dumps(SIG_A))   # phase1 ran before Dec 1
        self.assertEqual(self._gate("phase2", 0, SIG_B), 1)               # applied since then

    def test_dry_run_skips(self):
        self.assertEqual(self._gate("phase2", 3, SIG_A, dry=True), 0)
        self.assertEqual(self.calls, [])


if __name__ == "__main__":
    unittest.main()
