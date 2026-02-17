import argparse
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import resolve_input_file

from scripts.forecast.run_order_selector import (
    aggregate_monthly_duplicates,
    merge_summary_regressors,
    normalize_code,
    run_order_search_for_all_products,
)


BASE_DIR = Path(__file__).resolve().parents[2]
EXCEL_INPUT_FILE_NAME = "all_products_actuals_and_bookings.xlsx"
EXCEL_SUMMARY_FILE = BASE_DIR / "data" / "processed" / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx"
DEFAULT_OUTPUT_DIR = BASE_DIR / "outputs" / "parity_tests"
SQL_DEFAULTS = load_sql_defaults()
EXOG_COLUMNS = [
    "Open_Opportunities",
    "New_Opportunities",
    "Bookings",
    "Median_Months_Since_Last_Activity",
    "Open_Not_Modified_90_Days",
    "Pct_Open_Not_Modified_90_Days",
    "Early_to_Late_Ratio",
]
SUMMARY_KEY_COLS = {"Month", "group_key", "BU"}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Compare order-selector parity for Excel vs SQL inputs on a SKU subset."
    )
    ap.add_argument(
        "--server",
        default=SQL_DEFAULTS.server,
        help="SQL Server name/instance (defaults to .local/sql_connection.json if present).",
    )
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument(
        "--sku-pairs",
        default="",
        help='Comma-separated Product:Division pairs, e.g. "224:D100,842:D200".',
    )
    ap.add_argument(
        "--sample-from-order-summary",
        type=int,
        default=0,
        help="If > 0 and --sku-pairs not provided, pick first N pairs from order_search_summary.xlsx.",
    )
    ap.add_argument(
        "--min-month",
        default=None,
        help="Optional minimum month filter YYYY-MM-DD.",
    )
    ap.add_argument(
        "--max-month",
        default=None,
        help="Optional maximum month filter YYYY-MM-DD.",
    )
    ap.add_argument(
        "--output-dir",
        default=str(DEFAULT_OUTPUT_DIR),
    )
    return ap.parse_args()


def connect_sql(server: str, database: str, driver: str):
    import pyodbc

    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def parse_sku_pairs(raw: str) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    if not raw.strip():
        return pairs
    for part in raw.split(","):
        token = part.strip()
        if not token:
            continue
        if ":" not in token:
            raise ValueError(f"Invalid pair '{token}'. Expected Product:Division.")
        prod, div = token.split(":", 1)
        pairs.append((normalize_code(prod), normalize_code(div)))
    return pairs


def load_sample_pairs_from_order_summary(n: int) -> List[Tuple[str, str]]:
    order_path = resolve_input_file("order_search_summary.xlsx")
    if not order_path.exists():
        raise FileNotFoundError("order_search_summary.xlsx not found for sampling SKU pairs.")
    df = pd.read_excel(order_path)
    if "Product" not in df.columns or "Division" not in df.columns:
        raise ValueError("order_search_summary.xlsx missing Product/Division columns.")
    out: List[Tuple[str, str]] = []
    for _, r in df.iterrows():
        p = normalize_code(r.get("Product"))
        d = normalize_code(r.get("Division"))
        if not p or not d:
            continue
        out.append((p, d))
        if len(out) >= n:
            break
    if not out:
        raise ValueError("No SKU pairs found in order_search_summary.xlsx.")
    return out


def load_excel_input() -> pd.DataFrame:
    excel_input_file = resolve_input_file(EXCEL_INPUT_FILE_NAME)
    if not excel_input_file.exists():
        raise FileNotFoundError(f"Missing {excel_input_file}")
    df = pd.read_excel(excel_input_file)
    df = aggregate_monthly_duplicates(df, product_col="Product", division_col="Division", date_col="Month")
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return df


def load_excel_summary() -> pd.DataFrame:
    summary_path = EXCEL_SUMMARY_FILE
    interim_path = BASE_DIR / "data" / "interim" / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx"
    legacy_path = BASE_DIR / "salesforce_data" / "Salesforce Pipeline Monthly Summary.xlsx"
    if not summary_path.exists() and interim_path.exists():
        summary_path = interim_path
    if not summary_path.exists() and legacy_path.exists():
        summary_path = legacy_path
    if not summary_path.exists():
        return pd.DataFrame()
    df = pd.read_excel(summary_path, dtype={"group_key": str, "BU": str})
    if "Month" in df.columns:
        df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["group_key"] = df["group_key"].apply(normalize_code)
    df["BU"] = df["BU"].astype(str).apply(normalize_code)
    return df


