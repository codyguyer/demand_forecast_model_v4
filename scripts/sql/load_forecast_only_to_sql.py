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
from src.demand_forecast.sql import connect

BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()

PROD_FORECAST_TABLE = "dbo.fact_forecast_monthly"
TEST_FORECAST_TABLE = "dbo.fact_forecast_monthly_test"
# Mirrors scripts/forecast/run_order_selector.MIN_TRAIN_FOR_HOLDOUT: below this a
# product cannot be holdout-scored, so a missing scoreboard row is expected.
MIN_TRAIN_FOR_HOLDOUT = 24
FORECAST_INSERT_COLUMNS = (
    "product_code",
    "bu_code",
    "forecast_month",
    "model_type",
    "model_label",
    "model_group",
    "forecast_value",
    "lower_ci",
    "upper_ci",
    "p_order",
    "d_order",
    "q_order",
    "sp_order",
    "sd_order",
    "sq_order",
    "regressor_names",
    "regressor_details",
    "model_status",
    "model_status_reason",
    "run_id",
    "training_start",
    "training_end",
    "horizon_months_ahead",
    "recommended_model",
    "product_bu_forecast_month_model_type",
    "training_history_months",
    "training_history_source",
    "source_file",
    "source_row_number",
)


def _resolve_target_table(run_id: str, mode: str) -> str:
    if mode == "prod":
        return PROD_FORECAST_TABLE
    if mode == "test":
        return TEST_FORECAST_TABLE
    raise ValueError(f"Unknown --target-table mode: {mode!r}")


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
    # will not implicitly cast integer->boolean, so a true bool is the backend-safe form.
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


def d(v, month=False):
    x = pd.to_datetime(v, errors="coerce")
    if pd.isna(x):
        return None
    if month:
        x = x.to_period("M").to_timestamp()
    return x.date()


def many(cur, sql, rows):
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Load only stats forecast output into dbo.fact_forecast_monthly for a run_id.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--run-id", required=True, help="Target run_id for inserted forecast rows.")
    ap.add_argument("--forecast-file", default=None, help="Path to stats_model_forecasts_*.xlsx; defaults to latest.")
    ap.add_argument("--forecast-parquet-file", default=None, help="Path to forecast_library.parquet; preferred over --forecast-file.")
    ap.add_argument(
        "--allow-missing-lineage",
        action="store_true",
        help="Allow loading forecasts even when run_id lineage is missing in order/model/holdout tables.",
    )
    ap.add_argument(
        "--target-table",
        choices=("prod", "test"),
        required=True,
        help=(
            "Which fact table to load into. 'prod' loads dbo.fact_forecast_monthly; "
            "'test' loads dbo.fact_forecast_monthly_test. Must be specified explicitly: "
            "test/shadow forecast SQL writes must never land in the prod fact table by accident."
        ),
    )
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def resolve_forecast_file(path_arg: Optional[str]) -> Path:
    if path_arg:
        p = Path(path_arg)
        return p.resolve() if p.is_absolute() else (BASE / p).resolve()
    processed = sorted((BASE / "data" / "processed").glob("stats_model_forecasts_*.xlsx"))
    if processed:
        return processed[-1].resolve()
    fallback = resolve_optional_input_file("stats_model_forecasts_*.xlsx")
    if fallback is not None and fallback.exists():
        return fallback.resolve()
    raise FileNotFoundError("No stats_model_forecasts_*.xlsx found in data/processed.")


def resolve_forecast_parquet(path_arg: Optional[str]) -> Optional[Path]:
    if path_arg:
        p = Path(path_arg)
        return p.resolve() if p.is_absolute() else (BASE / p).resolve()
    candidates = sorted(BASE.glob("outputs/*_run_forecasts/forecast_library.parquet"))
    return candidates[-1].resolve() if candidates else None


def _fetch_pair_set(cur, table_name: str, run_id: str) -> set[tuple[str, str]]:
    cur.execute(
        f"""
        SELECT DISTINCT product_code, bu_code
        FROM {table_name}
        WHERE run_id = ?
        """,
        run_id,
    )
    out = set()
    for row in cur.fetchall():
        p = s(row[0])
        u = s(row[1])
        if p and u:
            out.add((p, u))
    return out


def _fetch_failed_model_pairs(cur, run_id: str) -> set[tuple[str, str]]:
    cur.execute(
        """
        SELECT DISTINCT product_code, bu_code
        FROM dbo.fact_model_summary
        WHERE run_id = ? AND chosen_model = 'FAILED'
        """,
        run_id,
    )
    return {(s(r[0]), s(r[1])) for r in cur.fetchall() if s(r[0]) and s(r[1])}


