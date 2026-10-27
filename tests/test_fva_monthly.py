"""Pure-function tests for the FVA monthly builder (no DB access)."""

from __future__ import annotations

import unittest
from datetime import date

import scripts.analysis.build_fva_monthly as fva


class TestMonthAndLagParsing(unittest.TestCase):
    def test_parse_months_range(self):
        months = fva.parse_months("2026-01..2026-06", today=date(2026, 7, 5))
        self.assertEqual(months[0], date(2026, 1, 1))
        self.assertEqual(months[-1], date(2026, 6, 1))
        self.assertEqual(len(months), 6)

    def test_parse_months_default_is_last_closed_month(self):
        self.assertEqual(fva.parse_months(None, today=date(2026, 7, 5)), [date(2026, 6, 1)])

    def test_parse_months_comma_list(self):
        months = fva.parse_months("2026-03,2026-01", today=date(2026, 7, 5))
        self.assertEqual(months, [date(2026, 1, 1), date(2026, 3, 1)])

    def test_parse_months_rejects_open_month(self):
        with self.assertRaises(ValueError):
            fva.parse_months("2026-07", today=date(2026, 7, 5))

    def test_parse_lags(self):
        self.assertEqual(fva.parse_lags("1,3"), [1, 3])
        self.assertEqual(fva.parse_lags("3, 1, 1"), [1, 3])
        with self.assertRaises(ValueError):
            fva.parse_lags("-1")


class TestRunSelection(unittest.TestCase):
    def test_parse_run_date_formats(self):
        self.assertEqual(fva.parse_run_date("RUN_20260601_130917Z"), date(2026, 6, 1))
        self.assertEqual(fva.parse_run_date("20260202T191450424325Z"), date(2026, 2, 2))
        self.assertEqual(fva.parse_run_date("RUN_20260302_STITCHED_MAR_REFRESH"), date(2026, 3, 2))
        self.assertIsNone(fva.parse_run_date("SHADOW_SFHAZARD_20260201"))

    def test_non_production_runs_excluded(self):
        self.assertTrue(fva.is_production_run("RUN_20260601_130917Z"))
        self.assertTrue(fva.is_production_run("RUN_20260302_STITCHED_MAR_REFRESH"))
        self.assertFalse(fva.is_production_run("SHADOW_SFHAZARD_20260201"))
        self.assertFalse(fva.is_production_run("OPT1_V4_DEV4_POSTFIX_20260101"))
        self.assertFalse(fva.is_production_run("RUN_20260504_202704Z_DEV_RECOVERY_TEST"))
        self.assertFalse(fva.is_production_run("RUN_20260309_D300_DOLLAR_VALIDATION"))

    def test_select_run_picks_latest_in_cutoff_month(self):
        candidates = [
            ("RUN_A", date(2026, 5, 2)),
            ("RUN_B", date(2026, 5, 20)),
            ("RUN_C", date(2026, 4, 15)),
        ]
        # target June, lag 1 -> cutoff month May -> latest May run
        self.assertEqual(fva.select_run(candidates, date(2026, 5, 1)), "RUN_B")

    def test_select_run_falls_back_to_latest_before_cutoff_end(self):
        candidates = [
            ("RUN_A", date(2026, 5, 2)),
            ("RUN_B", date(2026, 5, 20)),
        ]
        # cutoff month June has no run -> latest run before end of June
        self.assertEqual(fva.select_run(candidates, date(2026, 6, 1)), "RUN_B")

    def test_select_run_ignores_future_runs_and_handles_empty(self):
        candidates = [("RUN_LATER", date(2026, 7, 3))]
        self.assertIsNone(fva.select_run(candidates, date(2026, 6, 1)))
        self.assertIsNone(fva.select_run([], date(2026, 6, 1)))

    def test_select_run_same_day_tie_breaks_on_run_id_desc(self):
        candidates = [
            ("RUN_20260501_122432Z", date(2026, 5, 1)),
            ("RUN_20260501_195725Z", date(2026, 5, 1)),
        ]
        self.assertEqual(fva.select_run(candidates, date(2026, 5, 1)), "RUN_20260501_195725Z")


