from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.phase4_parallel_benchmark import _compare_multi_outputs


def _timestamp_slug() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _git_top_level(repo_path: Path) -> Path:
    out = subprocess.check_output(
        ["git", "-C", str(repo_path), "rev-parse", "--show-toplevel"],
        text=True,
    ).strip()
    return Path(out)


def _create_disposable_worktree(repo_path: Path, label: str) -> Path:
    top = _git_top_level(repo_path)
    target = Path(tempfile.mkdtemp(prefix=f"stage23_{label}_"))
    subprocess.run(
        ["git", "-C", str(top), "worktree", "add", "--detach", str(target), "HEAD"],
        check=True,
    )
    return target


def _cleanup_worktree(repo_path: Path, worktree_path: Path) -> None:
    top = _git_top_level(repo_path)
    subprocess.run(
        ["git", "-C", str(top), "worktree", "remove", "--force", str(worktree_path)],
        check=True,
    )


def _copy_snapshot_inputs(snapshot_dir: Path, target_repo: Path) -> None:
    raw_dir = target_repo / "data" / "raw"
    processed_dir = target_repo / "data" / "processed"
    salesforce_dir = processed_dir / "salesforce"
    raw_dir.mkdir(parents=True, exist_ok=True)
    processed_dir.mkdir(parents=True, exist_ok=True)
    salesforce_dir.mkdir(parents=True, exist_ok=True)

    shutil.copy2(snapshot_dir / "all_products_actuals_and_bookings.xlsx", raw_dir / "all_products_actuals_and_bookings.xlsx")
    shutil.copy2(snapshot_dir / "order_search_summary.xlsx", processed_dir / "order_search_summary.xlsx")
    summary_src = snapshot_dir / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx"
    shutil.copy2(summary_src, salesforce_dir / "Salesforce Pipeline Monthly Summary.xlsx")
    catalog_src = snapshot_dir / "product_catalog_master.xlsx"
    if catalog_src.exists():
        shutil.copy2(catalog_src, raw_dir / "product_catalog_master.xlsx")


def _run_stage(repo: Path, stage: str, sku_pairs: str, max_workers: int) -> None:
    module_map = {
        "run_multi_sku_engine": "scripts.forecast.run_multi_sku_engine",
        "run_forecasts": "scripts.forecast.run_forecasts",
    }
    cmd = [
        sys.executable,
        "-m",
        module_map[stage],
        "--data-source",
        "excel",
        "--fallback-policy",
        "never",
        "--write-mode",
        "both",
        "--sku-pairs",
        sku_pairs,
        "--max-workers",
        str(max_workers),
    ]
    subprocess.run(cmd, cwd=repo, check=True)


def _latest_stage_dir(repo: Path, stage: str) -> Path:
    matches = sorted((repo / "outputs").glob(f"*_{stage}"))
    if not matches:
        raise FileNotFoundError(f"No outputs found for stage {stage} in {repo}")
    return matches[-1]


def _resolve_stage23_outputs(multi_dir: Path, forecast_dir: Path) -> dict[str, Path]:
    multi_workbook = multi_dir / "multi_sku_engine.xlsx"
    forecast_parquet = forecast_dir / "forecast_library.parquet"
    if not multi_workbook.exists():
        raise FileNotFoundError(f"Missing multi-sku workbook: {multi_workbook}")
    if not forecast_parquet.exists():
        raise FileNotFoundError(f"Missing forecast parquet: {forecast_parquet}")
    return {
        "multi_workbook": multi_workbook,
        "forecast_parquet": forecast_parquet,
    }


