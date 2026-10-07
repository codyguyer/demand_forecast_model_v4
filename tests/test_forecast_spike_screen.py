from __future__ import annotations

import io
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from scripts.preflight import check_forecast_spikes as cli
from src.demand_forecast import forecast_spike_screen as fss

MONTHS = pd.date_range("2026-09-01", periods=12, freq="MS")
HISTORY = pd.date_range("2024-09-01", "2026-08-01", freq="MS")


def _product(**kw) -> fss.WatchProduct:
    base = dict(product_code="TBL", bu_code="D100", planned_in="quantity", unit_price_usd=5000.0)
    base.update(kw)
    return fss.WatchProduct(**base)


def _series(values, index=MONTHS) -> pd.Series:
    return pd.Series([float(v) for v in values], index=index[: len(values)])


def _flat_actuals(level=100.0) -> pd.Series:
    return pd.Series(level, index=HISTORY)


def _checks(findings) -> list[str]:
    return sorted(f.check for f in findings)


class TestScreenProduct(unittest.TestCase):
    t = fss.Thresholds()

    def test_flat_path_is_clean(self) -> None:
        path = _series([100] * 12)
        self.assertEqual(fss.screen_product(_product(), path, path, _flat_actuals(), self.t), [])

    def test_isolated_dip_is_flagged_like_the_artizan_crater(self) -> None:
        # Nov-2026 at $128K between ~$570K and ~$880K neighbours (Aug-2026 run).
        vals = [540_000, 688_000, 567_000, 128_000, 878_000, 540_000, 540_000, 540_000, 540_000, 540_000, 540_000, 540_000]
        p = _product(planned_in="dollars", unit_price_usd=1.0)
        findings = fss.screen_product(p, _series(vals), pd.Series(dtype=float), _flat_actuals(540_000), self.t)
        dips = [f for f in findings if f.check == fss.CHECK_DIP]
        self.assertEqual([f.forecast_month for f in dips], [pd.Timestamp("2026-12-01")])
        # reference = median of Oct, Nov, Jan, Feb = (567K + 688K) / 2
        self.assertAlmostEqual(dips[0].reference, 627_500, delta=1)
        self.assertAlmostEqual(dips[0].impact_usd, 627_500 - 128_000, delta=1)

    def test_a_spike_does_not_turn_its_neighbours_into_dips(self) -> None:
        vals = [100, 100, 100, 100, 400, 100, 100, 100, 100, 100, 100, 100]
        findings = fss.screen_product(_product(), _series(vals), pd.Series(dtype=float), _flat_actuals(), self.t)
        self.assertNotIn(fss.CHECK_DIP, _checks(findings))

    def test_isolated_spike_is_flagged(self) -> None:
        vals = [100, 100, 100, 100, 100, 400, 100, 100, 100, 100, 100, 100]
        findings = fss.screen_product(_product(), _series(vals), pd.Series(dtype=float), _flat_actuals(), self.t)
        self.assertEqual([(f.check, f.forecast_month) for f in findings], [(fss.CHECK_SPIKE, MONTHS[5])])

    def test_ends_need_every_neighbour_to_disagree(self) -> None:
        # First month is 100 beside 100 and 400: not a dip (it matches one neighbour).
        vals = [100, 100, 400, 100, 100, 100, 100, 100, 100, 100, 100, 100]
        findings = fss.screen_product(_product(), _series(vals), pd.Series(dtype=float), _flat_actuals(), self.t)
        self.assertNotIn((MONTHS[0], fss.CHECK_DIP), [(f.forecast_month, f.check) for f in findings])

    def test_small_dollar_moves_are_ignored(self) -> None:
        # 3x a neighbour, but only ~$20K at $1,000 a unit: below min_impact_usd.
        vals = [10, 10, 30, 10, 10, 10, 10, 10, 10, 10, 10, 10]
        p = _product(unit_price_usd=1000.0)
        self.assertEqual(fss.screen_product(p, _series(vals), pd.Series(dtype=float), _flat_actuals(10), self.t), [])

    def test_moves_below_share_of_average_month_are_ignored(self) -> None:
        # $ impact is large (expensive product) but the gap is < 25% of an average month.
        vals = [1000, 1000, 1200, 1000, 1000, 1000, 1000, 1000, 1000, 1000, 1000, 1000]
        p = _product(unit_price_usd=10_000.0)
        t = fss.Thresholds(neighbour_high_ratio=1.1)
        self.assertEqual(fss.screen_product(p, _series(vals), pd.Series(dtype=float), _flat_actuals(1000), t), [])

    def test_run_over_run_only_on_the_first_six_months(self) -> None:
        cur = _series([100] * 12)
        prior = _series([100, 100, 100, 100, 100, 30, 30, 30, 30, 30, 30, 30])
        findings = fss.screen_product(_product(), cur, prior, _flat_actuals(), self.t)
        ror = [f for f in findings if f.check == fss.CHECK_RUN_OVER_RUN]
        self.assertEqual([f.forecast_month for f in ror], [MONTHS[5]])

    def test_run_over_run_with_zero_prior_uses_absolute_gap(self) -> None:
        cur = _series([100] * 12)
        prior = _series([0] + [100] * 11)
        ror = [f for f in fss.screen_product(_product(), cur, prior, _flat_actuals(), self.t)
               if f.check == fss.CHECK_RUN_OVER_RUN]
        self.assertEqual(len(ror), 1)
        self.assertIsNone(ror[0].ratio)

    def test_missing_prior_run_skips_run_over_run(self) -> None:
        cur = _series([100] * 12)
        self.assertEqual(fss.screen_product(_product(), cur, pd.Series(dtype=float), _flat_actuals(), self.t), [])

    def test_ends_of_horizon_use_their_single_neighbour(self) -> None:
        vals = [400] + [100] * 11
        findings = fss.screen_product(_product(), _series(vals), pd.Series(dtype=float), _flat_actuals(), self.t)
        self.assertIn((MONTHS[0], fss.CHECK_SPIKE), [(f.forecast_month, f.check) for f in findings])

    def test_level_needs_both_last_year_and_run_rate_to_disagree(self) -> None:
        # Last year's Sep-Nov were tiny (a transition year), but the run rate is normal:
        # the forecast is only "off" against last year, so no level flag.
        act = _flat_actuals(100.0)
        act.loc[pd.Timestamp("2025-09-01"):pd.Timestamp("2025-11-01")] = 30.0
        findings = fss.screen_product(_product(), _series([100] * 12), pd.Series(dtype=float), act, self.t)
        self.assertNotIn(fss.CHECK_LEVEL, _checks(findings))

    def test_level_flags_when_both_disagree(self) -> None:
        findings = fss.screen_product(_product(), _series([250] * 12), pd.Series(dtype=float), _flat_actuals(), self.t)
        self.assertIn(fss.CHECK_LEVEL, _checks(findings))

    def test_level_skips_thin_last_year(self) -> None:
        act = _flat_actuals(100.0)
        act.loc[pd.Timestamp("2025-09-01"):pd.Timestamp("2025-11-01")] = 0.0
        findings = fss.screen_product(_product(), _series([250] * 12), pd.Series(dtype=float), act, self.t)
        self.assertNotIn(fss.CHECK_LEVEL, _checks(findings))

    def test_no_actuals_falls_back_to_floor_without_crashing(self) -> None:
        vals = [100, 100, 100, 100, 100, 400, 100, 100, 100, 100, 100, 100]
        findings = fss.screen_product(_product(), _series(vals), pd.Series(dtype=float), pd.Series(dtype=float), self.t)
        self.assertEqual(_checks(findings), [fss.CHECK_SPIKE])


