import argparse
import ast
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

import pandas as pd

from scripts.forecast.run_forecasts import (
    COL_ACTUALS,
    COL_BOOKINGS,
    COL_DATE,
    COL_DIVISION,
    COL_PRODUCT,
    NOTES_FILE,
    SUMMARY_PATH,
    COL_EARLY_TO_LATE_RATIO,
    COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY,
    COL_NEW_OPPORTUNITIES,
    COL_OPEN_NOT_MODIFIED_90_DAYS,
    COL_OPEN_OPPS,
    COL_PCT_OPEN_NOT_MODIFIED_90_DAYS,
    aggregate_monthly_duplicates,
    load_summary_report,
    load_model_choices,
    load_orders_map,
    merge_summary_regressors,
    normalize_code,
)
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import resolve_optional_input_file


BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()
OUT_DIR = BASE / "data" / "processed" / "parity_tests"
SUMMARY_COLS = [
    COL_OPEN_OPPS,
    COL_NEW_OPPORTUNITIES,
    COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY,
    COL_OPEN_NOT_MODIFIED_90_DAYS,
    COL_PCT_OPEN_NOT_MODIFIED_90_DAYS,
    COL_EARLY_TO_LATE_RATIO,
]


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Validate run_forecasts stage inputs: Excel vs SQL.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--sku-pairs", default="")
    ap.add_argument("--sample-from-order-summary", type=int, default=0)
    ap.add_argument("--min-month", default=None)
    ap.add_argument("--max-month", default=None)
    ap.add_argument("--output-dir", default=str(OUT_DIR))
    return ap.parse_args()


def connect(server: str, database: str, driver: str):
    import pyodbc

    return pyodbc.connect(
        f"Driver={{{driver}}};Server={server};Database={database};Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=False,
    )


def parse_sku_pairs(raw: str) -> List[Tuple[str, str]]:
    pairs: List[Tuple[str, str]] = []
    if not raw.strip():
        return pairs
    for token in raw.split(","):
        val = token.strip()
        if not val:
            continue
        if ":" not in val:
            raise ValueError(f"Invalid --sku-pairs token: {val}")
        p, d = val.split(":", 1)
        pairs.append((normalize_code(p), normalize_code(d)))
    return pairs


def load_sample_pairs(n: int) -> List[Tuple[str, str]]:
    path = resolve_optional_input_file("order_search_summary.xlsx")
    if path is None:
        raise FileNotFoundError("order_search_summary.xlsx not found.")
    df = pd.read_excel(path)
    out: List[Tuple[str, str]] = []
    for _, r in df.iterrows():
        p = normalize_code(r.get("Product"))
        d = normalize_code(r.get("Division"))
        if p and d:
            out.append((p, d))
        if len(out) >= n:
            break
    if not out:
        raise ValueError("Could not sample SKU pairs from order_search_summary.xlsx")
    return out


def apply_subset(df: pd.DataFrame, pairs: Iterable[Tuple[str, str]]) -> pd.DataFrame:
    pair_set = {(normalize_code(p), normalize_code(d)) for p, d in pairs}
    out = df.copy()
    out["_p"] = out[COL_PRODUCT].apply(normalize_code)
    out["_d"] = out[COL_DIVISION].apply(normalize_code)
    out = out[out.apply(lambda r: (r["_p"], r["_d"]) in pair_set, axis=1)]
    return out.drop(columns=["_p", "_d"])


def apply_month_filter(df: pd.DataFrame, min_month: Optional[str], max_month: Optional[str]) -> pd.DataFrame:
    if df.empty:
        return df
    out = df.copy()
    out[COL_DATE] = pd.to_datetime(out[COL_DATE], errors="coerce")
    if min_month:
        out = out[out[COL_DATE] >= pd.to_datetime(min_month)]
    if max_month:
        out = out[out[COL_DATE] <= pd.to_datetime(max_month)]
    return out


