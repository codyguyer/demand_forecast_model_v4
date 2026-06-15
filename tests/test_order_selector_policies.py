from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from scripts.forecast.run_order_selector import (
    DEFAULT_SELECTOR_CONFIG,
    _diff_configs_for_series,
    apply_holdout_veto,
    build_order_grid,
    select_diffs,
)


def _seasonal_series(n: int = 60, trend: float = 0.0, seasonal_amp: float = 20.0,
                     noise: float = 1.0, seed: int = 7) -> pd.Series:
    rng = np.random.default_rng(seed)
    t = np.arange(n)
    seasonal = seasonal_amp * np.sin(2 * np.pi * t / 12.0)
    values = 100.0 + trend * t + seasonal + rng.normal(0, noise, n)
    idx = pd.date_range("2021-01-01", periods=n, freq="MS")
    return pd.Series(values, index=idx)


class TestSelectDiffs(unittest.TestCase):
    def test_stationary_strongly_seasonal_series_gets_d0_D1(self) -> None:
        y = _seasonal_series(trend=0.0, seasonal_amp=30.0, noise=1.0)
        d, D, diag = select_diffs(y)
        self.assertEqual(d, 0)
        self.assertEqual(D, 1)
        self.assertGreaterEqual(diag["seasonal_strength"], 0.64)

    def test_trending_nonseasonal_series_gets_d1_D0(self) -> None:
        y = _seasonal_series(trend=5.0, seasonal_amp=0.0, noise=1.0)
        d, D, diag = select_diffs(y)
        self.assertEqual(d, 1)
        self.assertEqual(D, 0)
        self.assertLess(diag["seasonal_strength"], 0.64)

    def test_short_series_falls_back_to_legacy_D(self) -> None:
        y = _seasonal_series(n=18)
        _, D, _ = select_diffs(y)
        self.assertEqual(D, 1)


class TestDiffConfigs(unittest.TestCase):
    def test_fixed_policy_returns_legacy_only(self) -> None:
        y = _seasonal_series()
        configs, _ = _diff_configs_for_series(y, {"diff_policy": "fixed"})
        self.assertEqual(configs, [(1, 1)])

    def test_adaptive_policy_always_includes_legacy(self) -> None:
        y = _seasonal_series(trend=0.0, seasonal_amp=30.0)
        configs, _ = _diff_configs_for_series(y, {"diff_policy": "adaptive"})
        self.assertIn((1, 1), configs)
        self.assertLessEqual(len(configs), 2)

    def test_grid_doubles_with_two_diff_configs(self) -> None:
        base = build_order_grid(d=1, D=1)
        alt = build_order_grid(d=0, D=1)
        self.assertEqual(len(base), len(alt))
        combined = base + alt
        self.assertEqual(len(combined), 2 * len(base))


class TestApplyHoldoutVeto(unittest.TestCase):
    def _finalists(self, holdouts, rocvs) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "order": [(p, 1, 0) for p in range(len(holdouts))],
                "seasonal_order": [(0, 1, 1, 12)] * len(holdouts),
                "rocv_MAE": rocvs,
                "in_sample_MAE": rocvs,
                "AIC": rocvs,
                "holdout_MAE": holdouts,
            }
        )

    def test_no_veto_when_degradation_below_thresholds(self) -> None:
        finalists = self._finalists([10.5, 10.0, 12.0], [1.0, 2.0, 3.0])
        provisional = finalists.iloc[0].to_dict()
        chosen, vetoed, reason = apply_holdout_veto(provisional, finalists, 0.08, 0.50)
        # rel deg = 0.05 < 0.08 -> keep provisional even though abs > 0.5 is borderline
        self.assertFalse(vetoed)
        self.assertEqual(chosen["order"], provisional["order"])

    def test_veto_when_both_thresholds_exceeded(self) -> None:
        finalists = self._finalists([15.0, 10.0, 10.4], [1.0, 2.0, 1.5])
        provisional = finalists.iloc[0].to_dict()
        chosen, vetoed, reason = apply_holdout_veto(provisional, finalists, 0.08, 0.50)
        self.assertTrue(vetoed)
        # Best ROCV among non-vetoed survivors: rows 1 (rocv 2.0) and 2 (rocv 1.5).
        self.assertEqual(chosen["order"], (2, 1, 0))
        self.assertIn("holdout_degradation", reason)

    def test_keep_provisional_when_no_finite_holdout(self) -> None:
        finalists = self._finalists([np.nan, np.nan], [1.0, 2.0])
        provisional = finalists.iloc[0].to_dict()
        chosen, vetoed, reason = apply_holdout_veto(provisional, finalists, 0.08, 0.50)
        self.assertFalse(vetoed)
        self.assertEqual(reason, "no_finite_holdout")

    def test_replace_when_provisional_holdout_invalid(self) -> None:
        finalists = self._finalists([np.nan, 10.0], [1.0, 2.0])
        provisional = finalists.iloc[0].to_dict()
        chosen, vetoed, reason = apply_holdout_veto(provisional, finalists, 0.08, 0.50)
        self.assertTrue(vetoed)
        self.assertEqual(reason, "provisional_holdout_invalid")
        self.assertEqual(chosen["order"], (1, 1, 0))


class TestDefaultConfigIsLegacy(unittest.TestCase):
    def test_defaults_reproduce_legacy_behavior_knobs(self) -> None:
        self.assertEqual(DEFAULT_SELECTOR_CONFIG["selection_policy"], "holdout_first")
        self.assertEqual(DEFAULT_SELECTOR_CONFIG["diff_policy"], "fixed")
        self.assertEqual(DEFAULT_SELECTOR_CONFIG["fit_maxiter"], 200)
        self.assertEqual(DEFAULT_SELECTOR_CONFIG["candidate_top_n"], 5)


if __name__ == "__main__":
    unittest.main()
