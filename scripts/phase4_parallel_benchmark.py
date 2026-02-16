from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np
import pandas as pd

from src.demand_forecast.runtime_paths import create_run_dir, resolve_input_file


REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class StageSpec:
    stage: str
    module: str
    args_builder: Callable[[str, int, int], list[str]]
    output_resolver: Callable[[Path], Path]
    comparator: Callable[[Path, Path], dict]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Benchmark single-worker vs multi-worker parity/runtime for Phase 4."
    )
    parser.add_argument("--data-source", choices=["excel", "sql", "auto"], default="excel")
    parser.add_argument("--fallback-policy", choices=["never", "manual", "auto"], default="never")
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument("--medium-skus", type=int, default=30)
    parser.add_argument("--large-skus", type=int, default=90)
    parser.add_argument(
        "--stages",
        default="order_selector,run_multi_sku_engine,run_forecasts",
        help="Comma-separated stages to benchmark.",
    )
    parser.add_argument("--tolerance", type=float, default=1e-6)
    return parser.parse_args()


def _sku_pairs(count: int) -> str:
    path = resolve_input_file("all_products_actuals_and_bookings.xlsx")
    df = pd.read_excel(path, usecols=["Product", "Division"])
    keys = (
        df.assign(Product=df["Product"].astype(str), Division=df["Division"].astype(str))
        .drop_duplicates()
        .sort_values(["Product", "Division"])
        .head(count)
    )
    return ",".join(f"{r.Product}:{r.Division}" for r in keys.itertuples(index=False))


def _latest_new_run_dir(before: set[Path], pattern: str) -> Path:
    after = set(REPO_ROOT.glob(pattern))
    created = sorted(after - before)
    if not created:
        raise FileNotFoundError(f"No new run dir matched pattern {pattern}")
    return created[-1]


def _run_stage(module: str, args: list[str], stage: str) -> tuple[float, Path]:
    pattern = f"outputs/*_{stage}"
    before = set(REPO_ROOT.glob(pattern))
    cmd = [sys.executable, "-m", module, *args]
    t0 = time.perf_counter()
    subprocess.run(cmd, cwd=REPO_ROOT, check=True)
    elapsed = time.perf_counter() - t0
    run_dir = _latest_new_run_dir(before, pattern)
    return elapsed, run_dir


def _resolve_forecast_output(run_dir: Path) -> Path:
    files = sorted(run_dir.glob("stats_model_forecasts_*.xlsx"))
    if not files:
        raise FileNotFoundError(f"No stats_model_forecasts_*.xlsx found in {run_dir}")
    return files[-1]


def _compare_order_outputs(a: Path, b: Path) -> dict:
    keys = ["Product", "Division"]
    cols = [
        "Status",
        "Chosen_Order",
        "Chosen_Seasonal_Order",
        "Chosen_ROCV_MAE",
        "Chosen_InSample_MAE",
        "Chosen_Holdout_MAE",
    ]
    return _compare_tabular_excel(a, b, sheet_name=0, keys=keys, cols=cols)


def _compare_multi_outputs(a: Path, b: Path) -> dict:
    model_cmp = _compare_tabular_excel(
        a,
        b,
        sheet_name="Model_Summary",
        keys=["Product", "Division"],
        cols=["Chosen_Model", "Chosen_MAE", "Chosen_RMSE", "Chosen_ROCV_MAE"],
    )
    rec_cmp = _compare_tabular_excel(
        a,
        b,
        sheet_name="recommended_model_summary",
        keys=["Product", "Division"],
        cols=["Recommended_Model", "Reason"],
    )
    return {"model_summary": model_cmp, "recommended_model_summary": rec_cmp}


def _compare_forecast_outputs(a: Path, b: Path) -> dict:
    return _compare_tabular_excel(
        a,
        b,
        sheet_name="Forecast_Library",
        keys=["product_bu_forecast_month_model_type"],
        cols=["forecast_value", "model_status", "model_status_reason", "recommended_model"],
    )


