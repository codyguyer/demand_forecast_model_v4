#!/usr/bin/env python3
import argparse, sqlite3, csv
from pathlib import Path

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--clean", required=True, help="Path to clean_forecast.csv")
    ap.add_argument("--db", default="./out/dp_dev.sqlite")
    args = ap.parse_args()

    db_path = Path(args.db)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    cur = con.cursor()

    cur.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS fact_forecast_monthly (
        id INTEGER PRIMARY KEY,
        product_nk TEXT NOT NULL,
        bu_code TEXT,
        market_code TEXT,
        plan_month_key INTEGER NOT NULL,
        forecast_type TEXT NOT NULL,
        qty REAL,
        dollars_usd REAL,
        is_override INTEGER NOT NULL DEFAULT 0,
        cycle_code TEXT NOT NULL
    );
    """)

    # load clean csv
    with open(args.clean, newline="", encoding="utf-8") as f:
        rdr = csv.DictReader(f)
        rows = [(r["product_nk"], r["bu_code"], r["market_code"], int(r["plan_month_key"]), r["forecast_type"],
                 (None if r["qty"]=="" else float(r["qty"])), (None if r["dollars_usd"]=="" else float(r["dollars_usd"])),
                 int(r["is_override"]), r["cycle_code"]) for r in rdr]
    cur.executemany("""
        INSERT INTO fact_forecast_monthly
        (product_nk, bu_code, market_code, plan_month_key, forecast_type, qty, dollars_usd, is_override, cycle_code)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, rows)

    con.commit()
    con.close()
    print(f"Loaded {len(rows)} rows into {db_path}")

if __name__ == "__main__":
    main()
