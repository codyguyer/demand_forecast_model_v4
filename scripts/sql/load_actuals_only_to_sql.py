import argparse
import json
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import resolve_input_file
from src.demand_forecast.sql import connect, upsert

BASE_DIR = Path(__file__).resolve().parents[2]
DEFAULT_ACTUALS_FILE = "all_products_actuals_and_bookings.xlsx"
SQL_DEFAULTS = load_sql_defaults()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Load only actuals/bookings data into dbo.fact_actuals_monthly.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--actuals-file", default=DEFAULT_ACTUALS_FILE)
    ap.add_argument(
        "--sheet-name",
        default=None,
        help="Optional explicit sheet name. If omitted, tries 'Revised Actuals' then first sheet.",
    )
    ap.add_argument(
        "--mode",
        choices=["append_new_completed_months", "upsert_all", "replace_all"],
        default="append_new_completed_months",
        help=(
            "Load behavior: append_new_completed_months (default) only inserts months newer than current max loaded "
            "completed month; upsert_all refreshes all workbook rows by Product/BU/Month; "
            "replace_all truncates and reloads entire table."
        ),
    )
    ap.add_argument(
        "--as-of-date",
        default=None,
        help="Optional reference date (YYYY-MM-DD) for completed-month cutoff; defaults to today.",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview row counts/cutoffs without writing to SQL.",
    )
    ap.add_argument(
        "--include-incomplete-months",
        action="store_true",
        help=(
            "Also load current/future months from the workbook. Default OFF: the "
            "workbook carries full-year rows with zeros in unclosed months, and "
            "loading them plants misleading zero 'demand' in the fact table "
            "(2026-08 audit finding). Only pass this deliberately."
        ),
    )
    ap.add_argument(
        "--replace",
        action="store_true",
        help="Deprecated alias for --mode replace_all.",
    )
    return ap.parse_args()


def normalize_code(value: object) -> Optional[str]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    raw = str(value).strip()
    if not raw:
        return None
    if raw.endswith(".0"):
        try:
            raw = str(int(float(raw)))
        except Exception:
            pass
    return raw.upper()


def load_canonical_case_map(cur) -> dict:
    """Return {lower(btrim(product_code)) -> catalog product_code} from dim_product.

    dim_product is the naming authority for the whole system (planning sheets,
    shipments split labels, the forecast-upload views all use its casing). The
    actuals loader historically ``.upper()``-ed every code, which diverged from
    the catalog and — when a second casing was ever written for the same SKU —
    produced an orphaned duplicate series (the upsert key is the literal
    product_code). Canonicalizing to this map makes the actuals casing
    deterministic and catalog-aligned so no future load can create a case twin.

    Raises if the catalog itself contains case-insensitive collisions, which
    would make canonicalization ambiguous.
    """
    cur.execute("SELECT DISTINCT product_code FROM dbo.dim_product WHERE product_code IS NOT NULL")
    canon: dict = {}
    collisions: dict = {}
    for row in cur.fetchall():
        pc = row[0]
        if pc is None:
            continue
        pc = str(pc).strip()
        key = pc.lower()
        if not key:
            continue
        if key in canon and canon[key] != pc:
            collisions.setdefault(key, {canon[key]}).add(pc)
        else:
            canon.setdefault(key, pc)
    if collisions:
        raise ValueError(
            "dim_product has case-insensitive product_code collisions; cannot "
            f"canonicalize actuals casing: {collisions}"
        )
    return canon


def apply_canonical_case(code: Optional[str], canon_map: dict) -> Optional[str]:
    """Map a normalized code to its catalog casing when a case-insensitive
    match exists; otherwise leave it as-is (numeric / non-catalog codes)."""
    if code is None:
        return None
    return canon_map.get(str(code).strip().lower(), code)


