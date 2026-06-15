"""Characterization tests for the cand_adapt_bucket promotion (2026-06).

Smooth-transition contract, proven offline:
  * `--model-config legacy` activates NO campaign flags on ANY stage, so the
    pipeline reproduces pre-2026-06 behavior exactly (one-command rollback).
  * `--model-config adaptive_bucket` (the new production default) injects
    `--diff-policy adaptive` into stage 1 and `--blend-weight-mode bucket` into
    stage 3, and nothing else (stage-2 parallelism is the engine's own default).
  * Each stage script keeps legacy argparse defaults, so callers that do not opt
    in are unaffected.

The system-level golden comparison (legacy pipeline output byte-identical to the
pre-promotion production run) is the live Phase-0 step in the promotion runbook;
it requires a SQL/Excel pipeline run and is performed against fact_forecast_monthly_test.
"""

from __future__ import annotations

import sys
import unittest

from scripts.forecast.run_order_selector import DEFAULT_DIFF_POLICY
from scripts.run_full_pipeline_sql import _campaign_stage_flags, parse_args


class TestModelConfigActivation(unittest.TestCase):
    def test_default_is_adaptive_bucket(self) -> None:
        argv = sys.argv
        try:
            sys.argv = ["run_full_pipeline_sql.py"]
            self.assertEqual(parse_args().model_config, "adaptive_bucket")
        finally:
            sys.argv = argv

    def test_legacy_is_selectable_for_rollback(self) -> None:
        argv = sys.argv
        try:
            sys.argv = ["run_full_pipeline_sql.py", "--model-config", "legacy"]
            self.assertEqual(parse_args().model_config, "legacy")
        finally:
            sys.argv = argv


class TestSmoothTransitionLegacy(unittest.TestCase):
    """Legacy config must inject zero campaign flags on every stage."""

    def test_legacy_injects_nothing_on_any_stage(self) -> None:
        for stage in ("order_selector", "multi_sku_engine", "run_forecasts"):
            self.assertEqual(_campaign_stage_flags("legacy", stage), [])

    def test_stage_scripts_default_to_legacy(self) -> None:
        # Tie the wrapper rollback to the stage-level default: order selector
        # defaults to the fixed d=1,D=1 grid. (Blend default 'horizon' is covered
        # by test_blend_stabilization.test_defaults_match_legacy.)
        self.assertEqual(DEFAULT_DIFF_POLICY, "fixed")


class TestAdaptiveBucketActivation(unittest.TestCase):
    """adaptive_bucket injects exactly the two validated stage flags."""

    def test_stage1_gets_adaptive_differencing(self) -> None:
        self.assertEqual(
            _campaign_stage_flags("adaptive_bucket", "order_selector"),
            ["--diff-policy", "adaptive"],
        )

    def test_stage3_gets_bucket_blend(self) -> None:
        self.assertEqual(
            _campaign_stage_flags("adaptive_bucket", "run_forecasts"),
            ["--blend-weight-mode", "bucket"],
        )

    def test_stage2_is_not_flag_gated(self) -> None:
        # Parallel Stage 2 is the engine's verified-bit-exact default, not a flag.
        self.assertEqual(_campaign_stage_flags("adaptive_bucket", "multi_sku_engine"), [])


if __name__ == "__main__":
    unittest.main()
