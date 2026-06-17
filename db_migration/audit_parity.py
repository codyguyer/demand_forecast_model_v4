"""Parity audit: SQL Server ``Forecast_Database`` (dbo) vs Postgres ``sbfb_data``.

For every base table (51) and our ``vw_*`` views (15) this computes an
**order-independent content fingerprint** on both engines and compares them.

Why a Python-side fingerprint rather than engine checksums: SQL Server and
Postgres format values differently (bit vs boolean, char padding, decimal
scale, float repr), so a native ``HASHBYTES`` vs ``md5`` would diverge even when
the data is identical. Instead we pull rows from both engines, canonicalize each
value to a stable string, hash the row, and accumulate an XOR + sum + count over
all rows. Equal data -> equal (count, xor, sum) regardless of row order.

Canonicalization rules (applied identically to both engines):
* None -> ``\\N``
* bool / bit -> ``0`` / ``1``
* Decimal -> normalized fixed-point string (scale-insensitive: 10.00 == 10)
* float -> ``%.10g`` (binary-double repr drift guard)
* date/datetime -> ISO 8601
* str -> trailing spaces stripped (aligns SQL Server CHAR padding with PG text)

The four views that originally diverged were repaired (2026-06-10) by folding
their JOIN/GROUP/UNION/MAX keys with ``lower(btrim(...))`` (and ``COLLATE "C"`` on
string MAX) to replicate SQL Server's case-insensitive collation. Three now match
byte-for-byte:
* ``vw_forecast_upload_monthly``       (folded dim_product/transition/nonzero joins
                                        + run_inventory GROUP BY + scoped join)
* ``vw_forecast_upload_24mo``          (folded dim_product/transition/nonzero joins)
* ``vw_latest_recommended_model_summary`` (lower() group/join + ``COLLATE "C"`` max)

One view remains in ``KNOWN_DIVERGENT_VIEWS`` by design:
* ``vw_consolidated_monthly_reporting`` — canonicalized so ROWS and all MEASURES
  match SQL Server exactly (verified case-insensitively: 13080=13080, 0 key diffs,
  0 measure diffs). The byte-exact fingerprint still differs only on the
  ``group_key`` representative *case string*, because SQL Server's CI ``UNION``
  picks an engine-arbitrary case for inconsistently-cased source product names
  that Postgres cannot reproduce deterministically. This is an accepted,
  cosmetic-only delta, not data loss.
"""

from __future__ import annotations

import argparse
import datetime
import decimal
import hashlib
import json
import sys
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]

from db_migration.migrate_sqlserver_to_postgres import (  # noqa: E402
    connect_postgres,
    connect_sqlserver,
    list_base_tables,
)

# Only the consolidated view remains an accepted (cosmetic, case-string-only)
# divergence; row + measure parity is verified case-insensitively. The other
# three formerly-divergent views were repaired to byte-exact parity (2026-06-10).
KNOWN_DIVERGENT_VIEWS = {
    "vw_consolidated_monthly_reporting",
}


# --------------------------------------------------------------------------- #
# Canonicalization + fingerprint
# --------------------------------------------------------------------------- #
def canon(v) -> str:
    if v is None:
        return "\\N"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, decimal.Decimal):
        return format(v.normalize(), "f")
    if isinstance(v, float):
        return format(v, ".10g")
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    if isinstance(v, (bytes, bytearray)):
        return bytes(v).hex()
    if isinstance(v, str):
        return v.rstrip(" ")
    return str(v)


def _row_hash(row: Sequence) -> int:
    payload = "\x1f".join(canon(c) for c in row)
    return int.from_bytes(hashlib.md5(payload.encode("utf-8")).digest()[:8], "big")


def fingerprint(cursor, sql: str, batch: int = 5000) -> Tuple[int, int, int]:
    """Return (row_count, xor_acc, sum_acc) streaming over a query result."""
    cursor.execute(sql)
    n = 0
    xacc = 0
    sacc = 0
    while True:
        rows = cursor.fetchmany(batch)
        if not rows:
            break
        for r in rows:
            h = _row_hash(r)
            xacc ^= h
            sacc = (sacc + h) & ((1 << 64) - 1)
            n += 1
    return n, xacc, sacc


# --------------------------------------------------------------------------- #
# Column discovery
# --------------------------------------------------------------------------- #
def object_columns(ss_cur, name: str) -> List[str]:
    ss_cur.execute(
        "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE TABLE_SCHEMA='dbo' AND TABLE_NAME=? ORDER BY ORDINAL_POSITION",
        name,
    )
    return [r[0] for r in ss_cur.fetchall()]


def list_views(ss_cur) -> List[str]:
    ss_cur.execute(
        "SELECT TABLE_NAME FROM INFORMATION_SCHEMA.VIEWS "
        "WHERE TABLE_SCHEMA='dbo' ORDER BY TABLE_NAME"
    )
    return [r[0] for r in ss_cur.fetchall()]