def _build_forecast_diff(prod_forecasts: pd.DataFrame, fix_forecasts: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, object]]:
    prod = prod_forecasts.rename(
        columns={
            "model_type": "model_type_prod",
            "forecast_value": "forecast_value_prod",
            "recommended_model": "recommended_model_prod",
            "model_status": "model_status_prod",
        }
    )
    fix = fix_forecasts.rename(
        columns={
            "model_type": "model_type_fix",
            "forecast_value": "forecast_value_fix",
            "recommended_model": "recommended_model_fix",
            "model_status": "model_status_fix",
        }
    )
    merged = prod.merge(fix, on=["product_id", "bu_id", "forecast_month"], how="outer", indicator=True)
    merged["model_type"] = merged["model_type_fix"].combine_first(merged["model_type_prod"])
    merged["forecast_abs_diff"] = (
        pd.to_numeric(merged["forecast_value_fix"], errors="coerce")
        - pd.to_numeric(merged["forecast_value_prod"], errors="coerce")
    ).abs()
    raw_delta = pd.to_numeric(merged["forecast_value_fix"], errors="coerce") - pd.to_numeric(
        merged["forecast_value_prod"], errors="coerce"
    )
    baseline = pd.to_numeric(merged["forecast_value_prod"], errors="coerce")
    merged["forecast_pct_diff"] = raw_delta / baseline.where(baseline != 0)
    merged = merged[
        [
            "product_id",
            "bu_id",
            "forecast_month",
            "model_type",
            "forecast_value_prod",
            "forecast_value_fix",
            "forecast_abs_diff",
            "forecast_pct_diff",
            "recommended_model_prod",
            "recommended_model_fix",
            "model_status_prod",
            "model_status_fix",
        ]
    ].sort_values(["product_id", "bu_id", "forecast_month"]).reset_index(drop=True)

    rollup = (
        merged.groupby(["product_id", "bu_id"], dropna=False)
        .agg(
            forecast_value_prod=("forecast_value_prod", "sum"),
            forecast_value_fix=("forecast_value_fix", "sum"),
            forecast_abs_diff=("forecast_abs_diff", "sum"),
        )
        .reset_index()
    )
    rollup["forecast_pct_diff"] = (
        rollup["forecast_value_fix"] - rollup["forecast_value_prod"]
    ) / rollup["forecast_value_prod"].where(rollup["forecast_value_prod"] != 0)

    summary = {
        "rows_compared": int(len(merged)),
        "sku_count": int(rollup.shape[0]),
        "total_forecast_prod": float(pd.to_numeric(merged["forecast_value_prod"], errors="coerce").sum()),
        "total_forecast_fix": float(pd.to_numeric(merged["forecast_value_fix"], errors="coerce").sum()),
        "sum_abs_diff": float(pd.to_numeric(merged["forecast_abs_diff"], errors="coerce").sum()),
    }
    return merged, rollup, summary


def _build_model_switches(prod_rec: pd.DataFrame, fix_rec: pd.DataFrame) -> pd.DataFrame:
    prod = prod_rec.rename(
        columns={
            "Product": "product_id",
            "Division": "bu_id",
            "Recommended_Model": "recommended_model_prod",
        }
    )
    fix = fix_rec.rename(
        columns={
            "Product": "product_id",
            "Division": "bu_id",
            "Recommended_Model": "recommended_model_fix",
        }
    )
    merged = prod.merge(fix, on=["product_id", "bu_id"], how="outer")
    switches = merged[
        merged["recommended_model_prod"].fillna("").astype(str)
        != merged["recommended_model_fix"].fillna("").astype(str)
    ].copy()
    return switches.sort_values(["product_id", "bu_id"]).reset_index(drop=True)


def _read_recommended_models(multi_workbook: Path) -> pd.DataFrame:
    return pd.read_excel(multi_workbook, sheet_name="recommended_model_summary")


