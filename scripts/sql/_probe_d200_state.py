"""Read-only probe of DB state needed before going-live for D200 lights.

Usage: python scripts/sql/_probe_d200_state.py
"""
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from scripts.sql.load_budget_only_to_sql import connect


def main() -> int:
    cfg = load_sql_defaults()
    conn = connect(cfg.server, cfg.database, cfg.driver)
    cur = conn.cursor()

    print("\n=== object existence ===")
    for name, kind in [
        ("product_transition_map", "U"),
        ("product_transition_audit", "U"),
        ("fact_forecast_monthly", "U"),
        ("fact_forecast_monthly_test", "U"),
        ("dim_product", "U"),
        ("vw_forecast_upload_monthly", "V"),
        ("vw_transition_labels", "V"),
        ("vw_sku_to_group_key", "V"),
    ]:
        cur.execute(
            "SELECT 1 FROM sys.objects WHERE schema_id=SCHEMA_ID('dbo') AND name=? AND type=?",
            name,
            kind,
        )
        print(f"  {name:<38s}  exists={'yes' if cur.fetchone() else 'NO '}")

    print("\n=== product_transition_map content ===")
    cur.execute(
        "SELECT transition_status, COUNT(*) "
        "FROM dbo.product_transition_map "
        "GROUP BY transition_status"
    )
    for status, count in cur.fetchall():
        print(f"  status={status!s:<14s} count={count}")
    cur.execute("SELECT COUNT(*) FROM dbo.product_transition_map")
    print(f"  total rows in product_transition_map: {cur.fetchone()[0]}")

    print("\n=== D200 lights: are the four cbml/ceml/trml/waml mappings loaded? ===")
    cur.execute(
        """
        SELECT legacy_product_code, legacy_bu_code, new_product_code, new_bu_code,
               relationship_type, transition_status, blend_weight, blend_start_date
        FROM dbo.product_transition_map
        WHERE legacy_product_code IN
            (N'ITEM_CBML-L', N'ITEM_CEML-L', N'ITEM_TRML-L', N'ITEM_WAML-L',
             N'ITEM_153720-001', N'ITEM_153740-002', N'ITEM_153740-003',
             N'ITEM_153740-004', N'ITEM_153915-002', N'ITEM_M9-040', N'ITEM_M11-040')
          AND new_bu_code = N'D200'
        ORDER BY legacy_product_code
        """
    )
    rows = cur.fetchall()
    if not rows:
        print("  *** NONE FOUND in product_transition_map. Loader needs to run. ***")
    else:
        print(f"  found {len(rows)} D200 light/sterilizer mappings:")
        for r in rows:
            print(f"    {r[0]}/{r[1]}  ->  {r[2]}/{r[3]}  status={r[5]}  type={r[4]}  weight={r[6]}  start={r[7]}")

    print("\n=== run_ids in fact_forecast_monthly (top 15 by recency) ===")
    cur.execute(
        """
        SELECT TOP 15 run_id, COUNT(*) AS rows, MIN(load_dtm) AS min_load, MAX(load_dtm) AS max_load
        FROM dbo.fact_forecast_monthly
        GROUP BY run_id
        ORDER BY MAX(load_dtm) DESC
        """
    )
    for run_id, rows, mn, mx in cur.fetchall():
        prefix = "  RUN_" if run_id.startswith("RUN_") else "  ??? "
        print(f"{prefix}{run_id:<35s} rows={rows:>5}  loaded {mn} -> {mx}")

    print("\n=== May 2026 canonical run check (must exist for current/prior to align) ===")
    cur.execute(
        """
        SELECT run_id, COUNT(DISTINCT product_code) AS products, COUNT(DISTINCT bu_code) AS bus, COUNT(*) AS rows
        FROM dbo.fact_forecast_monthly
        WHERE run_id LIKE N'RUN[_]202605%'
        GROUP BY run_id
        ORDER BY run_id DESC
        """
    )
    for r in cur.fetchall():
        print(f"  {r[0]}  products={r[1]} bus={r[2]} rows={r[3]}")

    print("\n=== view sanity: is forecast_confidence_note populated for D200 lights? ===")
    try:
        cur.execute(
            """
            SELECT TOP 6
                product_code, bu_code, forecast_month, forecast_value,
                transition_label, forecast_confidence_note
            FROM dbo.vw_forecast_upload_monthly
            WHERE bu_code = N'D200'
              AND forecast_version = N'current'
              AND product_code IN (N'Cabinet Mounted LED Light', N'Wall Mounted LED Light',
                                   N'Chair Mounted LED Light', N'Ceiling Mounted LED Light',
                                   N'Track Mounted LED', N'LT-1500')
              AND forecast_month >= '2026-05-01'
            ORDER BY product_code, forecast_month
            """
        )
        rows = cur.fetchall()
        if not rows:
            print("  *** ZERO rows for D200 lights in current view. Either pipeline hasn't run on these or view filter excludes them. ***")
        else:
            for r in rows:
                print(f"  {r[0]:<28s} {r[1]} {r[2]} val={r[3]!s:<10s}  label={r[4] or '-'}  note={r[5]}")
    except Exception as e:
        print(f"  view query failed: {e}")

    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
