import argparse
import json
import uuid
from pathlib import Path
from typing import Optional

import pandas as pd
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import resolve_input_file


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
        "--replace",
        action="store_true",
        help="Replace all rows in dbo.fact_actuals_monthly with the workbook contents.",
    )
    return ap.parse_args()


def connect(server: str, database: str, driver: str):
    import pyodbc

    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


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


def prep_rows(df: pd.DataFrame, source_file: str, load_batch_id: str):
    data = df.copy()
    data["Product"] = data["Product"].apply(normalize_code)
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
        .agg({"Actuals": "sum", "Bookings": "sum"})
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


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("No SQL server provided. Pass --server or set .local/sql_connection.json")

    actuals_file_arg = Path(args.actuals_file)
    if actuals_file_arg.is_absolute():
        actuals_file = actuals_file_arg
    else:
        actuals_file = resolve_input_file(actuals_file_arg.name)

    df = load_actuals_df(actuals_file, args.sheet_name)
    batch_id = str(uuid.uuid4())
    grouped, rows = prep_rows(df, actuals_file.name, batch_id)

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        if args.replace:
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
        else:
            upsert_sql = """
            UPDATE dbo.fact_actuals_monthly
            SET actuals=?, bookings=?, source_file=?, load_batch_id=?, source_system='Excel', load_dtm=SYSUTCDATETIME()
            WHERE product_code=? AND bu_code=? AND month_start=?;
            IF @@ROWCOUNT=0
                INSERT INTO dbo.fact_actuals_monthly
                (actuals, bookings, source_file, load_batch_id, source_system, product_code, bu_code, month_start)
                VALUES (?, ?, ?, ?, 'Excel', ?, ?, ?);
            """
            for actuals, bookings, source_file, load_batch_id, product, division, month_date in rows:
                cur.execute(
                    upsert_sql,
                    actuals,
                    bookings,
                    source_file,
                    load_batch_id,
                    product,
                    division,
                    month_date,
                    actuals,
                    bookings,
                    source_file,
                    load_batch_id,
                    product,
                    division,
                    month_date,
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
                "replace_mode": bool(args.replace),
                "source_rows_raw": int(len(df)),
                "rows_loaded_after_grouping": int(len(grouped)),
                "unique_product_bu_pairs": int(grouped[["Product", "Division"]].drop_duplicates().shape[0]),
                "fact_actuals_monthly_post_count": post_count,
                "load_batch_id": batch_id,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
