"""Phase C: downstream sweep after Phase B relabel.

Read-only. Verifies that the views recompute correctly and that no 2026-05-01
rows survive anywhere.
"""
import json
from pathlib import Path

import pandas as pd
import pyodbc

BASE = Path(__file__).resolve().parents[2]
cfg = json.loads((BASE / ".local" / "sql_connection.json").read_text())
cs = (
    f"Driver={{{cfg['driver']}}};Server={cfg['server']};"
    f"Database={cfg['database']};Trusted_Connection=yes;TrustServerCertificate=yes;"
)


def hr(title: str) -> None:
    print()
    print("=" * 72)
    print(title)
    print("=" * 72)


with pyodbc.connect(cs) as c:
    hr("C1 — Latest-only view (vw_marketing_forecast_monthly_2026) for Apr/May 2026")
    c1 = pd.read_sql(
        """
        SELECT forecast_month, snapshot_month, COUNT(*) AS n_rows
          FROM dbo.vw_marketing_forecast_monthly_2026
         WHERE forecast_month BETWEEN '2026-04-01' AND '2026-05-01'
         GROUP BY forecast_month, snapshot_month
         ORDER BY forecast_month, snapshot_month
        """,
        c,
    )
    print(c1.to_string(index=False))

    hr("C2 — History view: is_latest_snapshot recomputation for forecast_month >= Apr-2026")
    c2 = pd.read_sql(
        """
        SELECT snapshot_month, COUNT(*) AS n_rows,
               SUM(CAST(is_latest_snapshot AS INT)) AS n_marked_latest
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE forecast_month >= '2026-04-01'
         GROUP BY snapshot_month
         ORDER BY snapshot_month
        """,
        c,
    )
    print(c2.to_string(index=False))

    hr("C3 — SKU 225 trajectory across all snapshots for Apr-2026 forecast_month")
    c3 = pd.read_sql(
        """
        SELECT snapshot_month, forecast_quantity, is_latest_snapshot
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = 'D100'
           AND product_code_raw = 'PROD_225'
           AND forecast_month = '2026-04-01'
         ORDER BY snapshot_month
        """,
        c,
    )
    print(c3.to_string(index=False))

    hr("C4 — Confirm no stray 2026-05-01 rows survive in fact_marketing_forecast_raw")
    c4 = pd.read_sql(
        """
        SELECT COUNT(*) AS n_remaining_may_rows
          FROM dbo.fact_marketing_forecast_raw
         WHERE snapshot_month = '2026-05-01'
        """,
        c,
    )
    print(c4.to_string(index=False))

    hr("C5 — Updated snapshot inventory (compare to A5)")
    c5 = pd.read_sql(
        """
        SELECT source_file, snapshot_month, COUNT(*) AS n_rows
          FROM dbo.fact_marketing_forecast_raw
         GROUP BY source_file, snapshot_month
         ORDER BY source_file, snapshot_month
        """,
        c,
    )
    print(c5.to_string(index=False))

    hr("C6 — Audit row note (confirm relabel annotation was appended)")
    c6 = pd.read_sql(
        """
        SELECT load_batch_id, notes
          FROM dbo.etl_load_audit
         WHERE load_batch_id = '948CBCD0-A261-4C79-8ADE-D2CD6115AD28'
        """,
        c,
    )
    if not c6.empty:
        print(f"load_batch_id: {c6.iloc[0]['load_batch_id']}")
        print(f"notes: {c6.iloc[0]['notes']}")

    # Summary
    hr("Phase C summary")
    n_remaining_may = int(c4.iloc[0]["n_remaining_may_rows"])
    apr_picks_apr_snap = (
        ((c1["forecast_month"] == pd.Timestamp("2026-04-01"))
         & (c1["snapshot_month"] == pd.Timestamp("2026-04-01"))).any()
    )
    n_apr_latest_in_history = int(
        c2.loc[c2["snapshot_month"] == pd.Timestamp("2026-04-01"), "n_marked_latest"].sum()
    ) if not c2.empty else 0

    print(f"  [{'PASS' if n_remaining_may == 0 else 'FAIL'}] No 2026-05-01 rows survive (C4={n_remaining_may})")
    print(f"  [{'PASS' if apr_picks_apr_snap else 'FAIL'}] Apr-26 forecast_month now uses 2026-04-01 snapshot in latest view")
    print(f"  [{'PASS' if n_apr_latest_in_history > 0 else 'FAIL'}] 2026-04-01 snapshot is marked is_latest for >=1 row in history view (n={n_apr_latest_in_history})")
