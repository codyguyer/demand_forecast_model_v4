"""Regression tests for the 2026-07-30 master-data change:

- product 631 added to the Dental BU (D200), cloning 641's D200 attributes
  (marketing manager Krista Beyke, quantity mode, sku Prod_631, active)
- the D200 product_family "641s" renamed to "Procedure Tables", now holding
  both 641 and 631
- 631/D200 actuals rows loaded into fact_actuals_monthly (zero history —
  the Dental slice accrues going forward)

631 stays under D100 in dim_product (PK = product_code, same as 641).
"""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

if not (BASE / ".local" / "sql_connection.json").exists():
    # Live-database integration test: needs this checkout's SQL connection file.
    raise unittest.SkipTest("live-database test: no .local/sql_connection.json in this checkout")


def _connect():
    cfg = json.loads((BASE / ".local" / "sql_connection.json").read_text(encoding="utf-8"))
    if cfg.get("backend") == "postgres":
        import psycopg2

        pg = cfg["postgres"]
        conn = psycopg2.connect(
            host=pg["host"], port=pg["port"], dbname=pg["dbname"], user=pg["user"],
            password=os.environ["PGPASSWORD"], sslmode=pg["sslmode"],
        )
        return conn, pg.get("schema", "sbfb_data") + "."
    import pyodbc

    conn = pyodbc.connect(
        f"Driver={{{cfg['driver']}}};Server={cfg['server']};"
        f"Database={cfg['database']};Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=False,
    )
    return conn, "dbo."


class Test631InDentalBu(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.conn, cls.prefix = _connect()

    @classmethod
    def tearDownClass(cls):
        cls.conn.close()

    def test_bu_attributes_631_d200_clones_641(self):
        cur = self.conn.cursor()
        cur.execute(
            f"""SELECT bu_name, sku_list, product_family, marketing_manager,
                       salesforce_feature_mode, forecast_status
                FROM {self.prefix}dim_product_bu_attributes
                WHERE product_code = '631' AND bu_code = 'D200'"""
        )
        rows = cur.fetchall()
        self.assertEqual(len(rows), 1, "expected exactly one 631/D200 attribute row")
        bu_name, sku_list, family, mm, mode, status = rows[0]
        self.assertEqual(bu_name, "Dental")
        self.assertEqual(sku_list, "Prod_631")
        self.assertEqual(family, "Procedure Tables")
        self.assertEqual(mm, "Krista Beyke")
        self.assertEqual((mode or "").lower(), "quantity")
        self.assertEqual(status, "active")

    def test_procedure_tables_family_holds_631_and_641(self):
        cur = self.conn.cursor()
        cur.execute(
            f"""SELECT product_code FROM {self.prefix}dim_product_bu_attributes
                WHERE bu_code = 'D200' AND product_family = 'Procedure Tables'
                ORDER BY product_code"""
        )
        self.assertEqual([r[0] for r in cur.fetchall()], ["631", "641"])

    def test_641s_family_is_gone(self):
        cur = self.conn.cursor()
        cur.execute(
            f"SELECT COUNT(*) FROM {self.prefix}dim_product_bu_attributes WHERE product_family = '641s'"
        )
        self.assertEqual(cur.fetchone()[0], 0)

    def test_product_bu_map_has_631_in_both_bus(self):
        cur = self.conn.cursor()
        cur.execute(
            f"""SELECT bu_code FROM {self.prefix}product_bu_map
                WHERE product_code = '631' ORDER BY bu_code"""
        )
        self.assertEqual([r[0] for r in cur.fetchall()], ["D100", "D200"])

    def test_dim_product_631_still_keyed_to_d100(self):
        cur = self.conn.cursor()
        cur.execute(
            f"""SELECT business_unit_code FROM {self.prefix}dim_product
                WHERE product_code = '631'"""
        )
        rows = cur.fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "D100")

    def test_actuals_have_631_d200_rows(self):
        cur = self.conn.cursor()
        cur.execute(
            f"""SELECT COUNT(*) FROM {self.prefix}fact_actuals_monthly
                WHERE product_code = '631' AND bu_code = 'D200'"""
        )
        self.assertEqual(cur.fetchone()[0], 60)


if __name__ == "__main__":
    unittest.main()
