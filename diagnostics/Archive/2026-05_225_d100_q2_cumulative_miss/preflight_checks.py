"""Read-only pre-flight data availability checks for the Feb-May 2026 225/D100
cumulative investigation. Run from the v4 repo root:

    python diagnostics/2026-05_225_d100_q2_cumulative_miss/preflight_checks.py

Confirms May actuals landed, marketing snapshots per target month, published
stats per target month, and SF pipeline/summary coverage through May. Prints a
PASS/FAIL line per check. Makes no writes.
"""
from __future__ import annotations

import json
import sys
import warnings
from pathlib import Path

import pandas as pd
import pyodbc

warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy")
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO_ROOT = Path(__file__).resolve().parents[2]
SQL_CONN_PATH = REPO_ROOT / ".local" / "sql_connection.json"


def conn_str() -> str:
    cfg = json.loads(SQL_CONN_PATH.read_text())
    return (
        f"DRIVER={{{cfg['driver']}}};"
        f"SERVER={cfg['server']};"
        f"DATABASE={cfg['database']};"
        f"Trusted_Connection=yes;"
    )


def q(sql: str, params: tuple | None = None) -> pd.DataFrame:
    with pyodbc.connect(conn_str()) as c:
        return pd.read_sql(sql, c, params=params or ())


TARGET_MONTHS = ["2026-02-01", "2026-03-01", "2026-04-01", "2026-05-01"]


def main():
    print("=" * 70)
    print("PRE-FLIGHT: 225 / D100 Feb-May 2026 cumulative investigation")
    print("=" * 70)

    # 1. Actuals per target month for SKU 225
    print("\n[1] fact_actuals_monthly -- SKU 225 actuals Feb-May 2026")
    a = q(
        """
        SELECT month_start, actuals, bookings
          FROM fact_actuals_monthly
         WHERE bu_code='D100' AND product_code='225'
           AND month_start >= '2026-02-01' AND month_start <= '2026-05-01'
         ORDER BY month_start
        """
    )
    print(a.to_string(index=False))
    have = set(pd.to_datetime(a["month_start"]).dt.strftime("%Y-%m-%d"))
    may_ok = ("2026-05-01" in have) and a.loc[
        pd.to_datetime(a["month_start"]).dt.strftime("%Y-%m-%d") == "2026-05-01", "actuals"
    ].notna().all()
    print(f"   May actuals present & non-null: {'PASS' if may_ok else 'FAIL'}")
    print(f"   All four target months present: {'PASS' if set(TARGET_MONTHS) <= have else 'FAIL -> missing ' + str(set(TARGET_MONTHS) - have)}")

    # 2. Marketing snapshots per target month (PROD_225)
    print("\n[2] vw_marketing_forecast_monthly_2026_history -- PROD_225 final-cycle commitment per target month")
    m = q(
        """
        SELECT forecast_month,
               MAX(CASE WHEN snapshot_month <= forecast_month THEN snapshot_month END) AS last_eligible_snapshot,
               COUNT(*) AS n_snaps
          FROM vw_marketing_forecast_monthly_2026_history
         WHERE bu_code='D100' AND product_code_raw='PROD_225'
           AND forecast_month >= '2026-02-01' AND forecast_month <= '2026-05-01'
         GROUP BY forecast_month
         ORDER BY forecast_month
        """
    )
    print(m.to_string(index=False))
    mkt_have = set(pd.to_datetime(m["forecast_month"]).dt.strftime("%Y-%m-%d"))
    print(f"   Marketing snapshot for each target month: {'PASS' if set(TARGET_MONTHS) <= mkt_have else 'FAIL -> missing ' + str(set(TARGET_MONTHS) - mkt_have)}")

    # 2b. The actual committed value per target month (latest snapshot <= forecast_month)
    print("\n[2b] Marketing committed qty per target month (latest snapshot <= forecast_month)")
    mc = q(
        """
        WITH elig AS (
          SELECT forecast_month, snapshot_month, forecast_quantity,
                 ROW_NUMBER() OVER (PARTITION BY forecast_month ORDER BY snapshot_month DESC) AS rn
            FROM vw_marketing_forecast_monthly_2026_history
           WHERE bu_code='D100' AND product_code_raw='PROD_225'
             AND forecast_month >= '2026-02-01' AND forecast_month <= '2026-05-01'
             AND snapshot_month <= forecast_month
        )
        SELECT forecast_month, snapshot_month AS final_cycle, forecast_quantity AS committed_qty
          FROM elig WHERE rn=1 ORDER BY forecast_month
        """
    )
    print(mc.to_string(index=False))

    # 3. Published stats per target month
    print("\n[3] vw_forecast_upload_monthly -- published stats per target month")
    s = q(
        """
        SELECT forecast_month, forecast_value AS stats_published, run_id, horizon_months_ahead
          FROM vw_forecast_upload_monthly
         WHERE forecast_version='current' AND product_code='225' AND bu_code='D100'
           AND forecast_month >= '2026-02-01' AND forecast_month <= '2026-05-01'
         ORDER BY forecast_month
        """
    )
    print(s.to_string(index=False))
    stats_have = set(pd.to_datetime(s["forecast_month"]).dt.strftime("%Y-%m-%d"))
    print(f"   Published stats for each target month: {'PASS' if set(TARGET_MONTHS) <= stats_have else 'FAIL -> missing ' + str(set(TARGET_MONTHS) - stats_have)}")

    # 4. SF summary coverage through May
    print("\n[4] fact_salesforce_monthly_summary_raw -- SKU 225 month coverage")
    sf = q(
        """
        SELECT MIN(month_value) AS min_month, MAX(month_value) AS max_month, COUNT(*) AS n
          FROM fact_salesforce_monthly_summary_raw
         WHERE bu_code='D100' AND group_key='225'
        """
    )
    print(sf.to_string(index=False))

    # 4b. SF pipeline snapshots through May + group_key resolves
    print("\n[4b] fact_salesforce_pipeline_snapshot_raw -- snapshot months 2026 (business_unit D100)")
    sp = q(
        """
        SELECT month_value AS snapshot_month, COUNT(*) AS n_rows
          FROM fact_salesforce_pipeline_snapshot_raw
         WHERE business_unit='D100' AND month_value >= '2026-01-01'
         GROUP BY month_value ORDER BY month_value
        """
    )
    print(sp.to_string(index=False))

    # 5. H2H panel: do 225's panel SKUs have stats+marketing for May? quick count
    print("\n[5] Marketing history rows for forecast_month=2026-05-01 (D100, any SKU)")
    h = q(
        """
        SELECT COUNT(DISTINCT product_code_raw) AS n_skus_with_may_snapshot
          FROM vw_marketing_forecast_monthly_2026_history
         WHERE bu_code='D100' AND forecast_month='2026-05-01' AND snapshot_month <= '2026-05-01'
        """
    )
    print(h.to_string(index=False))

    print("\n" + "=" * 70)
    print("Pre-flight complete. Review PASS/FAIL lines above before building.")
    print("=" * 70)


if __name__ == "__main__":
    main()
