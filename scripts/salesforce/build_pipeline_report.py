"""
Generate a monthly product summary report from Salesforce pipeline data.

Default mode is SQL-first (`--data-source sql`) using v4 raw tables:
- dbo.fact_salesforce_pipeline_snapshot_raw
- dbo.fact_sf_product_reference_raw
- dbo.fact_salesforce_closed_opportunities_raw

Excel fallback remains available (`--data-source excel`).
"""

from __future__ import annotations

import argparse
import json
import time
import zipfile
from pathlib import Path
from typing import Dict, Iterable, Optional

import pandas as pd

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.pipeline_zero_line import add_policy_argument as add_zero_line_policy_argument
from src.demand_forecast.pipeline_zero_line import apply_to_quantity as zero_line_quantity
from src.demand_forecast.sql import connect

DEFAULT_OUTPUT_NAME = "Salesforce Pipeline Monthly Summary.xlsx"
MERGED_PATTERN = "Merged Salesforce Pipeline *.xlsx"
CLOSED_OPPS_NAME = "closed_opportunities_allBUs.xlsx"
CLOSED_WON_STAGE = "8-PO In House"
CLOSED_LOST_STAGE = "Closed Lost"
DEFAULT_ROOT = REPO_ROOT / "data" / "raw" / "salesforce"
DEFAULT_REFERENCE = REPO_ROOT / "data" / "raw" / "sf_product_reference_key.csv"
DEFAULT_OUTPUT = REPO_ROOT / "data" / "processed" / "salesforce" / DEFAULT_OUTPUT_NAME


def _read_excel_with_retries(path: Path, retries: int = 3, sleep_seconds: float = 1.0, **kwargs) -> pd.DataFrame:
    last_exc: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            return pd.read_excel(path, **kwargs)
        except (zipfile.BadZipFile, PermissionError, OSError) as exc:
            last_exc = exc
            if attempt == retries:
                break
            time.sleep(sleep_seconds * attempt)
    assert last_exc is not None
    raise last_exc


def _parse_row_payload_json(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame()
    rows = []
    for payload in frame["row_payload_json"].tolist():
        if payload is None:
            continue
        try:
            parsed = json.loads(payload) if isinstance(payload, str) else payload
        except Exception:
            parsed = {}
        rows.append(parsed if isinstance(parsed, dict) else {})
    return pd.DataFrame(rows)


def parse_args() -> argparse.Namespace:
    sql_cfg = load_sql_defaults()
    parser = argparse.ArgumentParser(description="Build monthly Salesforce pipeline summary.")
    parser.add_argument("--data-source", choices=["sql", "excel"], default="sql")
    parser.add_argument("--fallback-to-excel", action="store_true")
    parser.add_argument("--server", default=sql_cfg.server)
    parser.add_argument("--database", default=sql_cfg.database)
    parser.add_argument("--driver", default=sql_cfg.driver)
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT)
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--reference", type=Path, default=DEFAULT_REFERENCE)
    parser.add_argument("--closed-opps", type=Path, default=DEFAULT_ROOT / CLOSED_OPPS_NAME)
    add_zero_line_policy_argument(parser)
    return parser.parse_args()


def normalise(val: str | float | int | None) -> str | None:
    if val is None:
        return None
    text = str(val).strip()
    return text.casefold() if text else None