class TestAdvisories(unittest.TestCase):
    def test_low_confidence_only_for_products_in_this_run(self) -> None:
        watch = fss.Watchlist(fss.Thresholds(), (_product(product_code="A"), _product(product_code="B")))
        current = pd.DataFrame({"product_code": "A", "bu_code": "D100", "forecast_month": MONTHS, "forecast_value": 100.0})
        conf = pd.DataFrame({"product_code": ["A", "B"], "bu_code": ["D100", "D100"],
                             "forecast_confidence_tier": ["Low", "Very low"], "forecast_confidence_wape": [0.6, 1.2]})
        report = fss.screen("RUN", watch, current, pd.DataFrame(), pd.DataFrame(), conf)
        self.assertEqual([f.product_code for f in report.advisories], ["A"])


class TestReferenceCodes(unittest.TestCase):
    """A replacement (228) screened against its legacy product's (224) history."""

    def _frames(self, new_value, legacy_prior, new_prior=None, legacy_run="RUN_NOV", new_run="RUN_DEC",
                new_months=3, new_source="transition_blended_history"):
        current = pd.DataFrame({"product_code": "228", "bu_code": "D100", "forecast_month": MONTHS,
                                "forecast_value": float(new_value)})
        prior_rows = [{"product_code": "224", "bu_code": "D100", "forecast_month": m, "forecast_value": legacy_prior,
                       "run_id": legacy_run} for m in MONTHS]
        if new_prior is not None:
            prior_rows += [{"product_code": "228", "bu_code": "D100", "forecast_month": m, "forecast_value": new_prior,
                            "run_id": new_run, "training_history_source": new_source} for m in MONTHS[:new_months]]
        actuals = pd.DataFrame(
            [{"product_code": "224", "bu_code": "D100", "month_start": m, "actuals": 800.0} for m in HISTORY]
            + [{"product_code": "228", "bu_code": "D100", "month_start": m, "actuals": 0.0} for m in HISTORY])
        return current, pd.DataFrame(prior_rows), actuals

    def test_reference_codes_load_from_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "w.yaml"
            f.write_text('products:\n  - {product_code: "228", bu_code: D100, reference_codes: ["224"]}\n',
                         encoding="utf-8")
            w = fss.load_watchlist(f)
        self.assertEqual(w.products[0].reference_codes, ("224",))
        self.assertIn(("224", "D100"), w.all_keys())
        self.assertNotIn(("224", "D100"), w.keys())

    def test_run_over_run_uses_legacy_prior_when_new_product_has_none(self) -> None:
        watch = fss.Watchlist(fss.Thresholds(), (_product(product_code="228", reference_codes=("224",)),))
        cur, pri, act = self._frames(new_value=2400.0, legacy_prior=800.0)
        report = fss.screen("RUN", watch, cur, pri, act)
        self.assertIn(fss.CHECK_RUN_OVER_RUN, {f.check for f in report.findings})
        # without the reference the same jump is invisible (no prior path, last year = 0)
        plain = fss.Watchlist(fss.Thresholds(), (_product(product_code="228"),))
        self.assertNotIn(fss.CHECK_RUN_OVER_RUN, {f.check for f in fss.screen("RUN", plain, cur, pri, act).findings})

    def test_family_level_forecast_is_clean(self) -> None:
        watch = fss.Watchlist(fss.Thresholds(), (_product(product_code="228", reference_codes=("224",)),))
        cur, pri, act = self._frames(new_value=850.0, legacy_prior=800.0)
        self.assertEqual(fss.screen("RUN", watch, cur, pri, act).findings, [])

    def test_own_prior_path_wins_over_reference(self) -> None:
        watch = fss.Watchlist(fss.Thresholds(), (_product(product_code="228", reference_codes=("224",)),))
        # own prior (850) for the first 3 months: no run-over-run flag there even though 224's old path was 100
        cur, pri, act = self._frames(new_value=850.0, legacy_prior=100.0, new_prior=850.0)
        flagged = {f.forecast_month for f in fss.screen("RUN", watch, cur, pri, act).findings
                   if f.check == fss.CHECK_RUN_OVER_RUN}
        self.assertTrue(all(m not in flagged for m in MONTHS[:3]))
        self.assertTrue(any(m in flagged for m in MONTHS[3:6]))


