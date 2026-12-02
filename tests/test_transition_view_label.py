"""TDD integration tests for the transition_label column in vw_forecast_upload_monthly.

These tests verify that the view correctly joins product_transition_map
and produces the expected label for each transition status.

RED phase: these tests are written BEFORE the view is modified.
They should FAIL until the SQL migration is applied.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

if not (BASE / ".local" / "sql_connection.json").exists():
    # Live-database integration test: needs this checkout's SQL connection file.
    raise unittest.SkipTest("live-database test: no .local/sql_connection.json in this checkout")

from src.demand_forecast.config import load_sql_defaults  # noqa: E402


def _connect():
    import pyodbc

    cfg = load_sql_defaults()
    return pyodbc.connect(
        f"Driver={{{cfg.driver}}};Server={cfg.server};"
        f"Database={cfg.database};Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=False,
    )


class TestTransitionLabelColumnExists(unittest.TestCase):
    """The view must have a transition_label column as its rightmost column."""

    def test_transition_label_is_last_column(self):
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT COLUMN_NAME
                FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = 'dbo'
                  AND TABLE_NAME = 'vw_forecast_upload_monthly'
                ORDER BY ORDINAL_POSITION
                """
            )
            columns = [row[0] for row in cur.fetchall()]
        finally:
            conn.close()

        self.assertIn("transition_label", columns, "Column 'transition_label' must exist in the view")
        # transition_label sits at the right edge of the view, immediately followed by
        # forecast_confidence_note; the WAPE-confidence columns (2026-09-14) are
        # appended after the note, so "last" is no longer asserted.
        self.assertIn("forecast_confidence_note", columns)
        self.assertEqual(
            columns.index("forecast_confidence_note"),
            columns.index("transition_label") + 1,
            "forecast_confidence_note must directly follow transition_label",
        )


class TestTransitionLabelValues(unittest.TestCase):
    """Test that the label reflects the correct transition status."""

    def test_product_not_in_transition_map_has_null_label(self):
        """Products with no transition mapping should have NULL label."""
        conn = _connect()
        try:
            cur = conn.cursor()
            # Product '204' is a standard product never in the transition map
            cur.execute(
                """
                SELECT TOP 1 transition_label
                FROM dbo.vw_forecast_upload_monthly
                WHERE product_code = N'204' AND bu_code = N'D100'
                """
            )
            row = cur.fetchone()
        finally:
            conn.close()

        if row is None:
            self.skipTest("Product 204:D100 not found in view — no forecast data loaded")
        self.assertIsNone(row[0], "Non-transition product should have NULL transition_label")

    def test_blending_product_shows_legacy_info(self):
        """Products with status='blending' should show 'Blended with <legacy>'."""
        conn = _connect()
        try:
            cur = conn.cursor()
            # Find any product currently in 'blending' status
            cur.execute(
                """
                SELECT TOP 1 ptm.new_product_code, ptm.new_bu_code,
                       ptm.legacy_product_code, ptm.legacy_bu_code
                FROM dbo.product_transition_map ptm
                WHERE ptm.transition_status = N'blending'
                """
            )
            blending_row = cur.fetchone()
        finally:
            conn.close()

        if blending_row is None:
            self.skipTest("No products with status='blending' in transition map")

        new_prod, new_bu, legacy_prod, legacy_bu = blending_row

        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT TOP 1 transition_label
                FROM dbo.vw_forecast_upload_monthly
                WHERE product_code = ? AND bu_code = ?
                """,
                new_prod,
                new_bu,
            )
            row = cur.fetchone()
        finally:
            conn.close()

        if row is None:
            self.skipTest(f"Product {new_prod}:{new_bu} not found in view — no forecast data")

        label = row[0]
        self.assertIsNotNone(label, "Blending product must have a non-NULL transition_label")
        self.assertTrue(
            label.startswith("Blended with "),
            f"Expected label to start with 'Blended with ', got: {label!r}",
        )
        self.assertIn(
            legacy_prod,
            label,
            f"Label should contain legacy product code '{legacy_prod}', got: {label!r}",
        )

    def test_graduated_product_shows_own_history(self):
        """Products with status='graduated' should show 'Own history (graduated)'."""
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT TOP 1 ptm.new_product_code, ptm.new_bu_code
                FROM dbo.product_transition_map ptm
                WHERE ptm.transition_status = N'graduated'
                """
            )
            grad_row = cur.fetchone()
        finally:
            conn.close()

        if grad_row is None:
            self.skipTest("No products with status='graduated' in transition map")

        new_prod, new_bu = grad_row

        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT TOP 1 transition_label
                FROM dbo.vw_forecast_upload_monthly
                WHERE product_code = ? AND bu_code = ?
                """,
                new_prod,
                new_bu,
            )
            row = cur.fetchone()
        finally:
            conn.close()

        if row is None:
            self.skipTest(f"Product {new_prod}:{new_bu} not found in view — no forecast data")

        self.assertEqual(
            row[0],
            "Own history (graduated)",
            f"Graduated product should show 'Own history (graduated)', got: {row[0]!r}",
        )

    def test_blending_many_to_one_shows_all_legacy(self):
        """Products with multiple legacy mappings should list all of them."""
        conn = _connect()
        try:
            cur = conn.cursor()
            # Find a new product with >1 legacy mapping
            cur.execute(
                """
                SELECT new_product_code, new_bu_code, COUNT(*) as cnt
                FROM dbo.product_transition_map
                WHERE transition_status = N'blending'
                GROUP BY new_product_code, new_bu_code
                HAVING COUNT(*) > 1
                """
            )
            multi_row = cur.fetchone()
        finally:
            conn.close()

        if multi_row is None:
            self.skipTest("No many-to-1 blending products found in transition map")

        new_prod, new_bu, cnt = multi_row

        conn = _connect()
        try:
            cur = conn.cursor()
            # Get all legacy codes for this product
            cur.execute(
                """
                SELECT legacy_product_code
                FROM dbo.product_transition_map
                WHERE new_product_code = ? AND new_bu_code = ?
                  AND transition_status = N'blending'
                """,
                new_prod,
                new_bu,
            )
            legacy_codes = [row[0] for row in cur.fetchall()]

            cur.execute(
                """
                SELECT TOP 1 transition_label
                FROM dbo.vw_forecast_upload_monthly
                WHERE product_code = ? AND bu_code = ?
                """,
                new_prod,
                new_bu,
            )
            row = cur.fetchone()
        finally:
            conn.close()

        if row is None:
            self.skipTest(f"Product {new_prod}:{new_bu} not found in view")

        label = row[0]
        for lc in legacy_codes:
            self.assertIn(lc, label, f"Label should contain legacy code '{lc}', got: {label!r}")


if __name__ == "__main__":
    unittest.main()
