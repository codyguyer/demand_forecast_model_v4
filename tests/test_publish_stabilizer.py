"""Whiplash publish stabilizer: frozen recipe, published-row selector, anchor
rules and the bad-prior escape (src/demand_forecast/publish_stabilizer.py,
scripts/forecast/run_publish_stabilizer.py). Grader parity on the real backtest
cells is scripts/analysis/publish_stabilizer_parity.py (local data only)."""

import argparse
import unittest
from datetime import date, datetime
from unittest import mock

import pandas as pd

from src.demand_forecast import publish_stabilizer as ps

RUN = "RUN_20261102_120000Z"        # cycle 2026-11 -> last closed month 2026-10
PRIOR_RUN = "RUN_20261005_135620Z"   # cycle 2026-10


def stage3(rows):
    """rows: (product, bu, month 'YYYY-MM', value[, model_type, recommended])."""
    out = []
    for r in rows:
        p, b, m, v = r[:4]
        mt = r[4] if len(r) > 4 else "BLEND"
        rec = r[5] if len(r) > 5 else True
        fm = pd.Timestamp(m + "-01")
        out.append({
            "product_id": p, "bu_id": b, "forecast_month": fm.strftime("%m/%d/%Y"),
            "forecast_value": float(v), "model_type": mt, "recommended_model": rec,
            "horizon_months_ahead": (fm.year - 2026) * 12 + fm.month - 10,
            "training_end": pd.Timestamp("2026-10-01"), "run_id": RUN,
        })
    return pd.DataFrame(out)


def prior(rows, run_id=PRIOR_RUN):
    return pd.DataFrame([
        {"product_code": p, "bu_code": b, "forecast_month": pd.Timestamp(m + "-01"),
         "forecast_value": float(v), "run_id": run_id, "model_type": "BLEND"}
        for p, b, m, v in rows
    ])


def published(res, month):
    a = res.audit
    return a[a["forecast_month"] == date.fromisoformat(month + "-01")].iloc[0]


class TestRecipe(unittest.TestCase):
    def test_lin4_values_are_the_graded_ones(self):
        self.assertAlmostEqual(ps.lin4_weight(1), 0.60)
        self.assertAlmostEqual(ps.lin4_weight(2), 0.40)
        self.assertAlmostEqual(ps.lin4_weight(3), 0.20)
        self.assertEqual(ps.lin4_weight(4), 0.0)
        self.assertEqual(ps.lin4_weight(12), 0.0)

    def test_frozen_constants(self):
        self.assertEqual((ps.BLEND_TAU, ps.DAMPING, ps.TRIGGER_THRESHOLD), (0.30, 0.6, 0.5))
        self.assertEqual(ps.REQUIRED_MODEL_CONFIG, "adaptive_bucket_guarded")


class TestSelector(unittest.TestCase):
    def test_blend_beats_recommended_constituent(self):
        df = stage3([("A", "D100", "2026-11", 10, "BLEND", False),
                     ("A", "D100", "2026-11", 99, "SARIMA", True)])
        self.assertEqual(df.loc[ps.select_published_rows(df), "model_type"].tolist(), ["BLEND"])

    def test_recommended_beats_other_without_blend(self):
        df = stage3([("A", "D100", "2026-11", 10, "ETS", False),
                     ("A", "D100", "2026-11", 20, "SARIMA", True)])
        self.assertEqual(df.loc[ps.select_published_rows(df), "model_type"].tolist(), ["SARIMA"])

    def test_single_row_publishes_even_if_not_recommended(self):
        df = stage3([("A", "D100", "2026-11", 10, "ETS", False)])
        self.assertTrue(ps.select_published_rows(df).all())

    def test_tie_breaks_on_model_type_ascending(self):
        df = stage3([("A", "D100", "2026-11", 10, "SBA", False),
                     ("A", "D100", "2026-11", 20, "ETS", False)])
        self.assertEqual(df.loc[ps.select_published_rows(df), "model_type"].tolist(), ["ETS"])

    def test_one_row_per_product_month(self):
        df = stage3([("A", "D100", "2026-11", 1, "BLEND", False), ("A", "D100", "2026-11", 2, "SARIMA", True),
                     ("a ", "d100", "2026-12", 3), ("B", "D200", "2026-11", 4)])
        self.assertEqual(int(ps.select_published_rows(df).sum()), 3)


