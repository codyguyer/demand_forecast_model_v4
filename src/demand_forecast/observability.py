from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import pandas as pd


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def write_stage_metrics(
    *,
    run_dir: Path,
    stage_name: str,
    runtime_seconds: float,
    metrics: dict[str, Any],
    artifacts: Optional[dict[str, Any]] = None,
) -> Path:
    payload = {
        "stage_name": stage_name,
        "generated_at_utc": _utc_now_iso(),
        "runtime_seconds": float(runtime_seconds),
        "metrics": metrics,
        "artifacts": artifacts or {},
    }
    out_path = run_dir / "stage_metrics.json"
    out_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return out_path


def read_stage_metrics(run_dir: Path) -> dict[str, Any]:
    path = run_dir / "stage_metrics.json"
    if not path.exists():
        raise FileNotFoundError(f"Missing stage metrics artifact: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def build_stage_health_row(run_id: str, stage_payload: dict[str, Any]) -> dict[str, Any]:
    metrics = stage_payload.get("metrics", {})
    generated_at_utc = str(stage_payload.get("generated_at_utc", "") or "")
    run_month = generated_at_utc[:7] if len(generated_at_utc) >= 7 else ""
    run_year = int(run_month.split("-")[0]) if run_month and run_month[:4].isdigit() else None
    sku_total = int(metrics.get("sku_pairs_total", 0) or 0)
    skipped = int(metrics.get("skipped_sku_count", 0) or 0)
    skip_rate = (float(skipped) / float(sku_total)) if sku_total > 0 else 0.0
    return {
        "run_id": run_id,
        "stage_name": stage_payload.get("stage_name", ""),
        "generated_at_utc": generated_at_utc,
        "run_month": run_month,
        "run_year": run_year,
        "runtime_seconds": float(stage_payload.get("runtime_seconds", 0.0) or 0.0),
        "sku_pairs_total": sku_total,
        "skipped_sku_count": skipped,
        "skip_rate": skip_rate,
        "output_rows": int(metrics.get("output_rows", 0) or 0),
        "input_rows": int(metrics.get("input_rows", 0) or 0),
        "row_counts_json": json.dumps(metrics.get("row_counts", {})),
        "skip_reasons_json": json.dumps(metrics.get("skip_reasons", {})),
        "model_family_utilization_json": json.dumps(metrics.get("model_family_utilization", {})),
        # Essbase coverage screen (input_coverage_screen / input_coverage_sql); 0 for other stages.
        "missing_sku_pairs": int(metrics.get("missing_sku_pairs", 0) or 0),
        "stale_targets": int(metrics.get("stale_targets", 0) or 0),
        "coverage_failed_checks": int(metrics.get("coverage_failed_checks", 0) or 0),
        "coverage_warned_checks": int(metrics.get("coverage_warned_checks", 0) or 0),
    }


def evaluate_stage_gates(
    stage_rows: list[dict[str, Any]],
    *,
    max_skip_rate: Optional[float] = None,
    max_runtime_seconds: Optional[float] = None,
    max_missing_sku_pairs: Optional[int] = None,
    max_coverage_failed_checks: Optional[int] = None,
) -> list[dict[str, Any]]:
    breaches: list[dict[str, Any]] = []
    for row in stage_rows:
        stage_name = row["stage_name"]
        missing_pairs = int(row.get("missing_sku_pairs", 0) or 0)
        if max_missing_sku_pairs is not None and missing_pairs > int(max_missing_sku_pairs):
            breaches.append(
                {
                    "stage_name": stage_name,
                    "gate_name": "max_missing_sku_pairs",
                    "actual": missing_pairs,
                    "threshold": int(max_missing_sku_pairs),
                    "message": f"missing_sku_pairs {missing_pairs} exceeded threshold {int(max_missing_sku_pairs)}",
                }
            )
        failed_checks = int(row.get("coverage_failed_checks", 0) or 0)
        if max_coverage_failed_checks is not None and failed_checks > int(max_coverage_failed_checks):
            breaches.append(
                {
                    "stage_name": stage_name,
                    "gate_name": "max_coverage_failed_checks",
                    "actual": failed_checks,
                    "threshold": int(max_coverage_failed_checks),
                    "message": f"coverage_failed_checks {failed_checks} exceeded threshold {int(max_coverage_failed_checks)}",
                }
            )
        if max_skip_rate is not None and float(row["skip_rate"]) > float(max_skip_rate):
            breaches.append(
                {
                    "stage_name": stage_name,
                    "gate_name": "max_skip_rate",
                    "actual": float(row["skip_rate"]),
                    "threshold": float(max_skip_rate),
                    "message": f"skip_rate {row['skip_rate']:.4f} exceeded threshold {max_skip_rate:.4f}",
                }
            )
        if max_runtime_seconds is not None and float(row["runtime_seconds"]) > float(max_runtime_seconds):
            breaches.append(
                {
                    "stage_name": stage_name,
                    "gate_name": "max_stage_runtime_seconds",
                    "actual": float(row["runtime_seconds"]),
                    "threshold": float(max_runtime_seconds),
                    "message": f"runtime_seconds {row['runtime_seconds']:.2f} exceeded threshold {max_runtime_seconds:.2f}",
                }
            )
    return breaches


def write_pipeline_health(
    *,
    output_dir: Path,
    run_id: str,
    stage_rows: list[dict[str, Any]],
    breaches: list[dict[str, Any]],
    gate_policy: str,
) -> tuple[Path, Path]:
    output_dir.mkdir(parents=True, exist_ok=True)
    summary = {
        "run_id": run_id,
        "generated_at_utc": _utc_now_iso(),
        "gate_policy": gate_policy,
        "stage_count": len(stage_rows),
        "gate_breach_count": len(breaches),
        "gate_breaches": breaches,
        "stages": stage_rows,
    }
    json_path = output_dir / "health_summary.json"
    json_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    csv_path = output_dir / "health_stage_table.csv"
    pd.DataFrame(stage_rows).to_csv(csv_path, index=False)
    return json_path, csv_path