def load_sql_input(conn) -> pd.DataFrame:
    q = """
    SELECT
        product_code AS Product,
        bu_code AS Division,
        month_start AS [Month],
        CAST(actuals AS FLOAT) AS Actuals,
        CAST(bookings AS FLOAT) AS Bookings
    FROM dbo.fact_actuals_monthly
    """
    df = pd.read_sql_query(q, conn)
    if df.empty:
        return df
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["Product"] = df["Product"].apply(normalize_code)
    df["Division"] = df["Division"].apply(normalize_code)
    return df


def _pick_payload_value(payload: Dict[str, object], keys: Sequence[str]) -> object:
    for k in keys:
        if k in payload:
            return payload[k]
    lowered = {str(k).lower(): v for k, v in payload.items()}
    for k in keys:
        lk = k.lower()
        if lk in lowered:
            return lowered[lk]
    return None


def load_sql_summary(conn) -> pd.DataFrame:
    q = """
    SELECT
        month_value,
        group_key,
        bu_code,
        row_payload_json
    FROM dbo.fact_salesforce_monthly_summary_raw
    """
    raw = pd.read_sql_query(q, conn)
    if raw.empty:
        return pd.DataFrame()

    rows: List[Dict[str, object]] = []
    for _, r in raw.iterrows():
        try:
            payload = json.loads(r.get("row_payload_json") or "{}")
        except Exception:
            payload = {}
        out = {
            "Month": r.get("month_value"),
            "group_key": normalize_code(r.get("group_key")),
            "BU": normalize_code(r.get("bu_code")),
            "Open_Opportunities": _pick_payload_value(payload, ["Open_Opportunities", "Open Opportunities"]),
            "New_Opportunities": _pick_payload_value(payload, ["New_Opportunities", "New Opportunities"]),
            "Median_Months_Since_Last_Activity": _pick_payload_value(
                payload, ["Median_Months_Since_Last_Activity", "Median Months Since Last Activity"]
            ),
            "Open_Not_Modified_90_Days": _pick_payload_value(
                payload, ["Open_Not_Modified_90_Days", "Open Not Modified 90 Days"]
            ),
            "Pct_Open_Not_Modified_90_Days": _pick_payload_value(
                payload, ["Pct_Open_Not_Modified_90_Days", "Pct Open Not Modified 90 Days"]
            ),
            "Early_to_Late_Ratio": _pick_payload_value(payload, ["Early_to_Late_Ratio", "Early to Late Ratio"]),
        }
        rows.append(out)
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    for c in EXOG_COLUMNS:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def prepare_summary_for_merge(df: pd.DataFrame, source_name: str) -> Tuple[pd.DataFrame, Dict[str, object]]:
    """
    Keep only summary columns that are actually populated, and never allow
    summary Bookings to overwrite base input Bookings.
    """
    if df.empty:
        return df, {"source": source_name, "merged_columns": [], "dropped_all_null_columns": []}

    out = df.copy()
    dropped_all_null: List[str] = []
    merged_cols: List[str] = []

    # Force Bookings to come from base actuals/fact_actuals_monthly.
    if "Bookings" in out.columns:
        out = out.drop(columns=["Bookings"])

    value_cols = [c for c in out.columns if c not in SUMMARY_KEY_COLS]
    keep_cols = list(SUMMARY_KEY_COLS)
    for c in value_cols:
        series = pd.to_numeric(out[c], errors="coerce")
        if series.notna().any():
            keep_cols.append(c)
            merged_cols.append(c)
        else:
            dropped_all_null.append(c)

    # Preserve stable column order.
    keep_cols = [c for c in ["Month", "group_key", "BU"] if c in keep_cols] + [c for c in keep_cols if c not in {"Month", "group_key", "BU"}]
    out = out[keep_cols]
    return out, {
        "source": source_name,
        "merged_columns": merged_cols,
        "dropped_all_null_columns": dropped_all_null,
    }


def apply_month_filter(df: pd.DataFrame, min_month: Optional[str], max_month: Optional[str]) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()
    out["Month"] = pd.to_datetime(out["Month"], errors="coerce")
    if min_month:
        out = out[out["Month"] >= pd.to_datetime(min_month)]
    if max_month:
        out = out[out["Month"] <= pd.to_datetime(max_month)]
    return out