class TestReferenceProvenance(unittest.TestCase):
    def test_pre_cutover_same_run_priors_are_summed(self) -> None:
        # Nov run forecast 224=700 and 228=150 separately; the family (850) is unchanged -> no flags
        watch = fss.Watchlist(fss.Thresholds(), (_product(product_code="228", reference_codes=("224",)),))
        cur, pri, act = TestReferenceCodes()._frames(new_value=850.0, legacy_prior=700.0, new_prior=150.0,
                                                    legacy_run="RUN_NOV", new_run="RUN_NOV", new_months=12,
                                                    new_source="own_history")
        self.assertEqual([f.check for f in fss.screen("RUN", watch, cur, pri, act).findings
                          if f.check == fss.CHECK_RUN_OVER_RUN], [])

    def test_pre_cutover_scoped_rerun_with_different_run_ids_still_sums(self) -> None:
        # Codex probe: legacy 700 and successor 150 from DIFFERENT runs, both own-history -> still summed
        watch = fss.Watchlist(fss.Thresholds(), (_product(product_code="228", reference_codes=("224",)),))
        cur, pri, act = TestReferenceCodes()._frames(new_value=850.0, legacy_prior=700.0, new_prior=150.0,
                                                    legacy_run="RUN_NOV", new_run="RUN_NOV_RERUN", new_months=12,
                                                    new_source="own_history")
        self.assertEqual([f.check for f in fss.screen("RUN", watch, cur, pri, act).findings
                          if f.check == fss.CHECK_RUN_OVER_RUN], [])