class TestStabilize(unittest.TestCase):
    def setUp(self):
        self.fc = stage3([("A", "D100", m, 100) for m in ("2026-11", "2026-12", "2027-01", "2027-02")])
        # prior run forecast Oct 10 (just-closed month), Nov..Feb 50
        self.pr = prior([("A", "D100", "2026-10", 10)] +
                        [("A", "D100", m, 50) for m in ("2026-11", "2026-12", "2027-01", "2027-02")])

    def run_(self, actual=10.0, **kw):
        return ps.stabilize(self.fc, self.pr, {("A", "D100"): actual}, kw.pop("exempt", set()), **kw)

    def test_damped_values_follow_lin4(self):
        res = self.run_()
        self.assertAlmostEqual(published(res, "2026-11")["published_value"], 0.4 * 100 + 0.6 * 50)
        self.assertAlmostEqual(published(res, "2026-12")["published_value"], 0.6 * 100 + 0.4 * 50)
        self.assertAlmostEqual(published(res, "2027-01")["published_value"], 0.8 * 100 + 0.2 * 50)
        self.assertEqual(published(res, "2027-02")["published_value"], 100)
        self.assertEqual(published(res, "2027-02")["reason"], ps.REASON_BEYOND_HORIZON)
        # the stage-3 frame carries the published value for the loader
        self.assertAlmostEqual(res.forecast["forecast_value"].iloc[0], 70.0)

    def test_trigger_edge_exactly_half_still_damps(self):
        res = self.run_(actual=20.0)  # |20-10|/20 = 0.5, not > 0.5
        self.assertEqual(published(res, "2026-11")["reason"], ps.REASON_DAMPED)

    def test_trigger_fires_above_half_and_publishes_raw(self):
        res = self.run_(actual=30.0)  # |30-10|/30 = 0.67
        self.assertEqual(published(res, "2026-11")["reason"], ps.REASON_TRIGGER)
        self.assertEqual(published(res, "2026-11")["published_value"], 100)
        self.assertEqual(res.summary["trigger_fire_rate"], 1.0)

    def test_trigger_cohort_counts_only_series_this_run_publishes(self):
        pr = pd.concat([self.pr, prior([("GONE", "D100", "2026-10", 5)])])
        res = ps.stabilize(self.fc, pr, {("A", "D100"): 10.0, ("GONE", "D100"): 500.0}, set())
        self.assertEqual((res.summary["trigger_cohort"], res.summary["trigger_fired"]), (1, 0))

    def test_missing_actual_counts_as_zero(self):
        res = ps.stabilize(self.fc, self.pr, {}, set())  # |0-10|/1 = 10
        self.assertEqual(published(res, "2026-11")["reason"], ps.REASON_TRIGGER)

    def test_exempt_series_publish_raw(self):
        res = self.run_(exempt={("A", "D100")})
        self.assertEqual(published(res, "2026-11")["reason"], ps.REASON_EXEMPT)
        self.assertEqual(published(res, "2026-11")["published_value"], 100)

    def test_no_prior_publishes_raw(self):
        res = ps.stabilize(self.fc, prior([]), {}, set())
        self.assertEqual(res.audit["reason"].tolist(),
                         [ps.REASON_NO_PRIOR] * 3 + [ps.REASON_BEYOND_HORIZON])
        self.assertTrue((res.audit["published_value"] == res.audit["raw_value"]).all())

    def test_untrusted_anchor_publishes_raw(self):
        res = self.run_(anchor_untrusted={PRIOR_RUN: ps.REASON_BAD_PRIOR})
        self.assertEqual(published(res, "2026-11")["reason"], ps.REASON_BAD_PRIOR)
        self.assertEqual(published(res, "2026-11")["published_value"], 100)

    def test_ignore_prior(self):
        res = self.run_(ignore_prior=True)
        self.assertEqual(set(res.audit["reason"]), {ps.REASON_IGNORED_PRIOR})

    def test_stale_actuals_fail_closed_whole_run(self):
        fc = self.fc.copy()
        fc["training_end"] = pd.Timestamp("2026-09-01")  # Nov run, but Oct not closed
        res = ps.stabilize(fc, self.pr, {("A", "D100"): 10.0}, set())
        self.assertEqual(set(res.audit["reason"]), {ps.REASON_HORIZON_MISMATCH})
        self.assertIsNotNone(res.summary["run_mismatch"])

    def test_sparse_series_uses_date_horizon_not_row_counter(self):
        # stage 3 numbers a gappy series 1, 2, 3...; the graded horizon comes from dates
        fc = stage3([("A", "D100", "2027-01", 100), ("A", "D100", "2027-02", 100)])
        fc["horizon_months_ahead"] = [1, 2]
        pr = prior([("A", "D100", "2026-10", 10), ("A", "D100", "2027-01", 50), ("A", "D100", "2027-02", 50)])
        res = ps.stabilize(fc, pr, {("A", "D100"): 10.0}, set())
        jan = published(res, "2027-01")
        self.assertEqual((jan["horizon"], jan["reason"]), (3, ps.REASON_DAMPED))
        self.assertAlmostEqual(jan["published_value"], 0.8 * 100 + 0.2 * 50)
        self.assertEqual(published(res, "2027-02")["reason"], ps.REASON_BEYOND_HORIZON)
        self.assertEqual(res.summary["horizon_column_disagreements"], 2)
        self.assertIsNone(res.summary["run_mismatch"])

    def test_constituent_rows_untouched_and_ci_recentred(self):
        fc = stage3([("A", "D100", "2026-11", 100, "BLEND", False), ("A", "D100", "2026-11", 7, "SARIMA", True)])
        fc["lower_ci"], fc["upper_ci"] = [80.0, 1.0], [120.0, 9.0]
        res = ps.stabilize(fc, self.pr, {("A", "D100"): 10.0}, set())
        blend = res.forecast[res.forecast["model_type"] == "BLEND"].iloc[0]
        sarima = res.forecast[res.forecast["model_type"] == "SARIMA"].iloc[0]
        self.assertAlmostEqual(blend["forecast_value"], 70.0)
        self.assertAlmostEqual(blend["lower_ci"], 50.0)
        self.assertAlmostEqual(blend["upper_ci"], 90.0)
        self.assertEqual((sarima["forecast_value"], sarima["lower_ci"]), (7.0, 1.0))

    def test_duplicate_prior_rows_rejected(self):
        dup = pd.concat([self.pr, self.pr.iloc[:1]])
        with self.assertRaises(ValueError):
            ps.stabilize(self.fc, dup, {}, set())