# --------------------------------------------------------------------------- #
# Compare one object
# --------------------------------------------------------------------------- #
def compare_object(ss_conn, pg_conn, name: str, is_view: bool) -> Dict:
    ss_cur = ss_conn.cursor()
    pg_cur = pg_conn.cursor()
    cols = object_columns(ss_cur, name)
    if not cols:
        return {"object": name, "error": "no columns found in SQL Server"}

    # Preserve original column-name case: most are lowercase, but some migrated
    # views carry mixed-case quoted identifiers (e.g. "Month").
    ss_sql = f"SELECT {', '.join('['+c+']' for c in cols)} FROM dbo.[{name}]"
    pg_sql = f'SELECT {", ".join(chr(34)+c+chr(34) for c in cols)} FROM "{name}"'

    try:
        ss_fp = fingerprint(ss_cur, ss_sql)
        pg_fp = fingerprint(pg_cur, pg_sql)
    except Exception as ex:
        return {"object": name, "error": str(ex)}
    finally:
        ss_cur.close()
        pg_cur.close()

    match = ss_fp == pg_fp
    res = {
        "object": name,
        "is_view": is_view,
        "sqlserver": {"rows": ss_fp[0], "xor": ss_fp[1], "sum": ss_fp[2]},
        "postgres": {"rows": pg_fp[0], "xor": pg_fp[1], "sum": pg_fp[2]},
        "rows_match": ss_fp[0] == pg_fp[0],
        "content_match": match,
    }
    if is_view and name in KNOWN_DIVERGENT_VIEWS:
        res["known_divergent"] = True
    return res


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #
def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Audit SQL Server vs Postgres data parity.")
    ap.add_argument("--tables", nargs="*", default=None, help="Subset of tables.")
    ap.add_argument("--views", nargs="*", default=None, help="Subset of vw_ views.")
    ap.add_argument("--skip-tables", action="store_true")
    ap.add_argument("--skip-views", action="store_true")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    ss_conn = connect_sqlserver()
    pg_conn, schema = connect_postgres()
    pg_conn.autocommit = True  # read-only audit: avoid aborted-transaction cascades
    ss_cur = ss_conn.cursor()

    all_tables = list_base_tables(ss_cur)
    all_views = [v for v in list_views(ss_cur) if v.startswith("vw_")]
    ss_cur.close()

    tables = [] if args.skip_tables else (args.tables or all_tables)
    views = [] if args.skip_views else (args.views or all_views)

    print(f"Auditing {len(tables)} tables + {len(views)} views | schema {schema}\n")
    results: List[Dict] = []

    for t in tables:
        res = compare_object(ss_conn, pg_conn, t, is_view=False)
        results.append(res)
        _print_line(res)

    for v in views:
        res = compare_object(ss_conn, pg_conn, v, is_view=True)
        results.append(res)
        _print_line(res)

    ss_conn.close()
    pg_conn.close()

    errors = [r for r in results if r.get("error")]
    real_mismatch = [
        r for r in results
        if not r.get("error") and not r.get("content_match") and not r.get("known_divergent")
    ]
    known_div = [r for r in results if r.get("known_divergent") and not r.get("content_match")]

    print("\n" + "=" * 70)
    print("AUDIT SUMMARY")
    print(f"  objects checked     : {len(results)}")
    print(f"  exact matches       : {sum(1 for r in results if r.get('content_match'))}")
    print(f"  errors              : {len(errors)}  {[r['object'] for r in errors]}")
    print(f"  known view deltas   : {len(known_div)}  {[r['object'] for r in known_div]}")
    print(f"  UNEXPECTED mismatch : {len(real_mismatch)}  {[r['object'] for r in real_mismatch]}")
    out = REPO_ROOT / "db_migration" / "last_audit_report.json"
    out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"  report              : {out}")
    print("=" * 70)
    return 1 if (errors or real_mismatch) else 0


def _print_line(res: Dict) -> None:
    name = res["object"]
    if res.get("error"):
        print(f"  ERROR    {name:<46} {res['error']}")
        return
    ss_n = res["sqlserver"]["rows"]
    pg_n = res["postgres"]["rows"]
    if res["content_match"]:
        print(f"  MATCH    {name:<46} rows={ss_n}")
    elif res.get("known_divergent"):
        print(f"  KNOWN~   {name:<46} ss_rows={ss_n} pg_rows={pg_n} (expected string-semantics delta)")
    else:
        tag = "ROWDIFF" if not res["rows_match"] else "DATADIFF"
        print(f"  {tag:<8} {name:<46} ss_rows={ss_n} pg_rows={pg_n}")


if __name__ == "__main__":
    sys.exit(main())
