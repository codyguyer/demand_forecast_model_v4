"""Unit tests for the 2026-07 guard set: forward-plausibility veto (stages 1+3),
blend-weight shrinkage/floor/cap, bias-streak corrector, streak-relaxed bias
gate, and pre-2023 bookings masking."""

from __future__ import annotations

import unittest
from unittest import mock

import numpy as np
import pandas as pd

import scripts.forecast.run_forecasts as rf
import scripts.forecast.run_multi_sku_engine as eng
import scripts.forecast.run_order_selector as ros
import scripts.run_full_pipeline_sql as pipeline
from src.demand_forecast.data_prep import mask_stale_bookings
from src.demand_forecast.forward_plausibility import evaluate_forward_path


def _flat_history(months: int = 36, level: float = 10.0) -> pd.Series:
    idx = pd.date_range("2022-01-01", periods=months, freq="MS")
    return pd.Series(np.full(months, level), index=idx)


class TestEvaluateForwardPath(unittest.TestCase):
    def test_sane_path_passes(self) -> None:
        vetoed, _ = evaluate_forward_path([10.0] * 12, _flat_history())
        self.assertFalse(vetoed)

    def test_max_ratio_veto(self) -> None:
        path = [10.0] * 11 + [100.0]
        vetoed, reason = evaluate_forward_path(path, _flat_history())
        self.assertTrue(vetoed)
        self.assertTrue(reason.startswith("max_ratio"))

    def test_sum_ratio_veto(self) -> None:
        path = [26.0] * 12  # sum 312 > 2.5*120; max 26 < 3*10=30
        vetoed, reason = evaluate_forward_path(path, _flat_history())
        self.assertTrue(vetoed)
        self.assertTrue(reason.startswith("sum_ratio"))

    def test_growth_ratio_veto(self) -> None:
        # Old spike lifts the trailing-36 max so the max rule stays quiet;
        # the compounding monotone tail is what trips the veto.
        hist = _flat_history()
        hist.iloc[5] = 50.0
        path = [10, 10, 10, 10, 10, 10, 12, 15, 20, 28, 36, 45]
        vetoed, reason = evaluate_forward_path(path, hist)
        self.assertTrue(vetoed)
        self.assertTrue(reason.startswith("growth_ratio"))

    def test_short_history_fails_open(self) -> None:
        vetoed, reason = evaluate_forward_path([1e6] * 12, _flat_history(months=6))
        self.assertFalse(vetoed)
        self.assertEqual(reason, "insufficient_history")


class TestStage1ForwardVeto(unittest.TestCase):
    def _fixture(self):
        y = _flat_history(48)
        best = {
            "order": (1, 1, 1), "seasonal_order": (0, 1, 1, 12), "converged": True,
            "rocv_MAE": 1.0, "in_sample_MAE": 1.0, "holdout_MAE": 1.0, "AIC": 10.0, "BIC": 11.0,
        }
        runner_up = dict(best, order=(1, 0, 1), seasonal_order=(0, 0, 1, 12), holdout_MAE=1.2)
        candidates = pd.DataFrame([best, runner_up])
        return y, best, runner_up, candidates

    def test_off_is_untouched(self) -> None:
        y, best, _, candidates = self._fixture()
        audit: dict = {}
        out = ros._apply_forward_veto(
            y, None, best, candidates, candidates, {"forward_veto": "off", "fit_maxiter": 50}, audit
        )
        self.assertIs(out, best)
        self.assertNotIn("forward_veto_checked", audit)

    def test_explosive_winner_replaced_by_runner_up(self) -> None:
        y, best, _, candidates = self._fixture()
        explosive = np.array([10, 12, 15, 20, 30, 45, 70, 110, 180, 300, 500, 900], dtype=float)
        sane = np.full(12, 10.0)

        def fake_path(y_, exog_, order, seasonal_order, maxiter):
            return explosive if tuple(order) == (1, 1, 1) else sane

        audit: dict = {}
        with mock.patch.object(ros, "_forward_path_for_candidate", side_effect=fake_path):
            out = ros._apply_forward_veto(
                y, None, best, candidates, candidates,
                {"forward_veto": "on", "fit_maxiter": 50}, audit,
            )
        self.assertEqual(tuple(out["order"]), (1, 0, 1))
        self.assertTrue(audit["forward_veto_applied"])
        self.assertTrue(audit["forward_veto_reason"])

    def test_all_vetoed_fails_open_to_original(self) -> None:
        y, best, _, candidates = self._fixture()
        explosive = np.array([10, 12, 15, 20, 30, 45, 70, 110, 180, 300, 500, 900], dtype=float)
        audit: dict = {}
        with mock.patch.object(ros, "_forward_path_for_candidate", return_value=explosive):
            out = ros._apply_forward_veto(
                y, None, best, candidates, candidates,
                {"forward_veto": "on", "fit_maxiter": 50}, audit,
            )
        self.assertEqual(tuple(out["order"]), (1, 1, 1))
        self.assertTrue(audit["forward_veto_exhausted"])


