"""The pipeline-export freshness rule holds on every path that loads Salesforce pipeline
data, not just /v4-full (2026-11-02: /v4-inputs had no check at all).

- the loader itself (refresh_salesforce_pipeline_to_sql) refuses to merge or load when a
  BU lacks the cycle month, so /planning-sheet-refresh, /sterilizer-refresh and manual
  runs are covered without each caller remembering to check;
- /v4-inputs (run_v4 --mode inputs) screens first, before the Essbase refresh, and passes
  its month + policy to the loader;
- /v4-full forwards its month + policy to the loader.
"""

import io
import sys
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import ops_lib  # noqa: E402
import run_v4  # noqa: E402

import scripts.run_full_pipeline_sql as full  # noqa: E402
import scripts.sql.refresh_salesforce_pipeline_to_sql as refresh_sql  # noqa: E402

FOLDERS = {
    "Medical": ("Medical Open Pipeline History", "Medical"),
    "Dental": ("Dental Open Pipeline History", "Dental"),
    "Vet": ("Vet Open Pipeline History", "A-H"),
}


def _make_root(tmp: Path, periods_by_bu: dict) -> Path:
    root = tmp / "salesforce"
    for bu, (folder, token) in FOLDERS.items():
        (root / folder).mkdir(parents=True, exist_ok=True)
        for period in periods_by_bu.get(bu, []):
            (root / folder / f"{period} {token} Pipeline.xlsx").write_bytes(b"")
    return root


class LoaderGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def _gate(self, root, period, policy):
        out = io.StringIO()
        with redirect_stdout(out):
            code = refresh_sql.pipeline_freshness_gate(root, period, policy)
        return code, out.getvalue()

    def test_missing_month_fails_by_default_policy(self):
        root = _make_root(self.tmp, {"Medical": ["2611"], "Dental": ["2610"], "Vet": ["2611"]})
        code, text = self._gate(root, "2611", "fail")
        self.assertEqual(code, 1)
        self.assertIn("pipeline_export_freshness FAIL", text)
        self.assertIn("--bu Dental --from-mail --period 2611", text)

    def test_all_present_passes(self):
        root = _make_root(self.tmp, {bu: ["2611"] for bu in FOLDERS})
        code, text = self._gate(root, "2611", "fail")
        self.assertEqual(code, 0)
        self.assertIn("pipeline_export_freshness OK", text)

    def test_warn_reports_but_does_not_stop(self):
        root = _make_root(self.tmp, {})
        code, text = self._gate(root, "2611", "warn")
        self.assertEqual(code, 0)
        self.assertIn("pipeline_export_freshness WARN", text)

    def test_off_skips(self):
        code, text = self._gate(_make_root(self.tmp, {}), "2611", "off")
        self.assertEqual(code, 0)
        self.assertIn("SKIPPED", text)

    def test_defaults_are_current_month_and_fail(self):
        with patch.object(sys, "argv", ["refresh"]):
            args = refresh_sql.parse_args()
        self.assertEqual(args.require_period, "current")
        self.assertEqual(args.pipeline_freshness_policy, "fail")

    def test_main_stops_before_merge_or_load(self):
        root = _make_root(self.tmp, {})
        ref = self.tmp / "ref.csv"
        ref.write_text("x\n", encoding="utf-8")
        args = Namespace(
            server="", database="db", driver="drv", pipeline_root=str(root),
            merge_script=str(refresh_sql.DEFAULT_MERGE_SCRIPT),
            combine_closed_opps_script=str(refresh_sql.DEFAULT_CLOSED_COMBINE_SCRIPT),
            summary_script=str(refresh_sql.DEFAULT_SUMMARY_SCRIPT),
            summary_file=str(self.tmp / "summary.xlsx"), reference_file=str(ref),
            closed_opps_dir=str(self.tmp / "closed"), closed_opps_file=str(self.tmp / "closed.xlsx"),
            skip_merge=False, skip_closed_opps_combine=False, skip_summary=False, merge_years=None,
            require_period="2611", pipeline_freshness_policy="fail", dry_run=False,
        )
        with patch.object(refresh_sql, "parse_args", return_value=args), \
                patch.object(refresh_sql, "run_script") as run_script, \
                patch.object(refresh_sql, "connect") as connect, \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                refresh_sql.main()
        self.assertEqual(cm.exception.code, 1)
        run_script.assert_not_called()
        connect.assert_not_called()


