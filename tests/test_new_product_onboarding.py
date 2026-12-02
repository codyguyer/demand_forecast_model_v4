"""TDD integration tests for onboarding 2 new products into forecast v4.

Products onboarded:
- group_key 18606  / sku_list prod_18606       / D200 / Lights                 / Krista Beyke  / quantity / SF code 153964
- group_key 9A698001 / sku_list ITEM_9A698001  / D200 / Sterilizer Accessories / Mandy Schlater / quantity / no SF code

RED phase: these assertions FAIL before product_catalog_master.xlsx is updated
and the catalog/SF loaders are run. They go GREEN once master data is seeded.

The fourth class (TestForecastRowsForRunId) is parameterized on a run_id and
only runs once a run-id artifact file exists; it goes GREEN after the scoped
3-phase pipeline + INSERT-SELECT into fact_forecast_monthly.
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

NEW_PRODUCTS = {
    "18606": {
        "sku_list": "Prod_18606",
        "product_family": "Lights",
        "marketing_manager": "Krista Beyke",
    },
    "9A698001": {
        "sku_list": "ITEM_9A698001",
        "product_family": "Sterilizer Accessories",
        "marketing_manager": "Mandy Schlater",
    },
}
EXPECTED_BU = "D200"
EXPECTED_SF_FEATURE_MODE = "quantity"
SF_CODE_FOR_18606 = "153964"

RUN_ID_ARTIFACT = BASE / "outputs" / "new_product_onboarding_run_id.txt"


def _connect():
    import pyodbc

    cfg = load_sql_defaults()
    return pyodbc.connect(
        f"Driver={{{cfg.driver}}};Server={cfg.server};"
        f"Database={cfg.database};Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=False,
    )


class TestDimProductHasNewSkus(unittest.TestCase):
    """dbo.dim_product must contain both new SKUs as active D200 products."""

    def test_both_skus_present_with_expected_attributes(self):
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT product_code, business_unit_code, product_family,
                       marketing_manager, salesforce_feature_mode, sku_list,
                       forecast_status, is_active
                FROM dbo.dim_product
                WHERE product_code IN (N'18606', N'9A698001')
                """
            )
            rows = {r[0]: r for r in cur.fetchall()}
        finally:
            conn.close()

        for product_code, expected in NEW_PRODUCTS.items():
            with self.subTest(product_code=product_code):
                self.assertIn(
                    product_code, rows,
                    f"dim_product missing row for product_code={product_code}",
                )
                row = rows[product_code]
                self.assertEqual(row[1], EXPECTED_BU, "business_unit_code")
                self.assertEqual(row[2], expected["product_family"], "product_family")
                self.assertEqual(row[3], expected["marketing_manager"], "marketing_manager")
                self.assertEqual(
                    (row[4] or "").lower(), EXPECTED_SF_FEATURE_MODE,
                    "salesforce_feature_mode",
                )
                self.assertEqual(row[5], expected["sku_list"], "sku_list")
                self.assertEqual(row[6], "active", "forecast_status")
                self.assertEqual(int(row[7]), 1, "is_active")


class TestDimProductBuAttributesHasNewSkus(unittest.TestCase):
    """dbo.dim_product_bu_attributes must contain both new SKUs."""

    def test_both_skus_present_with_expected_attributes(self):
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT product_code, bu_code, sku_list, product_family,
                       marketing_manager, salesforce_feature_mode, forecast_status
                FROM dbo.dim_product_bu_attributes
                WHERE product_code IN (N'18606', N'9A698001')
                  AND bu_code = N'D200'
                """
            )
            rows = {r[0]: r for r in cur.fetchall()}
        finally:
            conn.close()

        for product_code, expected in NEW_PRODUCTS.items():
            with self.subTest(product_code=product_code):
                self.assertIn(
                    product_code, rows,
                    f"dim_product_bu_attributes missing row for product_code={product_code} bu_code=D200",
                )
                row = rows[product_code]
                self.assertEqual(row[1], EXPECTED_BU, "bu_code")
                self.assertEqual(row[2], expected["sku_list"], "sku_list")
                self.assertEqual(row[3], expected["product_family"], "product_family")
                self.assertEqual(row[4], expected["marketing_manager"], "marketing_manager")
                self.assertEqual(
                    (row[5] or "").lower(), EXPECTED_SF_FEATURE_MODE,
                    "salesforce_feature_mode",
                )
                self.assertEqual(row[6], "active", "forecast_status")


class TestSfReferenceHas153964To18606(unittest.TestCase):
    """fact_sf_product_reference_raw must include 153964 -> 18606 mapping.

    The existing 153964 -> 153964 row stays untouched; this test only requires
    that the new 153964 -> 18606 D200 row is present.
    """

    def test_new_sf_mapping_row_exists(self):
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT COUNT(*)
                FROM dbo.fact_sf_product_reference_raw
                WHERE business_unit_code = N'D200'
                  AND salesforce_product_name = N'153964'
                  AND group_key = N'18606'
                """
            )
            count = cur.fetchone()[0]
        finally:
            conn.close()

        self.assertGreaterEqual(
            count, 1,
            "fact_sf_product_reference_raw missing required mapping "
            "(business_unit_code=D200, salesforce_product_name=153964, group_key=18606). "
            "Add a row to data/raw/sf_product_reference_key.csv and rerun "
            "scripts.sql.refresh_salesforce_pipeline_to_sql.",
        )


class TestForecastRowsForRunId(unittest.TestCase):
    """After scoped pipeline + INSERT-SELECT, fact_forecast_monthly must have
    rows for both new SKUs under the run_id recorded in
    outputs/new_product_onboarding_run_id.txt.

    Skipped when the artifact file does not exist (i.e., before Step 4 runs).
    """

    @classmethod
    def setUpClass(cls):
        if not RUN_ID_ARTIFACT.exists():
            raise unittest.SkipTest(
                f"Run-id artifact not yet written: {RUN_ID_ARTIFACT}. "
                "Skipping until the scoped pipeline run is launched."
            )
        cls.run_id = RUN_ID_ARTIFACT.read_text(encoding="utf-8").strip()
        if not cls.run_id:
            raise unittest.SkipTest(f"Run-id artifact is empty: {RUN_ID_ARTIFACT}")

    def test_fact_forecast_monthly_has_both_new_skus_for_run(self):
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT product_code, COUNT(*)
                FROM dbo.fact_forecast_monthly
                WHERE run_id = ?
                  AND product_code IN (N'18606', N'9A698001')
                GROUP BY product_code
                """,
                self.run_id,
            )
            counts = {r[0]: r[1] for r in cur.fetchall()}
        finally:
            conn.close()

        for product_code in NEW_PRODUCTS:
            with self.subTest(product_code=product_code):
                self.assertIn(
                    product_code, counts,
                    f"fact_forecast_monthly has no rows for product_code={product_code} "
                    f"under run_id={self.run_id}",
                )
                self.assertGreater(
                    counts[product_code], 0,
                    f"row count must be > 0 for product_code={product_code}",
                )


if __name__ == "__main__":
    unittest.main()
