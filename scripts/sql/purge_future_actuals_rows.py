"""Purge unclosed-month (current/future) rows from dbo.fact_actuals_monthly.

Background: the actuals workbook carries full-year rows with zeros in months
that have not happened yet. Loaders in ``upsert_all``/``replace_all`` modes
historically wrote those rows verbatim, planting zero "demand" for future
months that any reader without a month cutoff mis-counts as real data (this
invalidated a round of the 2026-08 whiplash validation). Both loaders now
drop unclosed months at load time; this script removes what already landed,
and is safe to re-run any time the pattern recurs.

A row is purged when ``month_start`` >= the first day of the current month.
Rows for the current month are included on purpose: partial-month data is just
as misleading as zeros, and the month reloads in full once it closes.

Safe by default: prints what it would delete and writes a CSV backup. Pass
``--execute`` to actually delete (single transaction, post-check).

Usage:
    python -m scripts.sql.purge_future_actuals_rows            # dry-run + backup
    python -m scripts.sql.purge_future_actuals_rows --execute  # delete for real
"""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timezone
from pathlib import Path

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.sql import connect

SQL_DEFAULTS = load_sql_defaults()
TABLE = "fact_actuals_monthly"
BASE_DIR = Path(__file__).resolve().parents[2]


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Purge unclosed-month rows from fact_actuals_monthly."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--execute", action="store_true",
                    help="Perform the delete (default: dry-run).")
    ap.add_argument("--backup-dir", default=None,
                    help="Where to write the CSV backup (default: .local/backups).")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    cutoff = date.today().replace(day=1)

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        cur.execute(
            f"SELECT product_code, bu_code, month_start, actuals, bookings, "
            f"source_file, load_batch_id, load_dtm "
            f"FROM dbo.{TABLE} WHERE month_start >= ? "
            f"ORDER BY month_start, bu_code, product_code",
            cutoff,
        )
        doomed = cur.fetchall()
        if not doomed:
            print(f"Nothing to purge: no rows with month_start >= {cutoff}.")
            return 0

        nonzero = [r for r in doomed
                   if (r[3] or 0) != 0 or (r[4] or 0) != 0]
        by_month: dict = {}
        for r in doomed:
            by_month[r[2]] = by_month.get(r[2], 0) + 1
        print(f"Rows with month_start >= {cutoff}: {len(doomed)}")
        for m in sorted(by_month):
            print(f"  {m}: {by_month[m]} row(s)")
        if nonzero:
            print(f"NOTE: {len(nonzero)} of these carry a nonzero actuals/bookings "
                  f"value (partial-month data). They are purged too -- the month "
                  f"reloads in full once it closes. Examples:")
            for r in nonzero[:5]:
                print(f"  {r[2]} {r[1]}/{r[0]}: actuals={r[3]} bookings={r[4]}")

        backup_dir = Path(args.backup_dir) if args.backup_dir else BASE_DIR / ".local" / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = backup_dir / f"purge_future_actuals_{stamp}.csv"
        with open(backup_path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["product_code", "bu_code", "month_start", "actuals",
                        "bookings", "source_file", "load_batch_id", "load_dtm"])
            w.writerows(doomed)
        print(f"Backup written: {backup_path}")

        if not args.execute:
            print("\nDRY-RUN: nothing deleted. Re-run with --execute to purge.")
            return 0

        cur.execute(f"DELETE FROM dbo.{TABLE} WHERE month_start >= ?", cutoff)
        cur.execute(f"SELECT COUNT(*) FROM dbo.{TABLE} WHERE month_start >= ?", cutoff)
        remaining = int(cur.fetchone()[0])
        if remaining:
            conn.rollback()
            print(f"ERROR: {remaining} row(s) still present after delete; "
                  f"ROLLED BACK.")
            return 1
        conn.commit()
        print(f"Deleted {len(doomed)} row(s). Post-check clean (0 remaining >= {cutoff}).")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