class TestAnchorClassification(unittest.TestCase):
    def cls(self, rid="R", notes=None, published=True, incidents=(), trusted=()):
        return ps.classify_anchor_run(rid, notes, published, set(incidents), set(trusted))

    def test_incident_registry_always_wins(self):
        self.assertEqual(self.cls(notes={}, incidents={"R"}), ps.REASON_BAD_PRIOR)
        self.assertEqual(self.cls(notes=None, incidents={"R"}, trusted={"R"}), ps.REASON_BAD_PRIOR)

    def test_warn_policy_alone_is_not_an_incident(self):
        notes = {"failed_checks": [], "blocking_overrides": [], "policies": {"coverage_policy": "warn"}}
        self.assertIsNone(self.cls(notes=notes))

    def test_blocking_override_or_failed_check_is_bad(self):
        self.assertEqual(self.cls(notes={"blocking_overrides": ["skip_coverage_screen"]}), ps.REASON_BAD_PRIOR)
        self.assertEqual(self.cls(notes={"failed_checks": ["x"]}), ps.REASON_BAD_PRIOR)

    def test_unpublished_post_feature_run_is_untrusted(self):
        self.assertEqual(self.cls(notes={}, published=False), ps.REASON_UNTRUSTED_PRIOR)

    def test_pre_feature_run_needs_trust_review(self):
        self.assertEqual(self.cls(notes=None), ps.REASON_UNTRUSTED_PRIOR)
        self.assertIsNone(self.cls(notes=None, trusted={"R"}))

    def test_unconfirmed_attempt_is_untrusted(self):
        self.assertEqual(self.cls(notes={"_record_status": "RUNNING"}), ps.REASON_UNTRUSTED_PRIOR)
        self.assertIsNone(self.cls(notes={"_record_status": "SUCCESS"}))


