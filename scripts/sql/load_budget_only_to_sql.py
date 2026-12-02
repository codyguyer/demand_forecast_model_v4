import argparse
import json
import sys
import uuid
from datetime import datetime
from pathlib import Path
from typing import Optional

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from scripts.ingest.build_actuals_bookings_from_raw import (
    PRODUCT_CATALOG_PATH,
    build_catalog_maps,
    check_division_collisions,
    map_group_key,
    normalize_code,
    parse_month_year,
)
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.grid_dedup import collapse_duplicate_grid_rows
from src.demand_forecast.sql import connect

SQL_DEFAULTS = load_sql_defaults()
DEFAULT_BUDGET_FILE = BASE / "data" / "raw" / "essbase" / "Budget_raw_data.xlsx"
SHEET_SPECS = (
    ("Essbase_raw_data_qty", 5, "quantity"),
    ("Essbase_raw_data_qty (Division)", 4, "quantity"),
    ("Essbase_raw_data_dollars", 4, "dollars"),
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load Budget_raw_data.xlsx into dbo.fact_budget_monthly with snapshot versioning."
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--budget-file", default=str(DEFAULT_BUDGET_FILE))
    parser.add_argument(
        "--snapshot-month",
        default=None,
        help="Snapshot month in YYYY-MM. Defaults to current local month.",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def table_exists(cur, table_name: str) -> bool:
    # information_schema is standard on both SQL Server and Postgres.
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
        table_name,
    )
    return cur.fetchone() is not None


def many(cur, sql: str, rows: list[tuple], fast: bool = True) -> None:
    if not rows:
        return
    cur.fast_executemany = fast
    cur.executemany(sql, rows)


def parse_snapshot_month(snapshot_month: Optional[str]) -> str:
    if snapshot_month is None:
        now = datetime.now()
        return f"{now.year:04d}-{now.month:02d}-01"
    text = snapshot_month.strip()
    try:
        parsed = datetime.strptime(text, "%Y-%m")
    except ValueError as ex:
        raise ValueError(f"Invalid --snapshot-month '{snapshot_month}'. Use YYYY-MM.") from ex
    return f"{parsed.year:04d}-{parsed.month:02d}-01"


def build_uom_map(path: Path) -> dict[tuple[str, str], str]:
    catalog = pd.read_excel(path)
    required = {"group_key", "business_unit_code", "salesforce_feature_mode"}
    missing = sorted(required - set(catalog.columns))
    if missing:
        raise RuntimeError(f"product_catalog_master.xlsx missing columns: {missing}")

    mapping: dict[tuple[str, str], str] = {}
    for _, row in catalog.iterrows():
        product_code = normalize_code(row.get("group_key"))
        bu_code = normalize_code(row.get("business_unit_code"))
        mode = normalize_code(row.get("salesforce_feature_mode"))
        if product_code and bu_code and mode:
            mapping[(product_code, bu_code)] = mode.lower()
    return mapping


def load_budget_sheet(
    path: Path,
    sheet_name: str,
    skiprows: int,
    measure: str,
    catalog_maps,
    uom_map: dict[tuple[str, str], str],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    raw = pd.read_excel(
        path,
        sheet_name=sheet_name,
        header=None,
        skiprows=skiprows,
        usecols=[0, 1, 2, 3, 4],
    )
    raw.columns = ["raw_product_code", "raw_bu_code", "raw_month", "raw_fiscal_year", "budget_value"]
    raw = raw.dropna(subset=["raw_product_code", "raw_bu_code", "raw_month", "raw_fiscal_year"], how="any").copy()
    raw["budget_value"] = pd.to_numeric(raw["budget_value"], errors="coerce")
    raw["product_code"] = [
        map_group_key(code, bu, catalog_maps)
        for code, bu in zip(raw["raw_product_code"], raw["raw_bu_code"])
    ]
    raw["bu_code"] = raw["raw_bu_code"].apply(normalize_code).replace({"DIVISION": "D200"})
    raw["budget_month"] = [
        parse_month_year(month, fy) for month, fy in zip(raw["raw_month"], raw["raw_fiscal_year"])
    ]
    raw["budget_measure"] = measure
    raw["source_sheet"] = sheet_name
    raw["uom_reference"] = [
        uom_map.get((normalize_code(prod), normalize_code(bu).replace("DIVISION", "D200")))
        for prod, bu in zip(raw["product_code"], raw["bu_code"])
    ]

    invalid = raw[raw["product_code"].isna() | raw["budget_month"].isna() | raw["bu_code"].eq("")].copy()
    invalid["invalid_reason"] = ""
    invalid.loc[invalid["product_code"].isna(), "invalid_reason"] += "unmapped_product;"
    invalid.loc[invalid["budget_month"].isna(), "invalid_reason"] += "invalid_month;"
    invalid.loc[invalid["bu_code"].eq(""), "invalid_reason"] += "missing_bu;"

    valid = raw.dropna(subset=["product_code", "budget_month"]).copy()
    valid = valid[valid["bu_code"].ne("")].copy()
    # Division rows are relabelled D200 above; refuse a product-month that also has a D200 row.
    check_division_collisions(
        valid, f"{path.name}:{sheet_name}",
        key_cols=("product_code", "budget_month", "budget_measure"), source_col="raw_bu_code",
    )
    valid = valid.sort_values(
        ["product_code", "bu_code", "budget_month", "budget_measure", "raw_product_code", "raw_bu_code"]
    )
    # The same member block typed into the grid twice would be doubled by the
    # groupby below. Collapse exact repeats while the RAW member code is still
    # on the frame: distinct members that map into one product_code (e.g.
    # PROD_LT-1200 and ITEM_cbml-l) must keep summing.
    valid, dedup_report = collapse_duplicate_grid_rows(
        valid,
        key_cols=["raw_product_code", "raw_bu_code", "raw_month", "raw_fiscal_year"],
        value_cols=["budget_value"],
        label=f"{path.name}:{sheet_name}",
    )
    for line in dedup_report.lines():
        print(line)
    grouped = (
        valid.groupby(
            ["product_code", "bu_code", "budget_month", "budget_measure"],
            as_index=False,
            dropna=False,
        )
        .agg(
            {
                "budget_value": lambda s: s.sum(min_count=1),
                "source_sheet": "first",
                "raw_product_code": "first",
                "raw_bu_code": "first",
                "raw_month": "first",
                "raw_fiscal_year": "first",
                "uom_reference": "first",
            }
        )
        .sort_values(["product_code", "bu_code", "budget_month", "budget_measure"])
    )
    return grouped, invalid


def load_budget_sheets(path: Path, catalog_path: Path) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, int], dict[str, int]]:
    catalog_maps = build_catalog_maps(catalog_path)
    uom_map = build_uom_map(catalog_path)
    valid_frames = []
    invalid_frames = []
    source_row_counts: dict[str, int] = {}
    invalid_row_counts: dict[str, int] = {}
    for sheet_name, skiprows, measure in SHEET_SPECS:
        grouped, invalid = load_budget_sheet(
            path=path,
            sheet_name=sheet_name,
            skiprows=skiprows,
            measure=measure,
            catalog_maps=catalog_maps,
            uom_map=uom_map,
        )
        source_row_counts[sheet_name] = int(len(grouped))
        invalid_row_counts[sheet_name] = int(len(invalid))
        if not grouped.empty:
            valid_frames.append(grouped)
        if not invalid.empty:
            invalid_frames.append(invalid)

    valid = pd.concat(valid_frames, ignore_index=True) if valid_frames else pd.DataFrame()
    # Same check across sheets: the "(Division)" sheet vs the D200 qty/dollars sheets.
    check_division_collisions(
        valid, path.name,
        key_cols=("product_code", "budget_month", "budget_measure"), source_col="raw_bu_code",
    )
    invalid = pd.concat(invalid_frames, ignore_index=True) if invalid_frames else pd.DataFrame()
    return valid, invalid, source_row_counts, invalid_row_counts


