"""Ad hoc runner: invoke phase 2 then phase 3 under a fixed run_id.

Used to resume the v4 pipeline from phase 2 after upstream stages already
completed. Bypasses run_full_pipeline_sql.py since that orchestrator has no
per-phase skip flags. Each phase is a subprocess.run with check=True; if phase
2 fails, phase 3 is not started.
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


def run(module: str, label: str) -> None:
    cmd = [
        sys.executable, "-u", "-m", module,
        "--data-source", "sql",
        "--fallback-policy", "never",
        "--model-run-id", RUN_ID,
        "--write-mode", "db",
        "--server", SERVER,
        "--database", DATABASE,
        "--driver", DRIVER,
    ]
    print(f"=== START {label} ({module}) ===", flush=True)
    subprocess.run(cmd, cwd=BASE, check=True)
    print(f"=== END {label} OK ===", flush=True)


if __name__ == "__main__":
    run("scripts.forecast.run_multi_sku_engine", "PHASE 2")
    run("scripts.forecast.run_forecasts", "PHASE 3")
