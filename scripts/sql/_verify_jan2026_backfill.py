"""Throwaway verification for the Jan-2026 marketing backfill load.

Confirms:
  - snapshot inventory now includes 2026-01-01
  - 14 portfolio SKUs + 103/203 special row are all present at the new snapshot
  - is_latest_snapshot remains 0 at 2026-01-01 (existing later snapshots still win)
  - the per-cycle SKU 225 trajectory matches what we expected from the Excel
"""
import json
import sys
from pathlib import Path

import pandas as pd
import pyodbc

BASE = Path(__file__).resolve().parents[2]
cfg = json.loads((BASE / ".local" / "sql_connection.json").read_text())
cs = (
    f"Driver={{{cfg['driver']}}};Server={cfg['server']};"
    f"Database={cfg['database']};Trusted_Connection=yes;TrustServerCertificate=yes;"
)

with pyodbc.connect(cs) as c:
    inv = pd.read_sql(
        """
        SELECT snapshot_month,
               COUNT(*) AS n_rows,
               COUNT(DISTINCT product_code_raw) AS n_skus,
               MIN(forecast_month) AS earliest_fm,
               MAX(forecast_month) AS latest_fm
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = 'D100'
         GROUP BY snapshot_month
         ORDER BY snapshot_month
        """,
        c,
    )
    print("=== Snapshot inventory for D100 ===")
    print(inv.to_string(index=False))
    print()

    new_snap = pd.read_sql(
        """
        SELECT product_code_raw,
               COUNT(DISTINCT forecast_month) AS n_months,
               SUM(CAST(is_latest_snapshot AS INT)) AS n_marked_latest
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE snapshot_month = '2026-01-01'
           AND bu_code = 'D100'
         GROUP BY product_code_raw
         ORDER BY product_code_raw
        """,
        c,
    )
    print("=== Per-SKU coverage at the new snapshot_month=2026-01-01 ===")
    print(new_snap.to_string(index=False))
    print()

    sku225 = pd.read_sql(
        """
        SELECT snapshot_month, forecast_month, forecast_quantity, is_latest_snapshot
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = 'D100'
           AND product_code_raw = 'PROD_225'
           AND forecast_month <= '2026-04-01'
         ORDER BY forecast_month, snapshot_month
        """,
        c,
    )
    print("=== PROD_225 trajectory across all snapshots (Jan-Apr forecast_months) ===")
    print(sku225.to_string(index=False))