def load_reference_map(path: Path) -> Dict[str, Dict[str, str]]:
    df = pd.read_csv(path, dtype=str)
    required = {"business_unit_code", "salesforce_product_name", "group_key"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Reference file missing columns: {', '.join(sorted(missing))}")

    df = df[list(required)].copy()
    for col in required:
        df[col] = df[col].map(lambda x: x.strip() if isinstance(x, str) else x)
    df = df.dropna(subset=["business_unit_code", "salesforce_product_name", "group_key"])

    mapping: Dict[str, Dict[str, str]] = {}
    for _, row in df.iterrows():
        bu = row["business_unit_code"]
        name = normalise(row["salesforce_product_name"])
        group_key = row["group_key"]
        if not bu or not name or not group_key:
            continue
        mapping.setdefault(bu, {})[name] = group_key
    return mapping


def load_reference_map_sql(conn) -> Dict[str, Dict[str, str]]:
    sql = """
    SELECT business_unit_code, salesforce_product_name, group_key
    FROM dbo.fact_sf_product_reference_raw
    WHERE business_unit_code IS NOT NULL AND salesforce_product_name IS NOT NULL AND group_key IS NOT NULL
    """
    df = pd.read_sql_query(sql, conn)
    if df.empty:
        return {}
    mapping: Dict[str, Dict[str, str]] = {}
    for _, row in df.iterrows():
        bu = str(row["business_unit_code"]).strip()
        name = normalise(row["salesforce_product_name"])
        group_key = str(row["group_key"]).strip()
        if not bu or not name or not group_key:
            continue
        mapping.setdefault(bu, {})[name] = group_key
    return mapping


def discover_merged_files(root: Path) -> Iterable[Path]:
    return sorted(root.glob(MERGED_PATTERN))


def attach_group_keys(df: pd.DataFrame, reference: Dict[str, Dict[str, str]]) -> pd.DataFrame:
    def lookup(row: pd.Series) -> str | None:
        bu = row.get("BU")
        if pd.isna(bu):
            return None
        bu_map = reference.get(str(bu).strip())
        if not bu_map:
            return None
        for col in ("Current OSC Product Name", "Product Code"):
            val = row.get(col)
            key = normalise(val)
            if key and key in bu_map:
                return bu_map[key]
        return None

    df["group_key"] = df.apply(lookup, axis=1)
    return df


def build_reverse_reference(reference: Dict[str, Dict[str, str]]) -> Dict[str, tuple[str, str] | None]:
    reverse: Dict[str, tuple[str, str] | None] = {}
    for bu, mapping in reference.items():
        for name, group_key in mapping.items():
            if name in reverse:
                reverse[name] = None
            else:
                reverse[name] = (bu, group_key)
    return reverse


# Closed opportunities carry no BU column; the Record Type is the BU (1:1 with the
# per-BU export the row came from: Medical/Dental/Animal Health).
RECORD_TYPE_BU = {"medical": "D100", "dental": "D200", "animal health": "D300"}


def attach_group_keys_closed(
    df: pd.DataFrame,
    reverse_reference: Dict[str, tuple[str, str] | None],
    reference: Optional[Dict[str, Dict[str, str]]] = None,
) -> pd.DataFrame:
    def lookup(row: pd.Series) -> tuple[str, str] | None:
        record_type = row.get("Opportunity Record Type")
        bu = RECORD_TYPE_BU.get(str(record_type).strip().lower()) if isinstance(record_type, str) else None
        for col in ("Product Code", "Product Family", "Product Sub Family", "Product Category"):
            val = row.get(col)
            key = normalise(val)
            if not key:
                continue
            match = reverse_reference.get(key)
            if match:
                return match
            # A code mapped in more than one BU is ambiguous by code alone; resolve it
            # with the opportunity's own BU instead of dropping the line.
            if match is None and key in reverse_reference and bu and reference:
                group_key = reference.get(bu, {}).get(key)
                if group_key:
                    return (bu, group_key)
        return None

    matches = df.apply(lookup, axis=1)
    df["BU"] = matches.map(lambda x: x[0] if isinstance(x, tuple) else None)
    df["group_key"] = matches.map(lambda x: x[1] if isinstance(x, tuple) else None)
    return df


def compute_flags(df: pd.DataFrame) -> pd.DataFrame:
    month_dt = pd.to_datetime(df["Month"], format="%Y-%m", errors="coerce")
    close_dt = pd.to_datetime(df.get("Close Date"), errors="coerce")
    created_dt = pd.to_datetime(df.get("Demand Planning Created Date"), format="%y/%m", errors="coerce")
    last_modified_dt = pd.to_datetime(df.get("Demand Planning Last Modified"), format="%y/%m", errors="coerce")

    df["Open Opportunity"] = close_dt > month_dt
    prev_month = (month_dt - pd.offsets.MonthBegin(1)).dt.to_period("M")
    df["New Opportunity"] = created_dt.dt.to_period("M") == prev_month

    month_index = month_dt.dt.year * 12 + month_dt.dt.month
    close_index = close_dt.dt.year * 12 + close_dt.dt.month
    expected_diff = close_index - month_index
    df["Expected Close Months Diff"] = expected_diff
    df["Open_Close_0_1_Months"] = df["Open Opportunity"] & expected_diff.between(0, 1, inclusive="both")
    df["Open_Close_2_3_Months"] = df["Open Opportunity"] & expected_diff.between(2, 3, inclusive="both")
    df["Open_Close_4_6_Months"] = df["Open Opportunity"] & expected_diff.between(4, 6, inclusive="both")
    df["Open_Close_7_12_Months"] = df["Open Opportunity"] & expected_diff.between(7, 12, inclusive="both")
    df["Open_Close_13_Plus_Months"] = df["Open Opportunity"] & (expected_diff >= 13)
    df["Open_Close_0_3_Months"] = df["Open Opportunity"] & expected_diff.between(0, 3, inclusive="both")

    last_index = last_modified_dt.dt.year * 12 + last_modified_dt.dt.month
    months_since = month_index - last_index
    df["Months Since Last Activity (Open)"] = months_since.where(df["Open Opportunity"])
    df["Stale 90 Days (Open)"] = ((month_dt - last_modified_dt).dt.days > 90) & df["Open Opportunity"]

    stage_series = df.get("Stage")
    if stage_series is None:
        stage_series = pd.Series(pd.NA, index=df.index)
    stage_num = pd.to_numeric(stage_series.astype(str).str.extract(r"^\s*(\d+)", expand=False), errors="coerce")
    df["Early Stage (Open)"] = stage_num.between(0, 3, inclusive="both") & df["Open Opportunity"]
    df["Late Stage (Open)"] = stage_num.between(4, 7, inclusive="both") & df["Open Opportunity"]
    return df


def prepare_numeric(df: pd.DataFrame, zero_line_policy: Optional[str] = None) -> pd.DataFrame:
    # 0%/$0 rule (2026-11-23): judged on the RAW values, before blanks are filled with
    # 0, so a blank price or probability keeps the line. Only Sum_Quantity changes;
    # the line stays in the frame and in every opportunity/line count.
    quantity = pd.to_numeric(df.get("Quantity"), errors="coerce")
    if "Probability" in df.columns and "Total Price" in df.columns:
        quantity = zero_line_quantity(quantity, df["Probability"], df["Total Price"], zero_line_policy)
    df["Total Price"] = pd.to_numeric(df.get("Total Price"), errors="coerce").fillna(0)
    df["Quantity"] = quantity.fillna(0)
    return df


def compute_top_decile_flags(df: pd.DataFrame) -> pd.DataFrame:
    df["Open_Top_Decile"] = False
    open_mask = df["Open Opportunity"] & df["Total Price"].notna()
    if open_mask.any():
        open_data = df.loc[open_mask, ["Month", "group_key", "BU", "Total Price"]]

        def is_top_decile(series: pd.Series) -> pd.Series:
            if series.empty:
                return pd.Series(False, index=series.index)
            threshold = series.quantile(0.9)
            return series >= threshold

        top_flags = open_data.groupby(["Month", "group_key", "BU"])["Total Price"].transform(is_top_decile)
        df.loc[open_mask, "Open_Top_Decile"] = top_flags
    df["Open_Top_Decile_Close_0_3"] = df["Open_Top_Decile"] & df["Open_Close_0_3_Months"]
    return df


def standardise_columns(df: pd.DataFrame) -> pd.DataFrame:
    return df.rename(columns={"Business Unit": "BU"})


def load_closed_opportunities(path: Path, reference: Dict[str, Dict[str, str]], max_month: pd.Timestamp) -> pd.DataFrame:
    df = _read_excel_with_retries(path)
    return _prepare_closed_features(df, reference, max_month)


def load_closed_opportunities_sql(conn, reference: Dict[str, Dict[str, str]], max_month: pd.Timestamp) -> pd.DataFrame:
    sql = "SELECT row_payload_json FROM dbo.fact_salesforce_closed_opportunities_raw"
    raw = pd.read_sql_query(sql, conn)
    df = _parse_row_payload_json(raw)
    return _prepare_closed_features(df, reference, max_month)


def _prepare_closed_features(df: pd.DataFrame, reference: Dict[str, Dict[str, str]], max_month: pd.Timestamp) -> pd.DataFrame:
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    missing = [col for col in ("Stage", "Created Date", "Close Date") if col not in df.columns]
    if missing:
        raise ValueError(
            f"Closed-opportunities input is missing required column(s) {missing}; columns "
            f"present: {list(df.columns)[:12]}. This usually means the Salesforce export is a "
            "Lightning 'Formatted Report' (header not on row 0, truncated at 15,000 rows) "
            "instead of 'Details Only' -- re-export and rerun."
        )
    df = df[df["Stage"].isin([CLOSED_WON_STAGE, CLOSED_LOST_STAGE])].copy()
    reverse_reference = build_reverse_reference(reference)
    df = attach_group_keys_closed(df, reverse_reference, reference)
    df = df.dropna(subset=["group_key", "BU"])
    df["Created Date"] = pd.to_datetime(df.get("Created Date"), errors="coerce")
    df["Close Date"] = pd.to_datetime(df.get("Close Date"), errors="coerce")
    df = df.dropna(subset=["Created Date", "Close Date"])
    df = df[df["Close Date"] >= df["Created Date"]]
    df = df[df["Close Date"] <= (max_month + pd.DateOffset(months=1))]
    close_month = df["Close Date"].dt.to_period("M").dt.to_timestamp()
    created_month = df["Created Date"].dt.to_period("M").dt.to_timestamp()
    df["Close Month"] = close_month
    df["Months To Close"] = close_month.dt.year * 12 + close_month.dt.month - created_month.dt.year * 12 - created_month.dt.month
    df["Days To Close"] = (df["Close Date"] - df["Created Date"]).dt.days
    df["Closed_Won"] = df["Stage"].eq(CLOSED_WON_STAGE)
    df["Closed_Lost"] = df["Stage"].eq(CLOSED_LOST_STAGE)
    df["Won_Close_0_3"] = df["Closed_Won"] & df["Months To Close"].between(0, 3, inclusive="both")
    df["Won_Close_4_6"] = df["Closed_Won"] & df["Months To Close"].between(4, 6, inclusive="both")
    df["Won_Close_7_12"] = df["Closed_Won"] & df["Months To Close"].between(7, 12, inclusive="both")
    df["Won_Close_13_Plus"] = df["Closed_Won"] & (df["Months To Close"] >= 13)
    df["Days_To_Close_Won"] = df["Days To Close"].where(df["Closed_Won"])
    return df


def build_closed_window_features(closed_df: pd.DataFrame, months: Iterable[pd.Timestamp]) -> pd.DataFrame:
    if closed_df.empty:
        return pd.DataFrame(columns=["Month", "group_key", "BU"])
    records = []
    for month in sorted(pd.to_datetime(pd.Series(list(months))).unique()):
        window_start = month - pd.DateOffset(months=23)
        window_df = closed_df[(closed_df["Close Month"] >= window_start) & (closed_df["Close Month"] <= month)]
        if window_df.empty:
            continue
        grouped = (
            window_df.groupby(["BU", "group_key"])
            .agg(
                Closed_Won_Count_24m=("Closed_Won", "sum"),
                Closed_Lost_Count_24m=("Closed_Lost", "sum"),
                Median_Days_To_Close_Won_24m=("Days_To_Close_Won", "median"),
                Mean_Days_To_Close_Won_24m=("Days_To_Close_Won", "mean"),
                Won_Close_0_3_Count_24m=("Won_Close_0_3", "sum"),
                Won_Close_4_6_Count_24m=("Won_Close_4_6", "sum"),
                Won_Close_7_12_Count_24m=("Won_Close_7_12", "sum"),
                Won_Close_13_Plus_Count_24m=("Won_Close_13_Plus", "sum"),
            )
            .reset_index()
        )
        grouped["Month"] = month
        denom = grouped["Closed_Won_Count_24m"] + grouped["Closed_Lost_Count_24m"]
        grouped["Closed_Win_Rate_24m"] = grouped["Closed_Won_Count_24m"].where(denom > 0) / denom
        grouped["Pct_Won_Close_0_3_24m"] = grouped["Won_Close_0_3_Count_24m"].where(grouped["Closed_Won_Count_24m"] > 0) / grouped["Closed_Won_Count_24m"]
        grouped["Pct_Won_Close_4_6_24m"] = grouped["Won_Close_4_6_Count_24m"].where(grouped["Closed_Won_Count_24m"] > 0) / grouped["Closed_Won_Count_24m"]
        grouped["Pct_Won_Close_7_12_24m"] = grouped["Won_Close_7_12_Count_24m"].where(grouped["Closed_Won_Count_24m"] > 0) / grouped["Closed_Won_Count_24m"]
        grouped["Pct_Won_Close_13_Plus_24m"] = grouped["Won_Close_13_Plus_Count_24m"].where(grouped["Closed_Won_Count_24m"] > 0) / grouped["Closed_Won_Count_24m"]
        records.append(grouped)
    if not records:
        return pd.DataFrame(columns=["Month", "group_key", "BU"])
    return pd.concat(records, ignore_index=True)


def _load_pipeline_excel(
    root: Path, reference: Dict[str, Dict[str, str]], zero_line_policy: Optional[str] = None
) -> pd.DataFrame:
    files = list(discover_merged_files(root))
    if not files:
        raise RuntimeError(f"No merged pipeline files found in {root} matching '{MERGED_PATTERN}'.")
    frames = []
    for file in files:
        df = _read_excel_with_retries(file)
        df = standardise_columns(df)
        required = {"Month", "BU"}
        if required - set(df.columns):
            continue
        df = attach_group_keys(df, reference)
        df = df.dropna(subset=["group_key"])
        df = prepare_numeric(df, zero_line_policy)
        df = compute_flags(df)
        df = compute_top_decile_flags(df)
        df["Month"] = pd.to_datetime(df["Month"], format="%Y-%m", errors="coerce")
        df = df.dropna(subset=["Month"])
        frames.append(df)
    if not frames:
        raise RuntimeError("No data rows matched the product reference mapping.")
    all_data = pd.concat(frames, ignore_index=True)
    all_data["Month"] = all_data["Month"].dt.to_period("M").dt.to_timestamp()
    return all_data


def _load_pipeline_sql(
    conn, reference: Dict[str, Dict[str, str]], zero_line_policy: Optional[str] = None
) -> pd.DataFrame:
    sql = "SELECT row_payload_json FROM dbo.fact_salesforce_pipeline_snapshot_raw"
    raw = pd.read_sql_query(sql, conn)
    if raw.empty:
        raise RuntimeError("No rows found in dbo.fact_salesforce_pipeline_snapshot_raw.")
    all_data = _parse_row_payload_json(raw)
    all_data = standardise_columns(all_data)
    if "Month" in all_data.columns:
        all_data["Month"] = pd.to_datetime(all_data["Month"], format="%Y-%m", errors="coerce")
    else:
        all_data["Month"] = pd.NaT
    all_data = all_data.dropna(subset=["Month"])
    all_data = attach_group_keys(all_data, reference)
    all_data = all_data.dropna(subset=["group_key"])
    all_data = prepare_numeric(all_data, zero_line_policy)
    all_data = compute_flags(all_data)
    all_data = compute_top_decile_flags(all_data)
    all_data["Month"] = all_data["Month"].dt.to_period("M").dt.to_timestamp()
    return all_data


def _aggregate_base(all_data: pd.DataFrame) -> pd.DataFrame:
    grouped = (
        all_data.groupby(["Month", "group_key", "BU"])
        .agg(
            Sum_Total_Price=("Total Price", "sum"),
            Sum_Quantity=("Quantity", "sum"),
            Open_Opportunities=("Open Opportunity", "sum"),
            New_Opportunities=("New Opportunity", "sum"),
            Median_Months_Since_Last_Activity=("Months Since Last Activity (Open)", "median"),
            Open_Not_Modified_90_Days=("Stale 90 Days (Open)", "sum"),
            Early_Open_Opportunities=("Early Stage (Open)", "sum"),
            Late_Open_Opportunities=("Late Stage (Open)", "sum"),
            Open_Expected_Close_0_1_Months=("Open_Close_0_1_Months", "sum"),
            Open_Expected_Close_2_3_Months=("Open_Close_2_3_Months", "sum"),
            Open_Expected_Close_4_6_Months=("Open_Close_4_6_Months", "sum"),
            Open_Expected_Close_7_12_Months=("Open_Close_7_12_Months", "sum"),
            Open_Expected_Close_13_Plus_Months=("Open_Close_13_Plus_Months", "sum"),
            Open_Top_Decile_Count=("Open_Top_Decile", "sum"),
            Open_Top_Decile_Close_0_3_Months=("Open_Top_Decile_Close_0_3", "sum"),
        )
        .reset_index()
        .sort_values(["Month", "group_key", "BU"])
    )
    grouped["Pct_Open_Not_Modified_90_Days"] = grouped["Open_Not_Modified_90_Days"].where(grouped["Open_Opportunities"] > 0) / grouped["Open_Opportunities"]
    grouped["Early_to_Late_Ratio"] = grouped["Early_Open_Opportunities"].where(grouped["Late_Open_Opportunities"] > 0) / grouped["Late_Open_Opportunities"]
    return grouped


def build_report(
    output_path: Path,
    data_source: str,
    root: Path,
    reference_path: Path,
    closed_opps_path: Path,
    server: Optional[str],
    database: str,
    driver: str,
    fallback_to_excel: bool,
    zero_line_policy: Optional[str] = None,
) -> Path:
    all_data = pd.DataFrame()
    grouped = pd.DataFrame()
    if data_source == "sql":
        if not server:
            if not fallback_to_excel:
                raise ValueError("SQL server is required in SQL mode.")
        else:
            try:
                with connect(server, database, driver) as conn:
                    reference = load_reference_map_sql(conn)
                    if not reference:
                        raise RuntimeError("No rows found in dbo.fact_sf_product_reference_raw.")
                    all_data = _load_pipeline_sql(conn, reference, zero_line_policy)
                    grouped = _aggregate_base(all_data)
                    max_month = all_data["Month"].max()
                    closed_df = load_closed_opportunities_sql(conn, reference, max_month)
                    closed_features = build_closed_window_features(closed_df, grouped["Month"].unique())
                    grouped = grouped.merge(closed_features, on=["Month", "group_key", "BU"], how="left")
            except Exception:
                if not fallback_to_excel:
                    raise

    if grouped.empty:
        reference = load_reference_map(reference_path)
        all_data = _load_pipeline_excel(root, reference, zero_line_policy)
        grouped = _aggregate_base(all_data)
        max_month = all_data["Month"].max()
        if closed_opps_path.exists():
            closed_df = load_closed_opportunities(closed_opps_path, reference, max_month)
            closed_features = build_closed_window_features(closed_df, grouped["Month"].unique())
            grouped = grouped.merge(closed_features, on=["Month", "group_key", "BU"], how="left")

    fill_zero_cols = [
        "Closed_Won_Count_24m",
        "Closed_Lost_Count_24m",
        "Won_Close_0_3_Count_24m",
        "Won_Close_4_6_Count_24m",
        "Won_Close_7_12_Count_24m",
        "Won_Close_13_Plus_Count_24m",
    ]
    for col in fill_zero_cols:
        if col in grouped.columns:
            grouped[col] = grouped[col].fillna(0)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    grouped.to_excel(output_path, index=False)
    return output_path


def main() -> None:
    args = parse_args()
    result = build_report(
        output_path=args.output.resolve(),
        data_source=args.data_source,
        root=args.root.resolve(),
        reference_path=args.reference.resolve(),
        closed_opps_path=args.closed_opps.resolve(),
        server=args.server,
        database=args.database,
        driver=args.driver,
        fallback_to_excel=args.fallback_to_excel,
        zero_line_policy=args.pipeline_zero_line_policy,
    )
    print(f"Wrote summary report to {result}")


if __name__ == "__main__":
    main()
