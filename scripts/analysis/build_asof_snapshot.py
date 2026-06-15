"""Build a point-in-time input snapshot for as-of backtest replays.

Produces outputs/backtests/snapshots/<cutoff>/ mirroring the repo data layout:
  data/raw/all_products_actuals_and_bookings.xlsx        (Month <= cutoff)
  data/raw/product_catalog_master.xlsx                   (copied as-is)
  data/raw/sf_product_reference_key.csv                  (copied as-is)
  data/raw/salesforce/Merged Salesforce Pipeline *.xlsx  (Month <= cutoff; empty files skipped)
  data/processed/salesforce/Salesforce Pipeline Monthly Summary.xlsx (Month <= cutoff)
  manifest.json

Notes:
- cutoff = last TRAINING month (inclusive). Stage scripts receive --as-of-month = cutoff+1.
- Actuals are current-restated values truncated by month, not true point-in-time
  values; identical inputs feed every arm, so arm deltas remain fair.
- sarima_order_overrides.xlsx is EXCLUDED by default: the manual overrides were
  authored after these cutoffs, so true PIT replays must not see them. Pass
  --include-overrides to copy it anyway.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SNAPSHOTS_ROOT = REPO_ROOT / "outputs" / "backtests" / "snapshots"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _cutoff_ts(cutoff: str) -> pd.Timestamp:
    return pd.Period(str(cutoff), freq="M").to_timestamp()


def _as_of_month(cutoff: str) -> str:
    return (pd.Period(str(cutoff), freq="M") + 1).strftime("%Y-%m")


def _truncate_excel_by_month(
    source: Path,
    target: Path,
    cutoff_ts: pd.Timestamp,
    month_col: str = "Month",
) -> dict:
    df = pd.read_excel(source)
    rows_in = len(df)
    if month_col not in df.columns:
        raise ValueError(f"{source.name}: expected a '{month_col}' column, found {list(df.columns)}")
    months = pd.to_datetime(df[month_col], errors="coerce")
    out = df[months.notna() & (months <= cutoff_ts)].copy()
    target.parent.mkdir(parents=True, exist_ok=True)
    if out.empty:
        return {
            "source": str(source),
            "rows_in": rows_in,
            "rows_out": 0,
            "max_month": None,
            "written": False,
        }
    out.to_excel(target, index=False, sheet_name="Sheet1")
    max_month = pd.to_datetime(out[month_col], errors="coerce").max()
    return {
        "source": str(source),
        "rows_in": rows_in,
        "rows_out": int(len(out)),
        "max_month": str(max_month.date()) if pd.notna(max_month) else None,
        "written": True,
        "sha256": _sha256(target),
    }


def _copy_as_is(source: Path, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return {"source": str(source), "copied": True, "sha256": _sha256(target)}


def _resolve_source(source_repo: Path, rel_candidates: list[str], name: str) -> Path:
    for rel in rel_candidates:
        candidate = source_repo / rel
        if candidate.exists():
            return candidate
    raise FileNotFoundError(f"Could not find {name} under {source_repo} (tried {rel_candidates})")


def build_snapshot(
    cutoff: str,
    source_repo: Path,
    snapshot_dir: Path,
    include_overrides: bool = False,
) -> dict:
    cutoff_ts = _cutoff_ts(cutoff)
    raw_dir = snapshot_dir / "data" / "raw"
    sf_raw_dir = raw_dir / "salesforce"
    sf_processed_dir = snapshot_dir / "data" / "processed" / "salesforce"
    for d in (raw_dir, sf_raw_dir, sf_processed_dir):
        d.mkdir(parents=True, exist_ok=True)

    artifacts: dict = {}

    actuals_src = _resolve_source(
        source_repo,
        [
            "data/processed/all_products_actuals_and_bookings.xlsx",
            "data/raw/all_products_actuals_and_bookings.xlsx",
            "all_products_actuals_and_bookings.xlsx",
        ],
        "actuals workbook",
    )
    artifacts["all_products_actuals_and_bookings.xlsx"] = _truncate_excel_by_month(
        actuals_src, raw_dir / "all_products_actuals_and_bookings.xlsx", cutoff_ts
    )

    summary_src = _resolve_source(
        source_repo,
        [
            "data/processed/salesforce/Salesforce Pipeline Monthly Summary.xlsx",
            "data/interim/salesforce/Salesforce Pipeline Monthly Summary.xlsx",
            "salesforce_data/Salesforce Pipeline Monthly Summary.xlsx",
        ],
        "Salesforce summary workbook",
    )
    artifacts["Salesforce Pipeline Monthly Summary.xlsx"] = _truncate_excel_by_month(
        summary_src, sf_processed_dir / "Salesforce Pipeline Monthly Summary.xlsx", cutoff_ts
    )

    pipeline_sources = sorted((source_repo / "data" / "raw" / "salesforce").glob("Merged Salesforce Pipeline *.xlsx"))
    if not pipeline_sources:
        pipeline_sources = sorted((source_repo / "salesforce_data").glob("Merged Salesforce Pipeline *.xlsx"))
    for src in pipeline_sources:
        info = _truncate_excel_by_month(src, sf_raw_dir / src.name, cutoff_ts)
        artifacts[src.name] = info
        if not info["written"]:
            print(f"  Skipped {src.name}: no rows at or before {cutoff}.")

    catalog_src = _resolve_source(
        source_repo,
        ["data/raw/product_catalog_master.xlsx", "product_catalog_master.xlsx"],
        "product catalog",
    )
    artifacts["product_catalog_master.xlsx"] = _copy_as_is(
        catalog_src, raw_dir / "product_catalog_master.xlsx"
    )

    sf_ref_src = _resolve_source(
        source_repo,
        [
            "data/raw/sf_product_reference_key.csv",
            "data/raw/salesforce/sf_product_reference_key.csv",
            "sf_product_reference_key.csv",
        ],
        "SF product reference key",
    )
    artifacts["sf_product_reference_key.csv"] = _copy_as_is(
        sf_ref_src, raw_dir / "sf_product_reference_key.csv"
    )

    overrides_src = None
    for rel in (
        "data/processed/sarima_order_overrides.xlsx",
        "data/raw/sarima_order_overrides.xlsx",
        "sarima_order_overrides.xlsx",
    ):
        if (source_repo / rel).exists():
            overrides_src = source_repo / rel
            break
    if include_overrides and overrides_src is not None:
        artifacts["sarima_order_overrides.xlsx"] = _copy_as_is(
            overrides_src, raw_dir / "sarima_order_overrides.xlsx"
        )
    else:
        artifacts["sarima_order_overrides.xlsx"] = {
            "copied": False,
            "reason": "excluded for point-in-time fidelity (overrides postdate cutoff)",
        }

    manifest = {
        "cutoff": cutoff,
        "as_of_month": _as_of_month(cutoff),
        "source_repo": str(source_repo),
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "include_overrides": bool(include_overrides),
        "limitations": [
            "Actuals are current-restated values truncated by month, not true point-in-time.",
            "Single current SF summary file truncated by month, not per-cycle snapshots.",
            "Excel-mode replay skips SQL-only product-transition blending.",
        ],
        "artifacts": artifacts,
    }
    (snapshot_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build a point-in-time backtest input snapshot.")
    parser.add_argument("--cutoff", required=True, help="Last training month YYYY-MM (inclusive).")
    parser.add_argument("--source-repo", default=str(REPO_ROOT), help="Repo to copy input files from.")
    parser.add_argument("--snapshot-dir", default=None, help="Override snapshot output directory.")
    parser.add_argument(
        "--include-overrides",
        action="store_true",
        help="Copy sarima_order_overrides.xlsx into the snapshot (off by default for PIT fidelity).",
    )
    parser.add_argument("--force", action="store_true", help="Rebuild even if the snapshot already exists.")
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    cutoff = str(args.cutoff)
    _cutoff_ts(cutoff)  # validate format early
    snapshot_dir = Path(args.snapshot_dir) if args.snapshot_dir else SNAPSHOTS_ROOT / cutoff
    if (snapshot_dir / "manifest.json").exists() and not args.force:
        print(f"Snapshot already exists: {snapshot_dir} (use --force to rebuild).")
        return 0
    print(f"Building snapshot for cutoff {cutoff} -> {snapshot_dir}")
    manifest = build_snapshot(
        cutoff=cutoff,
        source_repo=Path(args.source_repo).resolve(),
        snapshot_dir=snapshot_dir,
        include_overrides=args.include_overrides,
    )
    print(json.dumps({k: v for k, v in manifest.items() if k != "artifacts"}, indent=2))
    for name, info in manifest["artifacts"].items():
        rows = f"{info.get('rows_out', 'n/a')}/{info.get('rows_in', 'n/a')} rows" if "rows_in" in info else ""
        print(f"  {name}: {'OK' if info.get('written', info.get('copied')) else 'SKIPPED'} {rows}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