def load_actuals_df(path: Path, sheet_name: Optional[str]) -> pd.DataFrame:
    xls = pd.ExcelFile(path)
    chosen = sheet_name
    if chosen is None:
        if "Revised Actuals" in xls.sheet_names:
            chosen = "Revised Actuals"
        else:
            chosen = xls.sheet_names[0]
    df = pd.read_excel(path, sheet_name=chosen)
    required = {"Product", "Division", "Month", "Actuals"}
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Missing required columns in {path.name}/{chosen}: {missing}")
    return df


def prep_rows(df: pd.DataFrame, source_file: str, load_batch_id: str, canon_map: Optional[dict] = None):
    data = df.copy()
    data["Product"] = data["Product"].apply(normalize_code)
    if canon_map:
        data["Product"] = data["Product"].apply(lambda c: apply_canonical_case(c, canon_map))
    data["Division"] = data["Division"].apply(normalize_code)
    data["Month"] = pd.to_datetime(data["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    data["Actuals"] = pd.to_numeric(data["Actuals"], errors="coerce")
    if "Bookings" in data.columns:
        data["Bookings"] = pd.to_numeric(data["Bookings"], errors="coerce")
    else:
        data["Bookings"] = pd.NA

    data = data.dropna(subset=["Product", "Division", "Month"])
    grouped = (
        data.groupby(["Product", "Division", "Month"], as_index=False)
        # Bookings keeps missing as NULL (min_count=1): a plain sum turns an
        # all-NaN group into 0, which is how the 2026-10-01 grid shift wrote
        # Bookings = 0 over all history. Actuals stays a plain sum because the
        # planning sheets read COALESCE(actuals, bookings, 0).
        .agg({"Actuals": "sum", "Bookings": lambda s: s.sum(min_count=1)})
        .sort_values(["Product", "Division", "Month"])
    )

    rows = []
    for _, r in grouped.iterrows():
        month_date = pd.to_datetime(r["Month"]).date()
        actuals = None if pd.isna(r["Actuals"]) else float(r["Actuals"])
        bookings = None if pd.isna(r["Bookings"]) else float(r["Bookings"])
        rows.append(
            (
                actuals,
                bookings,
                source_file,
                load_batch_id,
                r["Product"],
                r["Division"],
                month_date,
            )
        )
    return grouped, rows


def last_completed_month(as_of: Optional[date] = None) -> pd.Timestamp:
    ref = pd.Timestamp(as_of or pd.Timestamp.today().date()).normalize()
    first_of_month = ref.replace(day=1)
    return first_of_month - pd.DateOffset(months=1)


def query_max_loaded_month(cur, cutoff_month: pd.Timestamp) -> Optional[pd.Timestamp]:
    cur.execute(
        "SELECT MAX(month_start) FROM dbo.fact_actuals_monthly WHERE month_start <= ?",
        cutoff_month.date(),
    )
    row = cur.fetchone()
    if not row or row[0] is None:
        return None
    return pd.Timestamp(row[0]).to_period("M").to_timestamp()


def rows_from_grouped(grouped: pd.DataFrame, source_file: str, load_batch_id: str):
    rows = []
    for _, r in grouped.iterrows():
        month_date = pd.to_datetime(r["Month"]).date()
        actuals = None if pd.isna(r["Actuals"]) else float(r["Actuals"])
        bookings = None if pd.isna(r["Bookings"]) else float(r["Bookings"])
        rows.append(
            (
                actuals,
                bookings,
                source_file,
                load_batch_id,
                r["Product"],
                r["Division"],
                month_date,
            )
        )
    return rows


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("No SQL server provided. Pass --server or set .local/sql_connection.json")

    actuals_file_arg = Path(args.actuals_file)
    if actuals_file_arg.is_absolute():
        actuals_file = actuals_file_arg
    else:
        actuals_file = resolve_input_file(actuals_file_arg.name)

    mode = args.mode
    if args.replace:
        mode = "replace_all"

    as_of_date = None
    if args.as_of_date:
        as_of_date = pd.Timestamp(args.as_of_date).date()

    df = load_actuals_df(actuals_file, args.sheet_name)
    batch_id = str(uuid.uuid4())

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        canon_map = load_canonical_case_map(cur)
        grouped, _ = prep_rows(df, actuals_file.name, batch_id, canon_map=canon_map)
        cutoff_month = None
        max_loaded_month = None
        grouped_to_load = grouped
        incomplete_rows_dropped = 0
        if not args.include_incomplete_months:
            # ALL modes drop unclosed months by default (previously only the
            # append mode did, so upsert_all/replace_all planted full-year
            # zero rows for future months -- the 2026-08 audit "zeros landmine").
            cutoff_month = last_completed_month(as_of_date)
            before = len(grouped_to_load)
            grouped_to_load = grouped_to_load[grouped_to_load["Month"] <= cutoff_month].copy()
            incomplete_rows_dropped = before - len(grouped_to_load)
        if mode == "append_new_completed_months":
            cutoff_month = last_completed_month(as_of_date)
            grouped_to_load = grouped_to_load[grouped_to_load["Month"] <= cutoff_month].copy()
            max_loaded_month = query_max_loaded_month(cur, cutoff_month)
            if max_loaded_month is not None:
                grouped_to_load = grouped_to_load[grouped_to_load["Month"] > max_loaded_month].copy()

        rows = rows_from_grouped(grouped_to_load, actuals_file.name, batch_id)

        if args.dry_run:
            cur.execute("SELECT COUNT(*) FROM dbo.fact_actuals_monthly")
            post_count = int(cur.fetchone()[0])
        elif mode == "replace_all":
            cur.execute("DELETE FROM dbo.fact_actuals_monthly")
            insert_sql = """
            INSERT INTO dbo.fact_actuals_monthly
            (actuals, bookings, source_file, load_batch_id, source_system, product_code, bu_code, month_start)
            VALUES (?, ?, ?, ?, 'Excel', ?, ?, ?)
            """
            insert_rows = [
                (actuals, bookings, source_file, load_batch_id, product, division, month_date)
                for actuals, bookings, source_file, load_batch_id, product, division, month_date in rows
            ]
            cur.fast_executemany = True
            cur.executemany(insert_sql, insert_rows)
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM dbo.fact_actuals_monthly")
            post_count = int(cur.fetchone()[0])
        else:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            upsert_rows = [
                (product, division, month_date, actuals, bookings, source_file, load_batch_id, "Excel", now)
                for actuals, bookings, source_file, load_batch_id, product, division, month_date in rows
            ]
            upsert(
                cur,
                "fact_actuals_monthly",
                key_cols=["product_code", "bu_code", "month_start"],
                value_cols=["actuals", "bookings", "source_file", "load_batch_id", "source_system", "load_dtm"],
                rows=upsert_rows,
            )
            conn.commit()
            cur.execute("SELECT COUNT(*) FROM dbo.fact_actuals_monthly")
            post_count = int(cur.fetchone()[0])
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    print(
        json.dumps(
            {
                "server": args.server,
                "database": args.database,
                "actuals_file": str(actuals_file),
                "mode": mode,
                "dry_run": bool(args.dry_run),
                "completed_month_cutoff": cutoff_month.strftime("%Y-%m-%d") if cutoff_month is not None else None,
                "max_loaded_completed_month_in_db": (
                    max_loaded_month.strftime("%Y-%m-%d") if max_loaded_month is not None else None
                ),
                "source_rows_raw": int(len(df)),
                "rows_loaded_after_grouping": int(len(grouped)),
                "incomplete_month_rows_dropped": int(incomplete_rows_dropped),
                "rows_selected_for_write": int(len(grouped_to_load)),
                "unique_product_bu_pairs_selected": (
                    int(grouped_to_load[["Product", "Division"]].drop_duplicates().shape[0])
                    if not grouped_to_load.empty
                    else 0
                ),
                "fact_actuals_monthly_post_count": post_count,
                "load_batch_id": batch_id,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
