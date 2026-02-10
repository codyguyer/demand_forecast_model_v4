
import argparse
import json
import uuid
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parent
DEFAULT_MANIFEST = BASE / "db_architecture" / "source_manifest.json"


def s(v):
    if pd.isna(v):
        return None
    t = str(v).strip()
    return t or None


def f(v):
    if pd.isna(v):
        return None
    try:
        return float(v)
    except Exception:
        return None


def i(v):
    if pd.isna(v):
        return None
    try:
        return int(v)
    except Exception:
        return None


def b(v):
    if pd.isna(v):
        return None
    if isinstance(v, bool):
        return 1 if v else 0
    t = str(v).strip().lower()
    if t in {"1", "true", "yes", "y", "t"}:
        return 1
    if t in {"0", "false", "no", "n", "f"}:
        return 0
    return None


def d(v, month=False):
    x = pd.to_datetime(v, errors="coerce")
    if pd.isna(x):
        return None
    if month:
        x = x.to_period("M").to_timestamp()
    return x.date()


def latest(pattern):
    files = sorted(BASE.glob(pattern))
    return files[-1] if files else None


def rpath(p):
    p = Path(p)
    return (p if p.is_absolute() else BASE / p).resolve()


def load_sources(manifest, compiled, stats, full=True):
    cfg = json.loads(manifest.read_text(encoding="utf-8"))
    notes_cfg_path = cfg.get("sarima_order_overrides_file") or cfg.get("notes_file") or "sarima_order_overrides.xlsx"
    paths = {
        "actuals": rpath(cfg["actuals_file"]),
        "catalog": rpath(cfg["product_catalog_file"]),
        "order": rpath(cfg["order_search_file"]),
        "multi": rpath(cfg["multi_sku_file"]),
        "notes": rpath(notes_cfg_path),
        "sf_ref": rpath(cfg["sf_product_reference_file"]),
        "sf_monthly": rpath(cfg["salesforce_monthly_summary_file"]),
        "skipped": rpath(cfg.get("skipped_products_file", "skipped_products.csv")),
        "compiled": compiled,
        "stats": stats,
    }
    miss = [str(v) for k, v in paths.items() if k not in {"skipped", "notes"} and not v.exists()]
    if miss:
        raise FileNotFoundError("Missing files:\n" + "\n".join(miss))

    pglob = cfg["salesforce_pipeline_glob"]
    pipe_files = sorted((BASE / Path(pglob).parent).glob(Path(pglob).name))

    nrows = None if full else 10
    data = {
        "actuals": pd.read_excel(paths["actuals"], sheet_name="Revised Actuals", nrows=nrows),
        "catalog": pd.read_excel(paths["catalog"], sheet_name="product_catalog_master", nrows=nrows),
        "forecast": pd.read_excel(paths["compiled"], sheet_name="Forecast_Library", nrows=nrows),
        "order": pd.read_excel(paths["order"], sheet_name=0, nrows=nrows),
        "model_summary": pd.read_excel(paths["multi"], sheet_name="Model_Summary", nrows=nrows),
        "rec_summary": pd.read_excel(paths["multi"], sheet_name="recommended_model_summary", nrows=nrows),
        "rankings": pd.read_excel(paths["multi"], sheet_name="Model_Rankings", nrows=nrows),
        "holdout": pd.read_excel(paths["multi"], sheet_name="Holdout_Forecast_Actuals", nrows=nrows),
        "sf_monthly": pd.read_excel(paths["sf_monthly"], sheet_name=0, nrows=nrows),
        "sf_ref": pd.read_csv(paths["sf_ref"], nrows=nrows),
        "skipped": pd.read_csv(paths["skipped"], nrows=nrows) if paths["skipped"].exists() else pd.DataFrame(),
    }

    notes_sheets = {}
    if paths["notes"].exists():
        nxl = pd.ExcelFile(paths["notes"])
        for sh in nxl.sheet_names:
            notes_sheets[sh] = pd.read_excel(paths["notes"], sheet_name=sh, nrows=nrows)
    data["notes_sheets"] = notes_sheets

    pipes = []
    for fp in pipe_files:
        df = pd.read_excel(fp, sheet_name=0, nrows=nrows)
        df["__source_file"] = fp.name
        pipes.append(df)
    data["sf_pipeline"] = pd.concat(pipes, ignore_index=True) if pipes else pd.DataFrame()

    return cfg, paths, pipe_files, data


