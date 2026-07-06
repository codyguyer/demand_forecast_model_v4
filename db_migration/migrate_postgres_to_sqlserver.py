"""Mirror Azure Postgres ``sbfb_data`` -> SQL Server LocalDB ``Forecast_Database`` (backup refresh).

This is the REVERSE of ``migrate_sqlserver_to_postgres.py``. Since the 2026-06-10 cutover,
Postgres is the live source of truth and the SQL Server LocalDB copy is a frozen rollback that
drifts stale. Run this to refresh the SQL Server copy so it is a current backup of Postgres.

The SQL Server schema already exists (it is the origin of the PG mirror), so this only moves
DATA: each target table is cleared and reloaded from Postgres. Mechanics handled:

* FK constraints are disabled for the whole run (``NOCHECK CONSTRAINT ALL``) and re-enabled at the
  end (``WITH CHECK CHECK CONSTRAINT ALL``, falling back to untrusted enable if validation fails).
* Tables referenced by a FK cannot be ``TRUNCATE``d even with the FK disabled, so they are cleared
  with ``DELETE``; every other table uses ``TRUNCATE`` (fast, resets the identity seed).
* IDENTITY columns are loaded with ``SET IDENTITY_INSERT ON`` and the seed is corrected afterward
  with ``DBCC CHECKIDENT(..., RESEED, max_id)`` so future auto-inserts don't collide.
* Value coercion: PG ``bool`` -> ``bit`` (0/1), ``uuid.UUID`` -> canonical string, ``memoryview``
  (bytea) -> ``bytes``.

Source rows are streamed with a server-side (named) psycopg2 cursor so huge tables (holdout ~1.3M)
never fully materialize in memory. Target inserts use pyodbc ``fast_executemany``.

Connections come from ``.local/sql_connection.json`` via the shared backend layer
(``src.demand_forecast.sql.connect``); ``PGPASSWORD`` is env-only.

Usage::

    python -m db_migration.migrate_postgres_to_sqlserver --dry-run          # preview counts
    python -m db_migration.migrate_postgres_to_sqlserver                     # full mirror (all tables)
    python -m db_migration.migrate_postgres_to_sqlserver --tables dim_product fact_actuals_monthly
    python -m db_migration.migrate_postgres_to_sqlserver --skip-matching     # skip tables whose counts already match
"""
from __future__ import annotations

import argparse
import json
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
import sys
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.sql import connect, load_db_config


# --------------------------------------------------------------------------- #
# Introspection (SQL Server = target authority)
# --------------------------------------------------------------------------- #
def ss_base_tables(ss) -> List[str]:
    c = ss.cursor()
    c.execute(
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
    )
    return [r[0] for r in c.fetchall()]


def ss_columns(ss, table: str) -> List[str]:
    c = ss.cursor()
    c.execute(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_NAME=? ORDER BY ORDINAL_POSITION",
        table,
    )
    return [r[0] for r in c.fetchall()]


def ss_identity_cols(ss) -> Dict[str, str]:
    c = ss.cursor()
    c.execute(
        "SELECT t.name, c.name FROM sys.identity_columns c "
        "JOIN sys.tables t ON t.object_id=c.object_id"
    )
    return {t: col for t, col in c.fetchall()}


def ss_referenced_parents(ss) -> Set[str]:
    c = ss.cursor()
    c.execute("SELECT DISTINCT OBJECT_NAME(referenced_object_id) FROM sys.foreign_keys")
    return {r[0] for r in c.fetchall()}


def pg_columns(pg, schema: str, table: str) -> Set[str]:
    c = pg.cursor()
    c.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema=%s AND table_name=%s",
        (schema, table),
    )
    return {r[0] for r in c.fetchall()}


def ss_count(ss, table: str) -> int:
    c = ss.cursor()
    c.execute(f"SELECT COUNT(*) FROM dbo.[{table}]")
    return int(c.fetchone()[0])


def pg_count(pg, table: str) -> int:
    c = pg.cursor()
    c.execute(f'SELECT COUNT(*) FROM "{table}"')
    return int(c.fetchone()[0])


