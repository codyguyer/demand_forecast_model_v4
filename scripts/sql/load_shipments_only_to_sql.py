import argparse
import json
import re
import sys
import uuid
from pathlib import Path
from typing import Optional

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from scripts.ingest.build_actuals_bookings_from_raw import (
    PRODUCT_CATALOG_PATH,
    build_catalog_maps,
    map_group_key,
    normalize_code,
)
from scripts.sql.load_budget_only_to_sql import (
    build_uom_map,
    connect,
    many,
    parse_snapshot_month,
    table_exists,
)
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.grid_dedup import collapse_duplicate_grid_rows


SQL_DEFAULTS = load_sql_defaults()
DEFAULT_SHIPMENTS_FILE = BASE / "data" / "raw" / "essbase" / "Shipments (scheduled and unscheduled).xlsx"
# Planning sheets are Americas-only. The shipments Essbase export is the one raw
# workbook that carries both "Americas" and "ROW" (rest-of-world) rows; every
# other input (actuals, budget, forecasts, marketing) is already scoped to
# Americas at the report level. Without this filter the groupby SUMs Americas +
# ROW into one inflated backlog. Pass --geography ALL to load every region.
DEFAULT_GEOGRAPHY = "Americas"

SCHEDULED_SPECS = (
    ("Scheduled Shipments", "without_warranty", 5, 6),
    ("Scheduled w Warranty", "with_warranty", 5, 6),
)
# Real workbook carries an extra header row on the unscheduled tabs ("Line
# Category Code" / "Order Type - SOP") above the bucket labels, so the bucket
# header sits at index 4, not 3. Reading row 3 conflates BOOKED - NOT SCHEDULED
# with ENTERED under one mislabeled bucket.
UNSCHEDULED_SPECS = (
    ("Unscheduled Shipments", "without_warranty", 4, 5),
    ("Unscheduled w Warranty", "with_warranty", 4, 6),
)
# D200 casework rolls up under a single "Total Casework" product label, with the
# Artizan vs Synthesis split carried in the LOCATION column instead of the product
# column. (Before the May-2026 Essbase shipments report change, the product column
# held the line names directly, so the loader produced two SKUs.) Without re-deriving
# the SKU from the location, both lines collapse into one combined "CASEWORK" code and
# the Artizan/Synthesis planning rows go stale. Map the location back to the line name
# so map_group_key resolves the correct SKU.
CASEWORK_AGGREGATE_LABELS = {"TOTAL CASEWORK", "CASEWORK"}
CASEWORK_LOCATION_PRODUCT = {
    ("D200", "LOC1020"): "Artizan Casework",
    ("D200", "LOC1080"): "Synthesis Casework",
}