class TestWeightFloorCapShrink(unittest.TestCase):
    def test_floor_keeps_family_alive(self) -> None:
        out = rf._apply_weight_floor_cap({"SARIMA": 0.99, "SARIMAX": 0.01}, floor=0.05, cap=0.60)
        self.assertGreaterEqual(out["SARIMAX"], 0.05 - 1e-9)
        self.assertLessEqual(out["SARIMA"], 0.60 + 1e-9)
        self.assertAlmostEqual(sum(out.values()), 1.0, places=9)

    def test_single_family_untouched_by_cap(self) -> None:
        out = rf._apply_weight_floor_cap({"SARIMA": 1.0}, floor=0.05, cap=0.60)
        self.assertAlmostEqual(out["SARIMA"], 1.0, places=9)

    def test_noop_at_defaults(self) -> None:
        weights = {"SARIMA": 0.9, "ETS": 0.1}
        self.assertEqual(rf._apply_weight_floor_cap(weights, 0.0, 1.0), weights)

    def test_shrinkage_pulls_toward_overall(self) -> None:
        bucket = {"SARIMA": 1.0, "SARIMAX": 0.0}
        overall = {"SARIMA": 0.5, "SARIMAX": 0.5}
        out = rf._shrink_bucket_weights(bucket, overall, shrinkage=0.3)
        self.assertAlmostEqual(out["SARIMAX"], 0.15, places=9)
        self.assertAlmostEqual(sum(out.values()), 1.0, places=9)


class TestBiasCorrector(unittest.TestCase):
    def _holdout(self, blend_errs) -> pd.DataFrame:
        base = pd.Timestamp("2025-01-01")
        rows = []
        for i, err in enumerate(blend_errs):
            rows.append({
                "Date": base + pd.DateOffset(months=i),
                "Actual": 100.0,
                "Blend": 100.0 + err,
            })
        return pd.DataFrame(rows)

    def test_over_streak_shrinks_forecast(self) -> None:
        factor, reason = rf._bias_corrector_factor(self._holdout([0, 0, 0, 0, 0, 0, 0, 0, 30, 30, 30, 30]))
        self.assertAlmostEqual(factor, 1.0 / 1.15, places=6)
        self.assertIn("streak", reason)

    def test_under_streak_raises_capped(self) -> None:
        factor, _ = rf._bias_corrector_factor(self._holdout([0, 0, 0, 0, 0, 0, 0, 0, -30, -30, -30, -30]))
        self.assertAlmostEqual(factor, 1.15, places=6)

    def test_no_streak_no_correction(self) -> None:
        factor, reason = rf._bias_corrector_factor(self._holdout([0, 0, 0, 0, 0, 0, 0, 0, 30, -30, 30, -30]))
        self.assertEqual(factor, 1.0)
        self.assertEqual(reason, "no_streak")

    def test_hysteresis_disengages_when_resolving(self) -> None:
        factor, reason = rf._bias_corrector_factor(self._holdout([0, 0, 0, 0, 0, 0, 0, 0, 40, 40, 8, 9]))
        self.assertEqual(factor, 1.0)
        self.assertEqual(reason, "hysteresis_disengaged")

    def test_below_threshold_no_correction(self) -> None:
        factor, reason = rf._bias_corrector_factor(self._holdout([0, 0, 0, 0, 0, 0, 0, 0, 12, 12, 12, 12]))
        self.assertEqual(factor, 1.0)
        self.assertEqual(reason, "below_threshold")