def duplicate_key_summary(df: pd.DataFrame) -> dict[str, object]:
    if df.empty:
        return {"duplicate_key_count": 0, "duplicate_row_count": 0, "sample": []}
    key_cols = ["product_code", "bu_code", "budget_month", "budget_measure"]
    dup_mask = df.duplicated(subset=key_cols, keep=False)
    dup_rows = df.loc[dup_mask, key_cols].copy()
    if dup_rows.empty:
        return {"duplicate_key_count": 0, "duplicate_row_count": 0, "sample": []}
    grouped = (
        dup_rows.groupby(key_cols, dropna=False)
        .size()
        .reset_index(name="row_count")
        .sort_values(["row_count", "product_code", "bu_code", "budget_month", "budget_measure"], ascending=[False, True, True, True, True])
    )
    sample = grouped.head(10).copy()
    if not sample.empty:
        sample["budget_month"] = pd.to_datetime(sample["budget_month"], errors="coerce").dt.strftime("%Y-%m-%d")
    return {
        "duplicate_key_count": int(len(grouped)),
        "duplicate_row_count": int(len(dup_rows)),
        "sample": sample.to_dict("records"),
    }


def build_rows(df: pd.DataFrame, source_file: str, snapshot_month_start: str, batch_id: str) -> list[tuple]:
    def _str_or_none(value):
        if value is None or (isinstance(value, float) and pd.isna(value)) or pd.isna(value):
            return None
        return str(value)

    rows: list[tuple] = []
    for _, row in df.iterrows():
        rows.append(
            (
                str(row["product_code"]),
                str(row["bu_code"]),
                pd.Timestamp(row["budget_month"]).date(),
                None if pd.isna(row["budget_value"]) else float(row["budget_value"]),
                str(row["budget_measure"]),
                _str_or_none(row.get("uom_reference")),
                pd.Timestamp(snapshot_month_start).date(),
                source_file,
                str(row["source_sheet"]),
                normalize_code(row["raw_product_code"]),
                normalize_code(row["raw_bu_code"]).replace("DIVISION", "D200"),
                normalize_code(row["raw_month"]),
                normalize_code(row["raw_fiscal_year"]),
                batch_id,
            )
        )
    return rows


