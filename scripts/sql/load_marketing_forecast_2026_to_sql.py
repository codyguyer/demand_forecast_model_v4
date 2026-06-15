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


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Load marketing forecast 2026 Data tab into dbo.fact_marketing_forecast_raw.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--source-file", required=True, help="Path to Marketing Forecast Data (copy).xlsx")
    ap.add_argument("--sheet", default="2026 Data")
    ap.add_argument("--start-row", type=int, default=6, help="1-based row where data starts (default: 6).")
    ap.add_argument(
        "--snapshot-month",
        required=True,
        help=(
            "Snapshot month in YYYY-MM. REQUIRED. Represents the marketing planning "
            "cycle these forecasts belong to (e.g., '2026-04' for the April cycle). "
            "Do NOT pass the date you happen to be running the load on."
        ),
    )
    ap.add_argument(
        "--allow-current-month",
        action="store_true",
        help=(
            "Override the safety check that forbids loading a snapshot equal to the "
            "current calendar month. Marketing cycle forecasts are conventionally "
            "locked in before the cycle month starts, so this should rarely be needed."
        ),
    )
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


def read_source(path: Path, sheet: str, start_row: int) -> pd.DataFrame:
    raw = pd.read_excel(path, sheet_name=sheet, header=None)
    start_idx = start_row - 1
    if len(raw) <= start_idx:
        raise ValueError(f"Sheet {sheet!r} does not contain start row {start_row}.")

    data = raw.iloc[start_idx:].copy()
    expected_cols = 11
    if data.shape[1] < expected_cols:
        raise ValueError(
            f"Sheet {sheet!r} expected at least {expected_cols} columns from row {start_row}; found {data.shape[1]}."
        )
    data = data.iloc[:, :expected_cols]
    data.columns = [
        "fiscal_year_raw",
        "bu_raw",
        "location_raw",
        "geography_raw",
        "product_raw",
        "period_raw",
        "budget_dollars",
        "forecast_dollars_fcst_only",
        "_blank",
        "budget_qty",
        "forecast_qty_fcst_only",
    ]
    data = data.drop(columns=["_blank"])

    for col in ["fiscal_year_raw", "bu_raw", "location_raw", "geography_raw", "product_raw", "period_raw"]:
        data[col] = data[col].map(s)
    for col in ["budget_dollars", "forecast_dollars_fcst_only", "budget_qty", "forecast_qty_fcst_only"]:
        data[col] = data[col].map(f)

    month_map = {"JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"}
    data = data[data["period_raw"].astype(str).str.upper().isin(month_map)].copy()
    data = data[data["fiscal_year_raw"].astype(str).str.upper().str.startswith("FY")].copy()
    data = data.reset_index(drop=True)
    return data


def parse_snapshot_month(snapshot_month: str) -> str:
    text = snapshot_month.strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m")
    except ValueError as ex:
        raise ValueError(f"Invalid --snapshot-month '{snapshot_month}'. Use YYYY-MM.") from ex
    return f"{parsed.year:04d}-{parsed.month:02d}-01"


def validate_snapshot_against_clock(snapshot_month_start: str, allow_current_month: bool) -> None:
    """Reject snapshots that the operator almost certainly mistyped.

    The 2026-05-04 incident relabeled an April-cycle load as May because the
    operator omitted --snapshot-month and the loader defaulted to today's month.
    This guard refuses snapshots in the future and refuses snapshots equal to
    the current month unless the operator opts in explicitly.
    """
    today = datetime.now().date()
    snap = datetime.strptime(snapshot_month_start, "%Y-%m-%d").date()
    current_month_start = today.replace(day=1)
    if snap > current_month_start:
        raise ValueError(
            f"snapshot_month {snapshot_month_start} is in the future relative to today "
            f"({today.isoformat()}). Marketing cycle forecasts must be loaded with the "
            f"cycle month they represent, not the load date."
        )
    if snap == current_month_start and not allow_current_month:
        raise ValueError(
            f"snapshot_month {snapshot_month_start} equals the current calendar month. "
            f"By convention, marketing cycle forecasts are locked in before the cycle "
            f"month starts. If this load truly belongs to the in-progress month, pass "
            f"--allow-current-month to confirm."
        )


def build_rows(
    df: pd.DataFrame,
    source_file: str,
    source_sheet: str,
    start_row: int,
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
                int(start_row + i),
                s(r["fiscal_year_raw"]),
                s(r["bu_raw"]),
                s(r["location_raw"]),
                s(r["geography_raw"]),
                s(r["product_raw"]),
                s(r["period_raw"]),
                f(r["forecast_dollars_fcst_only"]),
                f(r["forecast_qty_fcst_only"]),
                f(r["budget_dollars"]),
                f(r["budget_qty"]),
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

    snapshot_month_start = parse_snapshot_month(args.snapshot_month)
    validate_snapshot_against_clock(snapshot_month_start, args.allow_current_month)
    batch_id = str(uuid.uuid4())
    print(
        json.dumps(
            {
                "resolved_snapshot_month": snapshot_month_start,
                "source_file": source_path.name,
                "source_sheet": args.sheet,
                "batch_id": batch_id,
                "dry_run": bool(args.dry_run),
            },
            indent=2,
        ),
        flush=True,
    )
    df = read_source(source_path, args.sheet, args.start_row)
    dup_summary = duplicate_key_summary(df)
    if dup_summary["duplicate_key_count"] > 0:
        print(
            json.dumps(
                {
                    "warning": "duplicate_business_keys_detected",
                    **dup_summary,
                },
                indent=2,
            )
        )
    rows = build_rows(df, source_path.name, args.sheet, args.start_row, snapshot_month_start, batch_id)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "source_file": str(source_path),
                    "sheet": args.sheet,
                    "start_row": args.start_row,
                    "snapshot_month": snapshot_month_start,
                    "rows_after_parse": len(df),
                    "rows_to_write": len(rows),
                    "duplicate_key_count": dup_summary["duplicate_key_count"],
                    "duplicate_row_count": dup_summary["duplicate_row_count"],
                    "distinct_bu_raw": sorted(df["bu_raw"].dropna().unique().tolist()),
                    "distinct_location_raw": sorted(df["location_raw"].dropna().unique().tolist()),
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
            "load_scope": "marketing_forecast_2026_only",
            "source_file": str(source_path),
            "source_sheet": args.sheet,
            "start_row": args.start_row,
            "snapshot_month": snapshot_month_start,
            "row_count": len(rows),
            "duplicate_key_count": dup_summary["duplicate_key_count"],
            "duplicate_row_count": dup_summary["duplicate_row_count"],
            "duplicate_sample": dup_summary["sample"],
        }
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            batch_id,
            json.dumps(manifest),
            "marketing_forecast_2026_loader",
        )

        cur.execute(
            "DELETE FROM dbo.fact_marketing_forecast_raw WHERE source_file = ? AND source_sheet = ? AND snapshot_month = ?",
            source_path.name,
            args.sheet,
            snapshot_month_start,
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
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' WHERE load_batch_id=?",
            batch_id,
        )
        conn.commit()
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',error_message=? WHERE load_batch_id=?",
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
