
import argparse
import json
import os
import re
import uuid
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

from src.demand_forecast.config import load_app_config, load_sql_defaults
from src.demand_forecast.discontinued import normalize_catalog_forecast_status
from src.demand_forecast.runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_optional_input_file,
)
from src.demand_forecast.salesforce_stage_totals import build_stage_4_7_monthly_totals
from src.demand_forecast.sql import connect, ensure_table, upsert

BASE = Path(__file__).resolve().parents[2]
APP_CONFIG = load_app_config()
SQL_DEFAULTS = load_sql_defaults()
DEFAULT_MANIFEST = SQL_DEFAULTS.manifest
PROCESSED_DIR = BASE / APP_CONFIG.paths.data_processed.replace("/", os.sep)
CANONICAL_RENAMES = [
    (re.compile(r"folding kennels", flags=re.IGNORECASE), "Space Savers"),
    (re.compile(r"artisan casework", flags=re.IGNORECASE), "Artizan Casework"),
]


def s(v):
    if pd.isna(v):
        return None
    t = str(v).strip()
    if not t:
        return None
    for pattern, replacement in CANONICAL_RENAMES:
        if pattern.search(t):
            return replacement
    return t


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
    # Return a real bool (or None): pyodbc maps bool->BIT and psycopg2 maps
    # bool->boolean. Returning int 1/0 works for SQL Server's BIT but Postgres
    # will not implicitly cast integer->boolean, so a true bool is backend-safe.
    if pd.isna(v):
        return None
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t in {"1", "true", "yes", "y", "t"}:
        return True
    if t in {"0", "false", "no", "n", "f"}:
        return False
    return None


def d(v, month=False):
    x = pd.to_datetime(v, errors="coerce")
    if pd.isna(x):
        return None
    if month:
        x = x.to_period("M").to_timestamp()
    return x.date()


def _canonicalize_payload_obj(obj):
    if isinstance(obj, dict):
        return {k: _canonicalize_payload_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_canonicalize_payload_obj(v) for v in obj]
    if isinstance(obj, str):
        for pattern, replacement in CANONICAL_RENAMES:
            if pattern.search(obj):
                return replacement
        return obj
    return obj


