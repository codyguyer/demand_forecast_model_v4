"""Executable checks for the WAPE-based confidence tier (vw_forecast_confidence_recent).

Two layers:

* ``TestConfidenceMigrationContract`` - text contracts on the Postgres migration and
  the T-SQL blueprint (no DB): bands, window rule, fallback wording, appended columns.
* ``TestConfidenceTierSqlBoundaries`` - runs the EXACT ``vw_forecast_confidence_recent``
  SQL from the migration against an inline VALUES fixture standing in for
  ``fact_forecast_fva_monthly``. Read-only (SELECT only; no objects created), needs the
  Postgres backend to be reachable - skipped otherwise. Covers the 25/50/100 boundaries
  (exact + just above), 0/1/2/3 graded months, a gap inside the window, the Dec->Feb
  year rollover, zero actuals, and that excluded SKUs return NO row (the upload view's
  LEFT JOIN turns that into 'Not graded').
"""
from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

MIGRATION = BASE / "db_architecture" / "sql_migrations" / "20260914_forecast_confidence_wape.sql"
ROLLBACK = BASE / "db_architecture" / "sql_migrations" / "20260914_forecast_confidence_wape.rollback.sql"
SETUP = BASE / "db_architecture" / "sql_server_setup.sql"


def _small_view_sql(text: str) -> str:
    """The body of vw_forecast_confidence_recent (SELECT ... ;) from the migration text."""
    m = re.search(
        r"CREATE OR REPLACE VIEW vw_forecast_confidence_recent AS\n(.*?);\n",
        text,
        flags=re.S,
    )
    assert m, "vw_forecast_confidence_recent not found in migration"
    return m.group(1)


class TestConfidenceMigrationContract(unittest.TestCase):
    def test_migration_declares_bands_window_and_fallback(self) -> None:
        text = MIGRATION.read_text(encoding="utf-8")
        small = _small_view_sql(text)
        self.assertIn("forecaster = 'stats' AND lag_months = 1", small)
        self.assertIn("(MAX(target_month) - INTERVAL '2 months')::date AS window_start", small)
        self.assertIn("a.graded_months < 2 OR a.actual_abs_sum <= 0 THEN 'Not graded'", small)
        for band in ("<= 0.25 THEN 'High'", "<= 0.50 THEN 'Moderate'", "<= 1.00 THEN 'Low'", "ELSE 'Very low'"):
            self.assertIn(band, small)
        # upload view: note keeps its slot, new columns appended after it, fallback wording
        self.assertIn("LEFT JOIN vw_forecast_confidence_recent cr", text)
        self.assertIn("'Not yet graded - '", text)
        self.assertIn("' (history-based)'", text)
        self.assertNotIn("'% over last", text)  # literal % would be doubled by the psycopg2 adapter
        self.assertIn("chr(37), ' over last 3 closed months ('", text)
        note_at = text.index("END AS forecast_confidence_note")
        for col in (
            "AS forecast_confidence_tier",
            "AS forecast_confidence_wape",
            "AS forecast_confidence_window_start",
            "AS forecast_confidence_window_end",
            "AS confidence_history_months",
        ):
            self.assertGreater(text.index(col), note_at, col)
        self.assertLess(text.index("AS forecast_confidence_tier"), text.index("AS forecast_confidence_wape"))

    def test_rollback_keeps_appended_columns_as_typed_nulls(self) -> None:
        text = ROLLBACK.read_text(encoding="utf-8")
        self.assertIn("NULL::text AS forecast_confidence_tier", text)
        self.assertIn("NULL::double precision AS forecast_confidence_wape", text)
        self.assertIn("NULL::date AS forecast_confidence_window_start", text)
        self.assertIn("NULL::date AS forecast_confidence_window_end", text)
        self.assertIn("NULL::integer AS confidence_history_months", text)
        self.assertIn("' months - '", text)  # original note expression restored
        self.assertTrue(text.rstrip().endswith("DROP VIEW IF EXISTS vw_forecast_confidence_recent;"))
        self.assertLess(text.index("CREATE OR REPLACE VIEW vw_forecast_upload_monthly"), text.index("DROP VIEW"))

    def test_tsql_blueprint_mirrors_the_postgres_logic(self) -> None:
        text = SETUP.read_text(encoding="utf-8")
        self.assertIn("CREATE OR ALTER VIEW dbo.vw_forecast_confidence_recent", text)
        self.assertIn("DATEADD(MONTH, -2, MAX(target_month)) AS window_start", text)
        for band in ("<= 0.25 THEN N'High'", "<= 0.50 THEN N'Moderate'", "<= 1.00 THEN N'Low'", "ELSE N'Very low'"):
            self.assertIn(band, text)
        self.assertIn("LEFT JOIN dbo.vw_forecast_confidence_recent cr", text)
        self.assertIn("N'Not yet graded - '", text)
        # dependency order on a clean database: FVA table -> helper view -> upload view
        self.assertLess(
            text.index("CREATE TABLE dbo.fact_forecast_fva_monthly"),
            text.index("CREATE OR ALTER VIEW dbo.vw_forecast_confidence_recent"),
        )
        self.assertLess(
            text.index("CREATE OR ALTER VIEW dbo.vw_forecast_confidence_recent"),
            text.index("CREATE OR ALTER VIEW dbo.vw_forecast_upload_monthly"),
        )
        for col in ("AS forecast_confidence_tier", "AS forecast_confidence_wape", "AS confidence_history_months"):
            self.assertIn(col, text)