def filter_subset(df: pd.DataFrame, pairs: Iterable[Tuple[str, str]]) -> pd.DataFrame:
    pair_set = {(normalize_code(p), normalize_code(d)) for p, d in pairs}
    out = df.copy()
    out["_p"] = out["Product"].apply(normalize_code)
    out["_d"] = out["Division"].apply(normalize_code)
    out = out[out.apply(lambda r: (r["_p"], r["_d"]) in pair_set, axis=1)]
    return out.drop(columns=["_p", "_d"])


def compare_inputs(df_excel: pd.DataFrame, df_sql: pd.DataFrame) -> Tuple[Dict[str, object], pd.DataFrame]:
    cols = ["Actuals", "Bookings"] + [c for c in EXOG_COLUMNS if c != "Bookings"]
    for c in cols:
        if c not in df_excel.columns:
            df_excel[c] = pd.NA
        if c not in df_sql.columns:
            df_sql[c] = pd.NA

    e = df_excel.copy()
    s = df_sql.copy()
    e["key"] = (
        e["Product"].apply(normalize_code) + "|" + e["Division"].apply(normalize_code) + "|" + pd.to_datetime(e["Month"]).dt.strftime("%Y-%m")
    )
    s["key"] = (
        s["Product"].apply(normalize_code) + "|" + s["Division"].apply(normalize_code) + "|" + pd.to_datetime(s["Month"]).dt.strftime("%Y-%m")
    )

    ec = e[["key"] + cols].rename(columns={c: f"{c}_excel" for c in cols})
    sc = s[["key"] + cols].rename(columns={c: f"{c}_sql" for c in cols})
    merged = ec.merge(sc, on="key", how="outer", indicator=True)

    mismatch_rows: List[Dict[str, object]] = []
    metric_summary: Dict[str, Dict[str, float]] = {}
    for c in cols:
        left = pd.to_numeric(merged.get(f"{c}_excel"), errors="coerce")
        right = pd.to_numeric(merged.get(f"{c}_sql"), errors="coerce")
        diff = (left - right).abs()
        valid = diff.notna()
        metric_summary[c] = {
            "non_null_compared": int(valid.sum()),
            "max_abs_diff": float(diff[valid].max()) if valid.any() else 0.0,
            "sum_abs_diff": float(diff[valid].sum()) if valid.any() else 0.0,
        }

    for _, r in merged.iterrows():
        side = r["_merge"]
        if side != "both":
            mismatch_rows.append({"key": r["key"], "mismatch_type": f"key_only_{side}"})
            continue
        row_diff = False
        mismatch = {"key": r["key"], "mismatch_type": "value_diff"}
        for c in cols:
            le = pd.to_numeric(pd.Series([r.get(f"{c}_excel")]), errors="coerce").iloc[0]
            ri = pd.to_numeric(pd.Series([r.get(f"{c}_sql")]), errors="coerce").iloc[0]
            if pd.isna(le) and pd.isna(ri):
                continue
            if pd.notna(le) and pd.notna(ri) and abs(float(le) - float(ri)) <= 1e-9:
                continue
            row_diff = True
            mismatch[f"{c}_excel"] = le
            mismatch[f"{c}_sql"] = ri
        if row_diff:
            mismatch_rows.append(mismatch)

    summary = {
        "excel_rows": int(len(e)),
        "sql_rows": int(len(s)),
        "matched_keys": int((merged["_merge"] == "both").sum()),
        "excel_only_keys": int((merged["_merge"] == "left_only").sum()),
        "sql_only_keys": int((merged["_merge"] == "right_only").sum()),
        "column_metrics": metric_summary,
        "mismatch_row_count": len(mismatch_rows),
    }
    return summary, pd.DataFrame(mismatch_rows)


def compare_order_results(df_excel: pd.DataFrame, df_sql: pd.DataFrame) -> pd.DataFrame:
    e = df_excel.copy()
    s = df_sql.copy()
    required_cols = [
        "Product",
        "Division",
        "Status",
        "Chosen_Order",
        "Chosen_Seasonal_Order",
        "Chosen_ROCV_MAE",
        "Chosen_InSample_MAE",
        "Chosen_Holdout_MAE",
        "Chosen_AIC",
        "Chosen_BIC",
    ]
    for c in required_cols:
        if c not in e.columns:
            e[c] = pd.NA
        if c not in s.columns:
            s[c] = pd.NA
    e["pair"] = e["Product"].apply(normalize_code) + "|" + e["Division"].apply(normalize_code)
    s["pair"] = s["Product"].apply(normalize_code) + "|" + s["Division"].apply(normalize_code)
    comp = e.merge(s, on="pair", how="outer", suffixes=("_excel", "_sql"), indicator=True)
    comp["order_match"] = comp["Chosen_Order_excel"].astype(str) == comp["Chosen_Order_sql"].astype(str)
    comp["seasonal_order_match"] = (
        comp["Chosen_Seasonal_Order_excel"].astype(str) == comp["Chosen_Seasonal_Order_sql"].astype(str)
    )
    return comp


