"""Trust layer WS-2: unit tests for src.demand_forecast.cycle (run_id -> cycle
resolution). Pure logic only; the SQL mirror vw_run_cycle_map is parity-checked
separately against a live backend."""

from __future__ import annotations

import sys
import unittest
from datetime import date
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.cycle import (  # noqa: E402
    add_months,
    canonical_run_for_cycle,
    cycle_month,
    cycle_of,
    is_production_run,
    month_floor,
    months_between,
    parse_run_date,
    published_preference_rank,
    select_run,
)


class TestDateHelpers(unittest.TestCase):
    def test_month_floor(self):
        self.assertEqual(month_floor(date(2026, 8, 24)), date(2026, 8, 1))

    def test_add_months_across_year(self):
        self.assertEqual(add_months(date(2026, 11, 1), 3), date(2027, 2, 1))
        self.assertEqual(add_months(date(2026, 1, 1), -2), date(2025, 11, 1))

    def test_months_between(self):
        self.assertEqual(months_between(date(2026, 8, 1), date(2026, 5, 1)), 3)
        self.assertEqual(months_between(date(2026, 1, 1), date(2026, 3, 1)), -2)


class TestParseRunDate(unittest.TestCase):
    def test_pipeline_era(self):
        self.assertEqual(parse_run_date("RUN_20260803_141530Z"), date(2026, 8, 3))

    def test_per_sku_era(self):
        # Jan/Feb-2026 per-SKU run-id format
        self.assertEqual(parse_run_date("20260115T093011123456Z"), date(2026, 1, 15))

    def test_invalid_ids(self):
        self.assertIsNone(parse_run_date(None))
        self.assertIsNone(parse_run_date(""))
        self.assertIsNone(parse_run_date("BASELINE_FREEZE"))
        self.assertIsNone(parse_run_date("RUN_2026"))  # too few digits
        self.assertIsNone(parse_run_date("RUN_20261341_000000Z"))  # month 13 invalid

    def test_cycle_of(self):
        self.assertEqual(cycle_of("RUN_20260803_141530Z"), "2026-08")
        self.assertIsNone(cycle_of("garbage"))

    def test_cycle_month_roundtrip(self):
        self.assertEqual(cycle_month("2026-08"), date(2026, 8, 1))
        with self.assertRaises(ValueError):
            cycle_month("2026-13")


class TestIsProductionRun(unittest.TestCase):
    def test_clean_run_is_production(self):
        self.assertTrue(is_production_run("RUN_20260803_141530Z"))

    def test_excluded_tokens_any_case(self):
        for rid in (
            "RUN_20260803_141530Z_SHADOW",
            "RUN_20260803_141530Z_opt1",
            "RUN_20260803_TEST",
            "RUN_20260803_dev",
            "RUN_20260803_VALIDATION",
            "RUN_20260803_OLDSET",
            "RUN_20260803_PGTEST",
        ):
            self.assertFalse(is_production_run(rid), rid)

    def test_unparseable_is_never_production(self):
        self.assertFalse(is_production_run("NOT_A_RUN"))
        self.assertFalse(is_production_run(None))


class TestSelectRun(unittest.TestCase):
    def test_in_month_run_wins_over_earlier(self):
        candidates = [
            ("RUN_20260610_000000Z", date(2026, 6, 10)),
            ("RUN_20260705_000000Z", date(2026, 7, 5)),
        ]
        self.assertEqual(select_run(candidates, date(2026, 7, 1)), "RUN_20260705_000000Z")

    def test_latest_in_month_wins(self):
        candidates = [
            ("RUN_20260705_000000Z", date(2026, 7, 5)),
            ("RUN_20260720_000000Z", date(2026, 7, 20)),
        ]
        self.assertEqual(select_run(candidates, date(2026, 7, 1)), "RUN_20260720_000000Z")

    def test_fallback_to_latest_earlier_run(self):
        candidates = [
            ("RUN_20260510_000000Z", date(2026, 5, 10)),
            ("RUN_20260610_000000Z", date(2026, 6, 10)),
        ]
        self.assertEqual(select_run(candidates, date(2026, 7, 1)), "RUN_20260610_000000Z")

    def test_future_runs_excluded(self):
        candidates = [("RUN_20260805_000000Z", date(2026, 8, 5))]
        self.assertIsNone(select_run(candidates, date(2026, 7, 1)))

    def test_same_day_tie_breaks_on_run_id_desc(self):
        candidates = [
            ("RUN_20260705_090000Z", date(2026, 7, 5)),
            ("RUN_20260705_150000Z", date(2026, 7, 5)),
        ]
        self.assertEqual(select_run(candidates, date(2026, 7, 1)), "RUN_20260705_150000Z")


class TestCanonicalRunForCycle(unittest.TestCase):
    RUN_DATES = {
        "RUN_20260705_000000Z": date(2026, 7, 5),
        "RUN_20260720_000000Z": date(2026, 7, 20),
        "RUN_20260725_000000Z_SHADOW": date(2026, 7, 25),
        "RUN_20260610_000000Z": date(2026, 6, 10),
    }

    def test_latest_production_in_month(self):
        self.assertEqual(
            canonical_run_for_cycle(self.RUN_DATES, "2026-07"), "RUN_20260720_000000Z"
        )

    def test_shadow_run_never_canonical(self):
        # the SHADOW run is later in the month but excluded
        self.assertNotEqual(
            canonical_run_for_cycle(self.RUN_DATES, "2026-07"),
            "RUN_20260725_000000Z_SHADOW",
        )

    def test_no_run_in_month_means_no_canon(self):
        self.assertIsNone(canonical_run_for_cycle(self.RUN_DATES, "2026-08"))


class TestPublishedPreference(unittest.TestCase):
    def test_blend_outranks_recommended(self):
        self.assertEqual(published_preference_rank("BLENDED_SOFTMAX", False), 0)
        self.assertEqual(published_preference_rank("SARIMAX", True), 1)
        self.assertEqual(published_preference_rank("ETS", False), 2)
        # sort ascending: blend row first, mirroring vw_forecast_upload_monthly
        rows = [("SARIMAX", True), ("BLENDED_SOFTMAX", False)]
        rows.sort(key=lambda r: published_preference_rank(*r))
        self.assertEqual(rows[0][0], "BLENDED_SOFTMAX")


if __name__ == "__main__":
    unittest.main()