class TestStage3FamilyVeto(unittest.TestCase):
    def _fc_ok(self, family_paths: dict) -> pd.DataFrame:
        rows = []
        base = pd.Timestamp("2026-08-01")
        for family, path in family_paths.items():
            for h, val in enumerate(path, start=1):
                rows.append({
                    "family": family,
                    "horizon": h,
                    "forecast_value": float(val),
                    "forecast_month": base + pd.DateOffset(months=h - 1),
                })
        return pd.DataFrame(rows)

    def test_explosive_family_excluded(self) -> None:
        fc_ok = self._fc_ok({
            "SARIMA": [10.0] * 12,
            "SARIMAX": [10, 15, 25, 40, 70, 120, 200, 340, 560, 900, 1500, 2500],
        })
        vetoed = rf._forward_vetoed_families(fc_ok, _flat_history())
        self.assertEqual(set(vetoed), {"SARIMAX"})

    def test_all_vetoed_fails_open(self) -> None:
        explosive = [10, 15, 25, 40, 70, 120, 200, 340, 560, 900, 1500, 2500]
        fc_ok = self._fc_ok({"SARIMA": explosive, "SARIMAX": explosive})
        self.assertEqual(rf._forward_vetoed_families(fc_ok, _flat_history()), {})


class TestRecommendedModelVeto(unittest.TestCase):
    def _fc_df(self, sarimax_value: float = 1e9) -> pd.DataFrame:
        rows = []
        for h in range(1, 13):
            for grp, val in [
                ("with_regressor", sarimax_value),
                ("baseline_ets", 10.0),
                (rf.BLEND_MODEL_NAME, 10.0),
            ]:
                rows.append({
                    "model_group": grp,
                    "model_status": "ok",
                    "model_status_reason": "",
                    "forecast_value": val,
                    "horizon_months_ahead": h,
                })
        return pd.DataFrame(rows)

    def test_explosive_group_detected(self) -> None:
        vetoed = rf._forward_vetoed_model_groups(self._fc_df(), _flat_history())
        self.assertIn("with_regressor", vetoed)
        self.assertNotIn("baseline_ets", vetoed)
        self.assertNotIn(rf.BLEND_MODEL_NAME, vetoed)

    def test_vetoed_preferred_falls_back_to_blend(self) -> None:
        fc = self._fc_df()
        vetoed = rf._forward_vetoed_model_groups(fc, _flat_history())
        out = rf._apply_recommended_model_flags(fc, "with_regressor", vetoed_groups=vetoed)
        chosen = out.loc[out["recommended_model"], "model_group"].unique().tolist()
        self.assertEqual(chosen, [rf.BLEND_MODEL_NAME])

    def test_sane_preferred_kept(self) -> None:
        fc = self._fc_df(sarimax_value=11.0)
        vetoed = rf._forward_vetoed_model_groups(fc, _flat_history())
        out = rf._apply_recommended_model_flags(fc, "with_regressor", vetoed_groups=vetoed)
        chosen = out.loc[out["recommended_model"], "model_group"].unique().tolist()
        self.assertEqual(chosen, ["with_regressor"])

    def test_all_vetoed_fails_open_to_preferred(self) -> None:
        fc = self._fc_df()
        fc = fc[fc["model_group"] == "with_regressor"].copy()
        vetoed = rf._forward_vetoed_model_groups(fc, _flat_history())
        out = rf._apply_recommended_model_flags(fc, "with_regressor", vetoed_groups=vetoed)
        chosen = out.loc[out["recommended_model"], "model_group"].unique().tolist()
        self.assertEqual(chosen, ["with_regressor"])

    def test_aggregate_reflag_honors_veto_map(self) -> None:
        # The library-wide re-derivation must not re-promote a vetoed family.
        fc = self._fc_df()
        fc["product_id"] = "626_S_WS"
        fc["bu_id"] = "D100"
        vetoed = rf._forward_vetoed_model_groups(fc, _flat_history())
        choices = {rf.normalize_key("626_S_WS", "D100"): {"model": "SARIMAX_Bookings_Lag1"}}
        veto_map = {rf.normalize_key("626_S_WS", "D100"): vetoed}
        out = rf._apply_recommended_flags_all(fc, choices, veto_map)
        chosen = out.loc[out["recommended_model"], "model_group"].unique().tolist()
        self.assertEqual(chosen, [rf.BLEND_MODEL_NAME])
        # Without the map, the old bug: SARIMAX gets re-promoted.
        out_bug = rf._apply_recommended_flags_all(fc, choices, None)
        chosen_bug = out_bug.loc[out_bug["recommended_model"], "model_group"].unique().tolist()
        self.assertEqual(chosen_bug, ["with_regressor"])


