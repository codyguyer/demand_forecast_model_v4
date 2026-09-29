"""Unit tests for the v4 orchestrator's shared helpers (scripts/ops_lib.py).

These cover the pure parsing/judgment logic the OPS_STATUS_JSON line depends on,
so the orchestrator can be validated without running the multi-hour pipeline.
"""

import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import ops_lib  # noqa: E402


class ScrapeSignalsTests(unittest.TestCase):
    SAMPLE = [
        "Pipeline run_id: RUN_20260714_120000Z",
        ">> python -m scripts.forecast.run_order_selector",
        "[contract] order_selector: fact_order_search_summary rows for run_id=RUN_20260714_120000Z: 412",
        "[contract] run_forecasts: fact_forecast_monthly rows for run_id=RUN_20260714_120000Z: 8800",
        "Pipeline health summary: outputs/RUN_.../health_summary.json",
        "Completed pipeline run_id=RUN_20260714_120000Z",
    ]

    def test_run_id_and_completed(self):
        sig = ops_lib.scrape_pipeline_signals(self.SAMPLE)
        self.assertEqual(sig["run_id"], "RUN_20260714_120000Z")
        self.assertTrue(sig["completed"])
        self.assertEqual(sig["gate_breaches"], [])

    def test_contracts_parsed(self):
        sig = ops_lib.scrape_pipeline_signals(self.SAMPLE)
        self.assertEqual(len(sig["contracts"]), 2)
        self.assertEqual(sig["contracts"][0]["object"], "fact_order_search_summary")
        self.assertEqual(sig["contracts"][0]["rows"], 412)
        self.assertEqual(sig["contracts"][1]["rows"], 8800)

    def test_gate_breach_detected(self):
        lines = self.SAMPLE[:-1] + [
            "[GATE] run_forecasts skip_rate: 0.42 > 0.30",
        ]
        sig = ops_lib.scrape_pipeline_signals(lines)
        self.assertEqual(len(sig["gate_breaches"]), 1)
        self.assertIn("skip_rate", sig["gate_breaches"][0])

    def test_publish_outcome_flags(self):
        plain = ops_lib.scrape_pipeline_signals(self.SAMPLE)
        self.assertFalse(plain["publish_held"])
        self.assertFalse(plain["not_published"])
        held = ops_lib.scrape_pipeline_signals(
            ["Pipeline run_id: RUN_X", "Completed pipeline run_id=RUN_X -- PUBLISH HELD for review"]
        )
        self.assertTrue(held["publish_held"])
        self.assertTrue(held["completed"])
        skipped = ops_lib.scrape_pipeline_signals(
            ["Completed pipeline run_id=RUN_X -- NOT PUBLISHED: the spike screen did not run."]
        )
        self.assertTrue(skipped["not_published"])
        self.assertFalse(skipped["publish_held"])
        test_target = ops_lib.scrape_pipeline_signals([
            "WARNING:root:SKIPPING export_forecast_upload_csv -- forecast target table is 'test'",
            "Completed pipeline run_id=RUN_X",
        ])
        self.assertTrue(test_target["export_skipped"])
        self.assertFalse(plain["export_skipped"])

    def test_incomplete_run(self):
        sig = ops_lib.scrape_pipeline_signals(["Pipeline run_id: RUN_X", "Traceback (most recent call last):"])
        self.assertEqual(sig["run_id"], "RUN_X")
        self.assertFalse(sig["completed"])


class BenignTests(unittest.TestCase):
    def test_benign(self):
        self.assertTrue(ops_lib.is_benign("Warning: EXCEL PID 123 still running after Quit(); forcing termination"))

    def test_not_benign(self):
        self.assertFalse(ops_lib.is_benign("RuntimeError: Operational gate failure(s) detected"))


class ConfirmDestructiveTests(unittest.TestCase):
    def test_assume_yes(self):
        self.assertTrue(ops_lib.confirm_destructive("--actuals-mode replace_all", assume_yes=True))


if __name__ == "__main__":
    unittest.main()