def runid_from_stats(stats_file):
    df = pd.read_excel(stats_file, sheet_name="Forecast_Library")
    vals = sorted({s(x) for x in df.get("run_id", []) if s(x)})
    if not vals:
        raise ValueError("No run_id found in stats workbook")
    return vals[-1]
def connect(server, database, driver):
    import pyodbc

    c = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(c, autocommit=False)


def many(cur, sql, rows):
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def table_exists(cur, table_name):
    cur.execute(
        """
        SELECT 1
        FROM sys.tables t
        INNER JOIN sys.schemas s ON s.schema_id = t.schema_id
        WHERE s.name = 'dbo' AND t.name = ?
        """,
        table_name,
    )
    return cur.fetchone() is not None


def assert_required_tables(cur):
    required = [
        "etl_load_audit",
        "dim_business_unit",
        "dim_product",
        "product_bu_map",
        "dim_forecast_run",
        "fact_actuals_monthly",
        "fact_forecast_monthly",
        "fact_order_search_summary",
        "fact_model_summary",
        "fact_recommended_model_summary",
        "fact_model_rankings",
        "fact_holdout_forecast_actuals",
        "fact_salesforce_monthly_summary_raw",
        "fact_salesforce_pipeline_snapshot_raw",
        "fact_sf_product_reference_raw",
        "fact_skipped_products_raw",
    ]
    missing = [t for t in required if not table_exists(cur, t)]
    if not table_exists(cur, "fact_sarima_order_overrides_raw"):
        missing.append("fact_sarima_order_overrides_raw")
    if missing:
        raise RuntimeError(
            "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
            + "\n".join(f"- dbo.{x}" for x in missing)
        )


def load_dimensions(cur, data):
    cat = data["catalog"]
    act = data["actuals"]
    bu = {}
    for _, r in cat[["business_unit_code", "business_unit_name"]].drop_duplicates().iterrows():
        if s(r["business_unit_code"]):
            bu[s(r["business_unit_code"])] = s(r["business_unit_name"])
    for v in act["Division"].dropna().tolist():
        if s(v) and s(v) not in bu:
            bu[s(v)] = None

    bu_rows = [(name, code, code, name) for code, name in bu.items()]
    many(
        cur,
        """
        UPDATE dbo.dim_business_unit SET bu_name=COALESCE(?,bu_name),is_active=1,updated_at_utc=SYSUTCDATETIME() WHERE bu_code=?;
        IF @@ROWCOUNT=0 INSERT INTO dbo.dim_business_unit (bu_code,bu_name,is_active) VALUES (?,?,1);
        """,
        bu_rows,
    )

    prod_rows = []
    for _, r in cat.drop_duplicates(subset=["group_key"]).iterrows():
        p = s(r["group_key"])
        if not p:
            continue
        prod_rows.append(
            (
                s(r["business_unit_code"]), s(r["product_family"]), s(r["marketing_manager"]), s(r["salesforce_feature_mode"]), s(r["sku_list"]), p,
                p, s(r["business_unit_code"]), s(r["product_family"]), s(r["marketing_manager"]), s(r["salesforce_feature_mode"]), s(r["sku_list"]),
            )
        )
    many(
        cur,
        """
        UPDATE dbo.dim_product SET business_unit_code=?,product_family=?,marketing_manager=?,salesforce_feature_mode=?,sku_list=?,is_active=1,updated_at_utc=SYSUTCDATETIME() WHERE product_code=?;
        IF @@ROWCOUNT=0 INSERT INTO dbo.dim_product (product_code,business_unit_code,product_family,marketing_manager,salesforce_feature_mode,sku_list,is_active) VALUES (?,?,?,?,?,?,1);
        """,
        prod_rows,
    )

    map_rows = []
    for _, r in cat[["group_key", "business_unit_code"]].dropna().drop_duplicates().iterrows():
        p, u = s(r["group_key"]), s(r["business_unit_code"])
        if p and u:
            map_rows.append((p, u, p, u))
    many(
        cur,
        """
        UPDATE dbo.product_bu_map SET is_primary=1,updated_at_utc=SYSUTCDATETIME() WHERE product_code=? AND bu_code=?;
        IF @@ROWCOUNT=0 INSERT INTO dbo.product_bu_map (product_code,bu_code,is_primary) VALUES (?,?,1);
        """,
        map_rows,
    )