def load_excel_actuals_and_summary() -> pd.DataFrame:
    input_file = resolve_optional_input_file("all_products_actuals_and_bookings.xlsx")
    if input_file is None:
        raise FileNotFoundError("all_products_actuals_and_bookings.xlsx not found.")
    df = pd.read_excel(input_file)
    df = aggregate_monthly_duplicates(df, product_col=COL_PRODUCT, division_col=COL_DIVISION, date_col=COL_DATE)
    if SUMMARY_PATH.exists():
        summary_df = load_summary_report(SUMMARY_PATH)
        summary_cols = [c for c in summary_df.columns if c in SUMMARY_COLS]
        summary_df = summary_df[["group_key", "BU", "Month"] + summary_cols]
        df = merge_summary_regressors(df, summary_df)
    return df


def _pick_payload(payload: Dict[str, object], keys: Sequence[str]) -> object:
    if not isinstance(payload, dict):
        return None
    lowered = {str(k).lower(): v for k, v in payload.items()}
    for k in keys:
        if k in payload:
            return payload[k]
        lk = k.lower()
        if lk in lowered:
            return lowered[lk]
    return None


def load_sql_actuals_and_summary(conn) -> pd.DataFrame:
    act = pd.read_sql_query(
        """
        SELECT product_code AS Product, bu_code AS Division, month_start AS Month,
               CAST(actuals AS FLOAT) AS Actuals, CAST(bookings AS FLOAT) AS Bookings
        FROM dbo.fact_actuals_monthly
        """,
        conn,
    )
    if act.empty:
        return act
    act["Month"] = pd.to_datetime(act["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()

    sm = pd.read_sql_query(
        "SELECT month_value, group_key, bu_code, row_payload_json FROM dbo.fact_salesforce_monthly_summary_raw",
        conn,
    )
    if sm.empty:
        return act
    rows = []
    for _, r in sm.iterrows():
        try:
            payload = json.loads(r.get("row_payload_json") or "{}")
        except Exception:
            payload = {}
        rows.append(
            {
                "Month": r.get("month_value"),
                "group_key": normalize_code(r.get("group_key")),
                "BU": normalize_code(r.get("bu_code")),
                COL_OPEN_OPPS: _pick_payload(payload, [COL_OPEN_OPPS, "Open Opportunities"]),
                COL_NEW_OPPORTUNITIES: _pick_payload(payload, [COL_NEW_OPPORTUNITIES, "New Opportunities"]),
                COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY: _pick_payload(
                    payload, [COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY, "Median Months Since Last Activity"]
                ),
                COL_OPEN_NOT_MODIFIED_90_DAYS: _pick_payload(
                    payload, [COL_OPEN_NOT_MODIFIED_90_DAYS, "Open Not Modified 90 Days"]
                ),
                COL_PCT_OPEN_NOT_MODIFIED_90_DAYS: _pick_payload(
                    payload, [COL_PCT_OPEN_NOT_MODIFIED_90_DAYS, "Pct Open Not Modified 90 Days"]
                ),
                COL_EARLY_TO_LATE_RATIO: _pick_payload(payload, [COL_EARLY_TO_LATE_RATIO, "Early to Late Ratio"]),
            }
        )
    summary_df = pd.DataFrame(rows)
    summary_df["Month"] = pd.to_datetime(summary_df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    for c in SUMMARY_COLS:
        summary_df[c] = pd.to_numeric(summary_df[c], errors="coerce")
    summary_df = summary_df[["group_key", "BU", "Month"] + [c for c in SUMMARY_COLS if summary_df[c].notna().any()]]
    return merge_summary_regressors(act, summary_df)


def compare_inputs(df_excel: pd.DataFrame, df_sql: pd.DataFrame) -> Tuple[Dict[str, object], pd.DataFrame]:
    cols = [COL_ACTUALS, COL_BOOKINGS] + SUMMARY_COLS
    for c in cols:
        if c not in df_excel.columns:
            df_excel[c] = pd.NA
        if c not in df_sql.columns:
            df_sql[c] = pd.NA

    e = df_excel.copy()
    s = df_sql.copy()
    e["key"] = e[COL_PRODUCT].apply(normalize_code) + "|" + e[COL_DIVISION].apply(normalize_code) + "|" + pd.to_datetime(e[COL_DATE]).dt.strftime("%Y-%m")
    s["key"] = s[COL_PRODUCT].apply(normalize_code) + "|" + s[COL_DIVISION].apply(normalize_code) + "|" + pd.to_datetime(s[COL_DATE]).dt.strftime("%Y-%m")
    m = e[["key"] + cols].merge(s[["key"] + cols], on="key", how="outer", suffixes=("_excel", "_sql"), indicator=True)

    mismatches: List[Dict[str, object]] = []
    for _, r in m.iterrows():
        if r["_merge"] != "both":
            mismatches.append({"key": r["key"], "mismatch_type": f"key_only_{r['_merge']}"})
            continue
        diff = {"key": r["key"], "mismatch_type": "value_diff"}
        any_diff = False
        for c in cols:
            lx = pd.to_numeric(pd.Series([r[f"{c}_excel"]]), errors="coerce").iloc[0]
            sx = pd.to_numeric(pd.Series([r[f"{c}_sql"]]), errors="coerce").iloc[0]
            if pd.isna(lx) and pd.isna(sx):
                continue
            if pd.notna(lx) and pd.notna(sx) and abs(float(lx) - float(sx)) <= 1e-9:
                continue
            any_diff = True
            diff[f"{c}_excel"] = lx
            diff[f"{c}_sql"] = sx
        if any_diff:
            mismatches.append(diff)

    return {
        "excel_rows": int(len(e)),
        "sql_rows": int(len(s)),
        "matched_keys": int((m["_merge"] == "both").sum()),
        "excel_only_keys": int((m["_merge"] == "left_only").sum()),
        "sql_only_keys": int((m["_merge"] == "right_only").sum()),
        "mismatch_row_count": int(len(mismatches)),
    }, pd.DataFrame(mismatches)


def _parse_tuple(text, expected_len: int):
    try:
        val = ast.literal_eval(str(text))
    except Exception:
        return None
    if not isinstance(val, (list, tuple)) or len(val) != expected_len:
        return None
    try:
        return tuple(int(x) for x in val)
    except Exception:
        return None


def load_orders_map_sql(conn, run_id: str) -> Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]]:
    df = pd.read_sql_query(
        """
        SELECT product_code, bu_code, chosen_order, chosen_seasonal_order
        FROM dbo.fact_order_search_summary
        WHERE run_id = ?
        """,
        conn,
        params=[run_id],
    )
    if df.empty:
        df = pd.read_sql_query(
            """
            WITH ranked AS (
                SELECT product_code, bu_code, chosen_order, chosen_seasonal_order,
                       ROW_NUMBER() OVER (PARTITION BY product_code, bu_code ORDER BY load_dtm DESC, source_row_number DESC) AS rn
                FROM dbo.fact_order_search_summary
            )
            SELECT product_code, bu_code, chosen_order, chosen_seasonal_order
            FROM ranked
            WHERE rn = 1
            """,
            conn,
        )

    out: Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]] = {}
    for _, r in df.iterrows():
        o = _parse_tuple(r.get("chosen_order"), 3)
        so = _parse_tuple(r.get("chosen_seasonal_order"), 4)
        if o is None or so is None:
            continue
        out[(normalize_code(r.get("product_code")), normalize_code(r.get("bu_code")))] = (o, so)
    return out