class TestRowAssembly(unittest.TestCase):
    def _one_sku_frame(self, stats=12.0, marketing=15.0, actual=10.0, naive=11.0):
        key = ("224", "D100")
        return fva.assemble_fva_rows(
            target_month=date(2026, 6, 1),
            lag_months=1,
            stats_map={key: (stats, "RUN_20260501_195725Z")},
            marketing_map={key: marketing},
            actual_map={key: actual},
            naive_map={key: naive},
            marketing_snapshot=date(2026, 5, 1),
        )

    def test_signed_error_direction_positive_means_over_forecast(self):
        df = self._one_sku_frame(stats=12.0, actual=10.0)
        stats_row = df[df["forecaster"] == "stats"].iloc[0]
        self.assertAlmostEqual(stats_row["signed_error"], 2.0)
        self.assertAlmostEqual(stats_row["abs_error"], 2.0)
        marketing_row = df[df["forecaster"] == "marketing"].iloc[0]
        self.assertAlmostEqual(marketing_row["signed_error"], 5.0)

    def test_fva_vs_naive_sign_convention(self):
        # naive abs err = |11-10| = 1; stats abs err = 2 -> stats fva = 1 - 2 = -1 (destroys value)
        # marketing abs err = 5 -> fva = -4; a better-than-naive forecaster gets positive fva
        df = self._one_sku_frame(stats=12.0, marketing=10.5, actual=10.0, naive=11.0)
        stats_row = df[df["forecaster"] == "stats"].iloc[0]
        marketing_row = df[df["forecaster"] == "marketing"].iloc[0]
        naive_row = df[df["forecaster"] == "naive"].iloc[0]
        self.assertAlmostEqual(stats_row["fva_vs_naive"], -1.0)
        self.assertAlmostEqual(marketing_row["fva_vs_naive"], 0.5)  # 1.0 - 0.5 -> adds value
        self.assertTrue(naive_row.isna()["fva_vs_naive"])

    def test_source_refs(self):
        df = self._one_sku_frame()
        refs = dict(zip(df["forecaster"], df["source_ref"], strict=True))
        self.assertEqual(refs["stats"], "RUN_20260501_195725Z")
        self.assertEqual(refs["marketing"], "2026-05")
        self.assertEqual(refs["naive"], "sn-12")

    def test_missing_marketing_snapshot_yields_null_forecast_row(self):
        key = ("224", "D100")
        df = fva.assemble_fva_rows(
            target_month=date(2026, 1, 1),
            lag_months=1,
            stats_map={key: (12.0, "RUN_X")},
            marketing_map={},  # snapshot missing entirely - real scope gap
            actual_map={key: 10.0},
            naive_map={key: 11.0},
            marketing_snapshot=date(2025, 12, 1),
        )
        marketing_row = df[df["forecaster"] == "marketing"].iloc[0]
        self.assertTrue(marketing_row["forecast_value"] is None or marketing_row.isna()["forecast_value"])
        self.assertTrue(marketing_row.isna()["signed_error"])
        self.assertTrue(marketing_row.isna()["abs_error"])
        self.assertTrue(marketing_row.isna()["fva_vs_naive"])
        # actual still recorded on the NULL-forecast row
        self.assertAlmostEqual(marketing_row["actual"], 10.0)

    def test_universe_is_union_and_one_naive_row_per_lag(self):
        stats_only = ("626", "D100")
        marketing_only = ("Preva", "D200")
        df = fva.assemble_fva_rows(
            target_month=date(2026, 6, 1),
            lag_months=3,
            stats_map={stats_only: (5.0, "RUN_X")},
            marketing_map={marketing_only: 7.0},
            actual_map={stats_only: 4.0, marketing_only: 8.0},
            naive_map={stats_only: 6.0},
            marketing_snapshot=date(2026, 3, 1),
        )
        self.assertEqual(len(df), 6)  # 2 SKUs x 3 forecasters
        naive_rows = df[df["forecaster"] == "naive"]
        self.assertEqual(len(naive_rows), 2)
        # SKU without an M-12 actual gets a NULL naive forecast
        preva_naive = naive_rows[naive_rows["product_code"] == "Preva"].iloc[0]
        self.assertTrue(preva_naive.isna()["forecast_value"])

    def test_null_actual_yields_null_errors(self):
        key = ("NEW1", "D300")
        df = fva.assemble_fva_rows(
            target_month=date(2026, 6, 1),
            lag_months=1,
            stats_map={key: (5.0, "RUN_X")},
            marketing_map={},
            actual_map={},
            naive_map={},
            marketing_snapshot=date(2026, 5, 1),
        )
        stats_row = df[df["forecaster"] == "stats"].iloc[0]
        self.assertTrue(stats_row.isna()["signed_error"])
        self.assertTrue(stats_row.isna()["abs_error"])