def _compare_tabular_excel(
    a: Path,
    b: Path,
    *,
    sheet_name: str | int,
    keys: list[str],
    cols: list[str],
) -> dict:
    da = pd.read_excel(a, sheet_name=sheet_name)
    db = pd.read_excel(b, sheet_name=sheet_name)
    for key in keys:
        if key not in da.columns or key not in db.columns:
            return {"error": f"Missing key column {key}", "rows_a": len(da), "rows_b": len(db)}
    join_cols = [c for c in cols if c in da.columns and c in db.columns]
    ma = da[keys + join_cols].copy()
    mb = db[keys + join_cols].copy()
    merged = ma.merge(mb, on=keys, how="outer", suffixes=("_a", "_b"), indicator=True)
    key_mismatch = int((merged["_merge"] != "both").sum())
    compared = merged[merged["_merge"] == "both"].copy()
    exact_mismatch = 0
    float_max_abs = 0.0
    float_mismatch = 0
    for col in join_cols:
        ca = f"{col}_a"
        cb = f"{col}_b"
        sa = compared[ca]
        sb = compared[cb]
        if np.issubdtype(sa.dtype, np.number) or np.issubdtype(sb.dtype, np.number):
            sa_num = pd.to_numeric(sa, errors="coerce")
            sb_num = pd.to_numeric(sb, errors="coerce")
            diff = (sa_num - sb_num).abs()
            float_max_abs = max(float_max_abs, float(diff.max(skipna=True) or 0.0))
            float_mismatch += int((diff.fillna(0.0) > 1e-6).sum())
        else:
            exact_mismatch += int((sa.fillna("<NA>").astype(str) != sb.fillna("<NA>").astype(str)).sum())
    return {
        "rows_a": len(da),
        "rows_b": len(db),
        "joined_rows": len(compared),
        "key_mismatch_rows": key_mismatch,
        "exact_mismatch_cells": exact_mismatch,
        "float_mismatch_cells_over_1e-6": float_mismatch,
        "float_max_abs_diff": float_max_abs,
    }


def _stage_specs(args: argparse.Namespace) -> dict[str, StageSpec]:
    common = ["--data-source", args.data_source, "--fallback-policy", args.fallback_policy, "--write-mode", "db"]
    return {
        "order_selector": StageSpec(
            stage="run_order_selector",
            module="scripts.forecast.run_order_selector",
            args_builder=lambda sku_pairs, workers, _: [*common, "--sku-pairs", sku_pairs, "--max-workers", str(workers)],
            output_resolver=lambda run_dir: run_dir / "order_search_summary.xlsx",
            comparator=_compare_order_outputs,
        ),
        "run_multi_sku_engine": StageSpec(
            stage="run_multi_sku_engine",
            module="scripts.forecast.run_multi_sku_engine",
            args_builder=lambda sku_pairs, workers, cohort_size: [
                *common,
                "--sku-pairs",
                sku_pairs,
                "--max-workers",
                str(workers),
                "--model-run-id",
                f"BENCH_{cohort_size}",
            ],
            output_resolver=lambda run_dir: run_dir / "multi_sku_engine.xlsx",
            comparator=_compare_multi_outputs,
        ),
        "run_forecasts": StageSpec(
            stage="run_forecasts",
            module="scripts.forecast.run_forecasts",
            args_builder=lambda sku_pairs, workers, cohort_size: [
                *common,
                "--sku-pairs",
                sku_pairs,
                "--max-workers",
                str(workers),
                "--model-run-id",
                f"BENCH_{cohort_size}",
            ],
            output_resolver=_resolve_forecast_output,
            comparator=_compare_forecast_outputs,
        ),
    }


def main() -> int:
    args = _parse_args()
    selected = [s.strip() for s in args.stages.split(",") if s.strip()]
    specs = _stage_specs(args)
    for stage in selected:
        if stage not in specs:
            raise ValueError(f"Unknown stage '{stage}'. Supported: {sorted(specs)}")

    run_dir = create_run_dir("phase4_parallel_benchmark")
    cohorts = [("medium", args.medium_skus), ("large", args.large_skus)]
    summary: dict[str, dict] = {"config": vars(args), "results": {}}

    for cohort_name, cohort_size in cohorts:
        sku_pairs = _sku_pairs(cohort_size)
        summary["results"][cohort_name] = {"sku_count": cohort_size, "stages": {}}
        for stage_name in selected:
            spec = specs[stage_name]
            serial_args = spec.args_builder(sku_pairs, 1, cohort_size)
            parallel_args = spec.args_builder(sku_pairs, args.max_workers, cohort_size)

            serial_time, serial_run = _run_stage(spec.module, serial_args, spec.stage)
            parallel_time, parallel_run = _run_stage(spec.module, parallel_args, spec.stage)

            serial_out = spec.output_resolver(serial_run)
            parallel_out = spec.output_resolver(parallel_run)
            cmp = spec.comparator(serial_out, parallel_out)
            speedup = (serial_time / parallel_time) if parallel_time > 0 else None
            summary["results"][cohort_name]["stages"][stage_name] = {
                "serial_seconds": serial_time,
                "parallel_seconds": parallel_time,
                "speedup_x": speedup,
                "serial_run_dir": str(serial_run),
                "parallel_run_dir": str(parallel_run),
                "serial_output": str(serial_out),
                "parallel_output": str(parallel_out),
                "parity": cmp,
            }

    out_json = run_dir / "phase4_parallel_benchmark_summary.json"
    out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"Summary written to: {out_json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
