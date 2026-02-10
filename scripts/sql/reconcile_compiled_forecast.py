import argparse
import os
from pathlib import Path

import pandas as pd

from src.demand_forecast.config import load_app_config, load_sql_defaults
from src.demand_forecast.runtime_paths import create_run_dir, publish_to_processed

BASE = Path(__file__).resolve().parents[2]
APP_CONFIG = load_app_config()
SQL_DEFAULTS = load_sql_defaults()


def reconcile(server: str, database: str, driver: str, compiled_file: Path, run_dir: Path) -> int:
    import pyodbc

    conn = pyodbc.connect(
        f"Driver={{{driver}}};Server={server};Database={database};Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=False,
    )
    try:
        sql_df = pd.read_sql_query(
            """
            EXEC dbo.usp_export_compiled_stats_model_forecasts @source_file = ?
            """,
            conn,
            params=[compiled_file.name],
        )
    finally:
        conn.close()

    xl_df = pd.read_excel(compiled_file, sheet_name="Forecast_Library")
    cols = [
        "product_bu_forecast_month_model_type",
        "forecast_month",
        "forecast_value",
        "model_type",
        "regressor_names",
        "regressor_details",
        "model_status",
        "model_status_reason",
        "product_id",
        "bu_id",
        "run_id",
        "training_start",
        "training_end",
        "horizon_months_ahead",
        "recommended_model",
    ]
    xl_df = xl_df[cols].copy()
    sql_df = sql_df[cols].copy()

    for c in ["forecast_month", "training_start", "training_end"]:
        xl_df[c] = pd.to_datetime(xl_df[c], errors="coerce").dt.date
        sql_df[c] = pd.to_datetime(sql_df[c], errors="coerce").dt.date

    xl_df["forecast_value"] = pd.to_numeric(xl_df["forecast_value"], errors="coerce").round(10)
    sql_df["forecast_value"] = pd.to_numeric(sql_df["forecast_value"], errors="coerce").round(10)

    if len(xl_df) != len(sql_df):
        print(f"RECONCILIATION FAILED: row count mismatch excel={len(xl_df)} sql={len(sql_df)}")
        return 1

    diffs = []
    for i in range(len(xl_df)):
        for c in cols:
            x = xl_df.iloc[i][c]
            y = sql_df.iloc[i][c]
            if pd.isna(x) and pd.isna(y):
                continue
            if c == "forecast_value":
                x_num = pd.to_numeric(pd.Series([x]), errors="coerce").iloc[0]
                y_num = pd.to_numeric(pd.Series([y]), errors="coerce").iloc[0]
                if pd.notna(x_num) and pd.notna(y_num) and abs(float(x_num) - float(y_num)) <= 1e-6:
                    continue
            if x != y:
                diffs.append({"row_number": i + 2, "column": c, "excel_value": x, "sql_value": y})

    if diffs:
        out = run_dir / "reconciliation_mismatches.csv"
        pd.DataFrame(diffs).to_csv(out, index=False)
        published = publish_to_processed(out, target_name="reconciliation_mismatches.csv")
        print(f"RECONCILIATION FAILED: {len(diffs)} mismatches written to {out}")
        print(f"Canonical mismatch report: {published}")
        return 1

    print("RECONCILIATION PASSED")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--compiled-forecast-file")
    args = ap.parse_args()
    if not args.server:
        raise ValueError("No SQL server provided. Pass --server or set .local/sql_connection.json")

    run_dir = create_run_dir("reconcile_compiled_forecast")
    if args.compiled_forecast_file:
        compiled = Path(args.compiled_forecast_file).resolve()
    else:
        processed_dir = BASE / APP_CONFIG.paths.data_processed.replace("/", os.sep)
        candidates = sorted(processed_dir.glob("compiled_stats_model_forecasts_*.xlsx")) + sorted(
            BASE.glob("compiled_stats_model_forecasts_*.xlsx")
        )
        if not candidates:
            raise FileNotFoundError("No compiled_stats_model_forecasts_*.xlsx found in data/processed or repo root.")
        compiled = candidates[-1]
    raise SystemExit(reconcile(args.server, args.database, args.driver, compiled, run_dir))


if __name__ == "__main__":
    main()
