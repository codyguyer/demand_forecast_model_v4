import argparse
import ast
import json
import re
import uuid
from pathlib import Path

import pandas as pd

from scripts.forecast.run_forecasts import (
    COL_DIVISION,
    COL_PRODUCT,
    NOTES_FILE,
    normalize_key,
)
from scripts.forecast.run_multi_sku_engine import _load_manual_order_overrides
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import create_run_dir, publish_to_processed, resolve_optional_input_file


BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()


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


def _normalize_order_tuple(value, expected_len: int):
    text = s(value)
    if text is None:
        return None

    seq = None
    if isinstance(value, (list, tuple)):
        seq = list(value)
    else:
        try:
            parsed = ast.literal_eval(text)
            if isinstance(parsed, (list, tuple)):
                seq = list(parsed)
        except Exception:
            seq = None

    if seq is None:
        nums = re.findall(r"-?\d+", text)
        if len(nums) == expected_len:
            seq = [int(n) for n in nums]

    if seq is None:
        return text
    if len(seq) != expected_len:
        return text
    try:
        seq_int = tuple(int(float(x)) for x in seq)
    except Exception:
        return text
    return str(seq_int)


def f(v):
    try:
        is_na = pd.isna(v)
    except Exception:
        is_na = False
    if isinstance(is_na, bool) and is_na:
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
    ap.add_argument("--order-parquet-file", default=None)
    ap.add_argument("--notes-file", default=None)
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("--server is required")

    parquet_file = Path(args.order_parquet_file).resolve() if args.order_parquet_file else None
    if parquet_file is None:
        parquet_file = resolve_optional_input_file("order_search_summary.parquet")
    order_file = Path(args.order_file).resolve() if args.order_file else resolve_optional_input_file("order_search_summary.xlsx")
    if parquet_file is None and (order_file is None or not order_file.exists()):
        raise FileNotFoundError("order_search_summary.parquet or order_search_summary.xlsx not found")
    notes_file = Path(args.notes_file).resolve() if args.notes_file else NOTES_FILE
    notes_file_str = str(notes_file) if notes_file and Path(notes_file).exists() else None

    if parquet_file is not None and parquet_file.exists():
        df = pd.read_parquet(parquet_file)
        source_file_name = parquet_file.name
    else:
        df = pd.read_excel(order_file)
        source_file_name = order_file.name
    required = {COL_PRODUCT, COL_DIVISION, "Chosen_Order", "Chosen_Seasonal_Order"}
    if not required.issubset(df.columns):
        raise ValueError(f"Missing required columns in {order_file}: {sorted(required - set(df.columns))}")

    # Apply same manual order override behavior used by forecast script.
    if notes_file_str:
        override_map = _load_manual_order_overrides(notes_file_str)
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
                _normalize_order_tuple(r.get("Chosen_Order"), 3),
                _normalize_order_tuple(r.get("Chosen_Seasonal_Order"), 4),
                f(r.get("Chosen_ROCV_MAE")),
                f(r.get("Chosen_InSample_MAE")),
                f(r.get("Chosen_Holdout_MAE")),
                f(r.get("Chosen_AIC")),
                f(r.get("Chosen_BIC")),
                args.run_id,
                source_file_name,
                int(ix) + 2,
            )
        )

    run_dir = create_run_dir("load_order_summary_only_to_sql")
    preview = {
        "run_id": args.run_id,
        "order_file": str(order_file) if order_file is not None else None,
        "order_parquet_file": str(parquet_file) if parquet_file is not None else None,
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

    result = {"run_id": args.run_id, "row_count": len(rows), "load_batch_id": batch_id, "order_file": source_file_name}
    out = run_dir / "load_order_summary_only_to_sql_result.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    publish_to_processed(out, target_name="load_order_summary_only_to_sql_result.json")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