class TestStatsMapLagSelection(unittest.TestCase):
    def test_per_sku_pick_latest_run_in_cutoff_month(self):
        run_dates = {
            "RUN_20260501_122432Z": date(2026, 5, 1),
            "RUN_20260506_130602Z": date(2026, 5, 6),
            "RUN_20260601_130917Z": date(2026, 6, 1),
            "SHADOW_SFHAZARD_20260501": date(2026, 5, 1),
        }
        rows = [
            ("224", "D100", "RUN_20260501_122432Z", 40.0, None),
            ("224", "D100", "RUN_20260506_130602Z", 42.0, None),
            ("224", "D100", "RUN_20260601_130917Z", 44.0, None),  # after cutoff -> ignored
            ("224", "D100", "SHADOW_SFHAZARD_20260501", 99.0, None),  # non-prod -> ignored
        ]
        result = fva.build_stats_map(rows, run_dates, cutoff_month=date(2026, 5, 1), canon_map={})
        self.assertEqual(result[("224", "D100")], (42.0, "RUN_20260506_130602Z"))

    def test_fallback_to_prior_month_run_per_sku(self):
        run_dates = {"RUN_20260414_121234Z": date(2026, 4, 14)}
        rows = [("QC1", "D100", "RUN_20260414_121234Z", 13.0, None)]
        result = fva.build_stats_map(rows, run_dates, cutoff_month=date(2026, 5, 1), canon_map={})
        self.assertEqual(result[("QC1", "D100")], (13.0, "RUN_20260414_121234Z"))

    def test_no_eligible_run_leaves_sku_out_of_stats_map(self):
        run_dates = {"RUN_20260601_130917Z": date(2026, 6, 1)}
        rows = [("224", "D100", "RUN_20260601_130917Z", 44.0, None)]
        result = fva.build_stats_map(rows, run_dates, cutoff_month=date(2026, 5, 1), canon_map={})
        self.assertEqual(result, {})

    def test_canonical_casing_and_division_fold(self):
        run_dates = {"RUN_20260501_122432Z": date(2026, 5, 1)}
        rows = [
            ("CASEWORK", "D100", "RUN_20260501_122432Z", 3.0, None),
            ("9A599001", "Division", "RUN_20260501_122432Z", 2.0, None),
        ]
        canon = {"casework": "Casework"}
        result = fva.build_stats_map(rows, run_dates, cutoff_month=date(2026, 5, 1), canon_map=canon)
        self.assertIn(("Casework", "D100"), result)
        self.assertIn(("9A599001", "D200"), result)