def _pg_connection():
    """Live Postgres connection or None (backend not postgres / unreachable)."""
    try:
        from src.demand_forecast.config import load_sql_defaults
        from src.demand_forecast.sql import connect, get_backend

        if get_backend() != "postgres":
            return None
        cfg = load_sql_defaults()
        return connect(cfg.server, cfg.database, cfg.driver)
    except Exception:  # noqa: BLE001 - any failure -> skip
        return None


# (product, bu, target_month, actual, abs_error) -- forecaster='stats', lag 1.
# Window anchors on the max target_month present (2027-02-01) -> Dec-2026..Feb-2027.
_FIXTURE = [
    # exact-boundary tiers, 3 graded months each (actual 100/month)
    ("HI_EXACT", "D1", "2026-12-01", 100, 25), ("HI_EXACT", "D1", "2027-01-01", 100, 25), ("HI_EXACT", "D1", "2027-02-01", 100, 25),
    ("MOD_JUST", "D1", "2026-12-01", 100, 25), ("MOD_JUST", "D1", "2027-01-01", 100, 25), ("MOD_JUST", "D1", "2027-02-01", 100, 25.03),
    ("MOD_EXACT", "D1", "2026-12-01", 100, 50), ("MOD_EXACT", "D1", "2027-01-01", 100, 50), ("MOD_EXACT", "D1", "2027-02-01", 100, 50),
    ("LOW_JUST", "D1", "2026-12-01", 100, 50), ("LOW_JUST", "D1", "2027-01-01", 100, 50), ("LOW_JUST", "D1", "2027-02-01", 100, 50.03),
    ("LOW_EXACT", "D1", "2026-12-01", 100, 100), ("LOW_EXACT", "D1", "2027-01-01", 100, 100), ("LOW_EXACT", "D1", "2027-02-01", 100, 100),
    ("VLOW_JUST", "D1", "2026-12-01", 100, 100), ("VLOW_JUST", "D1", "2027-01-01", 100, 100), ("VLOW_JUST", "D1", "2027-02-01", 100, 100.03),
    # month-count rules
    ("ONE_MONTH", "D1", "2027-02-01", 100, 10),
    ("TWO_MONTHS", "D1", "2027-01-01", 100, 10), ("TWO_MONTHS", "D1", "2027-02-01", 100, 10),
    ("GAP_MID", "D1", "2026-12-01", 100, 10), ("GAP_MID", "D1", "2027-02-01", 100, 90),   # Jan missing -> 2 months, wape 0.5
    ("OLD_ONLY", "D1", "2026-09-01", 100, 10), ("OLD_ONLY", "D1", "2026-10-01", 100, 10),  # outside window -> no row
    ("ZERO_ACT", "D1", "2026-12-01", 0, 5), ("ZERO_ACT", "D1", "2027-01-01", 0, 5), ("ZERO_ACT", "D1", "2027-02-01", 0, 5),
    # weighted (not averaged) WAPE: big month dominates -> 110/300
    ("WEIGHTED", "D1", "2026-12-01", 10, 10), ("WEIGHTED", "D1", "2027-01-01", 10, 0), ("WEIGHTED", "D1", "2027-02-01", 280, 100),
]