def run_subset_order_selector(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(
            columns=[
                "Product",
                "Division",
                "Status",
                "Chosen_Order",
                "Chosen_Seasonal_Order",
                "Chosen_ROCV_MAE",
                "Chosen_InSample_MAE",
                "Chosen_Holdout_MAE",
                "Chosen_AIC",
                "Chosen_BIC",
            ]
        )
    return run_order_search_for_all_products(
        df,
        product_col="Product",
        division_col="Division",
        date_col="Month",
        target_col="Actuals",
        exog_cols=EXOG_COLUMNS,
    )


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("No SQL server provided. Pass --server or set .local/sql_connection.json")

    pairs = parse_sku_pairs(args.sku_pairs)
    if not pairs:
        if args.sample_from_order_summary <= 0:
            raise ValueError("Provide --sku-pairs or set --sample-from-order-summary > 0.")
        pairs = load_sample_pairs_from_order_summary(args.sample_from_order_summary)

    out_dir = Path(args.output_dir).resolve() / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)

    df_excel = load_excel_input()
    sf_excel = load_excel_summary()
    sf_excel_profile = {"source": "excel_summary", "merged_columns": [], "dropped_all_null_columns": []}
    if not sf_excel.empty:
        sf_excel, sf_excel_profile = prepare_summary_for_merge(sf_excel, "excel_summary")
        df_excel = merge_summary_regressors(df_excel, sf_excel)

    conn = connect_sql(args.server, args.database, args.driver)
    try:
        df_sql = load_sql_input(conn)
        sf_sql = load_sql_summary(conn)
    finally:
        conn.close()
    sf_sql_profile = {"source": "sql_summary", "merged_columns": [], "dropped_all_null_columns": []}
    if not sf_sql.empty:
        sf_sql, sf_sql_profile = prepare_summary_for_merge(sf_sql, "sql_summary")
        df_sql = merge_summary_regressors(df_sql, sf_sql)

    df_excel = apply_month_filter(df_excel, args.min_month, args.max_month)
    df_sql = apply_month_filter(df_sql, args.min_month, args.max_month)
    df_excel = filter_subset(df_excel, pairs)
    df_sql = filter_subset(df_sql, pairs)
    print(f"Subset rows: excel={len(df_excel)} sql={len(df_sql)}")

    input_summary, input_mismatches = compare_inputs(df_excel, df_sql)
    input_summary["summary_merge_profiles"] = [sf_excel_profile, sf_sql_profile]
    input_summary["bookings_source"] = "base_input_only (all_products_actuals_and_bookings.xlsx / dbo.fact_actuals_monthly)"
    input_mismatches.to_csv(out_dir / "input_mismatches.csv", index=False)
    (out_dir / "input_compare_summary.json").write_text(json.dumps(input_summary, indent=2), encoding="utf-8")

    result_excel = run_subset_order_selector(df_excel)
    result_sql = run_subset_order_selector(df_sql)
    result_excel.to_excel(out_dir / "order_selector_excel_subset.xlsx", index=False)
    result_sql.to_excel(out_dir / "order_selector_sql_subset.xlsx", index=False)
    result_compare = compare_order_results(result_excel, result_sql)
    result_compare.to_csv(out_dir / "order_selector_result_compare.csv", index=False)

    print(f"Parity test output directory: {out_dir}")
    print(f"SQL source: server={args.server}; database={args.database}")
    print("Bookings source: base input only (fact_actuals_monthly on SQL path)")
    print(f"SKU pairs tested: {len(pairs)}")
    print(f"Input mismatches: {input_summary['mismatch_row_count']}")
    if not result_compare.empty:
        order_matches = int(result_compare["order_match"].fillna(False).sum())
        seasonal_matches = int(result_compare["seasonal_order_match"].fillna(False).sum())
        print(f"Order matches: {order_matches}/{len(result_compare)}")
        print(f"Seasonal order matches: {seasonal_matches}/{len(result_compare)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