# --------------------------------------------------------------------------- #
# Value coercion PG -> SS
# --------------------------------------------------------------------------- #
def convert_row(row: Sequence) -> tuple:
    out = []
    for v in row:
        if isinstance(v, bool):
            out.append(1 if v else 0)
        elif isinstance(v, uuid.UUID):
            out.append(str(v))
        elif isinstance(v, memoryview):
            out.append(bytes(v))
        else:
            out.append(v)
    return tuple(out)


# --------------------------------------------------------------------------- #
# Constraint toggling
# --------------------------------------------------------------------------- #
def set_all_fks(ss, tables: List[str], enable: bool) -> List[str]:
    """Disable (enable=False) or re-enable (enable=True) all FK constraints. Returns warnings."""
    warns: List[str] = []
    c = ss.cursor()
    for t in tables:
        try:
            if enable:
                try:
                    c.execute(f"ALTER TABLE dbo.[{t}] WITH CHECK CHECK CONSTRAINT ALL")
                except Exception:
                    c.execute(f"ALTER TABLE dbo.[{t}] CHECK CONSTRAINT ALL")  # untrusted enable
                    warns.append(f"{t}: re-enabled FK(s) as untrusted (data failed WITH CHECK)")
            else:
                c.execute(f"ALTER TABLE dbo.[{t}] NOCHECK CONSTRAINT ALL")
        except Exception as ex:
            warns.append(f"{t}: constraint toggle failed: {ex}")
    ss.commit()
    return warns