def canonicalize_holdout_scoreboard(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame(columns=["Product", "Division", "Model", "Date", "Actual", "Forecast"])
    out = df.copy()
    out["Date"] = pd.to_datetime(out.get("Date"), errors="coerce").dt.to_period("M").dt.to_timestamp()
    out["Actual"] = pd.to_numeric(out.get("Actual"), errors="coerce")
    out["Forecast"] = pd.to_numeric(out.get("Forecast"), errors="coerce")
    out = out.dropna(subset=["Product", "Division", "Model", "Date"])
    if out.empty:
        return pd.DataFrame(columns=["Product", "Division", "Model", "Date", "Actual", "Forecast"])
    return (
        out.groupby(["Product", "Division", "Model", "Date"], dropna=False, as_index=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
    )


def _pairs_from_df(df: pd.DataFrame, product_col: str = "Product", division_col: str = "Division") -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    if df.empty or product_col not in df.columns or division_col not in df.columns:
        return pairs
    for _, row in df[[product_col, division_col]].drop_duplicates().iterrows():
        p = s(row.get(product_col))
        u = s(row.get(division_col))
        if p and u:
            pairs.add((p, u))
    return pairs


def _sample_pairs(pairs: set[tuple[str, str]], limit: int = 10) -> str:
    if not pairs:
        return ""
    sample = sorted(pairs)[:limit]
    text = ", ".join(f"{p}:{u}" for p, u in sample)
    if len(pairs) > limit:
        text += f", ... (+{len(pairs) - limit} more)"
    return text


def latest(pattern):
    files = sorted(BASE.glob(pattern))
    return files[-1] if files else None


def rpath(p):
    p = Path(p)
    return (p if p.is_absolute() else BASE / p).resolve()


def resolve_manifest_path(p):
    pth = Path(p)
    if pth.is_absolute() and pth.exists():
        return pth.resolve()
    rel = (BASE / pth).resolve()
    if rel.exists():
        return rel
    found = resolve_optional_input_file(pth.name)
    if found is not None and found.exists():
        return found.resolve()
    return rel


def load_sources(manifest, compiled, stats, full=True):
    cfg = json.loads(manifest.read_text(encoding="utf-8"))
    notes_cfg_path = cfg.get("sarima_order_overrides_file") or cfg.get("notes_file") or "sarima_order_overrides.xlsx"
    paths = {
        "actuals": resolve_manifest_path(cfg["actuals_file"]),
        "catalog": resolve_manifest_path(cfg["product_catalog_file"]),
        "order": resolve_manifest_path(cfg["order_search_file"]),
        "multi": resolve_manifest_path(cfg["multi_sku_file"]),
        "notes": resolve_manifest_path(notes_cfg_path),
        "sf_ref": resolve_manifest_path(cfg["sf_product_reference_file"]),
        "sf_monthly": resolve_manifest_path(cfg["salesforce_monthly_summary_file"]),
        "skipped": resolve_manifest_path(cfg.get("skipped_products_file", "skipped_products.csv")),
        "compiled": compiled,
        "stats": stats,
    }
    miss = [str(v) for k, v in paths.items() if k not in {"skipped", "notes"} and not v.exists()]
    if miss:
        raise FileNotFoundError("Missing files:\n" + "\n".join(miss))

    pglob = cfg["salesforce_pipeline_glob"]
    pipe_files = sorted((BASE / Path(pglob).parent).glob(Path(pglob).name))

    nrows = None if full else 10
    multi_xls = pd.ExcelFile(paths["multi"])
    holdout_sheet = "Holdout_Forecast_Actuals_Monthly" if "Holdout_Forecast_Actuals_Monthly" in multi_xls.sheet_names else "Holdout_Forecast_Actuals"
    holdout_detail_sheet = "Holdout_Forecast_Actuals_Detail" if "Holdout_Forecast_Actuals_Detail" in multi_xls.sheet_names else None

    data = {
        "actuals": pd.read_excel(paths["actuals"], sheet_name="Revised Actuals", nrows=nrows),
        "catalog": pd.read_excel(paths["catalog"], sheet_name="product_catalog_master", nrows=nrows),
        "forecast": pd.read_excel(paths["compiled"], sheet_name="Forecast_Library", nrows=nrows),
        "order": pd.read_excel(paths["order"], sheet_name=0, nrows=nrows),
        "model_summary": pd.read_excel(paths["multi"], sheet_name="Model_Summary", nrows=nrows),
        "rec_summary": pd.read_excel(paths["multi"], sheet_name="recommended_model_summary", nrows=nrows),
        "rankings": pd.read_excel(paths["multi"], sheet_name="Model_Rankings", nrows=nrows),
        "holdout": pd.read_excel(paths["multi"], sheet_name=holdout_sheet, nrows=nrows),
        "sf_monthly": pd.read_excel(paths["sf_monthly"], sheet_name=0, nrows=nrows),
        "sf_ref": pd.read_csv(paths["sf_ref"], nrows=nrows),
        "skipped": pd.read_csv(paths["skipped"], nrows=nrows) if paths["skipped"].exists() else pd.DataFrame(),
    }
    if holdout_detail_sheet:
        data["holdout_detail"] = pd.read_excel(paths["multi"], sheet_name=holdout_detail_sheet, nrows=nrows)
    else:
        data["holdout_detail"] = data["holdout"].copy()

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


def many(cur, sql, rows):
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def table_exists(cur, table_name):
    # information_schema is standard on both SQL Server and Postgres.
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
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
        "fact_salesforce_monthly_totals_stage_4_7",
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


def ensure_holdout_detail_table(cur):
    # No-op on Postgres (table provisioned by the migrator); runs DDL on SQL Server.
    ensure_table(
        cur,
        """
        IF OBJECT_ID(N'dbo.fact_holdout_forecast_actuals_detail', N'U') IS NULL
        BEGIN
            CREATE TABLE dbo.fact_holdout_forecast_actuals_detail (
                holdout_detail_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
                product_code NVARCHAR(50) NOT NULL,
                bu_code NVARCHAR(10) NOT NULL,
                run_id NVARCHAR(50) NOT NULL,
                model NVARCHAR(100) NOT NULL,
                forecast_date DATE NOT NULL,
                snapshot_month DATE NULL,
                months_ahead INT NULL,
                actual DECIMAL(28,10) NULL,
                forecast DECIMAL(28,10) NULL,
                source_file NVARCHAR(260) NULL,
                source_row_number INT NULL,
                load_batch_id UNIQUEIDENTIFIER NULL,
                load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_holdout_forecast_actuals_detail_load_dtm_auto DEFAULT (SYSUTCDATETIME())
            );
        END
        """
    )


def load_dimensions(cur, data):
    cat = normalize_catalog_forecast_status(data["catalog"])
    act = data["actuals"]
    bu = {}
    for _, r in cat[["business_unit_code", "business_unit_name"]].drop_duplicates().iterrows():
        if s(r["business_unit_code"]):
            bu[s(r["business_unit_code"])] = s(r["business_unit_name"])
    for v in act["Division"].dropna().tolist():
        if s(v) and s(v) not in bu:
            bu[s(v)] = None

    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # dim_business_unit: COALESCE keeps an existing name when the new one is null,
    # so this stays an inline per-row update-then-insert (backend-neutral).
    for code, name in bu.items():
        cur.execute(
            "UPDATE dbo.dim_business_unit SET bu_name=COALESCE(?,bu_name),is_active=?,updated_at_utc=SYSUTCDATETIME() WHERE bu_code=?",
            name,
            True,
            code,
        )
        if cur.rowcount == 0:
            cur.execute(
                "INSERT INTO dbo.dim_business_unit (bu_code,bu_name,is_active) VALUES (?,?,?)",
                code,
                name,
                True,
            )

    # A scheduled archive that is due (config/scheduled_changes.yaml) wins over a stale workbook:
    # a later catalog reload must never reactivate e.g. 224/225 after the 2026-12-01 cutover.
    from src.demand_forecast.scheduled_changes import catalog_reload_guard
    from src.demand_forecast.data_prep import normalize_code as _nc
    forced = catalog_reload_guard(cur, BASE)  # refuses while a due change is unapplied
    prod_rows = []
    for _, r in cat.drop_duplicates(subset=["group_key"]).iterrows():
        p = s(r["group_key"])
        if not p:
            continue
        status = s(r.get("forecast_status"))
        if (_nc(p), _nc(s(r["business_unit_code"]))) in forced and status != "archived":
            print(f"[SCHEDULED] keeping {p}/{s(r['business_unit_code'])} archived (scheduled change applied; "
                  f"workbook says {status!r})")
            status = "archived"
        is_active = status != "archived"  # BIT/boolean
        prod_rows.append(
            (
                p,
                s(r["business_unit_code"]),
                s(r["product_family"]),
                s(r["marketing_manager"]),
                s(r["salesforce_feature_mode"]),
                s(r["sku_list"]),
                status,
                is_active,
                now,
            )
        )
    upsert(
        cur,
        "dim_product",
        key_cols=["product_code"],
        value_cols=[
            "business_unit_code", "product_family", "marketing_manager", "salesforce_feature_mode",
            "sku_list", "forecast_status", "is_active", "updated_at_utc",
        ],
        rows=prod_rows,
    )

    map_rows = []
    for _, r in cat[["group_key", "business_unit_code"]].dropna().drop_duplicates().iterrows():
        p, u = s(r["group_key"]), s(r["business_unit_code"])
        if p and u:
            map_rows.append((p, u, True, now))
    upsert(
        cur,
        "product_bu_map",
        key_cols=["product_code", "bu_code"],
        value_cols=["is_primary", "updated_at_utc"],
        rows=map_rows,
    )


def load_actuals(cur, data, batch_id, source_file):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Only completed months belong in fact_actuals_monthly. The workbook carries
    # full-year rows with zeros in unclosed months; loading those plants
    # indistinguishable-from-real zero "demand" that any reader without a month
    # cutoff mis-counts (bit the 2026-08 whiplash validation). Current and
    # future months are skipped here and load naturally once they close.
    completed_cutoff = now.date().replace(day=1)  # first of current month (exclusive)
    rows = []
    skipped_incomplete = 0
    for _, r in data["actuals"].iterrows():
        p, u, m = s(r.get("Product")), s(r.get("Division")), d(r.get("Month"), month=True)
        if not (p and u and m):
            continue
        if m >= completed_cutoff:
            skipped_incomplete += 1
            continue
        rows.append((p, u, m, f(r.get("Actuals")), f(r.get("Bookings")), source_file, str(batch_id), "Excel", now))
    if skipped_incomplete:
        print(
            f"  actuals: skipped {skipped_incomplete} row(s) for months >= "
            f"{completed_cutoff} (not yet closed; they load once completed)"
        )
    upsert(
        cur,
        "fact_actuals_monthly",
        key_cols=["product_code", "bu_code", "month_start"],
        value_cols=["actuals", "bookings", "source_file", "load_batch_id", "source_system", "load_dtm"],
        rows=rows,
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
    if table_exists(cur, "fact_holdout_forecast_actuals_detail"):
        cur.execute("DELETE FROM dbo.fact_holdout_forecast_actuals_detail WHERE run_id = ?", run_id)
def load_run_tables(cur, data, run_id, batch_id, files, allow_missing_lineage=False):
    cur.execute(
        "UPDATE dbo.dim_forecast_run SET source_file=?,run_label=? WHERE run_id=?",
        files["stats"], files["run_label"], run_id,
    )
    if cur.rowcount == 0:
        cur.execute(
            "INSERT INTO dbo.dim_forecast_run (run_id,source_file,run_label) VALUES (?,?,?)",
            run_id, files["stats"], files["run_label"],
        )

    frows = []
    forecast_pairs_by_run: dict[str, set[tuple[str, str]]] = defaultdict(set)
    cur.execute("DELETE FROM dbo.fact_forecast_monthly WHERE source_file = ?", files["compiled"])
    for ix, r in data["forecast"].iterrows():
        p, u, fm, mt = s(r.get("product_id")), s(r.get("bu_id")), d(r.get("forecast_month"), month=True), s(r.get("model_type"))
        rid = s(r.get("run_id"))
        if not (p and u and fm and mt and rid):
            continue
        forecast_pairs_by_run[rid].add((p, u))
        frows.append((p, u, fm, mt, None, None, f(r.get("forecast_value")), None, None, None, None, None, None, None, None,
                      s(r.get("regressor_names")), s(r.get("regressor_details")), s(r.get("model_status")), s(r.get("model_status_reason")),
                      rid, d(r.get("training_start")), d(r.get("training_end")), i(r.get("horizon_months_ahead")), b(r.get("recommended_model")),
                      s(r.get("product_bu_forecast_month_model_type")), files["compiled"], int(ix) + 2, str(batch_id)))

    if not allow_missing_lineage:
        target_forecast_pairs = forecast_pairs_by_run.get(run_id, set())
        order_pairs = _pairs_from_df(data["order"], product_col="Product", division_col="Division")
        model_pairs = _pairs_from_df(data["model_summary"], product_col="Product", division_col="Division")
        holdout_pairs = _pairs_from_df(canonicalize_holdout_scoreboard(data["holdout"]), product_col="Product", division_col="Division")
        lineage_pairs = order_pairs & model_pairs & holdout_pairs

        missing = target_forecast_pairs - lineage_pairs
        if missing:
            raise ValueError(
                f"Missing lineage for target run_id={run_id}: {len(missing)} forecast SKU pair(s) are unmatched "
                f"({_sample_pairs(missing)}). Ensure order/model/holdout inputs are aligned before load, "
                "or rerun with --allow-missing-lineage."
            )

        non_target = {rid: pairs for rid, pairs in forecast_pairs_by_run.items() if rid != run_id and pairs}
        if non_target:
            details = "; ".join(
                f"{rid}: {_sample_pairs(pairs, limit=3)}" for rid, pairs in sorted(non_target.items())
            )
            raise ValueError(
                f"Compiled forecast contains rows for run_id(s) other than target run_id={run_id}. "
                f"Found {len(non_target)} non-target run_id(s): {details}. "
                "Use a compiled forecast scoped to one run_id, or rerun with --allow-missing-lineage."
            )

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
            rkrows.append((p, u, run_id, m, f(r.get("Test_MAE")), f(r.get("Test_RMSE")), f(r.get("ROCV_MAE")), f(r.get("AIC")), f(r.get("BIC")), s(r.get("Regressor_Name")), i(r.get("Regressor_Lag")), f(r.get("Regressor_Corr_Pearson")), f(r.get("Regressor_Corr_Spearman")), b(r.get("Accepted_by_rules")), f(r.get("WAPE")), b(r.get("passes_accuracy")), b(r.get("passes_rocv_sanity")), b(r.get("candidate")), b(r.get("qualifies_mae_close")), b(r.get("qualifies_bias")), b(r.get("qualifies_rmse_close")), b(r.get("used_bias_override")), f(r.get("DA")), i(r.get("DA_Valid_Periods")), f(r.get("bias")), f(r.get("abs_bias")), f(r.get("bias_pct")), f(r.get("abs_bias_pct")), s(r.get("Model_Type")), s(r.get("Skip_Reason")), i(r.get("Rank_by_Test_MAE")), files["multi"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_model_rankings (product_code,bu_code,run_id,model,test_mae,test_rmse,rocv_mae,aic,bic,regressor_name,regressor_lag,regressor_corr_pearson,regressor_corr_spearman,accepted_by_rules,wape,passes_accuracy,passes_rocv_sanity,candidate,qualifies_mae_close,qualifies_bias,qualifies_rmse_close,used_bias_override,da,da_valid_periods,bias,abs_bias,bias_pct,abs_bias_pct,model_type,skip_reason,rank_by_test_mae,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rkrows)

    holdout_scoreboard = canonicalize_holdout_scoreboard(data["holdout"])
    hrows = []
    for ix, r in holdout_scoreboard.iterrows():
        p, u, m, dt = s(r.get("Product")), s(r.get("Division")), s(r.get("Model")), d(r.get("Date"))
        if p and u and m and dt:
            hrows.append((p, u, run_id, m, dt, f(r.get("Actual")), f(r.get("Forecast")), files["multi"], int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_holdout_forecast_actuals (product_code,bu_code,run_id,model,forecast_date,actual,forecast,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?)""", hrows)
    hdrows = []
    for ix, r in data.get("holdout_detail", pd.DataFrame()).iterrows():
        p, u, m, dt = s(r.get("Product")), s(r.get("Division")), s(r.get("Model")), d(r.get("Date"))
        if p and u and m and dt:
            hdrows.append(
                (
                    p,
                    u,
                    run_id,
                    m,
                    dt,
                    d(r.get("snapshot_month")) if "snapshot_month" in r.index else None,
                    i(r.get("months_ahead")) if "months_ahead" in r.index else None,
                    f(r.get("Actual")),
                    f(r.get("Forecast")),
                    files["multi"],
                    int(ix) + 2,
                    str(batch_id),
                )
            )
    if hdrows and table_exists(cur, "fact_holdout_forecast_actuals_detail"):
        many(
            cur,
            """INSERT INTO dbo.fact_holdout_forecast_actuals_detail (product_code,bu_code,run_id,model,forecast_date,snapshot_month,months_ahead,actual,forecast,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            hdrows,
        )

    return {"forecast": len(frows), "order": len(orows), "model_summary": len(mrows), "recommended_summary": len(rrows), "model_rankings": len(rkrows), "holdout": len(hrows), "holdout_detail": len(hdrows)}


def replace_raw(cur, table, source_file, rows, sql):
    cur.execute(f"DELETE FROM dbo.{table} WHERE source_file=?", source_file)
    many(cur, sql, rows)


def replace_stage_4_7_monthly_totals(cur, pipeline_df: pd.DataFrame, ref_df: pd.DataFrame, batch_id: uuid.UUID) -> int:
    totals_df = build_stage_4_7_monthly_totals(pipeline_df, ref_df, normalize_value=s)
    rows = []
    for _, r in totals_df.iterrows():
        rows.append(
            (
                d(r.get("month_value"), month=True),
                s(r.get("group_key")),
                s(r.get("bu_code")),
                float(r.get("sum_quantity", 0) or 0),
                float(r.get("sum_total_price", 0) or 0),
                float(r.get("sum_factored_revenue", 0) or 0),
                float(r.get("sum_factored_quantity", 0) or 0),
                str(batch_id),
            )
        )
    cur.execute("DELETE FROM dbo.fact_salesforce_monthly_totals_stage_4_7")
    many(
        cur,
        "INSERT INTO dbo.fact_salesforce_monthly_totals_stage_4_7 (month_value,group_key,bu_code,sum_quantity,sum_total_price,sum_factored_revenue,sum_factored_quantity,load_batch_id) VALUES (?,?,?,?,?,?,?,?)",
        rows,
    )
    return len(rows)


def load_raw(cur, data, pipe_files, run_id, batch_id, files):
    counts = {"sf_monthly": 0, "sf_pipeline": 0, "sf_reference": 0, "sf_stage_4_7_monthly_totals": 0, "skipped_products": 0, "sarima_overrides": 0}

    sm = []
    for ix, r in data["sf_monthly"].iterrows():
        payload = _canonicalize_payload_obj({k: (None if pd.isna(v) else v) for k, v in r.items()})
        sm.append((files["sf_monthly"], int(ix) + 2, d(r.get("Month")), s(r.get("group_key")), s(r.get("BU")), json.dumps(payload, default=str), str(batch_id)))
    replace_raw(cur, "fact_salesforce_monthly_summary_raw", files["sf_monthly"], sm, "INSERT INTO dbo.fact_salesforce_monthly_summary_raw (source_file,source_row_number,month_value,group_key,bu_code,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?)")
    counts["sf_monthly"] = len(sm)

    for fp in pipe_files:
        rows = []
        pdf = data["sf_pipeline"][data["sf_pipeline"]["__source_file"] == fp.name].reset_index(drop=True)
        for ix, r in pdf.iterrows():
            payload = _canonicalize_payload_obj({k: (None if pd.isna(v) else v) for k, v in r.items() if k != "__source_file"})
            rows.append((fp.name, int(ix) + 2, d(r.get("Month")), s(r.get("Product Code")), s(r.get("Business Unit")), json.dumps(payload, default=str), str(batch_id)))
        replace_raw(cur, "fact_salesforce_pipeline_snapshot_raw", fp.name, rows, "INSERT INTO dbo.fact_salesforce_pipeline_snapshot_raw (source_file,source_row_number,month_value,product_code,business_unit,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?)")
        counts["sf_pipeline"] += len(rows)

    rf = []
    for ix, r in data["sf_ref"].iterrows():
        rf.append((files["sf_ref"], int(ix) + 2, s(r.get("business_unit_code")), s(r.get("salesforce_product_name")), s(r.get("group_key")), s(r.get("Units")), str(batch_id)))
    replace_raw(cur, "fact_sf_product_reference_raw", files["sf_ref"], rf, "INSERT INTO dbo.fact_sf_product_reference_raw (source_file,source_row_number,business_unit_code,salesforce_product_name,group_key,units,load_batch_id) VALUES (?,?,?,?,?,?,?)")
    counts["sf_reference"] = len(rf)
    counts["sf_stage_4_7_monthly_totals"] = replace_stage_4_7_monthly_totals(cur, data["sf_pipeline"], data["sf_ref"], batch_id)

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
            payload = _canonicalize_payload_obj({k: (None if pd.isna(v) else v) for k, v in r.items()})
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
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST)
    ap.add_argument("--compiled-forecast-file")
    ap.add_argument("--stats-forecast-file")
    ap.add_argument("--model-run-id")
    ap.add_argument(
        "--allow-missing-lineage",
        action="store_true",
        help="Allow load when compiled forecast rows are not fully aligned to target run lineage.",
    )
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    run_dir = create_run_dir("load_to_sql_server")

    manifest = rpath(args.manifest)
    if not manifest.exists():
        # fallback to runtime path resolution if default manifest moved
        fallback = resolve_optional_input_file(
            "source_manifest.json",
            search_dirs=[BASE / "db_architecture", PROCESSED_DIR, BASE],
        )
        if fallback is None or not fallback.exists():
            raise FileNotFoundError(manifest)
        manifest = fallback

    compiled = rpath(args.compiled_forecast_file) if args.compiled_forecast_file else latest("compiled_stats_model_forecasts_*.xlsx")
    stats = rpath(args.stats_forecast_file) if args.stats_forecast_file else latest("stats_model_forecasts_*.xlsx")
    if not compiled:
        candidates = sorted(PROCESSED_DIR.glob("compiled_stats_model_forecasts_*.xlsx"))
        if candidates:
            compiled = candidates[-1]
    if not stats:
        candidates = sorted(PROCESSED_DIR.glob("stats_model_forecasts_*.xlsx"))
        if candidates:
            stats = candidates[-1]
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
        dry_run_file = run_dir / "load_to_sql_server_dry_run.json"
        dry_run_file.write_text(json.dumps(resolved, indent=2), encoding="utf-8")
        published = publish_to_processed(dry_run_file, target_name="load_to_sql_server_dry_run.json")
        print("Dry run succeeded.\n" + json.dumps(resolved, indent=2))
        print(f"Dry-run artifact written: {dry_run_file}")
        print(f"Canonical dry-run artifact: {published}")
        return

    # Reload full data for actual DB writes.
    cfg, paths, pipe_files, data = load_sources(manifest, compiled, stats, full=True)
    if not args.server:
        raise ValueError("--server is required for non-dry run")

    batch_id = uuid.uuid4()
    conn = connect(args.server, args.database, args.driver)
    rc = {"actuals": 0, "forecast": 0, "order": 0, "model_summary": 0, "recommended_summary": 0, "model_rankings": 0, "holdout": 0, "holdout_detail": 0}
    raw_rc = {"sf_monthly": 0, "sf_pipeline": 0, "sf_reference": 0, "sf_stage_4_7_monthly_totals": 0, "skipped_products": 0, "sarima_overrides": 0}
    try:
        cur = conn.cursor()
        assert_required_tables(cur)
        ensure_holdout_detail_table(cur)
        cur.execute("INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) VALUES (?,'RUNNING',SUSER_SNAME(),?)", str(batch_id), json.dumps(resolved))
        load_dimensions(cur, data)
        rc["actuals"] = load_actuals(cur, data, batch_id, files["actuals"])
        clear_run(cur, run_id)
        rc.update(load_run_tables(cur, data, run_id, batch_id, files, allow_missing_lineage=args.allow_missing_lineage))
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