class TestPublishedPath(unittest.TestCase):
    def test_blend_wins_over_recommended(self) -> None:
        rows = pd.DataFrame(
            {
                "product_code": ["A", "A", "B"],
                "bu_code": ["D100"] * 3,
                "forecast_month": ["2026-09-01"] * 3,
                "model_type": ["ETS", "BLEND", "SBA"],
                "recommended_model": [True, False, True],
                "forecast_value": [1.0, 2.0, 3.0],
            }
        )
        out = fss.published_path(rows).set_index("product_code")["forecast_value"]
        self.assertEqual(out.to_dict(), {"A": 2.0, "B": 3.0})


class TestLatestPriorPath(unittest.TestCase):
    def test_picks_latest_run_per_product_with_run_id_tiebreak(self) -> None:
        rows = pd.DataFrame(
            {
                "product_code": ["A", "A", "A", "B"],
                "bu_code": ["D100"] * 4,
                "forecast_month": ["2026-09-01"] * 4,
                "model_type": ["BLEND"] * 4,
                "recommended_model": [False] * 4,
                "forecast_value": [1.0, 2.0, 3.0, 9.0],
                "run_id": ["RUN_1", "RUN_2", "RUN_3", "RUN_1"],
                "load_dtm": pd.to_datetime(["2026-08-01", "2026-08-10", "2026-08-10", "2026-08-01"]),
            }
        )
        out = cli.latest_prior_path(rows).set_index("product_code")["forecast_value"]
        self.assertEqual(out.to_dict(), {"A": 3.0, "B": 9.0})


class TestReport(unittest.TestCase):
    def _report(self, findings) -> fss.ScreenReport:
        return fss.ScreenReport(run_id="RUN_X", products_checked=3, findings=findings)

    def _finding(self, check=fss.CHECK_DIP, sku="TBL", impact=200_000.0) -> fss.Finding:
        return fss.Finding(sku, "D100", MONTHS[0], check, 10.0, 50.0, 0.2, "detail", impact)

    def test_clean_report_prints_no_gate_line(self) -> None:
        lines = self._report([]).gate_lines(fss.POLICY_WARN)
        self.assertFalse(any(line.startswith("[GATE]") for line in lines))
        self.assertTrue(lines[0].startswith("[spike-screen] PASS"))

    def test_advisory_alone_is_ok_and_not_a_gate_line(self) -> None:
        report = self._report([self._finding(check=fss.CHECK_LOW_CONFIDENCE)])
        self.assertTrue(report.ok)
        self.assertFalse(any(line.startswith("[GATE]") for line in report.gate_lines(fss.POLICY_HOLD)))
        self.assertEqual(fss.exit_code(report, fss.POLICY_HOLD), 0)

    def test_findings_print_one_detail_line_per_product_largest_first(self) -> None:
        report = self._report(
            [
                self._finding(sku="SMALL", impact=150_000),
                self._finding(sku="BIG", impact=900_000),
                self._finding(sku="BIG", check=fss.CHECK_SPIKE, impact=300_000),
            ]
        )
        lines = [line for line in report.gate_lines(fss.POLICY_HOLD) if line.startswith("[GATE]")]
        self.assertIn("HOLD", lines[0])
        self.assertEqual(len(lines), 3)
        self.assertIn("BIG:D100", lines[1])
        self.assertIn("(+1 more)", lines[1])
        self.assertEqual(report.total_line(), "==== TOTAL: 1/3 passed; 2 failed ====")

    def test_exit_code_by_policy(self) -> None:
        report = self._report([self._finding()])
        self.assertEqual(fss.exit_code(report, fss.POLICY_WARN), 0)
        self.assertEqual(fss.exit_code(report, fss.POLICY_HOLD), fss.EXIT_HELD)
        self.assertIn("HOLD", report.gate_lines(fss.POLICY_HOLD)[0])

    def test_review_page_caps_rows_per_product(self) -> None:
        many = [
            fss.Finding("TBL", "D100", MONTHS[k], fss.CHECK_DIP, 1.0, 5.0, 0.2, "d", 100_000.0 + k)
            for k in range(5)
        ]
        text = self._report(many).review_markdown()
        self.assertEqual(text.count("Dip vs the months around it"), 3)
        self.assertIn("+2 smaller issue(s)", text)

    def test_review_page_points_at_spike_fix_and_release(self) -> None:
        text = self._report([self._finding()]).review_markdown(fss.release_command("RUN_X"))
        self.assertIn("/forecast-spike-fix", text)
        self.assertIn("| TBL:D100 |", text)
        self.assertIn("--release-spike-hold RUN_X", text)
        self.assertIn("Dip vs the months around it", text)


