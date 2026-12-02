"""Scoped single-SKU reload into the forecast fact table.

Unlike ``load_forecast_only_to_sql.py`` (which DELETEs run-wide for a run_id),
this reloads ONLY one ``(product_code, bu_code)`` pair under an EXISTING run_id,
leaving every other SKU in that run untouched. Use it for single-SKU hotfixes —
e.g. a spike/dip corrected via a SARIMA order override (see ``/forecast-spike-fix``).

Safety rules baked in (do NOT "simplify" these away):
  * Scoped DELETE: ``WHERE run_id = ? AND product_code = ? AND bu_code = ?`` — never run-wide.
  * Aborts if the payload has ZERO rows for the pair, so a delete can never wipe the
    SKU's forecast without a replacement.
  * No explicit ``BEGIN TRANSACTION`` — a nested ``@@TRANCOUNT`` silently rolls back on a
    pyodbc disconnect. Rely on the implicit transaction + a single ``commit()``.
  * One constant ``load_batch_id`` stamps the whole patch (the batch's identity).
  * Re-verifies on a FRESH connection after commit (guards the silent-rollback gotcha).

Row-building, column list, target-table resolution and the value coercers are imported
from ``load_forecast_only_to_sql`` so the two loaders never drift.

Usage::

    python -m scripts.sql.load_forecast_sku_scoped \
        --run-id <RUN_ID> --product-code 225 --bu-code D100 \
        --target-table test \
        --forecast-file outputs/<RUN_ID>_run_forecasts/stats_model_forecasts_*.xlsx

Defaults ``--target-table test``. Test/shadow writes must never land in the prod fact
table by accident — pass ``--target-table prod`` explicitly to patch production.
"""

from __future__ import annotations

import argparse
import json
import uuid
from typing import Optional

import pandas as pd