class TestConfidenceTierSqlBoundaries(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.conn = _pg_connection()
        if cls.conn is None:
            raise unittest.SkipTest("Postgres backend not configured/reachable")
        body = _small_view_sql(MIGRATION.read_text(encoding="utf-8"))
        values = ",\n".join(
            f"('{p}', '{b}', DATE '{m}', {a}::double precision, {e}::double precision)" for p, b, m, a, e in _FIXTURE
        )
        fixture = (
            "(SELECT product_code, bu_code, target_month, 1::smallint AS lag_months, 'stats'::text AS forecaster, "
            "actual, abs_error FROM (VALUES\n" + values + "\n) AS v(product_code, bu_code, target_month, actual, abs_error))"
            " AS fact_forecast_fva_monthly"
        )
        assert body.count("FROM fact_forecast_fva_monthly") == 1
        sql = body.replace("FROM fact_forecast_fva_monthly", "FROM " + fixture)
        cur = cls.conn.cursor()
        cur.execute(sql)
        cols = [d[0] for d in cur.description]
        cls.rows = {r[cols.index("product_code")]: dict(zip(cols, r, strict=True)) for r in cur.fetchall()}
        cls.conn.rollback()

    @classmethod
    def tearDownClass(cls) -> None:
        if getattr(cls, "conn", None) is not None:
            cls.conn.close()

    def _tier(self, code: str) -> str:
        return self.rows[code]["tier"]

    def test_exact_boundaries_are_inclusive_and_just_above_steps_down(self) -> None:
        self.assertEqual(self._tier("HI_EXACT"), "High")
        self.assertEqual(self._tier("MOD_JUST"), "Moderate")
        self.assertEqual(self._tier("MOD_EXACT"), "Moderate")
        self.assertEqual(self._tier("LOW_JUST"), "Low")
        self.assertEqual(self._tier("LOW_EXACT"), "Low")
        self.assertEqual(self._tier("VLOW_JUST"), "Very low")

    def test_window_anchors_on_latest_graded_month_across_year_rollover(self) -> None:
        row = self.rows["HI_EXACT"]
        self.assertEqual(str(row["window_start"]), "2026-12-01")
        self.assertEqual(str(row["window_end"]), "2027-02-01")
        self.assertEqual(row["graded_months"], 3)

    def test_month_count_rules(self) -> None:
        self.assertEqual(self._tier("ONE_MONTH"), "Not graded")
        self.assertIsNone(self.rows["ONE_MONTH"]["wape"])
        self.assertEqual(self._tier("TWO_MONTHS"), "High")
        self.assertEqual(self.rows["GAP_MID"]["graded_months"], 2)
        self.assertEqual(self._tier("GAP_MID"), "Moderate")
        self.assertAlmostEqual(float(self.rows["GAP_MID"]["wape"]), 0.5)
        self.assertNotIn("OLD_ONLY", self.rows)  # nothing inside the window -> no row at all

    def test_zero_actuals_are_not_graded(self) -> None:
        self.assertEqual(self._tier("ZERO_ACT"), "Not graded")
        self.assertIsNone(self.rows["ZERO_ACT"]["wape"])

    def test_wape_is_volume_weighted_not_averaged(self) -> None:
        self.assertAlmostEqual(float(self.rows["WEIGHTED"]["wape"]), 110 / 300)
        self.assertEqual(self._tier("WEIGHTED"), "Moderate")


if __name__ == "__main__":
    unittest.main()