def _history_months_by_pair(rows: list[tuple]) -> dict[tuple[str, str], int]:
    """Longest known training_history_months per pair. A pair with no known value
    is left out, so its short history is unproven and its gap keeps blocking."""
    ix = FORECAST_INSERT_COLUMNS.index("training_history_months")
    out: dict[tuple[str, str], int] = {}
    for row in rows:
        months = row[ix]
        if not isinstance(months, int):
            continue
        key = (row[0], row[1])
        out[key] = max(out.get(key, months), months)
    return out


def _split_holdout_gaps(
    missing: set[tuple[str, str]],
    failed_pairs: set[tuple[str, str]],
    history_by_pair: dict[tuple[str, str], int],
    min_history: int = MIN_TRAIN_FOR_HOLDOUT,
) -> tuple[set[tuple[str, str]], set[tuple[str, str]]]:
    """Split pairs missing from the holdout scoreboard into (expected, blocking).

    A brand-new product with too little history for a holdout gets
    chosen_model=FAILED in the model summary and only a fallback forecast, so it
    can never have scoreboard rows. That gap is expected. Anything else missing
    from the scoreboard is a real lineage break and still blocks the load.
    """
    expected = {
        p for p in missing
        if p in failed_pairs and p in history_by_pair and history_by_pair[p] < min_history
    }
    return expected, missing - expected


def _missing_examples(missing: set[tuple[str, str]], limit: int = 10) -> str:
    sample = sorted(missing)[:limit]
    preview = ", ".join(f"{p}:{u}" for p, u in sample)
    if len(missing) > limit:
        preview += f", ... (+{len(missing) - limit} more)"
    return preview


def _out_of_range(v) -> bool:
    """True when a present numeric value cannot be stored in DECIMAL(28,10)."""
    try:
        is_na = pd.isna(v)
    except Exception:
        is_na = False
    if isinstance(is_na, bool) and is_na:
        return False
    try:
        out = float(v)
    except Exception:
        return False
    return not math.isfinite(out) or abs(out) >= 1e18


