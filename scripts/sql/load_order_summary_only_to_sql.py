import argparse
import json
import uuid
from pathlib import Path

import pandas as pd

from scripts.forecast.run_forecasts import (
    COL_DIVISION,
    COL_PRODUCT,
    NOTES_FILE,
    load_orders_map,
    normalize_key,
)
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import create_run_dir, publish_to_processed, resolve_optional_input_file


BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()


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


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Load only order_search_summary.xlsx into dbo.fact_order_search_summary for a run_id.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--order-file", default=None)
    ap.add_argument("--notes-file", default=None)
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("--server is required")

    order_file = Path(args.order_file).resolve() if args.order_file else resolve_optional_input_file("order_search_summary.xlsx")
    if order_file is None or not order_file.exists():
        raise FileNotFoundError("order_search_summary.xlsx not found")
    notes_file = Path(args.notes_file).resolve() if args.notes_file else NOTES_FILE
    notes_file_str = str(notes_file) if notes_file and Path(notes_file).exists() else None

    df = pd.read_excel(order_file)
    required = {COL_PRODUCT, COL_DIVISION, "Chosen_Order", "Chosen_Seasonal_Order"}
    if not required.issubset(df.columns):
        raise ValueError(f"Missing required columns in {order_file}: {sorted(required - set(df.columns))}")

    # Apply same manual order override behavior used by forecast script.
    if notes_file_str:
        override_map = load_orders_map(str(order_file), overrides_path=notes_file_str)
        for i, r in df.iterrows():
            key = normalize_key(r[COL_PRODUCT], r[COL_DIVISION])
            if key in override_map:
                df.at[i, "Chosen_Order"] = str(override_map[key][0])
                df.at[i, "Chosen_Seasonal_Order"] = str(override_map[key][1])

    rows = []
    for ix, r in df.iterrows():
        p, u = s(r.get(COL_PRODUCT)), s(r.get(COL_DIVISION))
        if not (p and u):
            continue
        rows.append(
            (
                p,
                u,
                s(r.get("Status")),
                s(r.get("Chosen_Order")),
                s(r.get("Chosen_Seasonal_Order")),
                f(r.get("Chosen_ROCV_MAE")),
                f(r.get("Chosen_InSample_MAE")),
                f(r.get("Chosen_Holdout_MAE")),
                f(r.get("Chosen_AIC")),
                f(r.get("Chosen_BIC")),
                args.run_id,
                order_file.name,
                int(ix) + 2,
            )
        )

    run_dir = create_run_dir("load_order_summary_only_to_sql")
    preview = {
        "run_id": args.run_id,
        "order_file": str(order_file),
        "notes_file": notes_file_str,
        "row_count": len(rows),
    }
    if args.dry_run:
        dry = run_dir / "load_order_summary_only_to_sql_dry_run.json"
        dry.write_text(json.dumps(preview, indent=2), encoding="utf-8")
        publish_to_processed(dry, target_name="load_order_summary_only_to_sql_dry_run.json")
        print("Dry run succeeded.\n" + json.dumps(preview, indent=2))
        return 0

    batch_id = str(uuid.uuid4())
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) VALUES (?,'RUNNING',SUSER_SNAME(),?)",
            batch_id,
            json.dumps(preview),
        )
        cur.execute("DELETE FROM dbo.fact_order_search_summary WHERE run_id = ?", args.run_id)
        many(
            cur,
            """
            INSERT INTO dbo.fact_order_search_summary
            (product_code,bu_code,status,chosen_order,chosen_seasonal_order,chosen_rocv_mae,chosen_insample_mae,chosen_holdout_mae,chosen_aic,chosen_bic,run_id,source_file,source_row_number,load_batch_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            [row + (batch_id,) for row in rows],
        )
        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' WHERE load_batch_id=?",
            batch_id,
        )
        conn.commit()
    except Exception as exc:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',error_message=? WHERE load_batch_id=?",
                str(exc),
                batch_id,
            )
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    result = {"run_id": args.run_id, "row_count": len(rows), "load_batch_id": batch_id, "order_file": order_file.name}
    out = run_dir / "load_order_summary_only_to_sql_result.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    publish_to_processed(out, target_name="load_order_summary_only_to_sql_result.json")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