def load_model_choices_sql(conn, run_id: str) -> Dict[Tuple[str, str], dict]:
    ms = pd.read_sql_query(
        """
        SELECT product_code, bu_code, chosen_model, regressor_name, regressor_lag,
               best_nonbaseline_model, best_nonbaseline_regressor_name, best_nonbaseline_regressor_lag
        FROM dbo.fact_model_summary
        WHERE run_id = ?
        """,
        conn,
        params=[run_id],
    )
    rec = pd.read_sql_query(
        "SELECT product_code, bu_code, recommended_model FROM dbo.fact_recommended_model_summary WHERE run_id = ?",
        conn,
        params=[run_id],
    )
    rec_map = {
        (normalize_code(r["product_code"]), normalize_code(r["bu_code"])): r["recommended_model"]
        for _, r in rec.iterrows()
        if r.get("recommended_model") is not None
    }
    out: Dict[Tuple[str, str], dict] = {}
    for _, r in ms.iterrows():
        key = (normalize_code(r["product_code"]), normalize_code(r["bu_code"]))
        model_name = rec_map.get(key) or r.get("chosen_model")
        out[key] = {
            "model": str(model_name) if model_name is not None else "",
            "reg_name": r.get("regressor_name"),
            "reg_lag": int(r["regressor_lag"]) if pd.notna(r.get("regressor_lag")) else None,
            "best_nonbaseline_model": r.get("best_nonbaseline_model"),
            "best_nonbaseline_reg_name": r.get("best_nonbaseline_regressor_name"),
            "best_nonbaseline_reg_lag": int(r["best_nonbaseline_regressor_lag"]) if pd.notna(r.get("best_nonbaseline_regressor_lag")) else None,
        }
    return out