class TestSummarize(unittest.TestCase):
    def test_wape_bias_and_fva_share(self):
        key_a = ("224", "D100")
        key_b = ("225", "D100")
        df = fva.assemble_fva_rows(
            target_month=date(2026, 6, 1),
            lag_months=1,
            stats_map={key_a: (12.0, "R"), key_b: (8.0, "R")},
            marketing_map={key_a: 15.0, key_b: 5.0},
            actual_map={key_a: 10.0, key_b: 10.0},
            naive_map={key_a: 11.0, key_b: 9.0},
            marketing_snapshot=date(2026, 5, 1),
        )
        summary = fva.summarize(df)
        stats = summary[(summary["forecaster"] == "stats") & (summary["group"] == "D100")].iloc[0]
        # stats: errors +2 and -2 on total actual 20 -> WAPE 20%, bias 0%
        self.assertAlmostEqual(stats["wape_pct"], 20.0)
        self.assertAlmostEqual(stats["bias_pct"], 0.0)
        # naive abs errors are 1 per SKU; stats abs errors are 2 -> fva negative for both
        self.assertAlmostEqual(stats["fva_pos_share_pct"], 0.0)
        marketing = summary[(summary["forecaster"] == "marketing") & (summary["group"] == "D100")].iloc[0]
        # marketing: +5 and -5 -> WAPE 50%, bias 0%
        self.assertAlmostEqual(marketing["wape_pct"], 50.0)




class _RecordingCursor:
    """Fake cursor: records SQL + params, answers COUNT(*) from a canned table."""

    def __init__(self, counts):
        self.counts = counts
        self.calls = []
        self._last = None

    def execute(self, sql, *params):
        self.calls.append((sql, params))
        self._last = self.counts.get(params, 0)

    def fetchone(self):
        return (self._last,)


class TestExistingPairCountsGradedOnly(unittest.TestCase):
    """The idempotent skip must count only GRADED stats rows (actual AND abs_error present).

    A block written before the month's actuals landed, or holding only marketing-side
    placeholders (stats forecast/abs_error NULL), must NOT count as existing, so the next
    run rebuilds it automatically (Codex HIL findings, 2026-09-14).
    """

    def test_predicate_requires_stats_actual_and_abs_error(self):
        cur = _RecordingCursor({(date(2026, 8, 1), 1): 0})
        counts = fva.existing_pair_counts(cur, [date(2026, 8, 1)], [1])
        self.assertEqual(counts, {(date(2026, 8, 1), 1): 0})
        sql, params = cur.calls[0]
        self.assertIn("forecaster = 'stats'", sql)
        self.assertIn("actual IS NOT NULL", sql)
        self.assertIn("abs_error IS NOT NULL", sql)
        self.assertEqual(params, (date(2026, 8, 1), 1))

    def test_placeholder_block_is_rebuilt_once_graded_rows_exist(self):
        # Simulates: first run (no forecast yet) -> 0 graded -> not skipped; later run
        # after the forecast/actuals exist -> graded rows -> skipped unless --rebuild.
        month, lag = date(2026, 8, 1), 1
        before = fva.existing_pair_counts(_RecordingCursor({(month, lag): 0}), [month], [lag])
        after = fva.existing_pair_counts(_RecordingCursor({(month, lag): 240}), [month], [lag])
        self.assertEqual(before[(month, lag)], 0)   # placeholder-only block -> rebuild
        self.assertGreater(after[(month, lag)], 0)  # graded block -> idempotent skip


if __name__ == "__main__":
    unittest.main()