def load_actuals(cur, data, batch_id, source_file):
    rows = []
    for _, r in data["actuals"].iterrows():
        p, u, m = s(r.get("Product")), s(r.get("Division")), d(r.get("Month"), month=True)
        if not (p and u and m):
            continue
        rows.append((f(r.get("Actuals")), f(r.get("Bookings")), source_file, str(batch_id), p, u, m, p, u, m, f(r.get("Actuals")), f(r.get("Bookings")), source_file, str(batch_id)))
    many(
        cur,
        """
        UPDATE dbo.fact_actuals_monthly SET actuals=?,bookings=?,source_file=?,load_batch_id=?,source_system='Excel',load_dtm=SYSUTCDATETIME() WHERE product_code=? AND bu_code=? AND month_start=?;
        IF @@ROWCOUNT=0 INSERT INTO dbo.fact_actuals_monthly (product_code,bu_code,month_start,actuals,bookings,source_system,source_file,load_batch_id) VALUES (?,?,?, ?,?,'Excel',?,?);
        """,
        rows,
    )
    return len(rows)


def clear_run(cur, run_id):
    for t in [
        "fact_order_search_summary",
        "fact_model_summary",
        "fact_recommended_model_summary",
        "fact_model_rankings",
        "fact_holdout_forecast_actuals",
        "fact_skipped_products_raw",
    ]:
        cur.execute(f"DELETE FROM dbo.{t} WHERE run_id = ?", run_id)