def compare_orders(excel_map, sql_map, pairs) -> pd.DataFrame:
    rows = []
    for p, d in pairs:
        e = excel_map.get((p, d))
        s = sql_map.get((p, d))
        rows.append(
            {
                "pair": f"{p}|{d}",
                "excel_order": None if e is None else str(e[0]),
                "excel_seasonal_order": None if e is None else str(e[1]),
                "sql_order": None if s is None else str(s[0]),
                "sql_seasonal_order": None if s is None else str(s[1]),
                "order_match": (e is not None and s is not None and e[0] == s[0]),
                "seasonal_order_match": (e is not None and s is not None and e[1] == s[1]),
            }
        )
    return pd.DataFrame(rows)


def compare_model_choices(excel_choices, sql_choices, pairs) -> pd.DataFrame:
    rows = []
    for p, d in pairs:
        e = excel_choices.get((p, d), {})
        s = sql_choices.get((p, d), {})
        rows.append(
            {
                "pair": f"{p}|{d}",
                "excel_model": e.get("model"),
                "sql_model": s.get("model"),
                "model_match": e.get("model") == s.get("model"),
                "excel_reg_name": e.get("reg_name"),
                "sql_reg_name": s.get("reg_name"),
                "reg_name_match": str(e.get("reg_name")) == str(s.get("reg_name")),
                "excel_reg_lag": e.get("reg_lag"),
                "sql_reg_lag": s.get("reg_lag"),
                "reg_lag_match": e.get("reg_lag") == s.get("reg_lag"),
            }
        )
    return pd.DataFrame(rows)