class TestPublishHold(unittest.TestCase):
    def setUp(self) -> None:
        self.hold_file = Path(tempfile.mkdtemp()) / "publish_hold.json"
        self.report = fss.ScreenReport(
            run_id="RUN_NEW",
            products_checked=46,
            findings=[fss.Finding("626", "D100", MONTHS[0], fss.CHECK_DIP, 1.0, 5.0, 0.2, "d", 500_000.0)],
        )

    def test_no_hold_file_allows_publish(self) -> None:
        self.assertIsNone(fss.check_publish_allowed(self.hold_file))

    def test_open_hold_blocks_publish_until_that_run_is_released(self) -> None:
        fss.place_hold(self.hold_file, self.report, Path("review.md"))
        with self.assertRaises(fss.PublishHeldError):
            fss.check_publish_allowed(self.hold_file)
        with self.assertRaises(fss.PublishHeldError):
            fss.check_publish_allowed(self.hold_file, "RUN_OTHER")
        held = fss.check_publish_allowed(self.hold_file, "RUN_NEW")
        # naming the run only unlocks this publish; the hold stays open until it succeeds
        self.assertEqual(held["status"], fss.HOLD_STATUS_HELD)
        self.assertIsNotNone(fss.open_hold(self.hold_file))
        released = fss.mark_released(self.hold_file, "RUN_NEW")
        self.assertEqual(released["status"], fss.HOLD_STATUS_RELEASED)
        self.assertIn("released_by", released)
        # once released, later publishes need no flag
        self.assertIsNone(fss.check_publish_allowed(self.hold_file))

    def test_clean_later_run_supersedes_an_open_hold(self) -> None:
        fss.place_hold(self.hold_file, self.report, Path("review.md"))
        retired = fss.supersede_hold(self.hold_file, "RUN_NEWER")
        self.assertEqual(retired["superseded_by"], "RUN_NEWER")
        self.assertIsNone(fss.check_publish_allowed(self.hold_file))

    def test_rescreening_the_held_run_clean_keeps_the_hold(self) -> None:
        fss.place_hold(self.hold_file, self.report, Path("review.md"))
        self.assertIsNone(fss.supersede_hold(self.hold_file, "RUN_NEW"))
        self.assertIsNotNone(fss.open_hold(self.hold_file))

    def test_banner_says_nothing_was_published(self) -> None:
        hold = fss.place_hold(self.hold_file, self.report, Path("review.md"))
        banner = fss.hold_banner(hold, "REVIEW TEXT")
        self.assertIn("PUBLISH HELD -- 1 watch-list product(s) need review", banner)
        self.assertIn("NOT updated", banner)
        self.assertIn("REVIEW TEXT", banner)
        self.assertIn("--release-spike-hold RUN_NEW", banner)


