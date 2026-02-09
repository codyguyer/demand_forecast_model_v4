import argparse
from pathlib import Path

import pandas as pd


BASE = Path(__file__).resolve().parent


def reconcile(server: str, database: str, driver: str, compiled_file: Path) -> int:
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
        out = BASE / "reconciliation_mismatches.csv"
        pd.DataFrame(diffs).to_csv(out, index=False)
        print(f"RECONCILIATION FAILED: {len(diffs)} mismatches written to {out}")
        return 1

    print("RECONCILIATION PASSED")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--database", default="Forecast_Database")
    ap.add_argument("--driver", default="ODBC Driver 17 for SQL Server")
    ap.add_argument("--compiled-forecast-file")
    args = ap.parse_args()

    compiled = (
        Path(args.compiled_forecast_file).resolve()
        if args.compiled_forecast_file
        else sorted(BASE.glob("compiled_stats_model_forecasts_*.xlsx"))[-1]
    )
    raise SystemExit(reconcile(args.server, args.database, args.driver, compiled))


if __name__ == "__main__":
    main()
