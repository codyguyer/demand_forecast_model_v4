from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.sql import connect_sql


SQL_DEFAULTS = load_sql_defaults()
SUMMARY_FILE_NAME = "Salesforce Pipeline Monthly Summary.xlsx"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _find_repo_input(repo_root: Path, filename: str) -> Optional[Path]:
    candidates = [
        repo_root / "data" / "processed" / filename,
        repo_root / "data" / "interim" / filename,
        repo_root / "data" / "raw" / filename,
        repo_root / filename,
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def _resolve_model_run_id(conn, explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    queries = [
        "SELECT TOP 1 run_id FROM dbo.fact_recommended_model_summary ORDER BY load_dtm DESC",
        "SELECT TOP 1 run_id FROM dbo.fact_model_summary ORDER BY load_dtm DESC",
        "SELECT TOP 1 run_id FROM dbo.fact_order_search_summary ORDER BY load_dtm DESC",
        "SELECT TOP 1 run_id FROM dbo.dim_forecast_run ORDER BY run_created_at DESC",
    ]
    for sql in queries:
        df = pd.read_sql_query(sql, conn)
        if not df.empty:
            return str(df.iloc[0]["run_id"])
    raise ValueError("Could not resolve model run_id from SQL. Pass --model-run-id explicitly.")


def _load_actuals_df(conn) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT product_code AS Product,
               bu_code AS Division,
               month_start AS Month,
               CAST(actuals AS FLOAT) AS Actuals,
               CAST(bookings AS FLOAT) AS Bookings
        FROM dbo.fact_actuals_monthly
        """,
        conn,
    )
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return df


def _pick_payload_value(payload: dict[str, object], keys: list[str]) -> object:
    lowered = {str(k).lower(): v for k, v in payload.items()}
    for key in keys:
        if key in payload:
            return payload[key]
        if key.lower() in lowered:
            return lowered[key.lower()]
    return None


def _load_summary_df(conn) -> pd.DataFrame:
    raw = pd.read_sql_query(
        "SELECT month_value, group_key, bu_code, row_payload_json FROM dbo.fact_salesforce_monthly_summary_raw",
        conn,
    )
    rows: list[dict[str, object]] = []
    for _, record in raw.iterrows():
        try:
            payload = json.loads(record.get("row_payload_json") or "{}")
        except Exception:
            payload = {}
        rows.append(
            {
                "Month": record.get("month_value"),
                "group_key": record.get("group_key"),
                "BU": record.get("bu_code"),
                "Open_Opportunities": _pick_payload_value(payload, ["Open_Opportunities", "Open Opportunities"]),
                "New_Opportunities": _pick_payload_value(payload, ["New_Opportunities", "New Opportunities"]),
                "Median_Months_Since_Last_Activity": _pick_payload_value(
                    payload,
                    ["Median_Months_Since_Last_Activity", "Median Months Since Last Activity"],
                ),
                "Open_Not_Modified_90_Days": _pick_payload_value(
                    payload,
                    ["Open_Not_Modified_90_Days", "Open Not Modified 90 Days"],
                ),
                "Pct_Open_Not_Modified_90_Days": _pick_payload_value(
                    payload,
                    ["Pct_Open_Not_Modified_90_Days", "Pct Open Not Modified 90 Days"],
                ),
                "Early_to_Late_Ratio": _pick_payload_value(payload, ["Early_to_Late_Ratio", "Early to Late Ratio"]),
            }
        )
    df = pd.DataFrame(rows)
    if not df.empty:
        df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return df


def _load_orders_df(conn, model_run_id: str) -> pd.DataFrame:
    return pd.read_sql_query(
        """
        SELECT product_code AS Product,
               bu_code AS Division,
               chosen_order AS Chosen_Order,
               chosen_seasonal_order AS Chosen_Seasonal_Order
        FROM dbo.fact_order_search_summary
        WHERE run_id = ?
        """,
        conn,
        params=[model_run_id],
    )


def export_sql_snapshot(
    *,
    actuals_df: pd.DataFrame,
    summary_df: pd.DataFrame,
    orders_df: pd.DataFrame,
    output_dir: Path,
    model_run_id: str,
    server: str,
    database: str,
    source_repo: Optional[Path] = None,
) -> dict[str, object]:
    output_dir.mkdir(parents=True, exist_ok=True)
    salesforce_dir = output_dir / "salesforce"
    salesforce_dir.mkdir(parents=True, exist_ok=True)

    actuals_path = output_dir / "all_products_actuals_and_bookings.xlsx"
    summary_path = salesforce_dir / SUMMARY_FILE_NAME
    orders_path = output_dir / "order_search_summary.xlsx"

    actuals_df.to_excel(actuals_path, index=False)
    summary_df.to_excel(summary_path, index=False)
    orders_df.to_excel(orders_path, index=False)

    copied_catalog = None
    if source_repo is not None:
        catalog_src = _find_repo_input(source_repo, "product_catalog_master.xlsx")
        if catalog_src is not None:
            copied_catalog = output_dir / "product_catalog_master.xlsx"
            shutil.copy2(catalog_src, copied_catalog)

    created_utc = datetime.now(timezone.utc).isoformat()
    manifest = {
        "created_utc": created_utc,
        "model_run_id": model_run_id,
        "server": server,
        "database": database,
        "files": {
            "actuals": {
                "path": actuals_path.name,
                "rows": int(len(actuals_df)),
                "sha256": _sha256_file(actuals_path),
            },
            "summary": {
                "path": str(summary_path.relative_to(output_dir)),
                "rows": int(len(summary_df)),
                "sha256": _sha256_file(summary_path),
            },
            "orders": {
                "path": orders_path.name,
                "rows": int(len(orders_df)),
                "sha256": _sha256_file(orders_path),
            },
        },
    }
    if copied_catalog is not None:
        manifest["files"]["product_catalog"] = {
            "path": copied_catalog.name,
            "rows": None,
            "sha256": _sha256_file(copied_catalog),
        }
    (output_dir / "snapshot_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export frozen SQL inputs for stage-2/stage-3 comparison runs.")
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--model-run-id", default=None)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--source-repo", default=str(REPO_ROOT))
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    conn = connect_sql(args.server, args.database, args.driver)
    try:
        model_run_id = _resolve_model_run_id(conn, args.model_run_id)
        actuals_df = _load_actuals_df(conn)
        summary_df = _load_summary_df(conn)
        orders_df = _load_orders_df(conn, model_run_id)
    finally:
        conn.close()

    manifest = export_sql_snapshot(
        actuals_df=actuals_df,
        summary_df=summary_df,
        orders_df=orders_df,
        output_dir=Path(args.output_dir).resolve(),
        model_run_id=model_run_id,
        server=args.server,
        database=args.database,
        source_repo=Path(args.source_repo).resolve(),
    )
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