def load_holdout_excel() -> pd.DataFrame:
    multi_path = resolve_optional_input_file("multi_sku_engine.xlsx")
    if multi_path is not None and multi_path.exists():
        xls = pd.ExcelFile(multi_path)
        if "Holdout_Forecast_Actuals_Monthly" in xls.sheet_names:
            df = pd.read_excel(multi_path, sheet_name="Holdout_Forecast_Actuals_Monthly")
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
            return df
        if "Holdout_Forecast_Actuals" in xls.sheet_names:
            df = pd.read_excel(multi_path, sheet_name="Holdout_Forecast_Actuals")
            df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
            return (
                df.groupby(["Product", "Division", "Model", "Date"], dropna=False, as_index=False)
                .agg({"Actual": "mean", "Forecast": "mean"})
            )

    path = resolve_optional_input_file("holdout_forecast_actuals.csv")
    if path is None or not path.exists():
        return pd.DataFrame(columns=["Product", "Division", "Model", "Date", "Actual", "Forecast"])
    df = pd.read_csv(path)
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return (
        df.groupby(["Product", "Division", "Model", "Date"], dropna=False, as_index=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
    )


def load_holdout_sql(conn, run_id: str) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT product_code AS Product, bu_code AS Division, model AS Model, forecast_date AS Date,
               CAST(actual AS FLOAT) AS Actual, CAST(forecast AS FLOAT) AS Forecast
        FROM dbo.fact_holdout_forecast_actuals
        WHERE run_id = ?
        """,
        conn,
        params=[run_id],
    )
    if not df.empty:
        df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return df


def compare_holdout(df_excel: pd.DataFrame, df_sql: pd.DataFrame, pairs) -> Tuple[Dict[str, object], pd.DataFrame]:
    e = apply_subset(df_excel, pairs) if not df_excel.empty else df_excel
    s = apply_subset(df_sql, pairs) if not df_sql.empty else df_sql
    e["key"] = e["Product"].apply(normalize_code) + "|" + e["Division"].apply(normalize_code) + "|" + e["Model"].astype(str) + "|" + pd.to_datetime(e["Date"]).dt.strftime("%Y-%m")
    s["key"] = s["Product"].apply(normalize_code) + "|" + s["Division"].apply(normalize_code) + "|" + s["Model"].astype(str) + "|" + pd.to_datetime(s["Date"]).dt.strftime("%Y-%m")
    m = e[["key", "Actual", "Forecast"]].merge(s[["key", "Actual", "Forecast"]], on="key", how="outer", suffixes=("_excel", "_sql"), indicator=True)
    mismatches: List[Dict[str, object]] = []
    for _, r in m.iterrows():
        if r["_merge"] != "both":
            mismatches.append({"key": r["key"], "mismatch_type": f"key_only_{r['_merge']}"})
            continue
        ax = pd.to_numeric(pd.Series([r["Actual_excel"]]), errors="coerce").iloc[0]
        ay = pd.to_numeric(pd.Series([r["Actual_sql"]]), errors="coerce").iloc[0]
        fx = pd.to_numeric(pd.Series([r["Forecast_excel"]]), errors="coerce").iloc[0]
        fy = pd.to_numeric(pd.Series([r["Forecast_sql"]]), errors="coerce").iloc[0]
        if (pd.notna(ax) and pd.notna(ay) and abs(float(ax) - float(ay)) > 1e-9) or (
            pd.notna(fx) and pd.notna(fy) and abs(float(fx) - float(fy)) > 1e-9
        ):
            mismatches.append({"key": r["key"], "mismatch_type": "value_diff", "Actual_excel": ax, "Actual_sql": ay, "Forecast_excel": fx, "Forecast_sql": fy})
    return {
        "excel_rows": int(len(e)),
        "sql_rows": int(len(s)),
        "matched_keys": int((m["_merge"] == "both").sum()),
        "excel_only_keys": int((m["_merge"] == "left_only").sum()),
        "sql_only_keys": int((m["_merge"] == "right_only").sum()),
        "mismatch_row_count": int(len(mismatches)),
    }, pd.DataFrame(mismatches)


def _resolve_run_id(conn, explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    stats_files = sorted((BASE / "data" / "processed").glob("stats_model_forecasts_*.xlsx"))
    if stats_files:
        df = pd.read_excel(stats_files[-1], sheet_name="Forecast_Library")
        vals = sorted({str(x).strip() for x in df.get("run_id", []) if str(x).strip() and str(x) != "nan"})
        if vals:
            return vals[-1]
    df = pd.read_sql_query("SELECT TOP 1 run_id FROM dbo.dim_forecast_run ORDER BY run_created_at DESC", conn)
    if df.empty:
        raise ValueError("Unable to resolve run_id")
    return str(df.iloc[0]["run_id"])


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("No SQL server provided.")

    pairs = parse_sku_pairs(args.sku_pairs)
    if not pairs:
        if args.sample_from_order_summary <= 0:
            raise ValueError("Provide --sku-pairs or --sample-from-order-summary > 0")
        pairs = load_sample_pairs(args.sample_from_order_summary)

    out_dir = Path(args.output_dir).resolve() / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ_run_forecasts_inputs")
    out_dir.mkdir(parents=True, exist_ok=True)

    conn = connect(args.server, args.database, args.driver)
    try:
        run_id = _resolve_run_id(conn, args.run_id)
        df_excel = load_excel_actuals_and_summary()
        df_sql = load_sql_actuals_and_summary(conn)
        df_excel = apply_subset(apply_month_filter(df_excel, args.min_month, args.max_month), pairs)
        df_sql = apply_subset(apply_month_filter(df_sql, args.min_month, args.max_month), pairs)
        input_summary, input_mismatches = compare_inputs(df_excel, df_sql)

        order_file = resolve_optional_input_file("order_search_summary.xlsx")
        if order_file is None:
            raise FileNotFoundError("order_search_summary.xlsx not found.")
        excel_orders = load_orders_map(str(order_file), overrides_path=str(NOTES_FILE) if NOTES_FILE.exists() else None)
        sql_orders = load_orders_map_sql(conn, run_id=run_id)
        orders_cmp = compare_orders(excel_orders, sql_orders, pairs)

        summary_file = resolve_optional_input_file("multi_sku_engine.xlsx")
        if summary_file is None:
            raise FileNotFoundError("multi_sku_engine.xlsx not found.")
        excel_choices = load_model_choices(str(summary_file))
        sql_choices = load_model_choices_sql(conn, run_id=run_id)
        model_cmp = compare_model_choices(excel_choices, sql_choices, pairs)

        holdout_excel = load_holdout_excel()
        holdout_sql = load_holdout_sql(conn, run_id=run_id)
        holdout_summary, holdout_mismatches = compare_holdout(holdout_excel, holdout_sql, pairs)
    finally:
        conn.close()

    input_mismatches.to_csv(out_dir / "forecast_input_data_mismatches.csv", index=False)
    orders_cmp.to_csv(out_dir / "forecast_order_map_compare.csv", index=False)
    model_cmp.to_csv(out_dir / "forecast_model_choice_compare.csv", index=False)
    holdout_mismatches.to_csv(out_dir / "forecast_holdout_mismatches.csv", index=False)

    summary = {
        "run_id": run_id,
        "sku_pairs_tested": len(pairs),
        "data_input_parity": input_summary,
        "orders_parity": {
            "rows": int(len(orders_cmp)),
            "order_match_count": int(orders_cmp["order_match"].fillna(False).sum()),
            "seasonal_order_match_count": int(orders_cmp["seasonal_order_match"].fillna(False).sum()),
        },
        "model_choice_parity": {
            "rows": int(len(model_cmp)),
            "model_match_count": int(model_cmp["model_match"].fillna(False).sum()),
            "reg_name_match_count": int(model_cmp["reg_name_match"].fillna(False).sum()),
            "reg_lag_match_count": int(model_cmp["reg_lag_match"].fillna(False).sum()),
        },
        "holdout_scoreboard_parity": holdout_summary,
    }
    (out_dir / "run_forecasts_input_parity_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"Output directory: {out_dir}")
    print(f"run_id: {run_id}")
    print(f"Input mismatches: {input_summary['mismatch_row_count']}")
    print(f"Orders match: {summary['orders_parity']['order_match_count']}/{summary['orders_parity']['rows']}")
    print(f"Model match: {summary['model_choice_parity']['model_match_count']}/{summary['model_choice_parity']['rows']}")
    print(f"Holdout mismatches: {holdout_summary['mismatch_row_count']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