def _read_forecast_parquet(forecast_parquet: Path) -> pd.DataFrame:
    df = pd.read_parquet(forecast_parquet)
    df["forecast_month"] = pd.to_datetime(df["forecast_month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    return df


def _compare_stage23_outputs(
    *,
    prod_multi: Path,
    fix_multi: Path,
    prod_forecast: Path,
    fix_forecast: Path,
    output_dir: Path,
    metadata: dict[str, object],
) -> dict[str, object]:
    output_dir.mkdir(parents=True, exist_ok=True)
    multi_compare = _compare_multi_outputs(prod_multi, fix_multi)
    (output_dir / "multi_sku_compare.json").write_text(json.dumps(multi_compare, indent=2), encoding="utf-8")

    diff_df, rollup_df, forecast_summary = _build_forecast_diff(
        _read_forecast_parquet(prod_forecast),
        _read_forecast_parquet(fix_forecast),
    )
    diff_df.to_csv(output_dir / "forecast_value_diffs.csv", index=False)
    rollup_df.to_csv(output_dir / "sku_rollup_diffs.csv", index=False)

    switches = _build_model_switches(
        _read_recommended_models(prod_multi),
        _read_recommended_models(fix_multi),
    )
    switches.to_csv(output_dir / "model_switches.csv", index=False)

    summary_payload = {
        **forecast_summary,
        "model_switch_count": int(len(switches)),
        "metadata": metadata,
    }
    (output_dir / "forecast_compare_summary.json").write_text(
        json.dumps(summary_payload, indent=2, default=str),
        encoding="utf-8",
    )
    return summary_payload


def _run_stage23_compare(
    *,
    prod_repo: Path,
    candidate_repo: Path,
    snapshot_dir: Path,
    output_dir: Path,
    sku_pairs: str,
    max_workers: int,
) -> dict[str, object]:
    prod_env = _create_disposable_worktree(prod_repo, "prod")
    fix_env = _create_disposable_worktree(candidate_repo, "fix")
    try:
        _copy_snapshot_inputs(snapshot_dir, prod_env)
        _copy_snapshot_inputs(snapshot_dir, fix_env)

        _run_stage(prod_env, "run_multi_sku_engine", sku_pairs, max_workers)
        prod_multi_dir = _latest_stage_dir(prod_env, "run_multi_sku_engine")
        _run_stage(prod_env, "run_forecasts", sku_pairs, max_workers)
        prod_forecast_dir = _latest_stage_dir(prod_env, "run_forecasts")

        _run_stage(fix_env, "run_multi_sku_engine", sku_pairs, max_workers)
        fix_multi_dir = _latest_stage_dir(fix_env, "run_multi_sku_engine")
        _run_stage(fix_env, "run_forecasts", sku_pairs, max_workers)
        fix_forecast_dir = _latest_stage_dir(fix_env, "run_forecasts")

        prod_outputs = _resolve_stage23_outputs(prod_multi_dir, prod_forecast_dir)
        fix_outputs = _resolve_stage23_outputs(fix_multi_dir, fix_forecast_dir)

        metadata = {
            "created_utc": datetime.now(timezone.utc).isoformat(),
            "sku_pairs": sku_pairs,
            "max_workers": max_workers,
            "prod_repo": str(prod_repo),
            "candidate_repo": str(candidate_repo),
            "snapshot_dir": str(snapshot_dir),
        }
        _compare_stage23_outputs(
            prod_multi=prod_outputs["multi_workbook"],
            fix_multi=fix_outputs["multi_workbook"],
            prod_forecast=prod_outputs["forecast_parquet"],
            fix_forecast=fix_outputs["forecast_parquet"],
            output_dir=output_dir,
            metadata=metadata,
        )
        (output_dir / "comparison_manifest.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
        return metadata
    finally:
        _cleanup_worktree(prod_repo, prod_env)
        _cleanup_worktree(candidate_repo, fix_env)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run stage-2/stage-3 side-by-side forecast comparison.")
    parser.add_argument("--prod-repo", required=True)
    parser.add_argument("--candidate-repo", required=True)
    parser.add_argument("--snapshot-dir", required=True)
    parser.add_argument("--sku-pairs", required=True)
    parser.add_argument("--max-workers", type=int, default=1)
    parser.add_argument("--output-dir", default=None)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    output_dir = (
        Path(args.output_dir).resolve()
        if args.output_dir
        else REPO_ROOT / "outputs" / "compare_runs" / f"{_timestamp_slug()}_prod_vs_remediation_stage23"
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = _run_stage23_compare(
        prod_repo=Path(args.prod_repo).resolve(),
        candidate_repo=Path(args.candidate_repo).resolve(),
        snapshot_dir=Path(args.snapshot_dir).resolve(),
        output_dir=output_dir,
        sku_pairs=args.sku_pairs,
        max_workers=args.max_workers,
    )
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