MONTH_PATTERN = re.compile(r"^SCH_SHP_DT_([A-Z]{3})_(\d{4})$")
MONTH_MAP = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Load Shipments (scheduled and unscheduled).xlsx into scheduled and unscheduled SQL snapshot tables."
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--shipments-file", default=str(DEFAULT_SHIPMENTS_FILE))
    parser.add_argument(
        "--snapshot-month",
        default=None,
        help="Snapshot month in YYYY-MM. Defaults to current local month.",
    )
    parser.add_argument(
        "--geography",
        default=DEFAULT_GEOGRAPHY,
        help=(
            "Geography to load (case-insensitive). Defaults to 'Americas' so "
            "planning-sheet backlog is not inflated by ROW. Pass 'ALL' to load "
            "every region."
        ),
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def _metric_to_measure(value: object) -> Optional[str]:
    text = normalize_code(value)
    if text == "QUANTITY_ORDERED":
        return "quantity"
    if text == "SO_EXTENDED_AMOUNT":
        return "dollars"
    return None


def _parse_scheduled_month(header_value: object):
    raw = normalize_code(header_value)
    match = MONTH_PATTERN.match(raw)
    if not match:
        return pd.NaT
    month_token, year_text = match.groups()
    month_num = MONTH_MAP.get(month_token)
    if month_num is None:
        return pd.NaT
    return pd.Timestamp(year=int(year_text), month=month_num, day=1)


def _normalize_bucket_name(value: object) -> Optional[str]:
    raw = normalize_code(value)
    if not raw:
        return None
    return raw.replace(" - ", "_").replace(" ", "_")


def _resolve_uom_reference(product_code: object, bu_code: object, uom_map: dict[tuple[str, str], str]) -> Optional[str]:
    product_norm = normalize_code(product_code)
    bu_norm = normalize_code(bu_code).replace("DIVISION", "D200")
    if not product_norm or not bu_norm:
        return None
    return uom_map.get((product_norm, bu_norm))


def _resolve_split_product(raw_bu: object, location: object, raw_product_code: object) -> object:
    """Re-derive the product label for BU/location-split shipment rows.

    Currently only D200 casework needs this: it arrives as a single
    "Total Casework" product with the Artizan/Synthesis distinction carried in the
    location column (Loc1020 -> Artizan, Loc1080 -> Synthesis). Returns the per-line
    product name so map_group_key resolves the right SKU; otherwise returns the
    original raw_product_code unchanged.
    """
    code = normalize_code(raw_product_code)
    if code not in CASEWORK_AGGREGATE_LABELS:
        return raw_product_code
    bu = normalize_code(raw_bu).replace("DIVISION", "D200")
    loc = normalize_code(location)
    return CASEWORK_LOCATION_PRODUCT.get((bu, loc), raw_product_code)


def _read_sheet(path: Path, sheet_name: str) -> pd.DataFrame:
    return pd.read_excel(path, sheet_name=sheet_name, header=None)


def _apply_geography_filter(body: pd.DataFrame, geography_filter: Optional[str]) -> pd.DataFrame:
    """Keep only rows whose geography matches geography_filter (case-insensitive).

    geography_filter of None or "ALL" disables filtering (loads every region).
    """
    if not geography_filter or geography_filter.strip().upper() == "ALL":
        return body
    target = geography_filter.strip().casefold()
    geo = body["geography"].apply(normalize_code).astype(str).str.strip().str.casefold()
    return body[geo == target].copy()


BODY_KEY_COLS = ["raw_bu_code", "geography", "location", "raw_product_code", "metric_name"]


def _collapse_duplicate_body_rows(
    raw: pd.DataFrame,
    body: pd.DataFrame,
    value_col_idxs: list[int],
    label: str,
) -> pd.DataFrame:
    """Drop byte-identical repeat rows from a shipments grid body.

    ``location`` stays in the key on purpose. The same member at two plants
    (Prod_7291 at Loc1130 and Loc1110) is a real split that must keep summing,
    whereas a member/location/metric row typed into the grid twice is a Smart
    View repeat that the groupby downstream would silently double. Only rows
    whose ENTIRE value tuple matches are collapsed.
    """
    if body.empty or not value_col_idxs:
        return body
    probe = body[BODY_KEY_COLS].copy()
    value_names: list[str] = []
    for col_idx in value_col_idxs:
        name = f"__value_{col_idx}"
        probe[name] = pd.to_numeric(raw.loc[body.index, col_idx], errors="coerce")
        value_names.append(name)
    probe, report = collapse_duplicate_grid_rows(
        probe, key_cols=BODY_KEY_COLS, value_cols=value_names, label=label
    )
    for line in report.lines():
        print(line)
    return body.loc[probe.index]


def load_scheduled_sheet(
    path: Path,
    sheet_name: str,
    warranty_scope: str,
    header_row_idx: int,
    data_row_idx: int,
    catalog_maps,
    uom_map: dict[tuple[str, str], str],
    geography_filter: Optional[str] = DEFAULT_GEOGRAPHY,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    raw = _read_sheet(path, sheet_name)
    header_values = raw.iloc[header_row_idx, 5:]
    month_columns: list[tuple[int, pd.Timestamp]] = []
    for col_idx, header_value in zip(range(5, raw.shape[1]), header_values.tolist()):
        shipment_month = _parse_scheduled_month(header_value)
        if pd.notna(shipment_month):
            month_columns.append((col_idx, shipment_month))

    body = raw.iloc[data_row_idx:, :5].copy()
    body.columns = ["raw_bu_code", "geography", "location", "raw_product_code", "metric_name"]
    # Filter to the target geography BEFORE the groupby so Americas and ROW are
    # never summed together. body keeps raw's original integer index, so the
    # raw.iat[row_idx, col_idx] month lookup below stays correct after filtering.
    body = _apply_geography_filter(body, geography_filter)
    body["raw_bu_code"] = body["raw_bu_code"].apply(normalize_code)
    body["raw_product_code"] = body["raw_product_code"].apply(lambda v: str(v).strip() if pd.notna(v) else v)
    body["measure"] = body["metric_name"].apply(_metric_to_measure)
    body["effective_product"] = [
        _resolve_split_product(bu, loc, prod)
        for bu, loc, prod in zip(body["raw_bu_code"], body["location"], body["raw_product_code"])
    ]
    body["product_code"] = [
        map_group_key(prod, bu, catalog_maps)
        for prod, bu in zip(body["effective_product"], body["raw_bu_code"])
    ]
    body["bu_code"] = body["raw_bu_code"].replace({"DIVISION": "D200"})
    body["warranty_scope"] = warranty_scope
    body["uom_reference"] = [
        _resolve_uom_reference(prod, bu, uom_map)
        for prod, bu in zip(body["product_code"], body["bu_code"])
    ]

    body = _collapse_duplicate_body_rows(
        raw, body, [c for c, _ in month_columns], f"{path.name}:{sheet_name}"
    )

    records: list[dict[str, object]] = []
    for row_idx, row in body.iterrows():
        for col_idx, shipment_month in month_columns:
            value = pd.to_numeric(raw.iat[row_idx, col_idx], errors="coerce")
            records.append(
                {
                    "product_code": row["product_code"],
                    "bu_code": row["bu_code"],
                    "shipment_month": shipment_month,
                    "shipment_value": value,
                    "shipment_measure": row["measure"],
                    "warranty_scope": row["warranty_scope"],
                    "uom_reference": row["uom_reference"],
                    "source_sheet": sheet_name,
                    "raw_product_code": row["raw_product_code"],
                    "raw_bu_code": row["raw_bu_code"],
                }
            )

    exploded = pd.DataFrame.from_records(records)
    invalid = exploded[
        exploded["product_code"].isna()
        | exploded["shipment_month"].isna()
        | exploded["bu_code"].isna()
        | exploded["shipment_measure"].isna()
    ].copy()
    invalid["invalid_reason"] = ""
    invalid.loc[invalid["product_code"].isna(), "invalid_reason"] += "unmapped_product;"
    invalid.loc[invalid["shipment_month"].isna(), "invalid_reason"] += "invalid_month;"
    invalid.loc[invalid["bu_code"].isna(), "invalid_reason"] += "missing_bu;"
    invalid.loc[invalid["shipment_measure"].isna(), "invalid_reason"] += "unknown_measure;"

    valid = exploded.dropna(subset=["product_code", "shipment_month", "bu_code", "shipment_measure"]).copy()
    valid = (
        valid.groupby(
            ["product_code", "bu_code", "shipment_month", "shipment_measure", "warranty_scope"],
            as_index=False,
            dropna=False,
        )
        .agg(
            {
                "shipment_value": lambda s: s.sum(min_count=1),
                "uom_reference": "first",
                "source_sheet": "first",
                "raw_product_code": "first",
                "raw_bu_code": "first",
            }
        )
        .sort_values(["product_code", "bu_code", "shipment_month", "shipment_measure", "warranty_scope"])
    )
    return valid, invalid


def load_unscheduled_sheet(
    path: Path,
    sheet_name: str,
    warranty_scope: str,
    header_row_idx: int,
    data_row_idx: int,
    catalog_maps,
    uom_map: dict[tuple[str, str], str],
    geography_filter: Optional[str] = DEFAULT_GEOGRAPHY,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    raw = _read_sheet(path, sheet_name)
    header_values = raw.iloc[header_row_idx, 5:]
    bucket_columns: list[tuple[int, str]] = []
    for col_idx, header_value in zip(range(5, raw.shape[1]), header_values.tolist()):
        bucket_name = _normalize_bucket_name(header_value)
        if bucket_name:
            bucket_columns.append((col_idx, bucket_name))

    body = raw.iloc[data_row_idx:, :5].copy()
    body.columns = ["raw_bu_code", "geography", "location", "raw_product_code", "metric_name"]
    # Filter to the target geography BEFORE the groupby (see scheduled loader).
    body = _apply_geography_filter(body, geography_filter)
    body = body.dropna(subset=["raw_bu_code", "raw_product_code", "metric_name"], how="any").copy()
    body["raw_bu_code"] = body["raw_bu_code"].apply(normalize_code)
    body["raw_product_code"] = body["raw_product_code"].apply(lambda v: str(v).strip() if pd.notna(v) else v)
    body["measure"] = body["metric_name"].apply(_metric_to_measure)
    body["effective_product"] = [
        _resolve_split_product(bu, loc, prod)
        for bu, loc, prod in zip(body["raw_bu_code"], body["location"], body["raw_product_code"])
    ]
    body["product_code"] = [
        map_group_key(prod, bu, catalog_maps)
        for prod, bu in zip(body["effective_product"], body["raw_bu_code"])
    ]
    body["bu_code"] = body["raw_bu_code"].replace({"DIVISION": "D200"})
    body["warranty_scope"] = warranty_scope
    body["uom_reference"] = [
        _resolve_uom_reference(prod, bu, uom_map)
        for prod, bu in zip(body["product_code"], body["bu_code"])
    ]

    body = _collapse_duplicate_body_rows(
        raw, body, [c for c, _ in bucket_columns], f"{path.name}:{sheet_name}"
    )

    records: list[dict[str, object]] = []
    for row_idx, row in body.iterrows():
        for col_idx, bucket_name in bucket_columns:
            value = pd.to_numeric(raw.iat[row_idx, col_idx], errors="coerce")
            records.append(
                {
                    "product_code": row["product_code"],
                    "bu_code": row["bu_code"],
                    "bucket_name": bucket_name,
                    "shipment_value": value,
                    "shipment_measure": row["measure"],
                    "warranty_scope": row["warranty_scope"],
                    "uom_reference": row["uom_reference"],
                    "source_sheet": sheet_name,
                    "raw_product_code": row["raw_product_code"],
                    "raw_bu_code": row["raw_bu_code"],
                }
            )

    exploded = pd.DataFrame.from_records(records)
    if exploded.empty:
        exploded = pd.DataFrame(
            columns=[
                "product_code",
                "bu_code",
                "bucket_name",
                "shipment_value",
                "shipment_measure",
                "warranty_scope",
                "uom_reference",
                "source_sheet",
                "raw_product_code",
                "raw_bu_code",
            ]
        )
    invalid = exploded[
        exploded["product_code"].isna()
        | exploded["bucket_name"].isna()
        | exploded["bu_code"].isna()
        | exploded["shipment_measure"].isna()
    ].copy()
    invalid["invalid_reason"] = ""
    invalid.loc[invalid["product_code"].isna(), "invalid_reason"] += "unmapped_product;"
    invalid.loc[invalid["bucket_name"].isna(), "invalid_reason"] += "missing_bucket;"
    invalid.loc[invalid["bu_code"].isna(), "invalid_reason"] += "missing_bu;"
    invalid.loc[invalid["shipment_measure"].isna(), "invalid_reason"] += "unknown_measure;"

    valid = exploded.dropna(subset=["product_code", "bucket_name", "bu_code", "shipment_measure"]).copy()
    valid = (
        valid.groupby(
            ["product_code", "bu_code", "bucket_name", "shipment_measure", "warranty_scope"],
            as_index=False,
            dropna=False,
        )
        .agg(
            {
                "shipment_value": lambda s: s.sum(min_count=1),
                "uom_reference": "first",
                "source_sheet": "first",
                "raw_product_code": "first",
                "raw_bu_code": "first",
            }
        )
        .sort_values(["product_code", "bu_code", "bucket_name", "shipment_measure", "warranty_scope"])
    )
    return valid, invalid


def load_shipments_workbook(
    path: Path,
    catalog_path: Path,
    geography_filter: Optional[str] = DEFAULT_GEOGRAPHY,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, int], dict[str, int]]:
    catalog_maps = build_catalog_maps(catalog_path)
    uom_map = build_uom_map(catalog_path)
    scheduled_frames: list[pd.DataFrame] = []
    scheduled_invalid_frames: list[pd.DataFrame] = []
    unscheduled_frames: list[pd.DataFrame] = []
    unscheduled_invalid_frames: list[pd.DataFrame] = []
    row_counts_by_sheet: dict[str, int] = {}
    invalid_row_counts_by_sheet: dict[str, int] = {}

    for sheet_name, warranty_scope, header_row_idx, data_row_idx in SCHEDULED_SPECS:
        valid, invalid = load_scheduled_sheet(
            path,
            sheet_name,
            warranty_scope,
            header_row_idx,
            data_row_idx,
            catalog_maps,
            uom_map,
            geography_filter,
        )
        row_counts_by_sheet[sheet_name] = int(len(valid))
        invalid_row_counts_by_sheet[sheet_name] = int(len(invalid))
        if not valid.empty:
            scheduled_frames.append(valid)
        if not invalid.empty:
            scheduled_invalid_frames.append(invalid)

    for sheet_name, warranty_scope, header_row_idx, data_row_idx in UNSCHEDULED_SPECS:
        valid, invalid = load_unscheduled_sheet(
            path,
            sheet_name,
            warranty_scope,
            header_row_idx,
            data_row_idx,
            catalog_maps,
            uom_map,
            geography_filter,
        )
        row_counts_by_sheet[sheet_name] = int(len(valid))
        invalid_row_counts_by_sheet[sheet_name] = int(len(invalid))
        if not valid.empty:
            unscheduled_frames.append(valid)
        if not invalid.empty:
            unscheduled_invalid_frames.append(invalid)

    scheduled = pd.concat(scheduled_frames, ignore_index=True) if scheduled_frames else pd.DataFrame()
    scheduled_invalid = pd.concat(scheduled_invalid_frames, ignore_index=True) if scheduled_invalid_frames else pd.DataFrame()
    unscheduled = pd.concat(unscheduled_frames, ignore_index=True) if unscheduled_frames else pd.DataFrame()
    unscheduled_invalid = pd.concat(unscheduled_invalid_frames, ignore_index=True) if unscheduled_invalid_frames else pd.DataFrame()
    return (
        scheduled,
        scheduled_invalid,
        unscheduled,
        unscheduled_invalid,
        row_counts_by_sheet,
        invalid_row_counts_by_sheet,
    )


def duplicate_key_summary(df: pd.DataFrame, key_cols: list[str]) -> dict[str, object]:
    if df.empty:
        return {"duplicate_key_count": 0, "duplicate_row_count": 0, "sample": []}
    dup_mask = df.duplicated(subset=key_cols, keep=False)
    dup_rows = df.loc[dup_mask, key_cols].copy()
    if dup_rows.empty:
        return {"duplicate_key_count": 0, "duplicate_row_count": 0, "sample": []}
    grouped = (
        dup_rows.groupby(key_cols, dropna=False)
        .size()
        .reset_index(name="row_count")
        .sort_values(["row_count"] + key_cols, ascending=[False] + [True] * len(key_cols))
    )
    sample = grouped.head(10).copy()
    for date_col in ("shipment_month",):
        if date_col in sample.columns:
            sample[date_col] = pd.to_datetime(sample[date_col], errors="coerce").dt.strftime("%Y-%m-%d")
    return {
        "duplicate_key_count": int(len(grouped)),
        "duplicate_row_count": int(len(dup_rows)),
        "sample": sample.to_dict("records"),
    }


def _uom_or_none(row: pd.Series) -> Optional[str]:
    v = row.get("uom_reference")
    if v is None or pd.isna(v):
        return None
    return str(v)


def build_scheduled_rows(df: pd.DataFrame, source_file: str, snapshot_month_start: str, batch_id: str) -> list[tuple]:
    rows: list[tuple] = []
    for _, row in df.iterrows():
        rows.append(
            (
                row["product_code"],
                row["bu_code"],
                pd.Timestamp(row["shipment_month"]).date(),
                None if pd.isna(row["shipment_value"]) else float(row["shipment_value"]),
                row["shipment_measure"],
                row["warranty_scope"],
                _uom_or_none(row),
                pd.Timestamp(snapshot_month_start).date(),
                source_file,
                row["source_sheet"],
                normalize_code(row["raw_product_code"]),
                normalize_code(row["raw_bu_code"]).replace("DIVISION", "D200"),
                batch_id,
            )
        )
    return rows


def build_unscheduled_rows(df: pd.DataFrame, source_file: str, snapshot_month_start: str, batch_id: str) -> list[tuple]:
    rows: list[tuple] = []
    for _, row in df.iterrows():
        rows.append(
            (
                row["product_code"],
                row["bu_code"],
                row["bucket_name"],
                None if pd.isna(row["shipment_value"]) else float(row["shipment_value"]),
                row["shipment_measure"],
                row["warranty_scope"],
                _uom_or_none(row),
                pd.Timestamp(snapshot_month_start).date(),
                source_file,
                row["source_sheet"],
                normalize_code(row["raw_product_code"]),
                normalize_code(row["raw_bu_code"]).replace("DIVISION", "D200"),
                batch_id,
            )
        )
    return rows


def main() -> int:
    args = parse_args()
    shipments_path = Path(args.shipments_file).resolve()
    if not shipments_path.exists():
        raise FileNotFoundError(f"Shipments file not found: {shipments_path}")
    catalog_path = PRODUCT_CATALOG_PATH.resolve()
    if not catalog_path.exists():
        raise FileNotFoundError(f"Product catalog not found: {catalog_path}")

    snapshot_month_start = parse_snapshot_month(args.snapshot_month)
    (
        scheduled,
        scheduled_invalid,
        unscheduled,
        unscheduled_invalid,
        row_counts_by_sheet,
        invalid_row_counts_by_sheet,
    ) = load_shipments_workbook(shipments_path, catalog_path, args.geography)
    scheduled_dupes = duplicate_key_summary(
        scheduled,
        ["product_code", "bu_code", "shipment_month", "shipment_measure", "warranty_scope"],
    )
    unscheduled_dupes = duplicate_key_summary(
        unscheduled,
        ["product_code", "bu_code", "bucket_name", "shipment_measure", "warranty_scope"],
    )
    batch_id = str(uuid.uuid4())
    scheduled_rows = build_scheduled_rows(scheduled, shipments_path.name, snapshot_month_start, batch_id)
    unscheduled_rows = build_unscheduled_rows(unscheduled, shipments_path.name, snapshot_month_start, batch_id)

    if args.dry_run:
        print(
            json.dumps(
                {
                    "shipments_file": str(shipments_path),
                    "snapshot_month": snapshot_month_start,
                    "geography": args.geography,
                    "scheduled_rows_to_write": len(scheduled_rows),
                    "unscheduled_rows_to_write": len(unscheduled_rows),
                    "row_counts_by_sheet": row_counts_by_sheet,
                    "invalid_row_counts_by_sheet": invalid_row_counts_by_sheet,
                    "scheduled_duplicate_key_count": scheduled_dupes["duplicate_key_count"],
                    "unscheduled_duplicate_key_count": unscheduled_dupes["duplicate_key_count"],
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
        required = ["etl_load_audit", "fact_shipments_scheduled_monthly", "fact_shipments_unscheduled_snapshot"]
        missing = [t for t in required if not table_exists(cur, t)]
        if missing:
            raise RuntimeError(
                "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
                + "\n".join(f"- dbo.{x}" for x in missing)
            )

        manifest = {
            "load_scope": "shipments_only",
            "source_file": str(shipments_path),
            "snapshot_month": snapshot_month_start,
            "geography": args.geography,
            "scheduled_row_count": len(scheduled_rows),
            "unscheduled_row_count": len(unscheduled_rows),
            "row_counts_by_sheet": row_counts_by_sheet,
            "invalid_row_counts_by_sheet": invalid_row_counts_by_sheet,
            "scheduled_duplicate_key_count": scheduled_dupes["duplicate_key_count"],
            "scheduled_duplicate_row_count": scheduled_dupes["duplicate_row_count"],
            "scheduled_duplicate_sample": scheduled_dupes["sample"],
            "unscheduled_duplicate_key_count": unscheduled_dupes["duplicate_key_count"],
            "unscheduled_duplicate_row_count": unscheduled_dupes["duplicate_row_count"],
            "unscheduled_duplicate_sample": unscheduled_dupes["sample"],
        }
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            batch_id,
            json.dumps(manifest),
            "shipments_loader",
        )

        cur.execute(
            "DELETE FROM dbo.fact_shipments_scheduled_monthly WHERE source_file = ? AND snapshot_month = ?",
            shipments_path.name,
            snapshot_month_start,
        )
        cur.execute(
            "DELETE FROM dbo.fact_shipments_unscheduled_snapshot WHERE source_file = ? AND snapshot_month = ?",
            shipments_path.name,
            snapshot_month_start,
        )
        # fast_executemany=False: pyodbc's fast path samples the first row's float
        # precision for DECIMAL bind size, which fails when leading rows are 0.0/None.
        many(
            cur,
            """
            INSERT INTO dbo.fact_shipments_scheduled_monthly
            (product_code,bu_code,shipment_month,shipment_value,shipment_measure,warranty_scope,uom_reference,snapshot_month,source_file,source_sheet,
             raw_product_code,raw_bu_code,load_batch_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            scheduled_rows,
            fast=False,
        )
        many(
            cur,
            """
            INSERT INTO dbo.fact_shipments_unscheduled_snapshot
            (product_code,bu_code,bucket_name,shipment_value,shipment_measure,warranty_scope,uom_reference,snapshot_month,source_file,source_sheet,
             raw_product_code,raw_bu_code,load_batch_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            unscheduled_rows,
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
                "scheduled_rows_loaded": len(scheduled_rows),
                "unscheduled_rows_loaded": len(unscheduled_rows),
                "snapshot_month": snapshot_month_start,
                "invalid_rows": int(len(scheduled_invalid) + len(unscheduled_invalid)),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