def load_run_tables(cur, data, run_id, batch_id, files):
    cur.execute(
        """
        UPDATE dbo.dim_forecast_run SET source_file=?,run_label=? WHERE run_id=?;
        IF @@ROWCOUNT=0 INSERT INTO dbo.dim_forecast_run (run_id,source_file,run_label) VALUES (?,?,?);
        """,
        files["stats"], files["run_label"], run_id, run_id, files["stats"], files["run_label"],
    )

    frows = []
    cur.execute("DELETE FROM dbo.fact_forecast_monthly WHERE source_file = ?", files["compiled"])
    for ix, r in data["forecast"].iterrows():
        p, u, fm, mt = s(r.get("product_id")), s(r.get("bu_id")), d(r.get("forecast_month"), month=True), s(r.get("model_type"))
        rid = s(r.get("run_id"))
        if not (p and u and fm and mt and rid):
            continue
        frows.append((p, u, fm, mt, None, None, f(r.get("forecast_value")), None, None, None, None, None, None, None, None,
                      s(r.get("regressor_names")), s(r.get("regressor_details")), s(r.get("model_status")), s(r.get("model_status_reason")),
                      rid, d(r.get("training_start")), d(r.get("training_end")), i(r.get("horizon_months_ahead")), b(r.get("recommended_model")),
                      s(r.get("product_bu_forecast_month_model_type")), files["compiled"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_forecast_monthly (product_code,bu_code,forecast_month,model_type,model_label,model_group,forecast_value,lower_ci,upper_ci,p_order,d_order,q_order,sp_order,sd_order,sq_order,regressor_names,regressor_details,model_status,model_status_reason,run_id,training_start,training_end,horizon_months_ahead,recommended_model,product_bu_forecast_month_model_type,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", frows)

    orows = []
    for ix, r in data["order"].iterrows():
        p, u = s(r.get("Product")), s(r.get("Division"))
        if p and u:
            orows.append((p, u, s(r.get("Status")), s(r.get("Chosen_Order")), s(r.get("Chosen_Seasonal_Order")), f(r.get("Chosen_ROCV_MAE")), f(r.get("Chosen_InSample_MAE")), f(r.get("Chosen_Holdout_MAE")), f(r.get("Chosen_AIC")), f(r.get("Chosen_BIC")), run_id, files["order"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_order_search_summary (product_code,bu_code,status,chosen_order,chosen_seasonal_order,chosen_rocv_mae,chosen_insample_mae,chosen_holdout_mae,chosen_aic,chosen_bic,run_id,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", orows)

    mrows = []
    for ix, r in data["model_summary"].iterrows():
        p, u = s(r.get("Product")), s(r.get("Division"))
        if p and u:
            mrows.append((p, u, run_id, s(r.get("Chosen_Model")), s(r.get("Model_Type")), s(r.get("Best_NonBaseline_Model")), b(r.get("Accepted_by_rules")), f(r.get("Baseline_MAE")), f(r.get("Baseline_RMSE")), f(r.get("Baseline_ROCV_MAE")), f(r.get("Baseline_DA")), f(r.get("Chosen_MAE")), f(r.get("Chosen_RMSE")), f(r.get("Chosen_ROCV_MAE")), f(r.get("Chosen_DA")), f(r.get("MAE_Improvement_Pct")), s(r.get("Regressor_Name")), i(r.get("Regressor_Lag")), s(r.get("Best_NonBaseline_Regressor_Name")), i(r.get("Best_NonBaseline_Regressor_Lag")), f(r.get("Regressor_Coef")), f(r.get("Regressor_pvalue")), f(r.get("Baseline_AIC")), f(r.get("Baseline_BIC")), f(r.get("Chosen_AIC")), f(r.get("Chosen_BIC")), files["multi"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_model_summary (product_code,bu_code,run_id,chosen_model,model_type,best_nonbaseline_model,accepted_by_rules,baseline_mae,baseline_rmse,baseline_rocv_mae,baseline_da,chosen_mae,chosen_rmse,chosen_rocv_mae,chosen_da,mae_improvement_pct,regressor_name,regressor_lag,best_nonbaseline_regressor_name,best_nonbaseline_regressor_lag,regressor_coef,regressor_pvalue,baseline_aic,baseline_bic,chosen_aic,chosen_bic,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", mrows)

    rrows = []
    for ix, r in data["rec_summary"].iterrows():
        p, u = s(r.get("Product")), s(r.get("Division"))
        if p and u:
            rrows.append((p, u, run_id, s(r.get("Recommended_Model")), s(r.get("Reason")), s(r.get("baseline_model")), f(r.get("baseline_mae")), f(r.get("baseline_rmse")), f(r.get("baseline_rocv")), f(r.get("baseline_DA")), f(r.get("mae_cutoff")), f(r.get("rmse_cutoff")), f(r.get("rocv_hard_max")), f(r.get("recommended_mae")), f(r.get("recommended_rmse")), f(r.get("recommended_rocv")), f(r.get("recommended_DA")), files["multi"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_recommended_model_summary (product_code,bu_code,run_id,recommended_model,reason,baseline_model,baseline_mae,baseline_rmse,baseline_rocv,baseline_da,mae_cutoff,rmse_cutoff,rocv_hard_max,recommended_mae,recommended_rmse,recommended_rocv,recommended_da,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rrows)

    rkrows = []
    for ix, r in data["rankings"].iterrows():
        p, u, m = s(r.get("Product")), s(r.get("Division")), s(r.get("Model"))
        if p and u and m:
            rkrows.append((p, u, run_id, m, f(r.get("Test_MAE")), f(r.get("Test_RMSE")), f(r.get("ROCV_MAE")), f(r.get("AIC")), f(r.get("BIC")), s(r.get("Regressor_Name")), i(r.get("Regressor_Lag")), b(r.get("Accepted_by_rules")), f(r.get("WAPE")), b(r.get("passes_accuracy")), b(r.get("passes_rocv_sanity")), b(r.get("candidate")), b(r.get("qualifies_mae_close")), b(r.get("qualifies_bias")), b(r.get("qualifies_rmse_close")), b(r.get("used_bias_override")), f(r.get("DA")), i(r.get("DA_Valid_Periods")), f(r.get("bias")), f(r.get("abs_bias")), f(r.get("bias_pct")), f(r.get("abs_bias_pct")), s(r.get("Model_Type")), s(r.get("Skip_Reason")), i(r.get("Rank_by_Test_MAE")), files["multi"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_model_rankings (product_code,bu_code,run_id,model,test_mae,test_rmse,rocv_mae,aic,bic,regressor_name,regressor_lag,accepted_by_rules,wape,passes_accuracy,passes_rocv_sanity,candidate,qualifies_mae_close,qualifies_bias,qualifies_rmse_close,used_bias_override,da,da_valid_periods,bias,abs_bias,bias_pct,abs_bias_pct,model_type,skip_reason,rank_by_test_mae,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rkrows)

    hrows = []
    holdout_seen = set()
    for ix, r in data["holdout"].iterrows():
        p, u, m, dt = s(r.get("Product")), s(r.get("Division")), s(r.get("Model")), d(r.get("Date"))
        if p and u and m and dt:
            key = (p, u, run_id, m, dt)
            if key in holdout_seen:
                continue
            holdout_seen.add(key)
            hrows.append((p, u, run_id, m, dt, f(r.get("Actual")), f(r.get("Forecast")), files["multi"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_holdout_forecast_actuals (product_code,bu_code,run_id,model,forecast_date,actual,forecast,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?)""", hrows)

    return {"forecast": len(frows), "order": len(orows), "model_summary": len(mrows), "recommended_summary": len(rrows), "model_rankings": len(rkrows), "holdout": len(hrows)}


def replace_raw(cur, table, source_file, rows, sql):
    cur.execute(f"DELETE FROM dbo.{table} WHERE source_file=?", source_file)
    many(cur, sql, rows)


def load_raw(cur, data, pipe_files, run_id, batch_id, files):
    counts = {"sf_monthly": 0, "sf_pipeline": 0, "sf_reference": 0, "skipped_products": 0, "sarima_overrides": 0}

    sm = []
    for ix, r in data["sf_monthly"].iterrows():
        sm.append((files["sf_monthly"], int(ix) + 2, d(r.get("Month")), s(r.get("group_key")), s(r.get("BU")), json.dumps({k: (None if pd.isna(v) else v) for k, v in r.items()}, default=str), str(batch_id)))
    replace_raw(cur, "fact_salesforce_monthly_summary_raw", files["sf_monthly"], sm, "INSERT INTO dbo.fact_salesforce_monthly_summary_raw (source_file,source_row_number,month_value,group_key,bu_code,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?)")
    counts["sf_monthly"] = len(sm)

    for fp in pipe_files:
        rows = []
        pdf = data["sf_pipeline"][data["sf_pipeline"]["__source_file"] == fp.name].reset_index(drop=True)
        for ix, r in pdf.iterrows():
            payload = {k: (None if pd.isna(v) else v) for k, v in r.items() if k != "__source_file"}
            rows.append((fp.name, int(ix) + 2, d(r.get("Month")), s(r.get("Product Code")), s(r.get("Business Unit")), json.dumps(payload, default=str), str(batch_id)))
        replace_raw(cur, "fact_salesforce_pipeline_snapshot_raw", fp.name, rows, "INSERT INTO dbo.fact_salesforce_pipeline_snapshot_raw (source_file,source_row_number,month_value,product_code,business_unit,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?)")
        counts["sf_pipeline"] += len(rows)

    rf = []
    for ix, r in data["sf_ref"].iterrows():
        rf.append((files["sf_ref"], int(ix) + 2, s(r.get("business_unit_code")), s(r.get("salesforce_product_name")), s(r.get("group_key")), s(r.get("Units")), str(batch_id)))
    replace_raw(cur, "fact_sf_product_reference_raw", files["sf_ref"], rf, "INSERT INTO dbo.fact_sf_product_reference_raw (source_file,source_row_number,business_unit_code,salesforce_product_name,group_key,units,load_batch_id) VALUES (?,?,?,?,?,?,?)")
    counts["sf_reference"] = len(rf)

    if not data["skipped"].empty:
        kr = []
        for ix, r in data["skipped"].iterrows():
            kr.append((run_id, files["skipped"], int(ix) + 2, s(r.get("Product")), s(r.get("Division")), s(r.get("Model")), s(r.get("Reason")), str(batch_id)))
        many(cur, "INSERT INTO dbo.fact_skipped_products_raw (run_id,source_file,source_row_number,product_code,bu_code,model_name,reason,load_batch_id) VALUES (?,?,?,?,?,?,?,?)", kr)
        counts["skipped_products"] = len(kr)

    cur.execute("DELETE FROM dbo.fact_sarima_order_overrides_raw WHERE source_file=?", files["notes"])
    for sheet_name, ndf in data.get("notes_sheets", {}).items():
        nr = []
        for ix, r in ndf.iterrows():
            payload = {k: (None if pd.isna(v) else v) for k, v in r.items()}
            nr.append(
                (
                    files["notes"],
                    sheet_name,
                    int(ix) + 2,
                    d(r.get("Date")),
                    s(r.get("group_key")),
                    s(r.get("BU")),
                    s(r.get("Chosen_Order")),
                    s(r.get("Chosen_Seasonal_Order")),
                    s(r.get("Notes")),
                    json.dumps(payload, default=str),
                    str(batch_id),
                )
            )
        many(
            cur,
            "INSERT INTO dbo.fact_sarima_order_overrides_raw (source_file,sheet_name,source_row_number,note_date,group_key,bu_code,chosen_order,chosen_seasonal_order,notes,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            nr,
        )
        counts["sarima_overrides"] += len(nr)
    return counts
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server")
    ap.add_argument("--database", default="Forecast_Database")
    ap.add_argument("--driver", default="ODBC Driver 17 for SQL Server")
    ap.add_argument("--manifest", default=str(DEFAULT_MANIFEST))
    ap.add_argument("--compiled-forecast-file")
    ap.add_argument("--stats-forecast-file")
    ap.add_argument("--model-run-id")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    manifest = rpath(args.manifest)
    if not manifest.exists():
        raise FileNotFoundError(manifest)

    compiled = rpath(args.compiled_forecast_file) if args.compiled_forecast_file else latest("compiled_stats_model_forecasts_*.xlsx")
    stats = rpath(args.stats_forecast_file) if args.stats_forecast_file else latest("stats_model_forecasts_*.xlsx")
    if not compiled or not stats:
        raise FileNotFoundError("Missing compiled/stats forecast workbook")

    cfg, paths, pipe_files, data = load_sources(manifest, compiled, stats, full=not args.dry_run)
    run_id = args.model_run_id or runid_from_stats(stats)
    run_label = stats.stem.replace("stats_model_forecasts_", "")

    files = {
        "compiled": paths["compiled"].name,
        "stats": paths["stats"].name,
        "order": paths["order"].name,
        "multi": paths["multi"].name,
        "notes": paths["notes"].name,
        "actuals": paths["actuals"].name,
        "sf_monthly": paths["sf_monthly"].name,
        "sf_ref": paths["sf_ref"].name,
        "skipped": paths["skipped"].name,
        "run_label": run_label,
    }

    resolved = {
        "manifest": str(manifest),
        "run_id": run_id,
        "run_label": run_label,
        "source_files": files,
        "salesforce_pipeline_files": [p.name for p in pipe_files],
    }

    if args.dry_run:
        print("Dry run succeeded.\n" + json.dumps(resolved, indent=2))
        return

    # Reload full data for actual DB writes.
    cfg, paths, pipe_files, data = load_sources(manifest, compiled, stats, full=True)
    if not args.server:
        raise ValueError("--server is required for non-dry run")

    batch_id = uuid.uuid4()
    conn = connect(args.server, args.database, args.driver)
    rc = {"actuals": 0, "forecast": 0, "order": 0, "model_summary": 0, "recommended_summary": 0, "model_rankings": 0, "holdout": 0}
    raw_rc = {"sf_monthly": 0, "sf_pipeline": 0, "sf_reference": 0, "skipped_products": 0, "sarima_overrides": 0}
    try:
        cur = conn.cursor()
        assert_required_tables(cur)
        cur.execute("INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) VALUES (?,'RUNNING',SUSER_SNAME(),?)", str(batch_id), json.dumps(resolved))
        load_dimensions(cur, data)
        rc["actuals"] = load_actuals(cur, data, batch_id, files["actuals"])
        clear_run(cur, run_id)
        rc.update(load_run_tables(cur, data, run_id, batch_id, files))
        raw_rc.update(load_raw(cur, data, pipe_files, run_id, batch_id, files))
        cur.execute(
            """
            UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS',
            rowcount_actuals=?,rowcount_forecast_library=?,rowcount_order_search=?,rowcount_model_summary=?,
            rowcount_recommended_summary=?,rowcount_model_rankings=?,rowcount_holdout=? WHERE load_batch_id=?
            """,
            rc["actuals"], rc["forecast"], rc["order"], rc["model_summary"], rc["recommended_summary"], rc["model_rankings"], rc["holdout"], str(batch_id),
        )
        conn.commit()
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute("UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',error_message=? WHERE load_batch_id=?", str(ex), str(batch_id))
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    print(json.dumps({"load_batch_id": str(batch_id), "run_id": run_id, "rowcounts": rc, "raw_rowcounts": raw_rc}, indent=2))


if __name__ == "__main__":
    main()
