"""Stats-vs-marketing gap review: logic, CLI, pipeline wiring and ops status."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts import ops_lib
from scripts.preflight import check_stats_marketing_gap as cli
from src.demand_forecast import stats_marketing_gap as smg

M = [date(2027, m, 1) for m in range(1, 13)]


def _stats(rows):
    return pd.DataFrame(rows, columns=["product_code", "bu_code", "forecast_month", "forecast_value"])


def _mkt(rows):
    return pd.DataFrame(rows, columns=["product_code", "bu_code", "forecast_month", "forecast_quantity",
                                       "forecast_dollars"])


def _flat_stats(code, bu, value, months=M):
    return [(code, bu, m, value) for m in months]


def _flat_mkt(code, bu, qty, dollars, months=M):
    return [(code, bu, m, qty, dollars) for m in months]


def _review(stats_rows, mkt_rows, measure=None, covered=M, **kw):
    return smg.review("RUN_T", _stats(stats_rows), _mkt(mkt_rows), measure or {}, covered, date(2026, 12, 1), **kw)


class TestReviewLogic(unittest.TestCase):
    def test_dollar_product_compares_dollars_not_units(self):
        r = _review(_flat_stats("Kennels", "D300", 130_000), _flat_mkt("Kennels", "D300", 0, 100_000),
                    measure={("KENNELS", "D300"): "dollars"})
        f = r.findings[0]
        self.assertEqual(f.measure, "dollars")
        self.assertAlmostEqual(f.windows[3].gap_pct, 0.30)
        self.assertAlmostEqual(f.windows[3].gap_dollars, 90_000)
        self.assertTrue(f.flagged)

    def test_unit_product_sized_with_monthly_marketing_price(self):
        mkt = _flat_mkt("224", "D100", 10, 50_000)  # $5,000 a unit
        mkt[0] = ("224", "D100", M[0], 10, 100_000)  # January priced at $10,000
        r = _review(_flat_stats("224", "D100", 20), mkt)
        w3 = r.findings[0].windows[3]
        self.assertAlmostEqual(w3.gap, 30)
        self.assertAlmostEqual(w3.gap_dollars, 10 * 10_000 + 10 * 5_000 * 2)
        self.assertTrue(w3.flagged)

    def test_month_without_price_uses_window_average(self):
        mkt = _flat_mkt("224", "D100", 10, 50_000, M[:3])
        mkt[1] = ("224", "D100", M[1], 0, 0)  # no plan in Feb -> no Feb price
        r = _review(_flat_stats("224", "D100", 10, M[:3]), mkt, covered=M[:3])
        w3 = r.findings[0].windows[3]
        self.assertAlmostEqual(w3.gap_dollars, 10 * 5_000)  # Feb gap of 10 units at the $5,000 average

    def test_unpriced_unit_product_is_listed_not_flagged(self):
        r = _review(_flat_stats("X1", "D100", 10), _flat_mkt("X1", "D100", 5, 0))
        self.assertEqual(r.flagged, [])
        self.assertEqual([f.product_code for f in r.unsized], ["X1"])
        self.assertIn("Could not size", smg.review_markdown(r))

    def test_threshold_edges(self):
        # exactly 25% and exactly the $25,000 3-month floor -> flagged; a dollar under either -> not.
        def flags(stats_value, mkt_value):
            m = {M[0]: float(mkt_value)}
            return smg._window_gap(3, [M[0]], {M[0]: float(stats_value)}, m, {}, m, "dollars").flagged
        self.assertTrue(flags(125_000, 100_000))  # +25.0%, gap $25,000
        self.assertFalse(flags(124_999, 100_000))  # gap $24,999 (and 24.999%)
        self.assertFalse(flags(240_000, 200_000))  # +20%, gap $40,000
        self.assertFalse(flags(12_500, 10_000))  # +25% but gap $2,500

    def test_marketing_zero_counts_as_unbounded_gap(self):
        r = _review(_flat_stats("K", "D300", 20_000), _flat_mkt("K", "D300", 0, 0),
                    measure={("K", "D300"): "dollars"})
        w = r.findings[0].windows[3]
        self.assertIsNone(w.gap_pct)
        self.assertTrue(w.flagged)
        self.assertIn("marketing 0", smg.review_markdown(r))

    def test_three_month_window_needs_all_three_months_covered(self):
        r = _review(_flat_stats("P", "D100", 100), _flat_mkt("P", "D100", 10, 50_000, M[:2]), covered=M[:2])
        f = r.findings[0]
        self.assertNotIn(3, f.windows)
        self.assertEqual(len(f.windows[12].months), 2)

    def test_no_marketing_coverage_compares_nothing_and_says_so(self):
        r = _review(_flat_stats("P", "D100", 100), [], covered=[])
        self.assertEqual((r.compared, r.flagged, r.stats_only), (0, [], []))
        md = smg.review_markdown(r)
        self.assertIn("No comparison was possible", md)
        self.assertIn('--sheet "2027 Data"', md)
        self.assertIn("flagged=0", r.summary_line("x"))

    def test_missing_marketing_months_are_coverage_not_zero(self):
        # Stats $40K/mo Jan-Mar; marketing has $40K in Jan and NO rows for Feb/Mar, while another
        # product makes Feb/Mar covered. Only January is comparable, and it agrees.
        stats = _flat_stats("A", "D100", 40_000, M[:3]) + _flat_stats("B", "D100", 10, M[:3])
        mkt = [("A", "D100", M[0], 0, 40_000)] + _flat_mkt("B", "D100", 10, 1_000, M[:3])
        r = _review(stats, mkt, measure={("A", "D100"): "dollars"}, covered=M[:3])
        a = next(f for f in r.findings if f.product_code == "A")
        self.assertNotIn(3, a.windows)  # the 3-month window needs all three months
        self.assertEqual(a.windows[12].months, [M[0]])
        self.assertAlmostEqual(a.windows[12].gap, 0.0)
        self.assertFalse(a.flagged)
        self.assertEqual(r.partial_coverage, {("A", "D100"): [M[1], M[2]]})
        self.assertIn("A D100 missing Feb 2027, Mar 2027", smg.review_markdown(r))

    def test_explicit_marketing_zeros_still_flag(self):
        stats = _flat_stats("A", "D100", 40_000, M[:3])
        mkt = [("A", "D100", M[0], 0, 40_000), ("A", "D100", M[1], 0, 0), ("A", "D100", M[2], 0, 0)]
        r = _review(stats, mkt, measure={("A", "D100"): "dollars"}, covered=M[:3])
        w3 = r.findings[0].windows[3]
        self.assertAlmostEqual(w3.gap_dollars, 80_000)
        self.assertTrue(w3.flagged)
        self.assertEqual(r.partial_coverage, {})

    def test_division_folds_to_d200(self):
        r = _review(_flat_stats("9A599001", "DIVISION", 100), _flat_mkt("9A599001", "D200", 50, 500_000))
        self.assertEqual(r.compared, 1)
        self.assertEqual(r.findings[0].bu_code, "D200")
        self.assertEqual((r.stats_only, r.marketing_only), ([], []))

    def test_one_sided_products_go_to_coverage(self):
        r = _review(_flat_stats("A", "D100", 1) + _flat_stats("B", "D100", 1), _flat_mkt("A", "D100", 1, 10)
                    + _flat_mkt("Comfort Stools", "D100", 1, 10))
        self.assertEqual(r.stats_only, [("B", "D100")])
        self.assertEqual(r.marketing_only, [("COMFORT STOOLS", "D100")])
        self.assertIn("Comfort Stools D100", smg.review_markdown(r))  # display keeps catalog casing

    def test_findings_sorted_by_dollar_gap(self):
        r = _review(_flat_stats("S", "D100", 2) + _flat_stats("L", "D100", 20),
                    _flat_mkt("S", "D100", 1, 100_000) + _flat_mkt("L", "D100", 10, 1_000_000))
        self.assertEqual([f.product_code for f in r.findings], ["L", "S"])

    def test_headline_is_the_flagged_window_not_always_the_12_month_one(self):
        # Next 3 months far above marketing; the 12 months net out close to the plan.
        stats = _flat_stats("P", "D100", 0, M[3:]) + _flat_stats("P", "D100", 200_000, M[:3])
        mkt = _flat_mkt("P", "D100", 0, 100_000, M[:3]) + _flat_mkt("P", "D100", 0, 50_000, M[3:])
        r = _review(stats, mkt, measure={("P", "D100"): "dollars"})
        f = r.findings[0]
        self.assertTrue(f.windows[3].flagged)
        self.assertFalse(f.windows[12].flagged)  # 12 months: $600K vs $750K = -20%, under the 25% bar
        self.assertEqual(f.headline().window, 3)
        self.assertIn("stats above marketing by $300,000 over the next 3 mo", smg.review_markdown(r))

    def test_negative_dollars_format(self):
        self.assertEqual(smg._fmt(-1234.4, "dollars"), "-$1,234")
        self.assertEqual(smg._fmt(1234.4, "dollars"), "$1,234")


class TestTrackRecord(unittest.TestCase):
    def _fva(self, rows):
        out = []
        for i, (s, m, a) in enumerate(rows):
            tm = date(2026, 9 + i, 1)
            out += [(tm, "224", "D100", "stats", s, a), (tm, "224", "D100", "marketing", m, a)]
        return pd.DataFrame(out, columns=["target_month", "product_code", "bu_code", "forecaster",
                                          "forecast_value", "actual"])

    def test_stats_closer_two_of_three(self):
        text, lean = smg.track_record(self._fva([(10, 20, 11), (10, 20, 12), (30, 20, 21)]))[("224", "D100")]
        self.assertEqual(lean, "stats")
        self.assertIn("stats closer 2, marketing closer 1", text)

    def test_split_record_has_no_lean(self):
        _, lean = smg.track_record(self._fva([(10, 20, 11), (30, 20, 21)]))[("224", "D100")]
        self.assertIsNone(lean)

    def test_one_graded_month_is_too_thin(self):
        text, lean = smg.track_record(self._fva([(10, 20, 11)]))[("224", "D100")]
        self.assertIsNone(lean)
        self.assertIn("last 1 graded month", text)

    def test_ungraded_months_are_ignored(self):
        self.assertEqual(smg.track_record(self._fva([(10, 20, None)])), {})


def _inputs(**kw):
    base = {
        "stats": _stats(_flat_stats("Kennels", "D300", 200_000)),
        "marketing": _mkt(_flat_mkt("Kennels", "D300", 0, 100_000)),
        "covered_months": M, "snapshot_month": date(2026, 12, 1),
        "measure_map": {("KENNELS", "D300"): "dollars"}, "family_map": {}, "confidence": {},
        "fva": pd.DataFrame(), "names": {},
    }
    base.update(kw)
    return base


class TestCli(unittest.TestCase):
    def _run(self, loader):
        with tempfile.TemporaryDirectory() as tmp:
            args = Namespace(run_id="RUN_T", forecast_table="prod", output_dir=tmp, snapshot_month=None)
            buf = io.StringIO()
            with redirect_stdout(buf):
                code, report = cli.run_review(args, loader=loader)
            files = sorted(p.name for p in Path(tmp).iterdir())
        return code, report, buf.getvalue(), files

    def test_flagged_run_exits_zero_and_writes_page_and_workbook(self):
        code, report, out, files = self._run(lambda *a: _inputs())
        self.assertEqual(code, 0)
        self.assertEqual(files, ["gaps.xlsx", "review.md"])
        self.assertIn("[gap-review] FLAG Kennels D300: stats above marketing by $1,200,000", out)
        self.assertIn("[gap-review] SUMMARY run_id=RUN_T flagged=1", out)
        self.assertNotIn("[GATE]", out)

    def test_loader_error_exits_two_without_gate_line(self):
        def boom(*a):
            raise LookupError("no rows")
        code, report, out, files = self._run(boom)
        self.assertEqual((code, report, files), (2, None, []))
        self.assertIn("[gap-review] ERROR LookupError: no rows", out)
        self.assertNotIn("[GATE]", out)

    def test_cycle_month_comes_from_run_id(self):
        self.assertEqual(cli.cycle_month("RUN_20270104_120000Z", None), date(2027, 1, 1))
        self.assertEqual(cli.cycle_month("ADHOC", pd.Timestamp("2026-12-15 10:00")), date(2026, 12, 1))


class TestOpsStatus(unittest.TestCase):
    def test_summary_line_is_scraped(self):
        r = _review(_flat_stats("K", "D300", 2), _flat_mkt("K", "D300", 1, 10))
        sig = ops_lib.scrape_pipeline_signals(["noise", r.summary_line("C:/o/review.md"),
                                               "Completed pipeline run_id=RUN_T"])
        self.assertEqual(sig["gap_review"], {"flagged": 0, "compared": 1, "snapshot": "2026-12",
                                             "covered_months": 12, "forecast_months": 12,
                                             "review": "C:/o/review.md"})
        self.assertEqual(sig["gate_breaches"], [])

    def test_absent_line_is_none(self):
        self.assertIsNone(ops_lib.scrape_pipeline_signals(["Completed pipeline run_id=RUN_T"])["gap_review"])


class TestPipelineWiring(unittest.TestCase):
    """After the spike screen, before the publish (also when held), never fatal."""

    def _run(self, fail_stage=None, run_fails=False, **overrides):
        from scripts import run_full_pipeline_sql as pipeline
        from tests.test_run_full_pipeline_sql_refresh_orchestration import _args

        stages: list[str] = []

        def fake_run_stage(_a, _r, stage_name, stage_cmd, subset_key_count=0):
            if stage_name == "scheduled_changes":
                return
            stages.append(stage_name)
            if stage_name == fail_stage:
                raise RuntimeError(f"{stage_name} broke")
            if stage_name == "stats_marketing_gap_review":
                stage_cmd()

        args = _args(skip_input_refresh=True, skip_coverage_screen=True, skip_spike_screen=False,
                     skip_gap_review=overrides.pop("skip_gap_review", False), **overrides)
        commands: list[list[str]] = []
        error = None

        def fake_run(cmd):
            commands.append(cmd)
            if run_fails and "scripts.preflight.check_stats_marketing_gap" in cmd:
                raise subprocess.CalledProcessError(2, cmd)

        buf = io.StringIO()
        try:
            with patch.object(pipeline, "parse_args", return_value=args), \
                    patch.object(pipeline, "_run", side_effect=fake_run), \
                    patch.object(pipeline, "_run_stage", side_effect=fake_run_stage), \
                    patch.object(pipeline, "_assert_contract_rows", lambda *a, **k: None), \
                    patch.object(pipeline, "parse_sku_pairs_count", return_value=0), \
                    patch.object(pipeline, "_query_row_count", return_value=1), \
                    patch.object(pipeline, "write_pipeline_health", return_value=(Path("h.json"), Path("h.csv"))), \
                    redirect_stdout(buf):
                pipeline.main()
        except Exception as exc:  # noqa: BLE001
            error = exc
        gap_cmds = [c for c in commands if "scripts.preflight.check_stats_marketing_gap" in c]
        return stages, gap_cmds, error, buf.getvalue()

    def test_runs_after_the_spike_screen_and_before_the_publish(self):
        stages, cmds, error, _ = self._run(forecast_target_table="prod", skip_upload_csv_export=False)
        self.assertIsNone(error)
        self.assertEqual(stages[-4:], ["run_forecasts", "forecast_spike_screen",
                                       "stats_marketing_gap_review", "export_forecast_upload_csv"])
        joined = " ".join(cmds[0])
        self.assertIn("--run-id RUN_TEST_001 --forecast-table prod", joined)
        self.assertTrue(cmds[0][-1].endswith("RUN_TEST_001_stats_marketing_gap"))

    def test_a_publish_failure_still_fails_the_run(self):
        stages, _, error, _ = self._run(fail_stage="export_forecast_upload_csv",
                                        forecast_target_table="prod", skip_upload_csv_export=False)
        self.assertEqual(stages[-2:], ["stats_marketing_gap_review", "export_forecast_upload_csv"])
        self.assertIn("export_forecast_upload_csv broke", str(error))

    def test_review_error_does_not_stop_the_publish(self):
        stages, _, error, _ = self._run(run_fails=True, forecast_target_table="prod", skip_upload_csv_export=False)
        self.assertIsNone(error)
        self.assertEqual(stages[-1], "export_forecast_upload_csv")

    def test_not_run_when_the_forecast_never_loaded(self):
        stages, _, error, _ = self._run(fail_stage="run_forecasts")
        self.assertNotIn("stats_marketing_gap_review", stages)
        self.assertIn("run_forecasts broke", str(error))

    def test_review_error_is_a_warning_only(self):
        stages, _, error, out = self._run(run_fails=True, forecast_target_table="prod", skip_upload_csv_export=False)
        self.assertIsNone(error)
        self.assertIn("[WARN] stats_marketing_gap_review could not run (exit 2)", out)

    def test_stage_record_failure_is_a_warning_only(self):
        stages, _, error, out = self._run(fail_stage="stats_marketing_gap_review")
        self.assertIsNone(error)
        self.assertIn("[WARN] stats_marketing_gap_review skipped", out)

    def test_test_target_reads_test_table(self):
        _, cmds, _, _ = self._run(forecast_target_table="test")
        self.assertIn("--forecast-table test", " ".join(cmds[0]))

    def test_skip_flag_and_excel_source_skip_it(self):
        self.assertNotIn("stats_marketing_gap_review", self._run(skip_gap_review=True)[0])
        self.assertNotIn("stats_marketing_gap_review", self._run(data_source="excel")[0])


if __name__ == "__main__":
    unittest.main()