class TestBiasStreakGate(unittest.TestCase):
    def _ts_df(self) -> pd.DataFrame:
        """Baseline: constant +25% over-forecast (streak). Challenger: +20% over
        in the trailing 4 months, noisier (+/-40) earlier, so its trailing bias
        improves the baseline's by 20% (fails the strict 30% gate, passes 15%)."""
        base = pd.Timestamp("2025-01-01")
        rows = []
        for h in range(12):
            date = base + pd.DateOffset(months=h)
            rows.append({"Product": "225", "Division": "D100", "Model": "SARIMA_baseline",
                         "Date": date, "Actual": 100.0, "Forecast": 125.0})
            if h < 8:
                challenger_fc = 100.0 + (40.0 if h % 2 == 0 else -40.0)
            else:
                challenger_fc = 120.0
            rows.append({"Product": "225", "Division": "D100", "Model": "ETS_baseline",
                         "Date": date, "Actual": 100.0, "Forecast": challenger_fc})
        return pd.DataFrame(rows)

    def _metrics_df(self) -> pd.DataFrame:
        return pd.DataFrame([
            {"Product": "225", "Division": "D100", "Model": "SARIMA_baseline",
             "Test_MAE": 25.0, "Test_RMSE": 25.0, "ROCV_MAE": 10.0},
            {"Product": "225", "Division": "D100", "Model": "ETS_baseline",
             "Test_MAE": 30.0, "Test_RMSE": 32.0, "ROCV_MAE": 10.0},
        ])

    def test_streak_flags_detects_baseline_streak(self) -> None:
        flags = eng.compute_bias_streak_flags(self._ts_df())
        by_model = dict(zip(flags["Model"], flags["bias_streak"], strict=True))
        self.assertTrue(by_model["SARIMA_baseline"])
        # The challenger's trailing-4 (+20 each month) is also a legitimate
        # streak; the gate only consults the BASELINE's flag.
        self.assertTrue(by_model["ETS_baseline"])

    def test_no_streak_when_signs_alternate(self) -> None:
        ts = self._ts_df()
        # Break the baseline's trailing streak: flip the sign of the last month.
        last_date = ts["Date"].max()
        mask = (ts["Model"] == "SARIMA_baseline") & (ts["Date"] == last_date)
        ts.loc[mask, "Forecast"] = 75.0
        flags = eng.compute_bias_streak_flags(ts)
        by_model = dict(zip(flags["Model"], flags["bias_streak"], strict=True))
        self.assertFalse(by_model["SARIMA_baseline"])

    def test_strict_gate_does_not_fire(self) -> None:
        summary = eng.select_recommended_model(
            self._metrics_df(), self._ts_df(), bias_window="trailing4", bias_streak_relax=False
        )
        row = summary.iloc[0]
        self.assertFalse(bool(row["used_bias_override"]))
        self.assertEqual(row["Recommended_Model"], "SARIMA_baseline")

    def test_relaxed_gate_fires_on_streak(self) -> None:
        summary = eng.select_recommended_model(
            self._metrics_df(), self._ts_df(), bias_window="trailing4", bias_streak_relax=True
        )
        row = summary.iloc[0]
        self.assertTrue(bool(row["used_bias_override"]))
        self.assertTrue(bool(row["bias_gate_relaxed"]))
        self.assertEqual(row["Recommended_Model"], "ETS_baseline")


