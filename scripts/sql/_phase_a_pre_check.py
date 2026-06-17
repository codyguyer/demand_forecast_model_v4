"""Phase A pre-check for the 2026-05-04 marketing snapshot_month mislabel fix.

Read-only. Prints results for human review before Phase B (UPDATE) runs.
See plan file: ~/.claude/plans/i-need-your-help-wiggly-gosling.md
"""
import json
from pathlib import Path

import pandas as pd
import pyodbc

BAD_BATCH = "948CBCD0-A261-4C79-8ADE-D2CD6115AD28"
BAD_SNAP = "2026-05-01"
GOOD_SNAP = "2026-04-01"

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
    hr(f"A1 — Bad-batch row inventory (batch={BAD_BATCH})")
    a1 = pd.read_sql(
        """
        SELECT COUNT(*)                     AS n_rows,
               MIN(snapshot_month)          AS min_snap,
               MAX(snapshot_month)          AS max_snap,
               COUNT(DISTINCT source_file)  AS n_source_files,
               COUNT(DISTINCT source_sheet) AS n_source_sheets,
               MIN(source_row_number)       AS min_srn,
               MAX(source_row_number)       AS max_srn
          FROM dbo.fact_marketing_forecast_raw
         WHERE load_batch_id = ?
        """,
        c,
        params=[BAD_BATCH],
    )
    print(a1.to_string(index=False))

    hr("A2 — Snapshot distribution within the bad batch (should be 1 row, snapshot_month=2026-05-01)")
    a2 = pd.read_sql(
        """
        SELECT snapshot_month, COUNT(*) AS n_rows
          FROM dbo.fact_marketing_forecast_raw
         WHERE load_batch_id = ?
         GROUP BY snapshot_month
         ORDER BY snapshot_month
        """,
        c,
        params=[BAD_BATCH],
    )
    print(a2.to_string(index=False))

    hr("A3 — etl_load_audit row for the bad batch")
    a3 = pd.read_sql(
        """
        SELECT load_batch_id, load_started_at_utc, load_finished_at_utc,
               load_status, initiated_by, notes, source_manifest
          FROM dbo.etl_load_audit
         WHERE load_batch_id = ?
        """,
        c,
        params=[BAD_BATCH],
    )
    if a3.empty:
        print("(no audit row found)")
    else:
        for col in ["load_batch_id", "load_started_at_utc", "load_finished_at_utc",
                    "load_status", "initiated_by"]:
            print(f"{col}: {a3.iloc[0][col]}")
        print("notes:")
        print(a3.iloc[0]["notes"])
        print("source_manifest:")
        try:
            sm = json.loads(a3.iloc[0]["source_manifest"] or "{}")
            print(json.dumps(sm, indent=2, default=str))
        except Exception:
            print(a3.iloc[0]["source_manifest"])

    hr("A4 — PK collision check (rows that would block the UPDATE)")
    a4 = pd.read_sql(
        """
        SELECT COUNT(*) AS would_collide_count
          FROM dbo.fact_marketing_forecast_raw bad
          INNER JOIN dbo.fact_marketing_forecast_raw good
               ON  good.source_file       = bad.source_file
              AND  good.source_sheet      = bad.source_sheet
              AND  good.source_row_number = bad.source_row_number
              AND  good.snapshot_month    = ?
         WHERE bad.load_batch_id = ?
           AND good.load_batch_id <> bad.load_batch_id
        """,
        c,
        params=[GOOD_SNAP, BAD_BATCH],
    )
    print(a4.to_string(index=False))

    hr("A5 — Full snapshot inventory for fact_marketing_forecast_raw")
    a5 = pd.read_sql(
        """
        SELECT source_file, snapshot_month, COUNT(*) AS n_rows,
               MIN(CAST(load_batch_id AS NVARCHAR(36))) AS sample_batch
          FROM dbo.fact_marketing_forecast_raw
         GROUP BY source_file, snapshot_month
         ORDER BY source_file, snapshot_month
        """,
        c,
    )
    print(a5.to_string(index=False))

    hr("A6 — fact_forecast_input_monthly cross-check")
    a6 = pd.read_sql(
        """
        SELECT COUNT(*) AS n_rows_from_bad_batch
          FROM dbo.fact_forecast_input_monthly
         WHERE load_batch_id = ?
        """,
        c,
        params=[BAD_BATCH],
    )
    print(a6.to_string(index=False))

    hr("A7 — Latest-only view currently in use for Apr/May 2026 forecast_months")
    a7 = pd.read_sql(
        """
        SELECT forecast_month, snapshot_month, COUNT(*) AS n_rows
          FROM dbo.vw_marketing_forecast_monthly_2026
         WHERE forecast_month BETWEEN '2026-04-01' AND '2026-05-01'
         GROUP BY forecast_month, snapshot_month
         ORDER BY forecast_month, snapshot_month
        """,
        c,
    )
    print(a7.to_string(index=False))

    # Auto-evaluate the four stop conditions for an at-a-glance summary.
    hr("Stop-condition summary (for human review)")
    n_bad = int(a1.iloc[0]["n_rows"])
    n_snaps_in_batch = int(a2["snapshot_month"].nunique())
    n_collide = int(a4.iloc[0]["would_collide_count"])
    n_input_monthly = int(a6.iloc[0]["n_rows_from_bad_batch"])
    audit_manifest = json.loads((a3.iloc[0]["source_manifest"] if not a3.empty else "{}") or "{}")
    audit_scope = audit_manifest.get("load_scope")

    flags = {
        "batch has rows": n_bad > 0,
        "A2 batch has exactly one snapshot (no mixed batch)": n_snaps_in_batch == 1,
        "A4 zero PK collisions": n_collide == 0,
        "A6 no rows in fact_forecast_input_monthly from this batch": n_input_monthly == 0,
        "A3 audit scope == 'marketing_forecast_2026_only'": audit_scope == "marketing_forecast_2026_only",
    }
    for k, v in flags.items():
        print(f"  [{'PASS' if v else 'FAIL'}] {k}")
    print()
    print(f"  n_rows_in_batch           = {n_bad}")
    print(f"  n_snaps_in_batch          = {n_snaps_in_batch}")
    print(f"  would_collide_count       = {n_collide}")
    print(f"  n_input_monthly_from_batch = {n_input_monthly}")
    print(f"  audit_load_scope          = {audit_scope!r}")