from src.demand_forecast.runtime_paths import create_run_dir, publish_to_processed
from src.demand_forecast.sql import connect
from scripts.sql.load_forecast_only_to_sql import (
    FORECAST_INSERT_COLUMNS,
    PROD_FORECAST_TABLE,
    SQL_DEFAULTS,
    _build_forecast_row,
    _resolve_target_table,
    many,
    resolve_forecast_file,
    resolve_forecast_parquet,
)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Scoped single-SKU reload into the forecast fact table (one product/bu under one run_id)."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--run-id", required=True, help="Existing run_id whose forecast is being patched.")
    ap.add_argument("--product-code", required=True, help="SKU / group_key to reload (e.g. 225).")
    ap.add_argument("--bu-code", required=True, help="BU / division code (e.g. D100).")
    ap.add_argument("--forecast-file", default=None, help="Path to stats_model_forecasts_*.xlsx; defaults to latest.")
    ap.add_argument("--forecast-parquet-file", default=None, help="Path to forecast_library.parquet; preferred over --forecast-file.")
    ap.add_argument(
        "--target-table",
        choices=("prod", "test"),
        default="test",
        help="Which fact table to load. Defaults to 'test'; pass 'prod' explicitly to patch dbo.fact_forecast_monthly.",
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument(
        "--allow-unblended",
        action="store_true",
        help=(
            "The run was loaded with --ensemble-blend on, and you mean to reload this SKU from a file "
            "that was NOT blended (its published value will then differ in method from every other SKU)."
        ),
    )
    return ap.parse_args()


BLENDED_PAYLOAD_NAMES = ("forecast_library_ensemble.parquet", "forecast_library_stabilized.parquet")
BLEND_MARKER = "ENSEMBLE_BLEND_APPLIED.txt"


def run_blend_mode(cur, run_id: str, target_mode: str) -> Optional[str]:
    """'on' / 'off' / ... as recorded in the run's input-gate record by the full pipeline;
    None when the run has no readable record (e.g. it was loaded phase by phase)."""
    stage = "input_gates" if target_mode == "prod" else "input_gates_test"
    cur.execute(
        "SELECT notes FROM dbo.fact_pipeline_stage_run WHERE run_id = ? AND stage_name = ?",
        run_id,
        stage,
    )
    row = cur.fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(row[0]).get("ensemble_blend")
    except (TypeError, ValueError):
        return None


def blend_refusal(blend_mode: Optional[str], payload_path, allow_unblended: bool) -> Optional[str]:
    """Why this reload must not proceed, or None. A run loaded with the ensemble blend on may only
    be patched from a blended library: the blend stage's output (or the stabilizer's output of it),
    sitting beside the marker file the blend stage writes."""
    if blend_mode != "on" or allow_unblended:
        return None
    from pathlib import Path

    p = Path(payload_path)
    if p.name in BLENDED_PAYLOAD_NAMES and (p.parent / BLEND_MARKER).exists():
        return None
    return (
        f"Run was loaded with --ensemble-blend on, but {p.name} is not a blended library. "
        "Reloading it would put an unblended value back for this SKU. Run the blend on the fix run first:\n"
        "  python -m scripts.forecast.run_ensemble_blend --forecast-library <fix run>/forecast_library.parquet "
        "--actuals <fix run>/all_products_actuals_and_bookings_revised.xlsx --out-dir <fix run>\n"
        "then pass --forecast-parquet-file <fix run>/forecast_library_ensemble.parquet "
        "(or --allow-unblended to load the unblended value on purpose)."
    )


def _matches(value, target: str) -> bool:
    if value is None:
        return False
    return str(value).strip().casefold() == target.strip().casefold()


def _load_payload(args: argparse.Namespace) -> tuple[pd.DataFrame, str, object]:
    forecast_parquet = None
    if args.forecast_parquet_file:
        forecast_parquet = resolve_forecast_parquet(args.forecast_parquet_file)
    elif not args.forecast_file:
        forecast_parquet = resolve_forecast_parquet(None)
    forecast_file = resolve_forecast_file(args.forecast_file) if forecast_parquet is None else None
    if forecast_parquet is not None and forecast_parquet.exists():
        return pd.read_parquet(forecast_parquet), forecast_parquet.name, forecast_parquet
    df = pd.read_excel(forecast_file, sheet_name="Forecast_Library")
    return df, forecast_file.name, forecast_file


def main() -> int:
    args = parse_args()
    if not args.server:
        raise ValueError("--server is required")

    df, source_name, source_path = _load_payload(args)
    if df.empty:
        raise ValueError(f"No rows in forecast payload: {source_name}")

    # Build every row, then keep ONLY this product/bu (case-insensitive, trimmed).
    all_rows = []
    for ix, r in df.iterrows():
        row = _build_forecast_row(ix, r, run_id=args.run_id, source_name=source_name)
        if row is not None:
            all_rows.append(row)
    # row layout: (product_code, bu_code, ...) — see FORECAST_INSERT_COLUMNS.
    rows = [row for row in all_rows if _matches(row[0], args.product_code) and _matches(row[1], args.bu_code)]

    if not rows:
        raise ValueError(
            f"No rows for product_code={args.product_code!r} bu_code={args.bu_code!r} in {source_name}. "
            "Refusing to run — a scoped DELETE with no replacement rows would wipe the SKU's forecast. "
            "Regenerate the single-SKU forecast first (run_forecasts.py --sku-pairs)."
        )

    target_table = _resolve_target_table(args.run_id, args.target_table)

    run_dir = create_run_dir("load_forecast_sku_scoped")
    preview = {
        "run_id": args.run_id,
        "product_code": args.product_code,
        "bu_code": args.bu_code,
        "target_table": target_table,
        "target_table_mode": args.target_table,
        "source_file": source_name,
        "row_count": len(rows),
        "rows_in_payload_total": len(all_rows),
    }
    if args.dry_run:
        dry = run_dir / "load_forecast_sku_scoped_dry_run.json"
        dry.write_text(json.dumps(preview, indent=2), encoding="utf-8")
        publish_to_processed(dry, target_name="load_forecast_sku_scoped_dry_run.json")
        print("Dry run succeeded.\n" + json.dumps(preview, indent=2))
        return 0

    batch_id = str(uuid.uuid4())
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        refusal = blend_refusal(run_blend_mode(cur, args.run_id, args.target_table), source_path, args.allow_unblended)
    except Exception:
        conn.close()
        raise
    if refusal:
        conn.close()
        raise ValueError(refusal)
    try:
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) VALUES (?,'RUNNING',SUSER_SNAME(),?)",
            batch_id,
            json.dumps(preview),
        )
        # SCOPED delete — this single SKU/run only. No explicit BEGIN TRANSACTION.
        cur.execute(
            f"DELETE FROM {target_table} WHERE run_id = ? AND product_code = ? AND bu_code = ?",
            args.run_id,
            args.product_code,
            args.bu_code,
        )
        deleted = cur.rowcount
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

    # Re-verify on a FRESH connection (the implicit txn may silently roll back on disconnect).
    verify_conn = connect(args.server, args.database, args.driver)
    try:
        vcur = verify_conn.cursor()
        vcur.execute(
            f"""
            SELECT forecast_month, model_type, forecast_value, recommended_model
            FROM {target_table}
            WHERE run_id = ? AND product_code = ? AND bu_code = ?
            ORDER BY forecast_month, model_type
            """,
            args.run_id,
            args.product_code,
            args.bu_code,
        )
        verify_rows = vcur.fetchall()
    finally:
        verify_conn.close()

    months = sorted({str(r[0]) for r in verify_rows})
    recommended = [(str(r[0]), r[1], r[2]) for r in verify_rows if r[3]]
    result = {
        "run_id": args.run_id,
        "product_code": args.product_code,
        "bu_code": args.bu_code,
        "target_table": target_table,
        "target_table_mode": args.target_table,
        "rows_deleted": int(deleted),
        "rows_inserted": len(rows),
        "rows_verified_fresh_conn": len(verify_rows),
        "distinct_forecast_months": len(months),
        "load_batch_id": batch_id,
        "source_file": source_name,
    }
    out = run_dir / "load_forecast_sku_scoped_result.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")
    publish_to_processed(out, target_name="load_forecast_sku_scoped_result.json")
    print(json.dumps(result, indent=2))
    if recommended:
        print("\nRecommended-model forecast (verified on fresh connection):")
        for fm, mt, val in recommended:
            print(f"  {fm}  {mt:<14} {val:,.1f}" if val is not None else f"  {fm}  {mt:<14} (null)")
    if len(verify_rows) == 0:
        print("\nWARNING: 0 rows found on re-verify — the load may have rolled back. Investigate before trusting prod.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
