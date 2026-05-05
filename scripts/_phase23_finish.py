"""Finish v4 pipeline from where _phase23_runner.py stopped.

Phase 2's run_multi_sku_engine completed and wrote parquet to
outputs/20260501T140232Z_run_multi_sku_engine/multi_sku_parquet, but the
runner skipped scripts.sql.load_multi_sku_only_to_sql (which the orchestrator
runs after phase 2). This script:

  1. Loads phase 2 parquet to SQL (dbo.fact_model_summary etc.)
  2. Runs phase 3 (run_forecasts) under the same run_id
  3. Loads phase 3 forecast parquet to SQL (dbo.fact_forecast_monthly)
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

RUN_ID = "RUN_20260501_122432Z"
SERVER = "(localdb)\\MSSQLLocalDB"
DATABASE = "Forecast_Database"
DRIVER = "ODBC Driver 17 for SQL Server"

BASE = Path(__file__).resolve().parents[1]
MULTI_PARQUET_DIR = BASE / "outputs" / "20260501T140232Z_run_multi_sku_engine" / "multi_sku_parquet"

SQL_ARGS = ["--server", SERVER, "--database", DATABASE, "--driver", DRIVER]


def run(cmd: list[str], label: str) -> None:
    print(f"=== START {label} ===", flush=True)
    print("    " + " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=BASE, check=True)
    print(f"=== END {label} OK ===", flush=True)


def latest_run_dir(prefix: str) -> Path:
    candidates = sorted((BASE / "outputs").glob(f"*_{prefix}"))
    if not candidates:
        raise FileNotFoundError(f"No outputs/*_{prefix} directory found")
    return candidates[-1]


if __name__ == "__main__":
    # 1. Load phase 2 parquet to SQL.
    run(
        [
            sys.executable, "-u", "-m", "scripts.sql.load_multi_sku_only_to_sql",
            "--model-run-id", RUN_ID,
            "--multi-parquet-dir", str(MULTI_PARQUET_DIR),
            *SQL_ARGS,
        ],
        "LOAD PHASE 2 PARQUET",
    )

    # 2. Run phase 3.
    run(
        [
            sys.executable, "-u", "-m", "scripts.forecast.run_forecasts",
            "--data-source", "sql",
            "--fallback-policy", "never",
            "--model-run-id", RUN_ID,
            "--write-mode", "db",
            *SQL_ARGS,
        ],
        "PHASE 3",
    )

    # 3. Load phase 3 forecast parquet to SQL.
    forecast_run_dir = latest_run_dir("run_forecasts")
    forecast_parquet = forecast_run_dir / "forecast_library.parquet"
    run(
        [
            sys.executable, "-u", "-m", "scripts.sql.load_forecast_only_to_sql",
            "--run-id", RUN_ID,
            "--forecast-parquet-file", str(forecast_parquet),
            "--target-table", "prod",
            *SQL_ARGS,
        ],
        "LOAD PHASE 3 PARQUET",
    )
    print("=== ALL DONE ===", flush=True)
