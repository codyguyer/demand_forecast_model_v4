"""Verify the ACTIVE forecast DB backend is reachable AND non-empty.

Guards against the 2026-06-17 failure mode where the Azure Postgres ``sbfb_data``
instance was found empty (0 tables) — pipelines would have silently produced
garbage. The backend smoke test proves the write path works; this proves the
schema is actually *populated* before you trust it.

For whatever backend ``connect()`` resolves (config ``backend`` key, or the
``DEMAND_FORECAST_DB_BACKEND`` / ``DB_BACKEND`` env override), it checks:

  * the connection opens;
  * base-table count vs the expected 51 (the canonical full schema);
  * view count vs the expected 15 ``vw_*`` views;
  * a core fact table (``fact_forecast_monthly``) has rows.

Exit code 0 = healthy, 1 = unhealthy / empty. Read-only — writes nothing.

Usage::

    python -m db_migration.backend_health_check
    python -m db_migration.backend_health_check --backend postgres   # force (requires PGPASSWORD)
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_TABLES = 51
EXPECTED_VIEWS = 15
CORE_TABLE = "dbo.fact_forecast_monthly"


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Health-check the active forecast DB backend (reachable + non-empty).")
    ap.add_argument(
        "--backend",
        choices=["postgres", "sqlserver"],
        default=None,
        help="Force a backend for this process (sets DEMAND_FORECAST_DB_BACKEND). Default: use config.",
    )
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if args.backend:
        os.environ["DEMAND_FORECAST_DB_BACKEND"] = args.backend

    from src.demand_forecast.sql import connect, get_backend

    backend = get_backend()
    print(f"backend resolved: {backend}")

    if backend == "postgres":
        schema = os.getenv("TARGET_SCHEMA") or os.getenv("PGSCHEMA") or "sbfb_data"
        if not os.getenv("PGPASSWORD"):
            print("  [WARN] PGPASSWORD is not set; a postgres connection will fail.")
    else:
        schema = "dbo"
    print(f"inspecting schema: {schema}")

    base_tables = 0
    views = 0
    core_rows: int | None = None
    errors: list[str] = []

    try:
        conn = connect()
    except Exception as exc:
        print(f"  [FAIL] could not connect: {exc}")
        print("\nRESULT: UNHEALTHY (connection failed)")
        return 1

    try:
        cur = conn.cursor()
        # information_schema is ANSI — works on both SQL Server and Postgres.
        try:
            cur.execute(
                "SELECT table_type, COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = ? GROUP BY table_type",
                schema,
            )
            for table_type, n in cur.fetchall():
                t = str(table_type).strip().upper()
                if t == "BASE TABLE":
                    base_tables = int(n)
                elif t == "VIEW":
                    views = int(n)
        except Exception as exc:
            errors.append(f"table inventory query failed: {exc}")

        try:
            cur.execute(f"SELECT COUNT(*) FROM {CORE_TABLE}")
            core_rows = int(cur.fetchone()[0])
        except Exception as exc:
            errors.append(f"{CORE_TABLE} row count failed (table may not exist): {exc}")
    finally:
        conn.close()

    print(f"  base tables : {base_tables} (expected {EXPECTED_TABLES})")
    print(f"  views       : {views} (expected {EXPECTED_VIEWS})")
    print(f"  {CORE_TABLE} rows: {core_rows if core_rows is not None else 'n/a'}")
    for e in errors:
        print(f"  [WARN] {e}")

    healthy = base_tables >= EXPECTED_TABLES and (core_rows or 0) > 0

    if base_tables == 0:
        print("\nRESULT: UNHEALTHY — schema is EMPTY (0 base tables). This instance looks wiped.")
        if backend == "postgres":
            print("        Recommend rolling back to the SQL Server copy: /db-backend-flip sqlserver")
        return 1
    if not healthy:
        print(
            f"\nRESULT: UNHEALTHY — base tables {base_tables}/{EXPECTED_TABLES}"
            f"{' and core table empty' if (core_rows or 0) == 0 else ''}."
        )
        if backend == "postgres":
            print("        Recommend rolling back to the SQL Server copy: /db-backend-flip sqlserver")
        return 1

    print(f"\nRESULT: HEALTHY — {backend} is live and populated ({base_tables} tables, {core_rows:,} core rows).")
    return 0


if __name__ == "__main__":
    code = main()
    sys.exit(code)
