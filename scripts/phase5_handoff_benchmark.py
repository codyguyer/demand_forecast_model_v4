from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable


REPO_ROOT = Path(__file__).resolve().parents[1]


def _timestamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _latest(glob_pattern: str) -> Path:
    matches = sorted(REPO_ROOT.glob(glob_pattern))
    if not matches:
        raise FileNotFoundError(f"No files matched: {glob_pattern}")
    return matches[-1]


def _run(cmd: list[str]) -> float:
    t0 = time.perf_counter()
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)
    return time.perf_counter() - t0


def _measure(label: str, parquet_cmd: Callable[[], list[str]], excel_cmd: Callable[[], list[str]]) -> dict:
    parquet_seconds = _run(parquet_cmd())
    excel_seconds = _run(excel_cmd())
    speedup = (excel_seconds / parquet_seconds) if parquet_seconds > 0 else None
    return {
        "stage": label,
        "parquet_seconds": parquet_seconds,
        "excel_seconds": excel_seconds,
        "speedup_excel_over_parquet": speedup,
    }


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Benchmark dry-run loader throughput for parquet vs workbook handoff inputs."
    )
    ap.add_argument("--run-id", default=f"BENCH_PHASE5_{_timestamp()}")
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    order_parquet = _latest("outputs/*_run_order_selector/order_search_summary.parquet")
    order_excel = _latest("outputs/*_run_order_selector/order_search_summary.xlsx")
    multi_parquet_dir = _latest("outputs/*_run_multi_sku_engine/multi_sku_parquet")
    multi_excel = _latest("outputs/*_run_multi_sku_engine/multi_sku_engine.xlsx")
    forecast_parquet = _latest("outputs/*_run_forecasts/forecast_library.parquet")
    forecast_excel = _latest("outputs/*_run_forecasts/stats_model_forecasts_*.xlsx")

    stage_results = [
        _measure(
            "load_order_summary_only_to_sql",
            parquet_cmd=lambda: [
                sys.executable,
                "-m",
                "scripts.sql.load_order_summary_only_to_sql",
                "--run-id",
                args.run_id,
                "--order-parquet-file",
                str(order_parquet),
                "--dry-run",
            ],
            excel_cmd=lambda: [
                sys.executable,
                "-m",
                "scripts.sql.load_order_summary_only_to_sql",
                "--run-id",
                args.run_id,
                "--order-file",
                str(order_excel),
                "--dry-run",
            ],
        ),
        _measure(
            "load_multi_sku_only_to_sql",
            parquet_cmd=lambda: [
                sys.executable,
                "-m",
                "scripts.sql.load_multi_sku_only_to_sql",
                "--model-run-id",
                args.run_id,
                "--multi-parquet-dir",
                str(multi_parquet_dir),
                "--dry-run",
            ],
            excel_cmd=lambda: [
                sys.executable,
                "-m",
                "scripts.sql.load_multi_sku_only_to_sql",
                "--model-run-id",
                args.run_id,
                "--multi-sku-file",
                str(multi_excel),
                "--dry-run",
            ],
        ),
        _measure(
            "load_forecast_only_to_sql",
            parquet_cmd=lambda: [
                sys.executable,
                "-m",
                "scripts.sql.load_forecast_only_to_sql",
                "--run-id",
                args.run_id,
                "--forecast-parquet-file",
                str(forecast_parquet),
                "--target-table",
                "prod",
                "--dry-run",
            ],
            excel_cmd=lambda: [
                sys.executable,
                "-m",
                "scripts.sql.load_forecast_only_to_sql",
                "--run-id",
                args.run_id,
                "--forecast-file",
                str(forecast_excel),
                "--target-table",
                "prod",
                "--dry-run",
            ],
        ),
    ]

    total_parquet = sum(x["parquet_seconds"] for x in stage_results)
    total_excel = sum(x["excel_seconds"] for x in stage_results)
    summary = {
        "generated_at_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "run_id": args.run_id,
        "stages": stage_results,
        "totals": {
            "parquet_seconds": total_parquet,
            "excel_seconds": total_excel,
            "speedup_excel_over_parquet": (total_excel / total_parquet) if total_parquet > 0 else None,
        },
    }
    out_dir = REPO_ROOT / "outputs" / f"{_timestamp()}_phase5_handoff_benchmark"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_file = out_dir / "phase5_handoff_benchmark_summary.json"
    out_file.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Wrote benchmark summary: {out_file}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