def _build_forecast_row(ix: int, r: pd.Series, *, run_id: str, source_name: str) -> Optional[tuple]:
    p = s(r.get("product_id"))
    u = s(r.get("bu_id"))
    fm = d(r.get("forecast_month"), month=True)
    mt = s(r.get("model_type"))
    if not (p and u and fm and mt):
        return None
    return (
        p,
        u,
        fm,
        mt,
        s(r.get("model_label")),
        s(r.get("model_group")),
        f(r.get("forecast_value")),
        f(r.get("lower_ci")),
        f(r.get("upper_ci")),
        i(r.get("p")),
        i(r.get("d")),
        i(r.get("q")),
        i(r.get("P")),
        i(r.get("D")),
        i(r.get("Q")),
        s(r.get("regressor_names")),
        s(r.get("regressor_details")),
        s(r.get("model_status")),
        s(r.get("model_status_reason")),
        run_id,
        d(r.get("training_start")),
        d(r.get("training_end")),
        i(r.get("horizon_months_ahead")),
        b(r.get("recommended_model")),
        s(r.get("product_bu_forecast_month_model_type")),
        i(r.get("training_history_months")),
        s(r.get("training_history_source")),
        source_name,
        int(ix) + 2,
    )


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("--server is required")

    forecast_parquet = None
    if args.forecast_parquet_file:
        forecast_parquet = resolve_forecast_parquet(args.forecast_parquet_file)
    elif not args.forecast_file:
        forecast_parquet = resolve_forecast_parquet(None)
    forecast_file = resolve_forecast_file(args.forecast_file) if forecast_parquet is None else None
    if forecast_parquet is not None and forecast_parquet.exists():
        df = pd.read_parquet(forecast_parquet)
        source_name = forecast_parquet.name
        source_label = str(forecast_parquet)
    else:
        df = pd.read_excel(forecast_file, sheet_name="Forecast_Library")
        source_name = forecast_file.name
        source_label = str(forecast_file)
    if df.empty:
        raise ValueError(f"No rows in forecast payload: {source_label}")

    rows = []
    sanitized_ci_count = 0
    bad_forecast_values = []
    for ix, r in df.iterrows():
        row = _build_forecast_row(ix, r, run_id=args.run_id, source_name=source_name)
        if row is None:
            continue
        if _out_of_range(r.get("forecast_value")):
            bad_forecast_values.append(
                f"{row[0]}:{row[1]} {r.get('forecast_month')} {row[3]} = {r.get('forecast_value')}"
            )
        sanitized_ci_count += sum(1 for c in ("lower_ci", "upper_ci") if _out_of_range(r.get(c)))
        rows.append(row)
    if bad_forecast_values:
        sample = "; ".join(bad_forecast_values[:10])
        if len(bad_forecast_values) > 10:
            sample += f"; ... (+{len(bad_forecast_values) - 10} more)"
        raise ValueError(
            f"{len(bad_forecast_values)} forecast_value(s) exceed DECIMAL(28,10) range "
            f"(non-finite or abs >= 1e18) and would load as NULL. Refusing to load. "
            f"Offenders: {sample}"
        )
    if sanitized_ci_count:
        print(f"WARNING: {sanitized_ci_count} lower_ci/upper_ci value(s) exceed DECIMAL(28,10) range; loading as NULL.")
    forecast_pairs = {(row[0], row[1]) for row in rows}

    target_table = _resolve_target_table(args.run_id, args.target_table)

    run_dir = create_run_dir("load_forecast_only_to_sql")
    preview = {
        "run_id": args.run_id,
        "target_table": target_table,
        "target_table_mode": args.target_table,
        "forecast_file": str(forecast_file) if forecast_file is not None else None,
        "forecast_parquet_file": str(forecast_parquet) if forecast_parquet is not None else None,
        "row_count": len(rows),
    }
    if args.dry_run:
        dry = run_dir / "load_forecast_only_to_sql_dry_run.json"
        dry.write_text(json.dumps(preview, indent=2), encoding="utf-8")
        publish_to_processed(dry, target_name="load_forecast_only_to_sql_dry_run.json")
        print("Dry run succeeded.\n" + json.dumps(preview, indent=2))
        return 0

    batch_id = str(uuid.uuid4())
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        if target_table == PROD_FORECAST_TABLE and not args.allow_missing_lineage:
            required_tables = {
                "dbo.fact_order_search_summary": "order selection",
                "dbo.fact_model_summary": "model summary",
                "dbo.fact_holdout_forecast_actuals": "holdout scoreboard",
            }
            for table_name, label in required_tables.items():
                lineage_pairs = _fetch_pair_set(cur, table_name, args.run_id)
                missing = forecast_pairs - lineage_pairs
                if missing and table_name == "dbo.fact_holdout_forecast_actuals":
                    expected, missing = _split_holdout_gaps(
                        missing,
                        _fetch_failed_model_pairs(cur, args.run_id),
                        _history_months_by_pair(rows),
                    )
                    for p, u in sorted(expected):
                        print(
                            f"ADVISORY: {p}:{u} has no holdout scoreboard rows (too little history; "
                            "model summary FAILED, fallback forecast only). Loading it anyway."
                        )
                if missing:
                    raise ValueError(
                        f"Missing {label} lineage for run_id={args.run_id}: "
                        f"{len(missing)} forecast SKU pair(s) are unmatched "
                        f"({_missing_examples(missing)}). "
                        "Load the missing stage artifacts first, or rerun with "
                        "--allow-missing-lineage to bypass."
                    )

        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) VALUES (?,'RUNNING',SUSER_SNAME(),?)",
            batch_id,
            json.dumps(preview),
        )
        run_label = source_name.replace("stats_model_forecasts_", "").replace(".xlsx", "").replace(".parquet", "")
        # Backend-neutral upsert: UPDATE (COALESCE keeps an existing label) then INSERT if no row matched.
        cur.execute(
            "UPDATE dbo.dim_forecast_run SET source_file=?,run_label=COALESCE(run_label,?) WHERE run_id=?",
            source_name,
            run_label,
            args.run_id,
        )
        if cur.rowcount == 0:
            cur.execute(
                "INSERT INTO dbo.dim_forecast_run (run_id,source_file,run_label) VALUES (?,?,?)",
                args.run_id,
                source_name,
                run_label,
            )
        cur.execute(f"DELETE FROM {target_table} WHERE run_id = ?", args.run_id)
        many(
            cur,
            f"""
            INSERT INTO {target_table}
            ({','.join(FORECAST_INSERT_COLUMNS + ('load_batch_id',))})
            VALUES ({','.join(['?'] * (len(FORECAST_INSERT_COLUMNS) + 1))})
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

    result = {
        "run_id": args.run_id,
        "target_table": target_table,
        "target_table_mode": args.target_table,
        "row_count": len(rows),
        "load_batch_id": batch_id,
        "forecast_file": source_name,
    }
    out = run_dir / "load_forecast_only_to_sql_result.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    publish_to_processed(out, target_name="load_forecast_only_to_sql_result.json")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