def main() -> int:
    args = parse_args()
    budget_path = Path(args.budget_file).resolve()
    if not budget_path.exists():
        raise FileNotFoundError(f"Budget file not found: {budget_path}")
    catalog_path = PRODUCT_CATALOG_PATH.resolve()
    if not catalog_path.exists():
        raise FileNotFoundError(f"Product catalog not found: {catalog_path}")

    snapshot_month_start = parse_snapshot_month(args.snapshot_month)
    valid, invalid, row_counts_by_sheet, invalid_row_counts = load_budget_sheets(budget_path, catalog_path)
    duplicate_summary = duplicate_key_summary(valid)
    batch_id = str(uuid.uuid4())
    rows = build_rows(valid, budget_path.name, snapshot_month_start, batch_id)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "budget_file": str(budget_path),
                    "snapshot_month": snapshot_month_start,
                    "rows_to_write": len(rows),
                    "row_counts_by_sheet": row_counts_by_sheet,
                    "invalid_row_counts_by_sheet": invalid_row_counts,
                    "duplicate_key_count": duplicate_summary["duplicate_key_count"],
                    "duplicate_row_count": duplicate_summary["duplicate_row_count"],
                    "duplicate_sample": duplicate_summary["sample"],
                },
                indent=2,
            )
        )
        return 0

    if not args.server:
        raise ValueError("No SQL server provided. Pass --server or set .local/sql_connection.json")

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        required = ["etl_load_audit", "fact_budget_monthly"]
        missing = [t for t in required if not table_exists(cur, t)]
        if missing:
            raise RuntimeError(
                "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
                + "\n".join(f"- dbo.{x}" for x in missing)
            )

        manifest = {
            "load_scope": "budget_monthly_only",
            "source_file": str(budget_path),
            "snapshot_month": snapshot_month_start,
            "row_count": len(rows),
            "row_counts_by_sheet": row_counts_by_sheet,
            "invalid_row_counts_by_sheet": invalid_row_counts,
            "duplicate_key_count": duplicate_summary["duplicate_key_count"],
            "duplicate_row_count": duplicate_summary["duplicate_row_count"],
            "duplicate_sample": duplicate_summary["sample"],
        }
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            batch_id,
            json.dumps(manifest),
            "budget_monthly_loader",
        )

        cur.execute(
            "DELETE FROM dbo.fact_budget_monthly WHERE source_file = ? AND snapshot_month = ?",
            budget_path.name,
            snapshot_month_start,
        )
        # fast_executemany=False: pyodbc's fast path samples the first row's float
        # precision for DECIMAL bind size, which fails when leading rows are 0.0.
        many(
            cur,
            """
            INSERT INTO dbo.fact_budget_monthly
            (product_code,bu_code,budget_month,budget_value,budget_measure,uom_reference,snapshot_month,source_file,source_sheet,
             raw_product_code,raw_bu_code,raw_month,raw_fiscal_year,load_batch_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
            fast=False,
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

    print(
        json.dumps(
            {
                "load_batch_id": batch_id,
                "rows_loaded": len(rows),
                "snapshot_month": snapshot_month_start,
                "invalid_rows": int(len(invalid)),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
