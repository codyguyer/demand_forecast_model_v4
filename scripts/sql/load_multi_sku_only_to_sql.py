import argparse
import json
import math
import uuid
from pathlib import Path
from typing import Optional

import pandas as pd

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_optional_input_file,
)
from src.demand_forecast.sql import connect, ensure_table

BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()
DEFAULT_MANIFEST = SQL_DEFAULTS.manifest


def s(v):
    if isinstance(v, (list, tuple, dict, set)):
        return str(v)
    try:
        is_na = pd.isna(v)
    except Exception:
        is_na = False
    if isinstance(is_na, bool) and is_na:
        return None
    t = str(v).strip()
    return t or None


def f(v):
    try:
        is_na = pd.isna(v)
    except Exception:
        is_na = False
    if isinstance(is_na, bool) and is_na:
        return None
    try:
        out = float(v)
        if not math.isfinite(out):
            return None
        # SQL DECIMAL(28,10) supports up to 18 integer digits.
        if abs(out) >= 1e18:
            return None
        return out
    except Exception:
        return None


def i(v):
    try:
        is_na = pd.isna(v)
    except Exception:
        is_na = False
    if isinstance(is_na, bool) and is_na:
        return None
    try:
        return int(v)
    except Exception:
        return None


def b(v):
    # Return a real bool (or None): pyodbc maps bool->BIT and psycopg2 maps
    # bool->boolean. Returning int 1/0 works for SQL Server's BIT but Postgres
    # will not implicitly cast integer->boolean, so a true bool is backend-safe.
    try:
        is_na = pd.isna(v)
    except Exception:
        is_na = False
    if isinstance(is_na, bool) and is_na:
        return None
    if isinstance(v, bool):
        return v
    t = str(v).strip().lower()
    if t in {"1", "true", "yes", "y", "t"}:
        return True
    if t in {"0", "false", "no", "n", "f"}:
        return False
    return None