# --------------------------------------------------------------------------- #
# Reload one table
# --------------------------------------------------------------------------- #
def reload_table(pg, ss, schema: str, table: str, col_names: List[str],
                 is_identity: Optional[str], referenced: bool, batch: int,
                 commit_every_rows: int) -> Dict:
    sel = ", ".join(f'"{c}"' for c in col_names)
    ins_cols = ", ".join(f"[{c}]" for c in col_names)
    marks = ", ".join("?" for _ in col_names)
    insert_sql = f"INSERT INTO dbo.[{table}] ({ins_cols}) VALUES ({marks})"

    scur = ss.cursor()
    # clear
    if referenced:
        scur.execute(f"DELETE FROM dbo.[{table}]")
    else:
        scur.execute(f"TRUNCATE TABLE dbo.[{table}]")
    if is_identity:
        scur.execute(f"SET IDENTITY_INSERT dbo.[{table}] ON")
    scur.fast_executemany = True

    # stream from PG via server-side cursor
    ncur = pg.cursor(name=f"mir_{table}")
    ncur.itersize = batch
    ncur.execute(f'SELECT {sel} FROM "{table}"')  # search_path already set on the connection

    loaded = 0
    since_commit = 0
    while True:
        rows = ncur.fetchmany(batch)
        if not rows:
            break
        payload = [convert_row(r) for r in rows]
        try:
            scur.executemany(insert_sql, payload)
        except Exception:
            # fall back to slow path to surface the offending row/type
            scur.fast_executemany = False
            scur.executemany(insert_sql, payload)
            scur.fast_executemany = True
        loaded += len(payload)
        since_commit += len(payload)
        if since_commit >= commit_every_rows:
            ss.commit()
            since_commit = 0
    ncur.close()

    if is_identity:
        scur.execute(f"SET IDENTITY_INSERT dbo.[{table}] OFF")
    ss.commit()

    # correct identity seed to max
    if is_identity and loaded > 0:
        s2 = ss.cursor()
        s2.execute(f"SELECT MAX([{is_identity}]) FROM dbo.[{table}]")
        mx = s2.fetchone()[0]
        if mx is not None:
            s2.execute(f"DBCC CHECKIDENT('dbo.[{table}]', RESEED, {int(mx)})")
        ss.commit()

    final_n = ss_count(ss, table)
    return {"table": table, "loaded": loaded, "target_rows_after": final_n}


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Mirror Postgres sbfb_data -> SQL Server LocalDB (backup refresh).")
    ap.add_argument("--tables", nargs="*", default=None, help="Subset of tables (default: all base tables).")
    ap.add_argument("--batch-size", type=int, default=2000)
    ap.add_argument("--commit-every-rows", type=int, default=50000, help="Commit the SS side every N rows within a table.")
    ap.add_argument("--skip-matching", action="store_true", help="Skip tables whose PG and SS row counts already match.")
    ap.add_argument("--dry-run", action="store_true", help="Report counts; do not write.")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    cfg = load_db_config()
    schema = cfg["postgres"]["schema"]

    pgw = connect(backend="postgres", autocommit=False)
    ssw = connect(backend="sqlserver", autocommit=False)
    pg = pgw._raw
    ss = ssw._raw

    all_tables = ss_base_tables(ss)
    tables = args.tables or all_tables
    unknown = sorted(set(tables) - set(all_tables))
    if unknown:
        sys.exit(f"Unknown tables (not SS base tables): {unknown}")

    identity = ss_identity_cols(ss)
    referenced = ss_referenced_parents(ss)

    print(f"Source PG schema: {schema} | target: SQL Server LocalDB | tables: {len(tables)} "
          f"| batch={args.batch_size} | dry_run={args.dry_run}")

    # dry-run: just show counts
    if args.dry_run:
        print(f"\n{'table':<46}{'pg':>10}{'ss':>10}{'delta':>10}")
        total_pg = 0
        for t in tables:
            pn, sn = pg_count(pg, t), ss_count(ss, t)
            total_pg += pn
            flag = "" if pn == sn else "  <-- differs"
            print(f"{t:<46}{pn:>10}{sn:>10}{pn-sn:>+10}{flag}")
        print(f"\nTotal PG rows across selected tables: {total_pg:,}")
        pgw.close(); ssw.close()
        return 0

    # plan clears/loads for the selected set; disable FKs across ALL tables (safe superset)
    warns = set_all_fks(ss, all_tables, enable=False)
    for w in warns:
        print("  [fk-disable]", w)

    results = []
    try:
        for t in tables:
            pn = pg_count(pg, t)
            sn = ss_count(ss, t)
            if args.skip_matching and pn == sn:
                print(f"  SKIP  {t:<46} counts match ({pn})")
                results.append({"table": t, "loaded": 0, "target_rows_after": sn, "source_rows": pn, "skipped": True, "match": True})
                continue
            cols = [c for c in ss_columns(ss, t) if c in pg_columns(pg, schema, t)]
            t0 = time.time()
            try:
                res = reload_table(
                    pg, ss, schema, t, cols, identity.get(t), t in referenced,
                    args.batch_size, args.commit_every_rows,
                )
                res["source_rows"] = pn
                res["match"] = res["target_rows_after"] == pn
                status = "OK" if res["match"] else "MISMATCH"
            except Exception as ex:
                ss.rollback()
                res = {"table": t, "loaded": 0, "source_rows": pn, "error": str(ex)}
                status = "ERROR"
            dt = time.time() - t0
            print(f"  {status:<8}{t:<46} loaded={res.get('loaded',0):>9} "
                  f"src={pn:>9} tgt={res.get('target_rows_after','?'):>9} ({dt:.1f}s)"
                  + (f"  !! {res['error']}" if res.get("error") else ""))
            results.append(res)
    finally:
        rewarns = set_all_fks(ss, all_tables, enable=True)
        for w in rewarns:
            print("  [fk-enable]", w)

    errors = [r for r in results if r.get("error")]
    mismatches = [r for r in results if r.get("match") is False and not r.get("error")]
    print("\nSUMMARY")
    print(f"  processed : {len(results)}")
    print(f"  errors    : {len(errors)}  {[r['table'] for r in errors]}")
    print(f"  mismatches: {len(mismatches)}  {[r['table'] for r in mismatches]}")
    out = REPO_ROOT / "db_migration" / "last_pg_to_ss_report.json"
    out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"  report    : {out}")

    pgw.close(); ssw.close()
    return 1 if (errors or mismatches) else 0


if __name__ == "__main__":
    raise SystemExit(main())
