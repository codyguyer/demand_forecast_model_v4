"""Strict parity check between two as-of backtest cells (serial vs parallel).

Compares multi_sku_engine.xlsx (every sheet) and forecast_library.parquet
positionally: identical row order is part of the contract (the parallel Stage 2
merges worker results in idx order), so any reordering, row-count change, or
float drift > tolerance is a parity violation.

Usage:
  python -m scripts.analysis.run_stage2_parity_check ^
      --cell-a outputs/backtests/parity_serial/2025-05 ^
      --cell-b outputs/backtests/parity_parallel/2025-05
Exit code 0 = parity, 1 = violations found.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

FLOAT_TOL = 1e-6


def _compare_frames(name: str, da: pd.DataFrame, db: pd.DataFrame) -> dict:
    issues: list[str] = []
    result = {
        "name": name,
        "rows_a": int(len(da)),
        "rows_b": int(len(db)),
        "cols_a": int(da.shape[1]),
        "cols_b": int(db.shape[1]),
        "float_max_abs_diff": 0.0,
        "float_mismatch_cells": 0,
        "exact_mismatch_cells": 0,
        "issues": issues,
    }
    if list(da.columns) != list(db.columns):
        issues.append(f"column sets differ: {sorted(set(da.columns) ^ set(db.columns))}")
        return result
    if len(da) != len(db):
        issues.append(f"row counts differ: {len(da)} vs {len(db)}")
        return result
    for col in da.columns:
        sa = da[col].reset_index(drop=True)
        sb = db[col].reset_index(drop=True)
        both_bool = pd.api.types.is_bool_dtype(sa.dtype) and pd.api.types.is_bool_dtype(sb.dtype)
        both_numeric = (
            not both_bool
            and pd.api.types.is_numeric_dtype(sa.dtype)
            and pd.api.types.is_numeric_dtype(sb.dtype)
        )
        if both_numeric:
            fa = pd.to_numeric(sa, errors="coerce")
            fb = pd.to_numeric(sb, errors="coerce")
            nan_mismatch = int((fa.isna() != fb.isna()).sum())
            if nan_mismatch:
                result["exact_mismatch_cells"] += nan_mismatch
                issues.append(f"{col}: {nan_mismatch} NaN-placement mismatches")
            diff = (fa - fb).abs()
            max_diff = float(diff.max(skipna=True) or 0.0)
            result["float_max_abs_diff"] = max(result["float_max_abs_diff"], max_diff)
            over = int((diff.fillna(0.0) > FLOAT_TOL).sum())
            if over:
                result["float_mismatch_cells"] += over
                issues.append(f"{col}: {over} cells differ > {FLOAT_TOL} (max {max_diff:.3e})")
        else:
            mism = int((sa.fillna("<NA>").astype(str) != sb.fillna("<NA>").astype(str)).sum())
            if mism:
                result["exact_mismatch_cells"] += mism
                issues.append(f"{col}: {mism} exact mismatches")
    return result


def compare_cells(cell_a: Path, cell_b: Path) -> dict:
    reports = []

    wb_a = cell_a / "multi_sku_engine.xlsx"
    wb_b = cell_b / "multi_sku_engine.xlsx"
    sheets_a = pd.read_excel(wb_a, sheet_name=None)
    sheets_b = pd.read_excel(wb_b, sheet_name=None)
    if set(sheets_a) != set(sheets_b):
        reports.append({
            "name": "multi_sku_engine.xlsx",
            "issues": [f"sheet sets differ: {sorted(set(sheets_a) ^ set(sheets_b))}"],
        })
    for sheet in sorted(set(sheets_a) & set(sheets_b)):
        reports.append(_compare_frames(f"multi_sku_engine.xlsx::{sheet}", sheets_a[sheet], sheets_b[sheet]))

    pq_a = pd.read_parquet(cell_a / "forecast_library.parquet")
    pq_b = pd.read_parquet(cell_b / "forecast_library.parquet")
    drop = [c for c in ("run_id",) if c in pq_a.columns and c in pq_b.columns]
    reports.append(
        _compare_frames(
            "forecast_library.parquet",
            pq_a.drop(columns=drop),
            pq_b.drop(columns=drop),
        )
    )

    violations = [r for r in reports if r.get("issues")]
    return {
        "cell_a": str(cell_a),
        "cell_b": str(cell_b),
        "float_tolerance": FLOAT_TOL,
        "sheets_compared": len(reports),
        "violations": len(violations),
        "reports": reports,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Strict stage-2/3 output parity check.")
    parser.add_argument("--cell-a", required=True)
    parser.add_argument("--cell-b", required=True)
    parser.add_argument("--output", default=None, help="Optional JSON report path.")
    args = parser.parse_args()

    summary = compare_cells(Path(args.cell_a), Path(args.cell_b))
    if args.output:
        Path(args.output).parent.mkdir(parents=True, exist_ok=True)
        Path(args.output).write_text(json.dumps(summary, indent=2), encoding="utf-8")

    for r in summary["reports"]:
        status = "OK" if not r.get("issues") else "VIOLATION"
        max_diff = r.get("float_max_abs_diff", 0.0)
        print(f"[{status}] {r['name']}: rows {r.get('rows_a')}=={r.get('rows_b')}, max float diff {max_diff:.3e}")
        for issue in r.get("issues", []):
            print(f"          - {issue}")

    if summary["violations"]:
        print(f"\nPARITY FAILED: {summary['violations']} artifact(s) with violations.")
        return 1
    print("\nPARITY OK: all compared artifacts identical within tolerance.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
