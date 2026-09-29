"""run_v4.py reports a spike-screen publish hold as its own outcome, not a failure,
and `--mode publish` carries the reviewed release through to the publish step."""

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


def _status(text: str) -> dict:
    lines = [line for line in text.splitlines() if line.startswith("OPS_STATUS_JSON=")]
    return json.loads(lines[-1].split("=", 1)[1])


class PublishHoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.hold_file = Path(tempfile.mkdtemp()) / "publish_hold.json"
        self.hold_file.write_text(
            json.dumps({"status": "held", "run_id": "RUN_H", "products_flagged": ["626:D100"],
                        "review": "outputs/RUN_H_forecast_spike_screen/review.md"}),
            encoding="utf-8",
        )
        p = patch.object(run_v4, "SPIKE_HOLD_FILE", self.hold_file)
        p.start()
        self.addCleanup(p.stop)

    def _call(self, argv, returncode, tail):
        calls = []

        def fake_tee(cmd, *_a, **_k):
            calls.append(cmd)
            return ops_lib.ProcResult(returncode, tail, "logs/x.log", 1.0)

        out, err = io.StringIO(), io.StringIO()
        with patch.object(ops_lib, "run_and_tee", side_effect=fake_tee), \
                patch.object(ops_lib, "assert_no_excel", lambda: None), \
                redirect_stdout(out), redirect_stderr(err):
            code = run_v4.main(argv)
        return code, calls, out.getvalue()

    def test_held_full_run_is_its_own_outcome(self):
        tail = [
            "Pipeline run_id: RUN_H",
            "[GATE] forecast_spike_screen HOLD run_id=RUN_H products_checked=46 products_flagged=1",
            "Completed pipeline run_id=RUN_H -- PUBLISH HELD for review",
        ]
        code, _, text = self._call(["--mode", "full", "--", "--skip-essbase-refresh"], 3, tail)
        self.assertEqual(code, run_v4.EXIT_PUBLISH_HELD)
        status = _status(text)
        self.assertTrue(status["publish_held"])
        self.assertFalse(status["published"])
        self.assertEqual(status["products_flagged"], ["626:D100"])
        self.assertIn("--mode publish --release-spike-hold RUN_H", status["release_command"])
        self.assertNotIn("FAILED", text)

    def test_clean_full_run_reports_published(self):
        tail = ["Pipeline run_id: RUN_C", "Completed pipeline run_id=RUN_C"]
        code, _, text = self._call(["--mode", "full", "--", "--skip-essbase-refresh"], 0, tail)
        self.assertEqual(code, 0)
        self.assertTrue(_status(text)["published"])

    def test_test_target_run_is_not_reported_published(self):
        tail = ["Pipeline run_id: RUN_T",
                "WARNING:root:SKIPPING export_forecast_upload_csv -- forecast target table is 'test'",
                "Completed pipeline run_id=RUN_T"]
        code, _, text = self._call(["--mode", "full", "--", "--skip-essbase-refresh"], 0, tail)
        self.assertEqual(code, 0)
        self.assertFalse(_status(text)["published"])

    def test_skipped_prod_export_is_not_reported_published(self):
        tail = ["Pipeline run_id: RUN_S",
                "WARNING:root:SKIPPING export_forecast_upload_csv -- --skip-upload-csv-export is set",
                "Completed pipeline run_id=RUN_S"]
        code, _, text = self._call(["--mode", "full", "--", "--skip-essbase-refresh"], 0, tail)
        self.assertEqual(code, 0)
        self.assertFalse(_status(text)["published"])

    def test_publish_refused_while_held(self):
        code, calls, text = self._call(["--mode", "publish"], 4, ["PUBLISH HELD: ..."])
        self.assertEqual(code, run_v4.EXIT_EXPORT_HELD)
        self.assertNotIn("--release-spike-hold", calls[0])
        status = _status(text)
        self.assertTrue(status["publish_held"])
        self.assertEqual(status["run_id"], "RUN_H")

    def test_refused_publish_reads_the_forwarded_hold_file(self):
        other = Path(tempfile.mkdtemp()) / "other_hold.json"
        other.write_text(json.dumps({"status": "held", "run_id": "RUN_OTHER", "review": "r.md"}), encoding="utf-8")
        code, _, text = self._call(["--mode", "publish", "--", "--hold-file", str(other)], 4, [])
        self.assertEqual(code, run_v4.EXIT_EXPORT_HELD)
        status = _status(text)
        self.assertEqual(status["run_id"], "RUN_OTHER")
        self.assertIn("--release-spike-hold RUN_OTHER", status["release_command"])

    def test_publish_with_release_forwards_the_run_id(self):
        code, calls, text = self._call(["--mode", "publish", "--release-spike-hold", "RUN_H"], 0, ["Published ..."])
        self.assertEqual(code, 0)
        self.assertEqual(calls[0][-2:], ["--release-spike-hold", "RUN_H"])
        self.assertIn("scripts.sql.export_forecast_upload_csv", calls[0])
        status = _status(text)
        self.assertTrue(status["published"])
        self.assertEqual(status["released_hold"], "RUN_H")


if __name__ == "__main__":
    unittest.main()