class TestAnchorQueryHelpers(unittest.TestCase):
    def test_candidates_are_previous_cycle_production_runs_only(self):
        from scripts.forecast import run_publish_stabilizer as rps

        dates = {
            "RUN_20261005_135620Z": date(2026, 10, 5),
            "RUN_20261001_105257Z": date(2026, 10, 1),
            "RUN_20260902_100000Z": date(2026, 9, 2),       # older month: never a fallback
            "RUN_20261010_TEST": date(2026, 10, 10),         # excluded tag
            RUN: date(2026, 11, 2),
        }
        self.assertEqual(rps.anchor_candidate_runs(dates, RUN),
                         ["RUN_20261001_105257Z", "RUN_20261005_135620Z"])

    def test_reduce_to_anchor_picks_latest_loaded_run_then_published_row(self):
        from scripts.forecast import run_publish_stabilizer as rps

        def row(run, mt, rec, v, loaded):
            return {"product_code": "A", "bu_code": "D100", "run_id": run, "forecast_month": date(2026, 11, 1),
                    "forecast_value": v, "model_type": mt, "model_label": None, "recommended_model": rec,
                    "source_row_number": None, "load_dtm": loaded}
        rows = pd.DataFrame([
            row("RUN_20261001_105257Z", "BLEND", True, 1.0, datetime(2026, 10, 1)),
            row("RUN_20261005_135620Z", "BLEND", False, 2.0, datetime(2026, 10, 5)),
            row("RUN_20261005_135620Z", "SARIMA", True, 3.0, datetime(2026, 10, 5)),
        ])
        out = rps.reduce_to_anchor(rows)
        self.assertEqual(out[["run_id", "forecast_value"]].values.tolist(), [["RUN_20261005_135620Z", 2.0]])


