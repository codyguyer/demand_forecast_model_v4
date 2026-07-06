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

from scripts.forecast.run_order_selector import (
    DEFAULT_DIFF_POLICY,
    FIXED_DIFF_POLICY_SKUS,
    _effective_diff_policy,
)
from scripts.run_full_pipeline_sql import _campaign_stage_flags, parse_args


class TestModelConfigActivation(unittest.TestCase):
    def test_default_is_adaptive_bucket_guarded(self) -> None:
        # Promoted 2026-07 (forward-guards campaign); adaptive_bucket remains
        # the first rollback and legacy the full rollback.
        argv = sys.argv
        try:
            sys.argv = ["run_full_pipeline_sql.py"]
            self.assertEqual(parse_args().model_config, "adaptive_bucket_guarded")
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


class TestPerSkuFixedDiffPolicyException(unittest.TestCase):
    """The 4 SKUs that regressed under adaptive at all 3 cutoffs are forced to
    the legacy fixed grid even when the global policy is adaptive."""

    def test_exception_skus_forced_fixed_under_adaptive(self) -> None:
        for prod, div in [("250", "D100"), ("253", "D100"), ("626", "D100"),
                          ("A-832-24-420-166", "D100")]:
            self.assertEqual(_effective_diff_policy(prod, div, "adaptive"), "fixed",
                             msg=f"{prod}/{div} should be forced fixed")

    def test_exception_set_is_exactly_the_four_regressors(self) -> None:
        self.assertEqual(
            FIXED_DIFF_POLICY_SKUS,
            frozenset({("250", "D100"), ("253", "D100"), ("626", "D100"),
                       ("A-832-24-420-166", "D100")}),
        )

    def test_non_exception_sku_keeps_global_policy(self) -> None:
        self.assertEqual(_effective_diff_policy("224", "D100", "adaptive"), "adaptive")
        self.assertEqual(_effective_diff_policy("224", "D100", "fixed"), "fixed")

    def test_exception_under_legacy_global_stays_fixed(self) -> None:
        self.assertEqual(_effective_diff_policy("250", "D100", "fixed"), "fixed")

    def test_key_matching_normalizes_case_whitespace_and_numeric(self) -> None:
        # normalize_code uppercases/strips and coerces ints; all must still match.
        self.assertEqual(_effective_diff_policy(250, "d100", "adaptive"), "fixed")
        self.assertEqual(_effective_diff_policy(" 253 ", " D100 ", "adaptive"), "fixed")


if __name__ == "__main__":
    unittest.main()