class TestWatchlist(unittest.TestCase):
    def _write(self, text: str) -> Path:
        d = tempfile.mkdtemp()
        p = Path(d) / "w.yaml"
        p.write_text(text, encoding="utf-8")
        return p

    def test_repo_watchlist_loads(self) -> None:
        w = fss.load_watchlist(Path(cli.DEFAULT_WATCHLIST))
        self.assertEqual(len(w.products), 46)
        self.assertTrue(all(p.unit_price_usd > 0 for p in w.products))

    def test_unknown_threshold_is_rejected(self) -> None:
        p = self._write("defaults: {bogus: 1}\nproducts: [{product_code: A, bu_code: D100}]\n")
        with self.assertRaises(ValueError):
            fss.load_watchlist(p)

    def test_duplicate_product_is_rejected(self) -> None:
        p = self._write("products: [{product_code: A, bu_code: D100}, {product_code: a, bu_code: d100}]\n")
        with self.assertRaises(ValueError):
            fss.load_watchlist(p)


class TestExportRefusesWhileHeld(unittest.TestCase):
    """export_forecast_upload_csv publishes nothing while a hold is open."""

    def _main(self, hold_file: Path, release=None, newer=()):
        import scripts.sql.export_forecast_upload_csv as export_mod

        args = Namespace(server="S", database="D", driver="X", output="out.csv", min_rows=1,
                         publish_xlsx=None, no_publish_xlsx=True, release_spike_hold=release,
                         hold_file=str(hold_file))
        buf = io.StringIO()
        with patch.object(export_mod, "_parse_args", return_value=args), \
                patch.object(export_mod, "runs_loaded_after", return_value=list(newer)), \
                patch.object(export_mod, "export_forecast_upload_csv") as export, redirect_stdout(buf):
            code = export_mod.main()
        return code, export.called, buf.getvalue()

    def test_held_publish_is_refused_then_released(self) -> None:
        hold_file = Path(tempfile.mkdtemp()) / "publish_hold.json"
        report = fss.ScreenReport(
            run_id="RUN_H", products_checked=46,
            findings=[fss.Finding("626", "D100", MONTHS[0], fss.CHECK_DIP, 1.0, 5.0, 0.2, "d", 500_000.0)],
        )
        fss.place_hold(hold_file, report, Path("review.md"))

        code, published, text = self._main(hold_file)
        self.assertEqual((code, published), (4, False))
        self.assertIn("PUBLISH HELD", text)

        code, published, text = self._main(hold_file, release="RUN_H")
        self.assertEqual((code, published), (0, True))
        self.assertIn("released", text)
        self.assertIsNone(fss.open_hold(hold_file))

    def test_failed_publish_keeps_the_hold(self) -> None:
        import scripts.sql.export_forecast_upload_csv as export_mod

        hold_file = Path(tempfile.mkdtemp()) / "publish_hold.json"
        report = fss.ScreenReport(
            run_id="RUN_H", products_checked=46,
            findings=[fss.Finding("626", "D100", MONTHS[0], fss.CHECK_DIP, 1.0, 5.0, 0.2, "d", 500_000.0)],
        )
        fss.place_hold(hold_file, report, Path("review.md"))
        args = Namespace(server="S", database="D", driver="X", output="out.csv", min_rows=1,
                         publish_xlsx=None, no_publish_xlsx=True, release_spike_hold="RUN_H",
                         hold_file=str(hold_file))
        with patch.object(export_mod, "_parse_args", return_value=args), \
                patch.object(export_mod, "runs_loaded_after", return_value=[]), \
                patch.object(export_mod, "export_forecast_upload_csv", side_effect=PermissionError("locked")), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(PermissionError):
                export_mod.main()
        self.assertIsNotNone(fss.open_hold(hold_file))

    def test_release_refused_when_a_newer_run_was_loaded_after_review(self) -> None:
        hold_file = Path(tempfile.mkdtemp()) / "publish_hold.json"
        report = fss.ScreenReport(
            run_id="RUN_H", products_checked=46,
            findings=[fss.Finding("626", "D100", MONTHS[0], fss.CHECK_DIP, 1.0, 5.0, 0.2, "d", 500_000.0)],
        )
        fss.place_hold(hold_file, report, Path("review.md"))
        code, published, text = self._main(hold_file, release="RUN_H", newer=["RUN_LATER"])
        self.assertEqual((code, published), (4, False))
        self.assertIn("RUN_LATER", text)
        self.assertIsNotNone(fss.open_hold(hold_file))

    def test_no_hold_publishes_normally(self) -> None:
        code, published, _ = self._main(Path(tempfile.mkdtemp()) / "none.json")
        self.assertEqual((code, published), (0, True))


