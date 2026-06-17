"""Reload the Azure Postgres ``sbfb_data`` mirror from SQL Server ``Forecast_Database``.

This is a repeatable, resumable **data refresh** tool. The Postgres tables already
exist (provisioned by the original migration); this script truncates each target
table and reloads its rows from SQL Server so the mirror carries the latest data.
Postgres **views are live queries over those tables**, so they reflect the new data
automatically — no view rebuild is needed unless a definition drifted (the parity
audit checks that separately).

Source connection: SQL Server via Windows auth, read from ``.local/sql_connection.json``.
Target connection: Postgres via standard ``PG*`` environment variables
(``PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE/PGSSLMODE``) plus ``TARGET_SCHEMA``
(default ``sbfb_data``). The password is **env-only** (``PGPASSWORD``).

Usage examples
--------------
    # full refresh of all 51 tables (skips tables whose counts already match)
    python -m db_migration.migrate_sqlserver_to_postgres

    # force reload even when counts match, just two tables
    python -m db_migration.migrate_sqlserver_to_postgres --force --tables fact_actuals_monthly dim_product

    # preview only
    python -m db_migration.migrate_sqlserver_to_postgres --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_SQL = REPO_ROOT / ".local" / "sql_connection.json"


# --------------------------------------------------------------------------- #
# Connections
# --------------------------------------------------------------------------- #
def connect_sqlserver():
    import pyodbc

    cfg = json.loads(LOCAL_SQL.read_text(encoding="utf-8"))
    conn = pyodbc.connect(
        f"Driver={{{cfg['driver']}}};Server={cfg['server']};Database={cfg['database']};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=True,
    )
    # Return GUIDs as canonical strings so the PG uuid columns accept them.
    conn.add_output_converter(-11, lambda v: str(uuid.UUID(bytes_le=v)) if v else None)  # SQL_GUID
    return conn


def connect_postgres():
    import psycopg2

    # Non-secret params: env var wins, else the .local postgres block, else default.
    pg_file = {}
    if LOCAL_SQL.exists():
        try:
            pg_file = json.loads(LOCAL_SQL.read_text(encoding="utf-8")).get("postgres", {}) or {}
        except Exception:
            pg_file = {}

    def pick(env_key, file_key, default):
        return os.getenv(env_key) or str(pg_file.get(file_key) or "") or default

    host = pick("PGHOST", "host", "")
    pwd = os.getenv("PGPASSWORD")  # password is env-only by policy
    if not host:
        sys.exit("Postgres host not set (PGHOST env or .local postgres.host).")
    if not pwd:
        sys.exit("PGPASSWORD is not set — the Postgres password must come from the environment.")
    schema = pick("TARGET_SCHEMA", "schema", "sbfb_data")
    conn = psycopg2.connect(
        host=host,
        port=int(pick("PGPORT", "port", "5432")),
        dbname=pick("PGDATABASE", "dbname", "ODS"),
        user=pick("PGUSER", "user", "cguyer"),
        password=pwd,
        sslmode=pick("PGSSLMODE", "sslmode", "require"),
        # TCP keepalives keep long-lived SSL pulls from stalling on idle drops.
        keepalives=1,
        keepalives_idle=30,
        keepalives_interval=10,
        keepalives_count=5,
        connect_timeout=30,
    )
    conn.autocommit = False
    cur = conn.cursor()
    cur.execute(f"SET search_path TO {schema}")
    cur.close()
    conn.commit()
    return conn, schema


# --------------------------------------------------------------------------- #
# Schema introspection / value conversion
# --------------------------------------------------------------------------- #
def list_base_tables(ss_cur) -> List[str]:
    ss_cur.execute(
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
    )
    return [r[0] for r in ss_cur.fetchall()]


def table_columns(ss_cur, table: str) -> List[Tuple[str, str]]:
    """Return [(column_name, data_type), ...] in ordinal order."""
    ss_cur.execute(
        "SELECT COLUMN_NAME, DATA_TYPE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_NAME=? ORDER BY ORDINAL_POSITION",
        table,
    )
    return [(r[0], r[1].lower()) for r in ss_cur.fetchall()]


def _bit_converter(v):
    if v is None:
        return None
    return bool(v)


def build_row_converter(cols: Sequence[Tuple[str, str]]) -> Callable[[Sequence], tuple]:
    """Build a per-row converter that fixes type mismatches PG won't coerce.

    The only mandatory fix is SQL Server ``bit`` -> Postgres ``boolean`` (PG does
    not implicitly cast 0/1). GUIDs are already stringified by the output converter.
    """
    bit_idx = [i for i, (_, dt) in enumerate(cols) if dt == "bit"]
    if not bit_idx:
        return lambda row: tuple(row)

    def convert(row):
        out = list(row)
        for i in bit_idx:
            out[i] = _bit_converter(out[i])
        return tuple(out)

    return convert


# --------------------------------------------------------------------------- #
# Reload one table
# --------------------------------------------------------------------------- #
def source_count(ss_cur, table: str) -> int:
    ss_cur.execute(f"SELECT COUNT(*) FROM dbo.[{table}]")
    return int(ss_cur.fetchone()[0])


def target_count(pg_cur, table: str) -> Optional[int]:
    try:
        pg_cur.execute(f'SELECT COUNT(*) FROM "{table}"')
        return int(pg_cur.fetchone()[0])
    except Exception:
        return None  # table missing in PG


def reload_table(ss_conn, pg_conn, table: str, batch_size: int, dry_run: bool) -> Dict:
    from psycopg2.extras import execute_values

    ss_cur = ss_conn.cursor()
    pg_cur = pg_conn.cursor()

    cols = table_columns(ss_cur, table)
    col_names = [c for c, _ in cols]
    convert = build_row_converter(cols)
    src_n = source_count(ss_cur, table)

    if dry_run:
        tgt_n = target_count(pg_cur, table)
        ss_cur.close()
        pg_cur.close()
        return {"table": table, "source_rows": src_n, "target_rows_before": tgt_n, "loaded": 0, "dry_run": True}

    # PG table must exist (provisioned by original migration).
    if target_count(pg_cur, table) is None:
        ss_cur.close()
        pg_cur.close()
        return {"table": table, "source_rows": src_n, "error": "target table missing in Postgres", "loaded": 0}

    quoted_cols = ", ".join(f'"{c}"' for c in col_names)
    insert_sql = f'INSERT INTO "{table}" ({quoted_cols}) VALUES %s'

    try:
        pg_cur.execute(f'TRUNCATE TABLE "{table}"')
        ss_cur.execute(f"SELECT {', '.join('['+c+']' for c in col_names)} FROM dbo.[{table}]")
        loaded = 0
        while True:
            batch = ss_cur.fetchmany(batch_size)
            if not batch:
                break
            rows = [convert(r) for r in batch]
            execute_values(pg_cur, insert_sql, rows, page_size=batch_size)
            loaded += len(rows)
        pg_conn.commit()
    except Exception as ex:
        pg_conn.rollback()
        ss_cur.close()
        pg_cur.close()
        return {"table": table, "source_rows": src_n, "error": str(ex), "loaded": 0}

    pg_cur2 = pg_conn.cursor()
    final_n = target_count(pg_cur2, table)
    pg_cur2.close()
    ss_cur.close()
    pg_cur.close()
    return {
        "table": table,
        "source_rows": src_n,
        "loaded": loaded,
        "target_rows_after": final_n,
        "match": final_n == src_n,
    }


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Reload Postgres sbfb_data from SQL Server (data refresh).")
    ap.add_argument("--tables", nargs="*", default=None, help="Subset of tables (default: all base tables).")
    ap.add_argument("--batch-size", type=int, default=5000)
    ap.add_argument("--force", action="store_true", help="Reload even if row counts already match.")
    ap.add_argument("--dry-run", action="store_true", help="Report counts; do not write.")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    ss_conn = connect_sqlserver()
    pg_conn, schema = connect_postgres()
    ss_cur = ss_conn.cursor()
    pg_cur = pg_conn.cursor()

    all_tables = list_base_tables(ss_cur)
    tables = args.tables or all_tables
    unknown = sorted(set(tables) - set(all_tables))
    if unknown:
        sys.exit(f"Unknown tables (not base tables in dbo): {unknown}")

    print(f"Target schema: {schema} | tables to process: {len(tables)} | batch={args.batch_size} "
          f"| force={args.force} | dry_run={args.dry_run}")

    results = []
    for t in tables:
        if not args.force and not args.dry_run:
            src_n = source_count(ss_cur, t)
            tgt_n = target_count(pg_cur, t)
            if tgt_n is not None and tgt_n == src_n:
                print(f"  SKIP  {t:<46} counts match ({src_n})")
                results.append({"table": t, "source_rows": src_n, "skipped": True, "match": True})
                continue
        t0 = time.time()
        res = reload_table(ss_conn, pg_conn, t, args.batch_size, args.dry_run)
        dt = time.time() - t0
        status = "ERROR" if res.get("error") else ("DRY" if res.get("dry_run") else ("OK" if res.get("match") else "MISMATCH"))
        print(f"  {status:<6}{t:<46} loaded={res.get('loaded',0):>9} "
              f"src={res.get('source_rows','?')} tgt={res.get('target_rows_after', res.get('target_rows_before','?'))} ({dt:.1f}s)"
              + (f"  !! {res['error']}" if res.get("error") else ""))
        results.append(res)

    ss_cur.close()
    pg_cur.close()
    ss_conn.close()
    pg_conn.close()

    errors = [r for r in results if r.get("error")]
    mismatches = [r for r in results if r.get("match") is False and not r.get("error")]
    print("\nSUMMARY")
    print(f"  processed : {len(results)}")
    print(f"  errors    : {len(errors)}  {[r['table'] for r in errors]}")
    print(f"  mismatches: {len(mismatches)}  {[r['table'] for r in mismatches]}")
    out = REPO_ROOT / "db_migration" / "last_reload_report.json"
    out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"  report    : {out}")
    return 1 if (errors or mismatches) else 0


if __name__ == "__main__":
    raise SystemExit(main())