class V4InputsTests(unittest.TestCase):
    def _stages(self, argv):
        calls = []

        def fake_tee(cmd, *_a, **_k):
            calls.append(cmd)
            return ops_lib.ProcResult(0, "", "logs/x.log", 1.0)

        with patch.object(ops_lib, "run_and_tee", side_effect=fake_tee), \
                patch.object(ops_lib, "assert_no_excel", lambda: None), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = run_v4.main(["--mode", "inputs", *argv])
        return code, calls

    @staticmethod
    def _find(calls, module):
        return next(c for c in calls if module in c)

    def test_screen_runs_first_and_loader_gets_month_and_policy(self):
        code, calls = self._stages([])
        self.assertEqual(code, 0)
        self.assertIn("scripts.preflight.check_pipeline_export_format", calls[0])
        screen = calls[0]
        self.assertEqual(screen[screen.index("--require-period") + 1], "current")
        self.assertEqual(screen[screen.index("--freshness-policy") + 1], "fail")
        loader = self._find(calls, "scripts.sql.refresh_salesforce_pipeline_to_sql")
        self.assertEqual(loader[loader.index("--require-period") + 1], "current")
        self.assertEqual(loader[loader.index("--pipeline-freshness-policy") + 1], "fail")

    def test_as_of_date_sets_the_month(self):
        _, calls = self._stages(["--actuals-as-of-date", "2026-10-05"])
        for module in ("scripts.preflight.check_pipeline_export_format",
                       "scripts.sql.refresh_salesforce_pipeline_to_sql"):
            cmd = self._find(calls, module)
            self.assertEqual(cmd[cmd.index("--require-period") + 1], "2610")

    def test_failed_screen_stops_before_essbase(self):
        calls = []

        def fake_tee(cmd, *_a, **_k):
            calls.append(cmd)
            return ops_lib.ProcResult(1, "", "logs/x.log", 1.0)

        with patch.object(ops_lib, "run_and_tee", side_effect=fake_tee), \
                patch.object(ops_lib, "assert_no_excel", lambda: None), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            code = run_v4.main(["--mode", "inputs"])
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 1)
        self.assertIn("scripts.preflight.check_pipeline_export_format", calls[0])

    def test_warn_policy_forwarded(self):
        _, calls = self._stages(["--pipeline-freshness-policy", "warn"])
        loader = self._find(calls, "scripts.sql.refresh_salesforce_pipeline_to_sql")
        self.assertEqual(loader[loader.index("--pipeline-freshness-policy") + 1], "warn")

    def test_off_policy_drops_the_freshness_check_everywhere(self):
        _, calls = self._stages(["--pipeline-freshness-policy", "off"])
        screen = self._find(calls, "scripts.preflight.check_pipeline_export_format")
        self.assertNotIn("--require-period", screen)
        loader = self._find(calls, "scripts.sql.refresh_salesforce_pipeline_to_sql")
        self.assertEqual(loader[loader.index("--pipeline-freshness-policy") + 1], "off")

    def test_skip_salesforce_skips_screen(self):
        _, calls = self._stages(["--skip-salesforce"])
        self.assertFalse(any("scripts.preflight.check_pipeline_export_format" in c for c in calls))


class V4FullLoaderArgsTests(unittest.TestCase):
    def _args(self, **kw):
        base = dict(salesforce_merge_years=None, salesforce_merge_all_years=False,
                    salesforce_skip_merge=False, salesforce_skip_summary=False,
                    salesforce_skip_closed_opps_combine=False, actuals_as_of_date=None,
                    pipeline_freshness_policy="fail")
        base.update(kw)
        return Namespace(**base)

    def test_loader_gets_current_and_fail(self):
        cmd = full._build_salesforce_refresh_cmd(self._args(), [])
        self.assertEqual(cmd[cmd.index("--require-period") + 1], "current")
        self.assertEqual(cmd[cmd.index("--pipeline-freshness-policy") + 1], "fail")

    def test_replay_month_and_warn_forwarded(self):
        cmd = full._build_salesforce_refresh_cmd(
            self._args(actuals_as_of_date="2026-10-05", pipeline_freshness_policy="warn"), [])
        self.assertEqual(cmd[cmd.index("--require-period") + 1], "2610")
        self.assertEqual(cmd[cmd.index("--pipeline-freshness-policy") + 1], "warn")


if __name__ == "__main__":
    unittest.main()
