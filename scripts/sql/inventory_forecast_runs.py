"""Read-only inventory of every distinct run_id in dbo.fact_forecast_monthly.

Writes data/analysis/forecast_run_inventory.csv with one row per run_id and
prints a short summary so the user can spot non-canonical (test/dev) runs
before relocating them to dbo.fact_forecast_monthly_test.

The derived_run_month_start and parse_success columns mirror the parse used
by dbo.vw_forecast_upload_monthly so the inventory shows exactly which bucket
the view is putting each run in. Run ids whose YYYYMMDD substring fails to
parse are the ones the view falls back to load_dtm month for, and are the
candidates for relocation.
"""

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from scripts.sql.load_budget_only_to_sql import connect


SQL_DEFAULTS = load_sql_defaults()
DEFAULT_OUTPUT = BASE / "data" / "analysis" / "forecast_run_inventory.csv"

INVENTORY_SQL = """
WITH parsed AS (
    SELECT
        f.run_id,
        f.product_code,
        f.bu_code,
        f.forecast_month,
        f.load_dtm,
        TRY_CONVERT(
            date,
            STUFF(
                STUFF(
                    SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8),
                    5, 0, N'-'
                ),
                8, 0, N'-'
            )
        ) AS parsed_date
    FROM dbo.fact_forecast_monthly f
)
SELECT
    p.run_id,
    COUNT(*)                              AS row_count,
    MIN(p.load_dtm)                       AS min_load_dtm,
    MAX(p.load_dtm)                       AS max_load_dtm,
    CASE
        WHEN MIN(p.parsed_date) IS NOT NULL
            THEN DATEFROMPARTS(YEAR(MIN(p.parsed_date)), MONTH(MIN(p.parsed_date)), 1)
        ELSE DATEFROMPARTS(YEAR(MIN(p.load_dtm)), MONTH(MIN(p.load_dtm)), 1)
    END                                   AS derived_run_month_start,
    CASE WHEN MIN(p.parsed_date) IS NOT NULL THEN 1 ELSE 0 END
                                          AS parse_success,
    COUNT(DISTINCT p.bu_code)             AS distinct_bus,
    COUNT(DISTINCT p.product_code)        AS distinct_products,
    MIN(p.forecast_month)                 AS forecast_month_min,
    MAX(p.forecast_month)                 AS forecast_month_max
FROM parsed p
GROUP BY p.run_id
ORDER BY MIN(p.load_dtm) DESC, p.run_id;
"""


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--output", default=str(DEFAULT_OUTPUT))
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    output_path = Path(args.output).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    conn = connect(args.server, args.database, args.driver)
    try:
        df = pd.read_sql(INVENTORY_SQL, conn)
    finally:
        conn.close()

    if df.empty:
        print("dbo.fact_forecast_monthly is empty; no run_ids to inventory.")
        df.to_csv(output_path, index=False)
        return 0

    df["parse_success"] = df["parse_success"].astype(bool)
    df.to_csv(output_path, index=False)

    parse_failures = df.loc[~df["parse_success"]]
    multi_bu = df.loc[df["distinct_bus"] > 1]

    summary = {
        "output_csv": str(output_path),
        "distinct_run_ids": int(len(df)),
        "total_rows_in_fact_table": int(df["row_count"].sum()),
        "parse_failure_run_ids": int(len(parse_failures)),
        "parse_failure_row_count": int(parse_failures["row_count"].sum()) if not parse_failures.empty else 0,
        "multi_bu_run_ids": int(len(multi_bu)),
    }
    print(json.dumps(summary, indent=2, default=str))

    if not parse_failures.empty:
        print("\nRun ids whose date substring failed to parse (likely test/dev pollution):")
        for _, row in parse_failures.iterrows():
            print(
                f"  {row['run_id']}  rows={row['row_count']}  "
                f"loaded {row['min_load_dtm']}  bus={row['distinct_bus']}  products={row['distinct_products']}"
            )
        print(
            "\nReview the CSV and add the run_ids you want to relocate to "
            "data/analysis/test_run_ids_to_move.txt (one per line, # for comments)."
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