class TestDollarModeGrading(unittest.TestCase):
    """Dollar-mode SKUs (casework, kennels) are graded in dollars since 2026-10-01:
    marketing comes from forecast_dollars, and every row carries measure='dollars'
    so readers never add dollars to units."""

    ART = ("Artizan Casework", "D200")
    TABLE = ("224", "D100")

    def _build(self, dollars_map):
        from unittest import mock

        uom = {self.ART: "dollars", self.TABLE: "quantity"}
        patches = {
            "fetch_stats_rows": mock.Mock(return_value=[]),
            "build_stats_map": mock.Mock(
                return_value={self.ART: (900_000.0, "RUN_A"), self.TABLE: (40.0, "RUN_A")}
            ),
            # quantity map reads dollar SKUs as 0 (forecast_quantity is 0 for them)
            "fetch_marketing_map": mock.Mock(
                return_value=({self.ART: 0.0, self.TABLE: 35.0}, {"mapped_rows": 2, "unmapped_rows": 0})
            ),
            "fetch_actuals_map": mock.Mock(return_value={self.ART: 1_000_000.0, self.TABLE: 50.0}),
            "fetch_marketing_dollars_map": mock.Mock(return_value=dollars_map),
        }
        with mock.patch.multiple(fva, **patches):
            return fva.build_month_lag(None, date(2026, 9, 1), 1, {}, {}, {}, uom)

    def test_dollar_sku_uses_marketing_dollars_and_is_tagged(self):
        df, cov = self._build({self.ART: 1_100_000.0})
        art = df[df["product_code"] == "Artizan Casework"].set_index("forecaster")
        self.assertEqual(set(art["measure"]), {"dollars"})
        self.assertEqual(art.loc["marketing", "forecast_value"], 1_100_000.0)
        self.assertEqual(art.loc["stats", "abs_error"], 100_000.0)
        table = df[df["product_code"] == "224"]
        self.assertEqual(set(table["measure"]), {"units"})
        self.assertEqual(table.set_index("forecaster").loc["marketing", "forecast_value"], 35.0)
        self.assertEqual(cov["dollar_mode_skus_graded"], 1)

    def test_missing_marketing_dollars_is_a_null_row_not_zero(self):
        df, _ = self._build({})
        art = df[df["product_code"] == "Artizan Casework"].set_index("forecaster")
        self.assertTrue(art.loc["marketing", "forecast_value"] != art.loc["marketing", "forecast_value"])  # NaN

    def test_summarize_never_pools_dollars_with_units(self):
        df, _ = self._build({self.ART: 1_100_000.0})
        groups = set(fva.summarize(df)["group"])
        self.assertIn("D200 ($)", groups)
        self.assertIn("D100", groups)
        self.assertNotIn("D200", groups)

    def test_measure_for_defaults_to_units(self):
        self.assertEqual(fva.measure_for(("X", "D100"), {}), "units")
        self.assertEqual(fva.measure_for(("X", "D100"), {("X", "D100"): "dollars"}), "dollars")


class _RowsCursor:
    def __init__(self, rows):
        self.rows = rows

    def execute(self, *args):
        pass

    def fetchall(self):
        return list(self.rows)


class TestLocationDuplicates(unittest.TestCase):
    ALIAS = {("ITEM_CMWS", "D300"): "CMWS"}
    CANON: dict = {}

    def test_vet_member_under_loc_and_total_counted_once(self):
        cur = _RowsCursor([("ITEM_CMWS", "D300", "LOC1080", 10.5), ("ITEM_CMWS", "D300", "Location", 10.5)])
        qty, cov = fva.fetch_marketing_map(cur, date(2026, 9, 1), date(2026, 8, 1), self.ALIAS, self.CANON)
        self.assertEqual(qty[("CMWS", "D300")], 10.5)
        self.assertEqual(cov["mapped_rows"], 1)
        dollars = fva.fetch_marketing_dollars_map(cur, date(2026, 9, 1), date(2026, 8, 1), self.ALIAS, self.CANON)
        self.assertEqual(dollars[("CMWS", "D300")], 10.5)

    def test_loc_only_member_kept(self):
        rows = [("ITEM_CMWS", "D300", "LOC1080", 4.0)]
        self.assertEqual(fva.drop_location_child_duplicates(rows), rows)

    def test_casework_location_split_untouched(self):
        rows = [("TOTAL CASEWORK", "D200", "LOC1020", 1.0), ("TOTAL CASEWORK", "D200", "LOC1080", 2.0),
                ("TOTAL CASEWORK", "D200", "Location", 3.0)]
        self.assertEqual(fva.drop_location_child_duplicates(rows), rows)
        dollars = fva.fetch_marketing_dollars_map(_RowsCursor(rows), date(2026, 9, 1), date(2026, 8, 1), {}, self.CANON)
        self.assertEqual(dollars, {("ARTIZAN CASEWORK", "D200"): 1.0, ("SYNTHESIS CASEWORK", "D200"): 2.0})
