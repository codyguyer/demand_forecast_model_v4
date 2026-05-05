"""Snapshot rows targeted for relocation before any DELETE happens.

Reads the user-curated allowlist at data/analysis/test_run_ids_to_move.txt
(one run_id per line, '#' starts a comment), then SELECT * FROM
dbo.fact_forecast_monthly WHERE run_id IN (...) and writes the result to
data/analysis/forecast_runs_backup_<UTC>.parquet plus a sidecar
data/analysis/forecast_runs_backup_<UTC>.json with per-run row counts.

This script makes no DML changes. Run it before the transactional move
(20260501_isolate_tagged_runs.sql) so there is a forensic snapshot
independent of the test table.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from scripts.sql.load_budget_only_to_sql import connect


SQL_DEFAULTS = load_sql_defaults()
DEFAULT_ALLOWLIST = BASE / "data" / "analysis" / "test_run_ids_to_move.txt"
DEFAULT_OUTPUT_DIR = BASE / "data" / "analysis"


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--allowlist", default=str(DEFAULT_ALLOWLIST))
    ap.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    return ap.parse_args()


def read_allowlist(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(
            f"Allowlist file not found: {path}\n"
            "Create it with one run_id per line. Lines starting with '#' are comments.\n"
            "Run inventory_forecast_runs.py first to see the candidates."
        )
    run_ids: list[str] = []
    seen: set[str] = set()
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        if line in seen:
            continue
        seen.add(line)
        run_ids.append(line)
    if not run_ids:
        raise ValueError(f"Allowlist {path} contains no run_ids.")
    return run_ids


def fetch_rows(conn, run_ids: list[str]) -> pd.DataFrame:
    placeholders = ",".join("?" for _ in run_ids)
    sql = f"SELECT * FROM dbo.fact_forecast_monthly WHERE run_id IN ({placeholders})"
    return pd.read_sql(sql, conn, params=run_ids)


def main() -> int:
    args = parse_args()
    allowlist_path = Path(args.allowlist).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    run_ids = read_allowlist(allowlist_path)
    print(f"Allowlist contains {len(run_ids)} run_id(s).")

    conn = connect(args.server, args.database, args.driver)
    try:
        df = fetch_rows(conn, run_ids)
    finally:
        conn.close()

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    parquet_path = output_dir / f"forecast_runs_backup_{timestamp}.parquet"
    sidecar_path = output_dir / f"forecast_runs_backup_{timestamp}.json"

    df.to_parquet(parquet_path, index=False)

    per_run_counts = (
        df.groupby("run_id").size().sort_values(ascending=False).to_dict()
        if not df.empty
        else {}
    )
    missing = [rid for rid in run_ids if rid not in per_run_counts]

    sidecar = {
        "snapshot_utc": timestamp,
        "allowlist_file": str(allowlist_path),
        "parquet_file": str(parquet_path),
        "row_count_total": int(len(df)),
        "row_count_per_run_id": {k: int(v) for k, v in per_run_counts.items()},
        "run_ids_with_zero_rows": missing,
    }
    sidecar_path.write_text(json.dumps(sidecar, indent=2), encoding="utf-8")

    print(json.dumps(sidecar, indent=2))
    if missing:
        print(
            "\nWARNING: the run_ids above had ZERO rows in dbo.fact_forecast_monthly.\n"
            "They may be misspelled, already moved, or never loaded. Verify before "
            "running 20260501_isolate_tagged_runs.sql."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