def d(v):
    x = pd.to_datetime(v, errors="coerce")
    if pd.isna(x):
        return None
    return x.date()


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
        "dim_forecast_run",
        "fact_model_summary",
        "fact_recommended_model_summary",
        "fact_model_rankings",
        "fact_holdout_forecast_actuals",
        "fact_skipped_products_raw",
    ]
    missing = [t for t in required if not table_exists(cur, t)]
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
                load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_holdout_forecast_actuals_detail_load_dtm_auto2 DEFAULT (SYSUTCDATETIME())
            );
        END
        """,
    )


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


def runid_from_stats(stats_file: Path):
    df = pd.read_excel(stats_file, sheet_name="Forecast_Library")
    vals = sorted({s(x) for x in df.get("run_id", []) if s(x)})
    if not vals:
        raise ValueError("No run_id found in stats workbook")
    return vals[-1]


def resolve_inputs(
    manifest_path: Path,
    multi_sku_file: Optional[str],
    skipped_file: Optional[str],
    stats_file: Optional[str],
    require_stats: bool = True,
):
    cfg = json.loads(manifest_path.read_text(encoding="utf-8"))
    multi = resolve_manifest_path(multi_sku_file) if multi_sku_file else resolve_manifest_path(cfg["multi_sku_file"])
    skipped = resolve_manifest_path(skipped_file) if skipped_file else resolve_manifest_path(
        cfg.get("skipped_products_file", "skipped_products.csv")
    )

    stats = rpath(stats_file) if stats_file else latest("stats_model_forecasts_*.xlsx")
    processed_stats = sorted((BASE / "data" / "processed").glob("stats_model_forecasts_*.xlsx"))
    if not stats and processed_stats:
        stats = processed_stats[-1]
    if not stats:
        stats = resolve_optional_input_file("stats_model_forecasts_*.xlsx")

    if not multi.exists():
        raise FileNotFoundError(f"Missing multi_sku_file: {multi}")
    if require_stats and (stats is None or not Path(stats).exists()):
        raise FileNotFoundError("Missing stats forecast workbook (required to resolve run_id)")
    stats_path = Path(stats).resolve() if stats is not None and Path(stats).exists() else None
    return Path(multi).resolve(), Path(skipped).resolve(), stats_path


def load_multi_data(multi_path: Path):
    xls = pd.ExcelFile(multi_path)
    holdout_sheet = "Holdout_Forecast_Actuals_Monthly" if "Holdout_Forecast_Actuals_Monthly" in xls.sheet_names else "Holdout_Forecast_Actuals"
    holdout_detail_sheet = "Holdout_Forecast_Actuals_Detail" if "Holdout_Forecast_Actuals_Detail" in xls.sheet_names else None
    holdout = pd.read_excel(multi_path, sheet_name=holdout_sheet)
    holdout_detail = pd.read_excel(multi_path, sheet_name=holdout_detail_sheet) if holdout_detail_sheet else holdout.copy()
    return {
        "model_summary": pd.read_excel(multi_path, sheet_name="Model_Summary"),
        "rec_summary": pd.read_excel(multi_path, sheet_name="recommended_model_summary"),
        "rankings": pd.read_excel(multi_path, sheet_name="Model_Rankings"),
        "holdout": holdout,
        "holdout_detail": holdout_detail,
    }


def load_multi_data_parquet(parquet_dir: Path):
    model_summary = pd.read_parquet(parquet_dir / "model_summary.parquet")
    rec_summary = pd.read_parquet(parquet_dir / "recommended_model_summary.parquet")
    rankings = pd.read_parquet(parquet_dir / "model_rankings.parquet")
    holdout = pd.read_parquet(parquet_dir / "holdout_forecast_actuals.parquet")
    holdout_detail_path = parquet_dir / "holdout_forecast_actuals_detail.parquet"
    holdout_detail = pd.read_parquet(holdout_detail_path) if holdout_detail_path.exists() else holdout.copy()
    return {
        "model_summary": model_summary,
        "rec_summary": rec_summary,
        "rankings": rankings,
        "holdout": holdout,
        "holdout_detail": holdout_detail,
    }


def clear_multi_run(cur, run_id):
    for t in [
        "fact_model_summary",
        "fact_recommended_model_summary",
        "fact_model_rankings",
        "fact_holdout_forecast_actuals",
        "fact_skipped_products_raw",
    ]:
        cur.execute(f"DELETE FROM dbo.{t} WHERE run_id = ?", run_id)
    if table_exists(cur, "fact_holdout_forecast_actuals_detail"):
        cur.execute("DELETE FROM dbo.fact_holdout_forecast_actuals_detail WHERE run_id = ?", run_id)


def insert_multi_tables(cur, data, run_id, batch_id, multi_source_file):
    mrows = []
    for ix, r in data["model_summary"].iterrows():
        p, u = s(r.get("Product")), s(r.get("Division"))
        if p and u:
            mrows.append((p, u, run_id, s(r.get("Chosen_Model")), s(r.get("Model_Type")), s(r.get("Best_NonBaseline_Model")), b(r.get("Accepted_by_rules")), f(r.get("Baseline_MAE")), f(r.get("Baseline_RMSE")), f(r.get("Baseline_ROCV_MAE")), f(r.get("Baseline_DA")), f(r.get("Chosen_MAE")), f(r.get("Chosen_RMSE")), f(r.get("Chosen_ROCV_MAE")), f(r.get("Chosen_DA")), f(r.get("MAE_Improvement_Pct")), s(r.get("Regressor_Name")), i(r.get("Regressor_Lag")), s(r.get("Best_NonBaseline_Regressor_Name")), i(r.get("Best_NonBaseline_Regressor_Lag")), f(r.get("Regressor_Coef")), f(r.get("Regressor_pvalue")), f(r.get("Baseline_AIC")), f(r.get("Baseline_BIC")), f(r.get("Chosen_AIC")), f(r.get("Chosen_BIC")), multi_source_file, int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_model_summary (product_code,bu_code,run_id,chosen_model,model_type,best_nonbaseline_model,accepted_by_rules,baseline_mae,baseline_rmse,baseline_rocv_mae,baseline_da,chosen_mae,chosen_rmse,chosen_rocv_mae,chosen_da,mae_improvement_pct,regressor_name,regressor_lag,best_nonbaseline_regressor_name,best_nonbaseline_regressor_lag,regressor_coef,regressor_pvalue,baseline_aic,baseline_bic,chosen_aic,chosen_bic,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", mrows)

    rrows = []
    for ix, r in data["rec_summary"].iterrows():
        p, u = s(r.get("Product")), s(r.get("Division"))
        if p and u:
            rrows.append((p, u, run_id, s(r.get("Recommended_Model")), s(r.get("Reason")), s(r.get("baseline_model")), f(r.get("baseline_mae")), f(r.get("baseline_rmse")), f(r.get("baseline_rocv")), f(r.get("baseline_DA")), f(r.get("mae_cutoff")), f(r.get("rmse_cutoff")), f(r.get("rocv_hard_max")), f(r.get("recommended_mae")), f(r.get("recommended_rmse")), f(r.get("recommended_rocv")), f(r.get("recommended_DA")), multi_source_file, int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_recommended_model_summary (product_code,bu_code,run_id,recommended_model,reason,baseline_model,baseline_mae,baseline_rmse,baseline_rocv,baseline_da,mae_cutoff,rmse_cutoff,rocv_hard_max,recommended_mae,recommended_rmse,recommended_rocv,recommended_da,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rrows)

    rkrows = []
    for ix, r in data["rankings"].iterrows():
        p, u, m = s(r.get("Product")), s(r.get("Division")), s(r.get("Model"))
        if p and u and m:
            rkrows.append((p, u, run_id, m, f(r.get("Test_MAE")), f(r.get("Test_RMSE")), f(r.get("ROCV_MAE")), f(r.get("AIC")), f(r.get("BIC")), s(r.get("Regressor_Name")), i(r.get("Regressor_Lag")), f(r.get("Regressor_Corr_Pearson")), f(r.get("Regressor_Corr_Spearman")), b(r.get("Accepted_by_rules")), f(r.get("WAPE")), b(r.get("passes_accuracy")), b(r.get("passes_rocv_sanity")), b(r.get("candidate")), b(r.get("qualifies_mae_close")), b(r.get("qualifies_bias")), b(r.get("qualifies_rmse_close")), b(r.get("used_bias_override")), f(r.get("DA")), i(r.get("DA_Valid_Periods")), f(r.get("bias")), f(r.get("abs_bias")), f(r.get("bias_pct")), f(r.get("abs_bias_pct")), s(r.get("Model_Type")), s(r.get("Skip_Reason")), i(r.get("Rank_by_Test_MAE")), multi_source_file, int(ix) + 2, str(batch_id)))
    many(cur, """INSERT INTO dbo.fact_model_rankings (product_code,bu_code,run_id,model,test_mae,test_rmse,rocv_mae,aic,bic,regressor_name,regressor_lag,regressor_corr_pearson,regressor_corr_spearman,accepted_by_rules,wape,passes_accuracy,passes_rocv_sanity,candidate,qualifies_mae_close,qualifies_bias,qualifies_rmse_close,used_bias_override,da,da_valid_periods,bias,abs_bias,bias_pct,abs_bias_pct,model_type,skip_reason,rank_by_test_mae,source_file,source_row_number,load_batch_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rkrows)

    holdout_scoreboard = canonicalize_holdout_scoreboard(data["holdout"])
    hrows = []
    for ix, r in holdout_scoreboard.iterrows():
        p, u, m, dt = s(r.get("Product")), s(r.get("Division")), s(r.get("Model")), d(r.get("Date"))
        if p and u and m and dt:
            hrows.append((p, u, run_id, m, dt, f(r.get("Actual")), f(r.get("Forecast")), multi_source_file, int(ix) + 2, str(batch_id)))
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
                    multi_source_file,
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

    return {
        "model_summary": len(mrows),
        "recommended_summary": len(rrows),
        "model_rankings": len(rkrows),
        "holdout": len(hrows),
        "holdout_detail": len(hdrows),
    }


