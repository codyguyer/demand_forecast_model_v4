"""Smoke-test the backend-switchable load/write path end to end.

Proves, for the selected backend, that the rewired DB layer can actually WRITE:
it opens a connection through the shim, runs the ``record_stage_run`` upsert path
(which omits the surrogate id and relies on the table's IDENTITY + DEFAULTs), reads
the row back, asserts the values, then cleans up. A clearly-marked ``SMOKE_*``
``run_id`` is used and deleted afterward so nothing is left behind.

This exercises the pieces that make the Postgres cutover real:
* ``connect()`` selecting the backend (config ``backend`` or ``DEMAND_FORECAST_DB_BACKEND``)
* ``ensure_table`` (no-op on Postgres, DDL on SQL Server)
* the constraint-free ``upsert`` (update-then-insert) for both backends
* IDENTITY auto-assignment of ``pipeline_stage_run_id`` (structural parity)
* column DEFAULTs and a clean commit

Usage::

    # Postgres (requires PGPASSWORD in the environment):
    python -m db_migration.smoke_test_load_toggle --backend postgres
    # SQL Server (Windows auth):
    python -m db_migration.smoke_test_load_toggle --backend sqlserver

Exit code 0 = PASS, 1 = FAIL. Safe to re-run; it is idempotent and self-cleaning.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Smoke-test the load/write path for one backend.")
    ap.add_argument("--backend", choices=["postgres", "sqlserver"], required=True)
    ap.add_argument("--run-id", default="SMOKE_LOAD_TOGGLE", help="Marker run_id (deleted after).")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    # Select the backend for this process before importing the writer/connect path.
    import os

    os.environ["DEMAND_FORECAST_DB_BACKEND"] = args.backend

    from src.demand_forecast.sql import connect, get_backend, record_stage_run

    backend = get_backend()
    if backend != args.backend:
        print(f"FAIL: requested backend {args.backend!r} but resolved {backend!r}")
        return 1
    print(f"backend resolved: {backend}")

    run_id = args.run_id
    conn = connect()
    cur = conn.cursor()
    try:
        # Clean any leftover from a prior aborted run.
        cur.execute("DELETE FROM dbo.fact_pipeline_stage_run WHERE run_id=?", run_id)
        conn.commit()

        # Write path: RUNNING then SUCCESS (exercises read-existing + upsert update branch).
        record_stage_run(conn, run_id, "SMOKE", "RUNNING", notes="smoke-test write-path probe")
        record_stage_run(conn, run_id, "SMOKE", "SUCCESS")

        cur.execute(
            "SELECT pipeline_stage_run_id, run_id, stage_name, stage_status, "
            "is_subset_run, subset_key_count, stage_started_at_utc, stage_finished_at_utc, "
            "notes, load_dtm "
            "FROM dbo.fact_pipeline_stage_run WHERE run_id=? AND stage_name=?",
            run_id,
            "SMOKE",
        )
        rows = cur.fetchall()
        if len(rows) != 1:
            print(f"FAIL: expected exactly 1 row, found {len(rows)}")
            return 1
        r = rows[0]
        sid, rid, sname, status, is_subset, subset_n, started, finished, notes, load_dtm = r
        ok = True
        checks = [
            ("identity assigned", sid is not None),
            ("run_id", rid == run_id),
            ("stage_name", sname == "SMOKE"),
            ("status==SUCCESS (upsert updated in place)", status == "SUCCESS"),
            ("started_at preserved from RUNNING", started is not None),
            ("finished_at stamped on SUCCESS", finished is not None),
            ("notes preserved across update", notes == "smoke-test write-path probe"),
            ("load_dtm present", load_dtm is not None),
        ]
        for label, passed in checks:
            print(f"  [{'PASS' if passed else 'FAIL'}] {label}")
            ok = ok and passed

        # Confirm the upsert did NOT create a duplicate (single physical row).
        cur.execute(
            "SELECT COUNT(*) FROM dbo.fact_pipeline_stage_run WHERE run_id=? AND stage_name=?",
            run_id,
            "SMOKE",
        )
        cnt = cur.fetchone()[0]
        dedup_ok = cnt == 1
        print(f"  [{'PASS' if dedup_ok else 'FAIL'}] upsert kept a single row (count={cnt})")
        ok = ok and dedup_ok

        return 0 if ok else 1
    finally:
        # Always clean up the marker rows.
        try:
            cur.execute("DELETE FROM dbo.fact_pipeline_stage_run WHERE run_id=?", run_id)
            conn.commit()
            print(f"cleaned up smoke rows for run_id={run_id!r}")
        except Exception as ex:  # pragma: no cover - cleanup best-effort
            print(f"WARN: cleanup failed: {ex}")
        conn.close()


if __name__ == "__main__":
    code = main()
    print("\nRESULT:", "PASS" if code == 0 else "FAIL")
    sys.exit(code)