class TestOrchestratorRecord(unittest.TestCase):
    def ns(self, **kw):
        base = dict(skip_coverage_screen=False, coverage_policy="warn", pipeline_format_policy="warn",
                    spike_policy="hold", gate_policy="warn", skip_input_refresh=False, skip_spike_screen=False,
                    skip_pipeline_format_check=False, data_source="sql", forecast_target_table="prod",
                    model_config="adaptive_bucket_guarded", stabilizer="on", sku_pairs="")
        base.update(kw)
        return argparse.Namespace(**base)

    def test_warn_policies_record_no_override(self):
        from scripts import run_full_pipeline_sql as rf

        notes = rf._input_gate_notes(self.ns())
        self.assertEqual(notes["blocking_overrides"], [])
        self.assertIsNone(ps.classify_anchor_run("R", notes, True, set(), set()))

    def test_skipping_the_coverage_screen_is_a_blocking_override(self):
        from scripts import run_full_pipeline_sql as rf

        notes = rf._input_gate_notes(self.ns(skip_coverage_screen=True))
        self.assertEqual(notes["blocking_overrides"], ["skip_coverage_screen"])

    def test_skipping_the_pipeline_format_check_is_a_blocking_override(self):
        from scripts import run_full_pipeline_sql as rf

        notes = rf._input_gate_notes(self.ns(skip_pipeline_format_check=True))
        self.assertEqual(notes["blocking_overrides"], ["skip_pipeline_format_check"])
        self.assertEqual(ps.classify_anchor_run("R", notes, True, set(), set()), ps.REASON_BAD_PRIOR)

    def test_closed_opps_verdict(self):
        import tempfile

        from scripts import run_full_pipeline_sql as rf

        with tempfile.TemporaryDirectory() as tmp:
            ok = rf._closed_opps_measured(self._verdict(tmp, 0, ["[GATE] closed_opps_freshness OK"]))
            warned = rf._closed_opps_measured(self._verdict(
                tmp, 0, ["[GATE] closed_opps_freshness WARN (1 of 3 BU(s))"]))  # policy=warn: exit 0
            silent = rf._closed_opps_measured(self._verdict(tmp, 0, []))
            not_run = rf._closed_opps_measured(None)
            notes = rf._input_gate_notes(self.ns(), {"input_closed_opps_freshness": self._verdict(
                tmp, 0, ["[GATE] closed_opps_freshness WARN (1 of 3 BU(s))"])})
        self.assertEqual(ok[1], [])
        self.assertEqual(warned[1], ["input_closed_opps_freshness:[GATE] closed_opps_freshness WARN (1 of 3 BU(s))"])
        self.assertEqual(silent[1], ["input_closed_opps_freshness:no verdict line"])
        self.assertEqual(not_run, ({"ran": False}, []))
        self.assertEqual(ps.classify_anchor_run("R", notes, True, set(), set()), ps.REASON_BAD_PRIOR)

    def test_skipping_the_closed_opps_screen_is_a_blocking_override(self):
        from scripts import run_full_pipeline_sql as rf

        notes = rf._input_gate_notes(self.ns(skip_closed_opps_check=True, closed_opps_policy="fail"))
        self.assertEqual(notes["blocking_overrides"], ["skip_closed_opps_check"])
        self.assertEqual(notes["policies"]["closed_opps_policy"], "fail")
        self.assertEqual(ps.classify_anchor_run("R", notes, True, set(), set()), ps.REASON_BAD_PRIOR)

    def _report(self, tmp, stage, checks, errors=()):
        import json
        from pathlib import Path

        d = Path(tmp) / stage
        d.mkdir()
        (d / "coverage_report.json").write_text(json.dumps(
            {"policy": "warn", "exit_code": 0, "totals": {}, "checks": checks, "errors": list(errors)}))
        return d

    def test_downgraded_coverage_warnings_do_not_fail_the_run(self):
        import tempfile

        from scripts import run_full_pipeline_sql as rf

        with tempfile.TemporaryDirectory() as tmp:
            dirs = {"input_coverage_screen": self._report(tmp, "s", [
                {"target": "actuals", "check": "fy_complete", "status": "warn", "downgraded": True}])}
            notes = rf._input_gate_notes(self.ns(), dirs, attempt_id="a1")
        self.assertEqual(notes["failed_checks"], [])
        self.assertEqual(notes["measured"]["input_coverage_screen"]["downgraded"], ["actuals:fy_complete"])
        self.assertFalse(notes["measured"]["input_coverage_sql"]["ran"])
        self.assertEqual(notes["attempt_id"], "a1")

    def test_measured_fail_errors_and_unreadable_reports_fail_the_run(self):
        import tempfile
        from pathlib import Path

        from scripts import run_full_pipeline_sql as rf

        with tempfile.TemporaryDirectory() as tmp:
            screen = self._report(tmp, "s", [{"target": "bookings", "check": "value_presence", "status": "fail"}],
                                  errors=["boom"])
            missing = Path(tmp) / "no_report"
            missing.mkdir()
            notes = rf._input_gate_notes(self.ns(), {"input_coverage_screen": screen, "input_coverage_sql": missing})
        self.assertIn("input_coverage_screen:bookings:value_presence", notes["failed_checks"])
        self.assertTrue(any(f.startswith("input_coverage_screen:errors") for f in notes["failed_checks"]))
        self.assertTrue(any(f.startswith("input_coverage_sql:report_unreadable") for f in notes["failed_checks"]))
        self.assertEqual(ps.classify_anchor_run("R", notes, True, set(), set()), ps.REASON_BAD_PRIOR)

    def test_nonzero_coverage_exit_fails_the_run(self):
        import json
        import tempfile
        from pathlib import Path

        from scripts import run_full_pipeline_sql as rf

        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "coverage_report.json").write_text(json.dumps({"exit_code": 1, "checks": [], "errors": []}))
            _, failed = rf._coverage_measured("input_coverage_screen", d)
        self.assertEqual(failed, ["input_coverage_screen:exit_code 1"])

    def _verdict(self, tmp, exit_code, lines):
        import json
        import uuid
        from pathlib import Path

        d = Path(tmp) / uuid.uuid4().hex
        d.mkdir()
        (d / "verdict.json").write_text(json.dumps({"exit_code": exit_code, "gate_lines": lines}))
        return d

    def test_pipeline_format_verdict(self):
        import tempfile
        from pathlib import Path

        from scripts import run_full_pipeline_sql as rf

        with tempfile.TemporaryDirectory() as tmp:
            ok = rf._pipeline_format_measured(self._verdict(tmp, 0, ["[GATE] pipeline_export_format OK"]))
            wrong = rf._pipeline_format_measured(self._verdict(
                tmp, 0, ["[GATE] pipeline_export_format WRONG_REPORT 1 file(s)"]))  # policy=warn: exit 0
            silent = rf._pipeline_format_measured(self._verdict(tmp, 0, []))
            empty = Path(tmp) / "empty"
            empty.mkdir()
            unreadable = rf._pipeline_format_measured(empty)
            not_run = rf._pipeline_format_measured(None)
        self.assertEqual(ok[1], [])
        self.assertEqual(len(wrong[1]), 1)
        self.assertEqual(silent[1], ["input_pipeline_format:no verdict line"])
        self.assertTrue(unreadable[1][0].startswith("input_pipeline_format:verdict_unreadable"))
        self.assertEqual(not_run, ({"ran": False}, []))

    def test_pipeline_freshness_verdict(self):
        import tempfile

        from scripts import run_full_pipeline_sql as rf

        fresh_ok = "[GATE] pipeline_export_freshness OK (every BU has 2611)"
        fmt_ok = "[GATE] pipeline_export_format OK"
        stale = "[GATE] pipeline_export_freshness WARN (1 BU(s) missing the 2611 export: D100)"
        with tempfile.TemporaryDirectory() as tmp:
            clean = rf._pipeline_format_measured(self._verdict(tmp, 0, [fresh_ok, fmt_ok, fresh_ok]))
            warned = rf._pipeline_format_measured(self._verdict(tmp, 0, [stale, fmt_ok, stale]))
            fresh_only = rf._pipeline_format_measured(self._verdict(tmp, 0, [fresh_ok]))
        self.assertEqual(clean[1], [])
        # policy=warn exits 0, but a run trained on an unfiled month must not anchor
        self.assertEqual(warned[1], [f"input_pipeline_format:{stale}; {stale}"])
        self.assertEqual(len(fresh_only[1]), 1)

    def test_capture_gate_writes_verdict_and_keeps_run_failure(self):
        import json
        import subprocess
        import sys
        import tempfile
        from pathlib import Path

        from scripts import run_full_pipeline_sql as rf

        script = "print('x'); print('[GATE] pipeline_export_format OK'); import sys; sys.exit({})"
        with tempfile.TemporaryDirectory() as tmp:
            vf = Path(tmp) / "a" / "verdict.json"
            rf._run_capture_gate([sys.executable, "-c", script.format(0)], vf, "[GATE] pipeline_export_format")
            self.assertEqual(json.loads(vf.read_text())["gate_lines"], ["[GATE] pipeline_export_format OK"])
            with self.assertRaises(subprocess.CalledProcessError):
                rf._run_capture_gate([sys.executable, "-c", script.format(1)], vf, "[GATE] pipeline_export_format")
            self.assertEqual(json.loads(vf.read_text())["exit_code"], 1)

    def test_test_target_records_never_share_the_prod_key(self):
        from scripts import run_full_pipeline_sql as rf

        self.assertEqual(rf._input_gates_stage_name(self.ns(forecast_target_table="prod")), "input_gates")
        self.assertEqual(rf._input_gates_stage_name(self.ns(forecast_target_table="test")), "input_gates_test")

    def test_orchestrator_constants_mirror_module(self):
        from scripts import run_full_pipeline_sql as rf

        self.assertEqual(rf.STABILIZER_BLEND_TAU, ps.BLEND_TAU)
        self.assertEqual(rf.STABILIZER_MODEL_CONFIG, ps.REQUIRED_MODEL_CONFIG)