class TestGuardedConfigContract(unittest.TestCase):
    """Pin adaptive_bucket_guarded to the flag set validated by the 2026-07
    campaign (guardV arm). Any drift between tested and injected flags must be
    a deliberate, re-validated change."""

    def test_guarded_flag_contract(self) -> None:
        self.assertEqual(
            pipeline._campaign_stage_flags("adaptive_bucket_guarded", "order_selector"),
            ["--diff-policy", "adaptive", "--forward-veto", "on"],
        )
        self.assertEqual(
            pipeline._campaign_stage_flags("adaptive_bucket_guarded", "multi_sku_engine"),
            [],
        )
        self.assertEqual(
            pipeline._campaign_stage_flags("adaptive_bucket_guarded", "run_forecasts"),
            [
                "--blend-weight-mode", "bucket",
                "--forward-veto", "on",
                "--blend-weight-shrinkage", "0.3",
                "--blend-weight-floor", "0.05",
                "--blend-weight-cap", "0.60",
            ],
        )

    def test_adaptive_bucket_unchanged(self) -> None:
        self.assertEqual(
            pipeline._campaign_stage_flags("adaptive_bucket", "order_selector"),
            ["--diff-policy", "adaptive"],
        )
        self.assertEqual(
            pipeline._campaign_stage_flags("adaptive_bucket", "run_forecasts"),
            ["--blend-weight-mode", "bucket"],
        )
        self.assertEqual(pipeline._campaign_stage_flags("adaptive_bucket", "multi_sku_engine"), [])

    def test_legacy_injects_nothing(self) -> None:
        for stage in ("order_selector", "multi_sku_engine", "run_forecasts"):
            self.assertEqual(pipeline._campaign_stage_flags("legacy", stage), [])


class TestMaskStaleBookings(unittest.TestCase):
    def test_pre_2023_masked_post_kept(self) -> None:
        df = pd.DataFrame({
            "Month": ["2022-06-01", "2022-12-01", "2023-01-01", "2024-05-01"],
            "Bookings": [0.0, 5.0, 7.0, 9.0],
            "Actuals": [10.0, 10.0, 10.0, 10.0],
        })
        out = mask_stale_bookings(df)
        self.assertTrue(np.isnan(out.loc[0, "Bookings"]))
        self.assertTrue(np.isnan(out.loc[1, "Bookings"]))
        self.assertEqual(out.loc[2, "Bookings"], 7.0)
        self.assertEqual(out.loc[3, "Bookings"], 9.0)
        # Actuals untouched.
        self.assertEqual(out["Actuals"].tolist(), [10.0] * 4)


class TestBlendHoldoutHistory(unittest.TestCase):
    def test_reconstructs_weighted_blend(self) -> None:
        base = pd.Timestamp("2025-01-01")
        rows = []
        for h in range(12):
            date = base + pd.DateOffset(months=h)
            rows.append({"Product": "224", "Division": "D100", "Model": "SARIMA_baseline",
                         "Date": date, "Actual": 100.0, "Forecast": 110.0})
            rows.append({"Product": "224", "Division": "D100", "Model": "ETS_baseline",
                         "Date": date, "Actual": 100.0, "Forecast": 90.0})
        holdout = pd.DataFrame(rows)
        weights = {h: {"SARIMA": 0.5, "ETS": 0.5} for h in range(1, 13)}
        out = rf._blend_holdout_history(holdout, "224", "D100", weights, {})
        self.assertEqual(len(out), 12)
        self.assertTrue(np.allclose(out["Blend"], 100.0))


if __name__ == "__main__":
    unittest.main()
