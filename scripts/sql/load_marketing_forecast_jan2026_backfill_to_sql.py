"""One-off backfill loader for marketing's Jan-2026 medical-tables forecasts.

The production monthly loader (load_marketing_forecast_2026_to_sql.py) targets
`Marketing Forecast Data.xlsx` with its 11-column layout and starts loading
at row 6 of the "2026 Data" sheet. This backfill file has a different
structure: 8 named columns on Sheet1, one row per (product, period), with
typo'd column headers and only the forecast_qty populated (no dollar or
budget columns).

The load uses snapshot_month=2026-01-01 (matching the Excel column), which
does not currently exist in fact_marketing_forecast_raw, so this is purely
additive. It does NOT affect what the latest-snapshot view
(vw_marketing_forecast_monthly_2026) returns for any forecast_month that
already has a Feb-2026-or-later snapshot.

Reversal:
    DELETE FROM dbo.fact_marketing_forecast_raw
     WHERE source_file = 'Jan 1 Marketing Forecasts - medical tables.xlsx'
       AND snapshot_month = '2026-01-01';
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.sql import connect

SQL_DEFAULTS = load_sql_defaults()

SNAPSHOT_MONTH = "2026-01-01"
SOURCE_SHEET_DEFAULT = "Sheet1"


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description=(
            "Load the Jan-2026 marketing forecast backfill (medical tables) into "
            "dbo.fact_marketing_forecast_raw at snapshot_month=2026-01-01."
        )
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument(
        "--source-file",
        required=True,
        help="Path to 'Jan 1 Marketing Forecasts - medical tables.xlsx'.",
    )
    ap.add_argument("--sheet", default=SOURCE_SHEET_DEFAULT)
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
        table_name,
    )
    return cur.fetchone() is not None


def many(cur, sql: str, rows: list[tuple]) -> None:
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def s(v):
    if pd.isna(v):
        return None
    t = str(v).strip()
    return t or None


def f(v):
    if pd.isna(v):
        return None
    x = pd.to_numeric(v, errors="coerce")
    if pd.isna(x):
        return None
    return float(x)


def read_source(path: Path, sheet: str) -> pd.DataFrame:
    """Read the backfill Excel and normalize its quirks.

    Quirks handled:
      - `goagraphy_raw` typo -> `geography_raw`
      - `forecast_qty_fcast_only` typo -> `forecast_qty_fcst_only`
      - Empty separator rows between products
      - No dollar/budget columns (will be loaded as NULL)
    """
    raw = pd.read_excel(path, sheet_name=sheet)

    rename_map = {
        "goagraphy_raw": "geography_raw",
        "forecast_qty_fcast_only": "forecast_qty_fcst_only",
    }
    raw = raw.rename(columns=rename_map)

    expected = {
        "fiscal_year_raw",
        "bu_raw",
        "location_raw",
        "geography_raw",
        "product_raw",
        "period_raw",
        "forecast_qty_fcst_only",
        "snapshot_month",
    }
    missing = expected - set(raw.columns)
    if missing:
        raise ValueError(
            f"Backfill sheet {sheet!r} missing expected columns: {sorted(missing)}. "
            f"Got: {sorted(raw.columns)}"
        )

    data = raw.copy()

    # Drop full-NaN separator rows
    data = data.dropna(how="all").copy()

    # Drop rows missing the keys we actually need
    required_keys = ["fiscal_year_raw", "bu_raw", "product_raw", "period_raw"]
    data = data.dropna(subset=required_keys).copy()

    # Period filter (defensive)
    months = {"JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"}
    data = data[data["period_raw"].astype(str).str.upper().str.strip().isin(months)].copy()
    data = data[data["fiscal_year_raw"].astype(str).str.upper().str.startswith("FY")].copy()

    data = data.reset_index(drop=True)
    return data


def build_rows(
    df: pd.DataFrame,
    source_file: str,
    source_sheet: str,
    snapshot_month_start: str,
    batch_id: str,
) -> list[tuple]:
    rows = []
    for i, r in df.iterrows():
        payload = {k: (None if pd.isna(v) else v) for k, v in r.items()}
        rows.append(
            (
                source_file,
                source_sheet,
                snapshot_month_start,
                int(i) + 1,
                s(r["fiscal_year_raw"]),
                s(r["bu_raw"]),
                s(r["location_raw"]),
                s(r["geography_raw"]),
                s(r["product_raw"]),
                s(r["period_raw"]),
                None,  # forecast_dollars_fcst_only — not in backfill
                f(r["forecast_qty_fcst_only"]),
                None,  # budget_dollars — not in backfill
                None,  # budget_qty — not in backfill
                json.dumps(payload, default=str),
                batch_id,
            )
        )
    return rows


def duplicate_key_summary(df: pd.DataFrame) -> dict:
    key_cols = ["fiscal_year_raw", "bu_raw", "location_raw", "geography_raw", "product_raw", "period_raw"]
    keyed = df.copy()
    for c in key_cols:
        keyed[c] = keyed[c].astype(str).str.strip().str.upper()
    dup_mask = keyed.duplicated(subset=key_cols, keep=False)
    dup_rows = keyed[dup_mask].copy()
    if dup_rows.empty:
        return {"duplicate_key_count": 0, "duplicate_row_count": 0, "sample": []}
    grouped = (
        dup_rows.groupby(key_cols, dropna=False)
        .size()
        .reset_index(name="row_count")
        .sort_values(["row_count"] + key_cols, ascending=[False] + [True] * len(key_cols))
    )
    return {
        "duplicate_key_count": int(len(grouped)),
        "duplicate_row_count": int(len(dup_rows)),
        "sample": grouped.head(10).to_dict("records"),
    }


def main() -> int:
    args = parse_args()
    source_path = Path(args.source_file).resolve()
    if not source_path.exists():
        raise FileNotFoundError(f"Source file not found: {source_path}")

    df = read_source(source_path, args.sheet)
    batch_id = str(uuid.uuid4())
    dup_summary = duplicate_key_summary(df)
    if dup_summary["duplicate_key_count"] > 0:
        print(
            json.dumps(
                {"warning": "duplicate_business_keys_detected", **dup_summary}, indent=2
            )
        )
    rows = build_rows(df, source_path.name, args.sheet, SNAPSHOT_MONTH, batch_id)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "source_file": str(source_path),
                    "sheet": args.sheet,
                    "snapshot_month": SNAPSHOT_MONTH,
                    "rows_after_parse": len(df),
                    "rows_to_write": len(rows),
                    "duplicate_key_count": dup_summary["duplicate_key_count"],
                    "duplicate_row_count": dup_summary["duplicate_row_count"],
                    "distinct_bu_raw": sorted(df["bu_raw"].dropna().unique().tolist()),
                    "distinct_location_raw": sorted(df["location_raw"].dropna().unique().tolist()),
                    "distinct_geography_raw": sorted(df["geography_raw"].dropna().unique().tolist()),
                    "distinct_product_raw_count": int(df["product_raw"].nunique()),
                    "distinct_product_raw": sorted(df["product_raw"].dropna().unique().tolist()),
                    "distinct_period_raw": sorted(df["period_raw"].dropna().unique().tolist()),
                    "forecast_qty_min": float(df["forecast_qty_fcst_only"].min()),
                    "forecast_qty_max": float(df["forecast_qty_fcst_only"].max()),
                    "nulls_loaded_as_blank": [
                        "forecast_dollars_fcst_only",
                        "budget_dollars",
                        "budget_qty",
                    ],
                },
                indent=2,
            )
        )
        return 0

    if not args.server:
        raise ValueError("--server is required")

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        required = ["etl_load_audit", "fact_marketing_forecast_raw"]
        missing = [t for t in required if not table_exists(cur, t)]
        if missing:
            raise RuntimeError(
                "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
                + "\n".join(f"- dbo.{x}" for x in missing)
            )

        manifest = {
            "load_scope": "marketing_forecast_jan2026_backfill",
            "source_file": str(source_path),
            "source_sheet": args.sheet,
            "snapshot_month": SNAPSHOT_MONTH,
            "row_count": len(rows),
            "duplicate_key_count": dup_summary["duplicate_key_count"],
            "duplicate_row_count": dup_summary["duplicate_row_count"],
            "duplicate_sample": dup_summary["sample"],
            "note": (
                "One-off backfill of marketing's Jan-1-2026 forecasts (medical tables). "
                "Loaded with NULL dollar/budget columns by design."
            ),
        }
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) "
            "VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            batch_id,
            json.dumps(manifest),
            "marketing_forecast_jan2026_backfill_loader",
        )

        # Idempotent: re-running the loader replaces the prior backfill set.
        cur.execute(
            "DELETE FROM dbo.fact_marketing_forecast_raw "
            "WHERE source_file = ? AND source_sheet = ? AND snapshot_month = ?",
            source_path.name,
            args.sheet,
            SNAPSHOT_MONTH,
        )
        many(
            cur,
            """
            INSERT INTO dbo.fact_marketing_forecast_raw
            (source_file,source_sheet,snapshot_month,source_row_number,fiscal_year_raw,bu_raw,location_raw,geography_raw,product_raw,period_raw,
             forecast_dollars_fcst_only,forecast_qty_fcst_only,budget_dollars,budget_qty,row_payload_json,load_batch_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )

        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' "
            "WHERE load_batch_id=?",
            batch_id,
        )
        conn.commit()
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',error_message=? "
                "WHERE load_batch_id=?",
                str(ex),
                batch_id,
            )
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    print(json.dumps({"load_batch_id": batch_id, "rows_loaded": len(rows)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