class TestFvaGradesPublishedRow(unittest.TestCase):
    def test_blend_row_beats_recommended_constituent(self):
        from scripts.analysis import build_fva_monthly as fva

        loaded = datetime(2026, 10, 5)
        rows = [("A", "D100", PRIOR_RUN, 7.0, loaded, "SARIMA", True),
                ("A", "D100", PRIOR_RUN, 70.0, loaded, "BLEND", False)]
        out = fva.build_stats_map(rows, {PRIOR_RUN: date(2026, 10, 5)}, date(2026, 10, 1), {})
        self.assertEqual(out[("A", "D100")], (70.0, PRIOR_RUN))

    def test_view_tie_breaks_source_row_then_model_type(self):
        from scripts.analysis import build_fva_monthly as fva

        loaded = datetime(2026, 10, 5)
        dates, cutoff = {PRIOR_RUN: date(2026, 10, 5)}, date(2026, 10, 1)
        by_src = [("A", "D100", PRIOR_RUN, 1.0, loaded, "ETS", False, 1),
                  ("A", "D100", PRIOR_RUN, 2.0, loaded, "SBA", False, 5)]
        self.assertEqual(fva.build_stats_map(by_src, dates, cutoff, {})[("A", "D100")][0], 2.0)
        by_type = [("A", "D100", PRIOR_RUN, 1.0, loaded, "SBA", False, None),
                   ("A", "D100", PRIOR_RUN, 2.0, loaded, "ETS", False, None)]
        self.assertEqual(fva.build_stats_map(by_type, dates, cutoff, {})[("A", "D100")][0], 2.0)

    def test_single_unrecommended_row_is_still_graded(self):
        from scripts.analysis import build_fva_monthly as fva

        rows = [("A", "D100", PRIOR_RUN, 4.0, datetime(2026, 10, 5), "ETS", False, None)]
        out = fva.build_stats_map(rows, {PRIOR_RUN: date(2026, 10, 5)}, date(2026, 10, 1), {})
        self.assertEqual(out[("A", "D100")], (4.0, PRIOR_RUN))

    def test_legacy_five_tuples_still_work(self):
        from scripts.analysis import build_fva_monthly as fva

        rows = [("A", "D100", PRIOR_RUN, 7.0, datetime(2026, 10, 5))]
        out = fva.build_stats_map(rows, {PRIOR_RUN: date(2026, 10, 5)}, date(2026, 10, 1), {})
        self.assertEqual(out[("A", "D100")], (7.0, PRIOR_RUN))


class TestExportRecordsPublishedRuns(unittest.TestCase):
    def test_only_current_version_runs_are_recorded(self):
        from scripts.sql import export_forecast_upload_csv as ex

        df = pd.DataFrame({"run_id": ["RUN_B", "RUN_B", "RUN_A"],
                           "forecast_version": ["current", "current", "prior"]})
        with mock.patch.object(ex, "connect_sql") as conn, \
                mock.patch("scripts.forecast.run_publish_stabilizer.record_published_export") as rec:
            ex.record_published_runs(df, server="s", database="d", driver="x", publish_xlsx_path=ex.Path("w.xlsx"))
        rec.assert_called_once()
        self.assertEqual(rec.call_args.args[1], ["RUN_B"])
        conn.return_value.close.assert_called_once()

    def test_record_failure_does_not_raise(self):
        from scripts.sql import export_forecast_upload_csv as ex

        with mock.patch.object(ex, "connect_sql", side_effect=RuntimeError("db down")):
            ex.record_published_runs(pd.DataFrame({"run_id": ["R"]}), server="s", database="d", driver="x",
                                     publish_xlsx_path=ex.Path("w.xlsx"))


if __name__ == "__main__":
    unittest.main()