def insert_skipped(cur, skipped_df, run_id, batch_id, skipped_source_file):
    if skipped_df.empty:
        return 0
    rows = []
    for ix, r in skipped_df.iterrows():
        rows.append((run_id, skipped_source_file, int(ix) + 2, s(r.get("Product")), s(r.get("Division")), s(r.get("Model")), s(r.get("Reason")), str(batch_id)))
    many(cur, "INSERT INTO dbo.fact_skipped_products_raw (run_id,source_file,source_row_number,product_code,bu_code,model_name,reason,load_batch_id) VALUES (?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Load only multi_sku_engine outputs into SQL run tables.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--manifest", default=DEFAULT_MANIFEST)
    ap.add_argument("--multi-sku-file", default=None, help="Override multi_sku_engine.xlsx path.")
    ap.add_argument("--multi-parquet-dir", default=None, help="Directory containing parquet handoff artifacts.")
    ap.add_argument("--skipped-products-file", default=None, help="Override skipped_products.csv path.")
    ap.add_argument("--stats-forecast-file", default=None, help="Stats workbook used to resolve run_id if --model-run-id not provided.")
    ap.add_argument("--model-run-id", default=None, help="Target run_id to replace for multi-sku result tables.")
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    run_dir = create_run_dir("load_multi_sku_only_to_sql")

    manifest = rpath(args.manifest)
    if not manifest.exists():
        fallback = resolve_optional_input_file(
            "source_manifest.json",
            search_dirs=[BASE / "db_architecture", BASE / "data" / "processed", BASE],
        )
        if fallback is None or not fallback.exists():
            raise FileNotFoundError(manifest)
        manifest = fallback

    multi_parquet_dir = Path(args.multi_parquet_dir).resolve() if args.multi_parquet_dir else None
    require_stats = args.model_run_id is None
    if multi_parquet_dir is not None:
        multi_path = multi_parquet_dir
        skipped_path = multi_parquet_dir / "skipped_products.parquet"
        if require_stats:
            _, _, stats_path = resolve_inputs(
                manifest_path=manifest,
                multi_sku_file=args.multi_sku_file,
                skipped_file=args.skipped_products_file,
                stats_file=args.stats_forecast_file,
                require_stats=True,
            )
        else:
            stats_path = None
    else:
        multi_path, skipped_path, stats_path = resolve_inputs(
            manifest_path=manifest,
            multi_sku_file=args.multi_sku_file,
            skipped_file=args.skipped_products_file,
            stats_file=args.stats_forecast_file,
            require_stats=require_stats,
        )
    run_id = args.model_run_id or runid_from_stats(stats_path)
    if multi_parquet_dir is not None:
        data = load_multi_data_parquet(multi_parquet_dir)
        skipped_parquet = multi_parquet_dir / "skipped_products.parquet"
        skipped_df = pd.read_parquet(skipped_parquet) if skipped_parquet.exists() else pd.DataFrame()
    else:
        data = load_multi_data(multi_path)
        skipped_df = pd.read_csv(skipped_path) if skipped_path.exists() else pd.DataFrame()

    resolved = {
        "manifest": str(manifest),
        "server": args.server,
        "database": args.database,
        "run_id": run_id,
        "multi_sku_file": str(multi_path),
        "multi_parquet_dir": str(multi_parquet_dir) if multi_parquet_dir is not None else None,
        "skipped_products_file": str(skipped_path) if skipped_path.exists() else None,
        "stats_forecast_file": str(stats_path) if stats_path is not None else None,
        "sheet_rows": {
            "Model_Summary": int(len(data["model_summary"])),
            "recommended_model_summary": int(len(data["rec_summary"])),
            "Model_Rankings": int(len(data["rankings"])),
            "Holdout_Forecast_Actuals": int(len(data["holdout"])),
            "Holdout_Forecast_Actuals_Detail": int(len(data.get("holdout_detail", pd.DataFrame()))),
            "skipped_products": int(len(skipped_df)),
        },
    }

    if args.dry_run:
        dry_run_file = run_dir / "load_multi_sku_only_to_sql_dry_run.json"
        dry_run_file.write_text(json.dumps(resolved, indent=2), encoding="utf-8")
        published = publish_to_processed(dry_run_file, target_name="load_multi_sku_only_to_sql_dry_run.json")
        print("Dry run succeeded.\n" + json.dumps(resolved, indent=2))
        print(f"Dry-run artifact written: {dry_run_file}")
        print(f"Canonical dry-run artifact: {published}")
        return 0

    if not args.server:
        raise ValueError("--server is required for non-dry run")

    batch_id = str(uuid.uuid4())
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        assert_required_tables(cur)
        ensure_holdout_detail_table(cur)

        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) VALUES (?,'RUNNING',SUSER_SNAME(),?)",
            batch_id,
            json.dumps({**resolved, "scope": "multi_sku_only"}),
        )

        run_label = stats_path.stem.replace("stats_model_forecasts_", "") if stats_path is not None else str(run_id)
        run_source = multi_path.name if multi_parquet_dir is None else multi_parquet_dir.name
        # Backend-neutral upsert: UPDATE (COALESCE keeps an existing label) then INSERT if none matched.
        cur.execute(
            "UPDATE dbo.dim_forecast_run SET source_file=?,run_label=COALESCE(run_label,?) WHERE run_id=?",
            run_source,
            run_label,
            run_id,
        )
        if cur.rowcount == 0:
            cur.execute(
                "INSERT INTO dbo.dim_forecast_run (run_id,source_file,run_label) VALUES (?,?,?)",
                run_id,
                run_source,
                run_label,
            )

        clear_multi_run(cur, run_id)
        source_name = multi_path.name if multi_parquet_dir is None else multi_parquet_dir.name
        skipped_source_name = skipped_path.name if multi_parquet_dir is None else "skipped_products.parquet"
        rc = insert_multi_tables(cur, data, run_id, batch_id, source_name)
        rc["skipped_products"] = insert_skipped(cur, skipped_df, run_id, batch_id, skipped_source_name)

        cur.execute(
            """
            UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS',
            rowcount_actuals=0,rowcount_forecast_library=0,rowcount_order_search=0,rowcount_model_summary=?,
            rowcount_recommended_summary=?,rowcount_model_rankings=?,rowcount_holdout=? WHERE load_batch_id=?
            """,
            rc["model_summary"],
            rc["recommended_summary"],
            rc["model_rankings"],
            rc["holdout"],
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

    result = {
        "load_batch_id": batch_id,
        "run_id": run_id,
        "scope": "multi_sku_only",
        "source_multi_file": multi_path.name if multi_parquet_dir is None else multi_parquet_dir.name,
        "rowcounts": rc,
    }
    result_file = run_dir / "load_multi_sku_only_to_sql_result.json"
    result_file.write_text(json.dumps(result, indent=2), encoding="utf-8")
    published = publish_to_processed(result_file, target_name="load_multi_sku_only_to_sql_result.json")
    print(json.dumps(result, indent=2))
    print(f"Result artifact written: {result_file}")
    print(f"Canonical result artifact: {published}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
