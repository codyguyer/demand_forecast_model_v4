"""Phase B: relabel snapshot_month from 2026-05-01 to 2026-04-01 for the
mislabeled marketing-forecast batch loaded on 2026-05-04.

Transactional. Verifies row counts before COMMIT. Will ROLLBACK on mismatch.
Run only after Phase A (_phase_a_pre_check.py) confirms all gates PASS.
"""
import json
from pathlib import Path

import pyodbc

BAD_BATCH = "948CBCD0-A261-4C79-8ADE-D2CD6115AD28"
BAD_SNAP = "2026-05-01"
GOOD_SNAP = "2026-04-01"
EXPECTED_ROWS = 4092  # confirmed by Phase A A1

BASE = Path(__file__).resolve().parents[2]
cfg = json.loads((BASE / ".local" / "sql_connection.json").read_text())
cs = (
    f"Driver={{{cfg['driver']}}};Server={cfg['server']};"
    f"Database={cfg['database']};Trusted_Connection=yes;TrustServerCertificate=yes;"
)


def fetchone_int(cur, sql: str, params=()) -> int:
    cur.execute(sql, params)
    row = cur.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


with pyodbc.connect(cs, autocommit=False) as c:
    cur = c.cursor()

    try:
        n_before_at_bad = fetchone_int(
            cur,
            "SELECT COUNT(*) FROM dbo.fact_marketing_forecast_raw "
            "WHERE load_batch_id = ? AND snapshot_month = ?",
            [BAD_BATCH, BAD_SNAP],
        )
        n_before_at_good = fetchone_int(
            cur,
            "SELECT COUNT(*) FROM dbo.fact_marketing_forecast_raw "
            "WHERE load_batch_id = ? AND snapshot_month = ?",
            [BAD_BATCH, GOOD_SNAP],
        )
        print(f"B1_before: n_at_bad_snap={n_before_at_bad}, n_at_good_snap={n_before_at_good}")

        if n_before_at_bad != EXPECTED_ROWS:
            raise RuntimeError(
                f"Refusing to UPDATE: expected {EXPECTED_ROWS} rows at bad snapshot, "
                f"found {n_before_at_bad}. Re-run Phase A and re-investigate."
            )
        if n_before_at_good != 0:
            raise RuntimeError(
                f"Refusing to UPDATE: found {n_before_at_good} rows already at the good "
                f"snapshot for this batch. Investigate before proceeding."
            )

        # The corrective UPDATE.
        cur.execute(
            "UPDATE dbo.fact_marketing_forecast_raw "
            "SET snapshot_month = ? "
            "WHERE load_batch_id = ? AND snapshot_month = ?",
            GOOD_SNAP,
            BAD_BATCH,
            BAD_SNAP,
        )
        rowcount = cur.rowcount
        print(f"UPDATE affected {rowcount} rows")

        # Annotate the audit row.
        cur.execute(
            "UPDATE dbo.etl_load_audit "
            "SET notes = CONCAT(ISNULL(notes,N''), "
            "N' | 2026-05-13 manual snapshot_month relabel from 2026-05-01 to 2026-04-01: "
            "system-clock default mislabeled an April-cycle load as May. "
            "See plan file wiggly-gosling.') "
            "WHERE load_batch_id = ?",
            BAD_BATCH,
        )
        audit_rowcount = cur.rowcount
        print(f"etl_load_audit note appended on {audit_rowcount} row(s)")

        # Post-update verification.
        n_after_at_bad = fetchone_int(
            cur,
            "SELECT COUNT(*) FROM dbo.fact_marketing_forecast_raw "
            "WHERE load_batch_id = ? AND snapshot_month = ?",
            [BAD_BATCH, BAD_SNAP],
        )
        n_after_at_good = fetchone_int(
            cur,
            "SELECT COUNT(*) FROM dbo.fact_marketing_forecast_raw "
            "WHERE load_batch_id = ? AND snapshot_month = ?",
            [BAD_BATCH, GOOD_SNAP],
        )
        print(f"B2_after_at_bad_snap:  {n_after_at_bad} (expected 0)")
        print(f"B3_after_at_good_snap: {n_after_at_good} (expected {EXPECTED_ROWS})")

        if n_after_at_bad != 0 or n_after_at_good != EXPECTED_ROWS:
            raise RuntimeError(
                "Post-update counts do not match expectations. Rolling back."
            )

        c.commit()
        print("COMMIT successful.")
    except Exception as ex:
        c.rollback()
        print(f"ROLLBACK due to: {ex}")
        raise
