"""Provision the Azure Postgres ``sbfb_data`` schema from the SQL Server blueprint.

This is the missing bootstrap step that the data-refresh (``migrate_sqlserver_to_postgres``)
and key/identity (``apply_structural_parity``) tools assume has already run. It
recreates, from SQL Server ``dbo`` onto Postgres ``sbfb_data``:

1. ``CREATE SCHEMA IF NOT EXISTS sbfb_data``
2. ``CREATE TABLE IF NOT EXISTS`` for every dbo base table, columns + nullability
   only (PRIMARY KEY / identity are left to ``apply_structural_parity``, and data
   to ``migrate_sqlserver_to_postgres`` — same division of labour as the original
   migration).
3. ``CREATE OR REPLACE VIEW`` for every dbo view, with a best-effort T-SQL->PG
   rewrite. Views are retried across passes (a view may depend on another), and
   any that still fail are reported for a manual fix — they are not needed for the
   pipeline to run, only for downstream consumers.

Idempotent and re-runnable: it is the standing recovery/bootstrap path so the PG
mirror can be rebuilt from SQL Server at any time (fresh environment, or a wiped
schema). Source: SQL Server via Windows auth (``.local``). Target: Postgres via
``PG*`` env (password env-only), schema ``TARGET_SCHEMA`` (default ``sbfb_data``).

Usage:
    python -m db_migration.provision_pg_schema --dry-run            # preview DDL only
    python -m db_migration.provision_pg_schema --tables-only        # schema + tables
    python -m db_migration.provision_pg_schema                      # tables + views
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]

from db_migration.migrate_sqlserver_to_postgres import (  # noqa: E402
    connect_postgres,
    connect_sqlserver,
)


# --------------------------------------------------------------------------- #
# SQL Server -> Postgres type mapping
# --------------------------------------------------------------------------- #
def pg_type(data_type: str, char_len, num_prec, num_scale) -> str:
    """Map a SQL Server column type to its Postgres equivalent.

    String types map to ``text`` (unbounded; avoids truncation and length drift —
    the data load validated row counts at cutover). Raises on an unmapped type so
    nothing is silently mis-provisioned.
    """
    t = data_type.lower()
    simple = {
        "int": "integer",
        "bigint": "bigint",
        "smallint": "smallint",
        "tinyint": "smallint",          # PG has no tinyint
        "bit": "boolean",
        "float": "double precision",
        "real": "real",
        "date": "date",
        "datetime": "timestamp",
        "datetime2": "timestamp",
        "smalldatetime": "timestamp",
        "datetimeoffset": "timestamptz",
        "time": "time",
        "uniqueidentifier": "uuid",
        "money": "numeric(19,4)",
        "smallmoney": "numeric(10,4)",
        "text": "text",
        "ntext": "text",
        "nvarchar": "text",
        "varchar": "text",
        "nchar": "text",
        "char": "text",
        "xml": "text",
        "varbinary": "bytea",
        "binary": "bytea",
        "image": "bytea",
    }
    if t in simple:
        return simple[t]
    if t in ("decimal", "numeric"):
        p = int(num_prec) if num_prec is not None else 38
        s = int(num_scale) if num_scale is not None else 0
        return f"numeric({p},{s})"
    raise ValueError(f"Unmapped SQL Server type: {data_type!r} (len={char_len}, prec={num_prec}, scale={num_scale})")


# --------------------------------------------------------------------------- #
# Tables
# --------------------------------------------------------------------------- #
def ss_base_tables(ss_cur) -> List[str]:
    ss_cur.execute(
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
    )
    return [r[0] for r in ss_cur.fetchall()]


def ss_columns(ss_cur, table: str) -> List[Tuple[str, str, bool]]:
    """Return [(column_name, pg_type, not_null), ...] in ordinal order."""
    ss_cur.execute(
        "SELECT COLUMN_NAME, DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, NUMERIC_PRECISION, "
        "NUMERIC_SCALE, IS_NULLABLE FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_NAME=? ORDER BY ORDINAL_POSITION",
        table,
    )
    out = []
    for name, dt, clen, prec, scale, nullable in ss_cur.fetchall():
        out.append((name, pg_type(dt, clen, prec, scale), str(nullable).upper() == "NO"))
    return out


def create_table_ddl(schema: str, table: str, cols: List[Tuple[str, str, bool]]) -> str:
    lines = []
    for name, typ, not_null in cols:
        lines.append(f'    "{name}" {typ}{" NOT NULL" if not_null else ""}')
    body = ",\n".join(lines)
    return f'CREATE TABLE IF NOT EXISTS {schema}."{table}" (\n{body}\n);'


# --------------------------------------------------------------------------- #
# Views (best-effort T-SQL -> Postgres rewrite)
# --------------------------------------------------------------------------- #
def ss_views(ss_cur) -> List[Tuple[str, str]]:
    ss_cur.execute(
        "SELECT TABLE_NAME, VIEW_DEFINITION FROM INFORMATION_SCHEMA.VIEWS "
        "WHERE TABLE_SCHEMA='dbo' ORDER BY TABLE_NAME"
    )
    return [(r[0], r[1] or "") for r in ss_cur.fetchall()]


def translate_view(schema: str, name: str, definition: str) -> str:
    """Rewrite a T-SQL view definition for Postgres (best effort)."""
    sql = definition
    # Normalise the CREATE ... VIEW dbo.<name> header to CREATE OR REPLACE VIEW <schema>."<name>"
    sql = re.sub(
        r"^\s*CREATE\s+(?:OR\s+ALTER\s+)?VIEW\s+(?:\[?dbo\]?\.)?\[?" + re.escape(name) + r"\]?",
        f'CREATE OR REPLACE VIEW {schema}."{name}"',
        sql,
        count=1,
        flags=re.IGNORECASE,
    )
    # Strip remaining dbo. qualifiers (objects resolve via search_path = schema).
    sql = re.sub(r"\[?dbo\]?\.", "", sql, flags=re.IGNORECASE)
    # [identifier] -> "identifier"
    sql = re.sub(r"\[([^\]]+)\]", r'"\1"', sql)
    # Common T-SQL idioms -> Postgres.
    sql = re.sub(r"\bISNULL\s*\(", "COALESCE(", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bGETDATE\s*\(\s*\)", "CURRENT_TIMESTAMP", sql, flags=re.IGNORECASE)
    sql = re.sub(r"\bGETUTCDATE\s*\(\s*\)", "(CURRENT_TIMESTAMP AT TIME ZONE 'UTC')", sql, flags=re.IGNORECASE)
    return sql.strip()


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Provision Postgres sbfb_data schema/tables/views from SQL Server.")
    ap.add_argument("--dry-run", action="store_true", help="Print DDL; do not execute.")
    ap.add_argument("--tables-only", action="store_true", help="Schema + tables; skip views.")
    ap.add_argument("--views-only", action="store_true", help="Views only (tables assumed present).")
    ap.add_argument("--view-passes", type=int, default=4, help="Retry passes for inter-dependent views.")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    ss_conn = connect_sqlserver()
    ss_cur = ss_conn.cursor()

    if args.dry_run:
        pg_conn = None
        schema = "sbfb_data"
        pg_cur = None
    else:
        pg_conn, schema = connect_postgres()
        pg_cur = pg_conn.cursor()

    results: Dict[str, object] = {"schema": schema, "tables": [], "views": [], "errors": []}

    def run_ddl(label: str, ddl: str, bucket: str) -> None:
        if args.dry_run:
            print(f"-- {label}\n{ddl}\n")
            results[bucket].append({"name": label, "dry_run": True})
            return
        try:
            pg_cur.execute("SAVEPOINT sp")
            pg_cur.execute(ddl)
            pg_cur.execute("RELEASE SAVEPOINT sp")
            print(f"  OK    {label}")
            results[bucket].append({"name": label, "ok": True})
        except Exception as ex:
            pg_cur.execute("ROLLBACK TO SAVEPOINT sp")
            print(f"  FAIL  {label}: {str(ex).splitlines()[0][:120]}")
            results["errors"].append({"name": label, "error": str(ex)})

    # Schema
    if not args.views_only:
        if not args.dry_run:
            pg_cur.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
            pg_conn.commit()
        print(f"Schema: {schema} (created if missing)")

        # Tables
        tables = ss_base_tables(ss_cur)
        print(f"Provisioning {len(tables)} tables...")
        for t in tables:
            cols = ss_columns(ss_cur, t)
            run_ddl(t, create_table_ddl(schema, t, cols), "tables")
        if not args.dry_run:
            pg_conn.commit()

    # Views (retry passes for inter-view dependencies)
    if not args.tables_only:
        views = ss_views(ss_cur)
        print(f"Provisioning {len(views)} views (up to {args.view_passes} passes)...")
        pending = list(views)
        for _pass in range(args.view_passes):
            if not pending:
                break
            still: List[Tuple[str, str]] = []
            for name, definition in pending:
                ddl = translate_view(schema, name, definition)
                if args.dry_run:
                    print(f"-- VIEW {name}\n{ddl}\n")
                    continue
                try:
                    pg_cur.execute("SAVEPOINT spv")
                    pg_cur.execute(ddl)
                    pg_cur.execute("RELEASE SAVEPOINT spv")
                    print(f"  OK    view {name}")
                except Exception:
                    pg_cur.execute("ROLLBACK TO SAVEPOINT spv")
                    still.append((name, definition))
            if not args.dry_run:
                pg_conn.commit()
            pending = still
        if args.dry_run:
            for name, _ in views:
                results["views"].append({"name": name, "dry_run": True})
        else:
            for name, definition in views:
                if (name, definition) not in pending:
                    results["views"].append({"name": name, "ok": True})
            for name, definition in pending:
                # Last attempt's error for the report.
                try:
                    pg_cur.execute("SAVEPOINT spv")
                    pg_cur.execute(translate_view(schema, name, definition))
                    pg_cur.execute("RELEASE SAVEPOINT spv")
                    results["views"].append({"name": name, "ok": True})
                except Exception as ex:
                    pg_cur.execute("ROLLBACK TO SAVEPOINT spv")
                    results["errors"].append({"name": f"view {name}", "error": str(ex)})
            pg_conn.commit()

    ss_cur.close()
    ss_conn.close()
    if pg_conn is not None:
        pg_cur.close()
        pg_conn.close()

    n_tables = len([r for r in results["tables"] if r.get("ok") or r.get("dry_run")])
    n_views = len([r for r in results["views"] if r.get("ok") or r.get("dry_run")])
    print("\nSUMMARY")
    print(f"  tables: {n_tables}")
    print(f"  views : {n_views}")
    print(f"  errors: {len(results['errors'])}  {[e['name'] for e in results['errors']]}")
    if not args.dry_run:
        out = REPO_ROOT / "db_migration" / "last_provision_report.json"
        out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
        print(f"  report: {out}")
    return 1 if results["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