class TestCli(unittest.TestCase):
    SPIKE = [100, 100, 100, 100, 100, 400] + [100] * 6
    CLEAN = [100] * 12

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())

    def _args(self, **kw) -> Namespace:
        base = dict(run_id="RUN_X", forecast_table="prod", watchlist=str(cli.DEFAULT_WATCHLIST),
                    output_dir=str(self.tmp / "out"), hold_file=str(self.tmp / "publish_hold.json"),
                    policy="hold")
        base.update(kw)
        return Namespace(**base)

    def _loader(self, vals):
        def load(run_id, forecast_table, watchlist):
            product = watchlist.products[0]
            current = pd.DataFrame(
                {
                    "product_code": product.product_code,
                    "bu_code": product.bu_code,
                    "forecast_month": MONTHS,
                    "model_type": "BLEND",
                    "recommended_model": False,
                    "forecast_value": vals,
                }
            )
            actuals = pd.DataFrame(
                {"product_code": product.product_code, "bu_code": product.bu_code,
                 "month_start": HISTORY, "actuals": 100.0}
            )
            return current, pd.DataFrame(), actuals, pd.DataFrame()
        return load

    def _run(self, args, loader):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code, report = cli.run_screen(args, loader=loader)
        return code, report, buf.getvalue()

    def test_hold_on_findings_writes_review_and_hold(self) -> None:
        code, report, text = self._run(self._args(), self._loader(self.SPIKE))
        self.assertEqual(code, fss.EXIT_HELD)
        self.assertIn("[GATE] forecast_spike_screen HOLD", text)
        review = (self.tmp / "out" / "review.md").read_text(encoding="utf-8")
        self.assertIn("--release-spike-hold RUN_X", review)
        hold = fss.open_hold(self.tmp / "publish_hold.json")
        self.assertEqual(hold["run_id"], "RUN_X")
        self.assertEqual(len(hold["products_flagged"]), 1)
        self.assertFalse((self.tmp / "out" / "findings.csv").exists())
        # the other 45 watch-list products had no rows in this stubbed run
        self.assertEqual(len(report.missing_products), 45)

    def test_clean_run_publishes_and_retires_an_older_hold(self) -> None:
        self._run(self._args(run_id="RUN_OLD"), self._loader(self.SPIKE))
        code, _, text = self._run(self._args(run_id="RUN_NEW"), self._loader(self.CLEAN))
        self.assertEqual(code, 0)
        self.assertNotIn("[GATE]", text)
        self.assertIn("RUN_OLD retired", text)
        self.assertIsNone(fss.open_hold(self.tmp / "publish_hold.json"))

    def test_warn_exits_zero_and_places_no_hold(self) -> None:
        code, _, text = self._run(self._args(policy="warn"), self._loader(self.SPIKE))
        self.assertEqual(code, 0)
        self.assertIn("[spike-screen] WARN", text)
        # the publish went ahead, so nothing may mark the run as a gate breach
        self.assertNotIn("[GATE]", text)
        self.assertIsNone(fss.read_hold(self.tmp / "publish_hold.json"))

    def test_screen_error_holds_under_hold_and_passes_under_warn(self) -> None:
        def broken(*_a):
            raise LookupError("no rows")

        code, _, text = self._run(self._args(policy="warn"), broken)
        self.assertEqual(code, 0)
        self.assertIn("[spike-screen] ERROR", text)
        self.assertNotIn("[GATE]", text)
        self.assertIsNone(fss.read_hold(self.tmp / "publish_hold.json"))

        code, _, text = self._run(self._args(), broken)
        self.assertEqual(code, fss.EXIT_HELD)
        self.assertIn("[GATE] forecast_spike_screen ERROR", text)
        hold = fss.open_hold(self.tmp / "publish_hold.json")
        self.assertIn("no rows", hold["error"])
        self.assertIn("could not run", fss.hold_banner(hold, ""))

    def test_policy_off_skips(self) -> None:
        code, report, text = self._run(self._args(policy="off"), self._loader(self.SPIKE))
        self.assertEqual((code, report), (0, None))
        self.assertNotIn("[GATE]", text)


if __name__ == "__main__":
    unittest.main()
