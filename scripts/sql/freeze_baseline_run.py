import argparse
import hashlib
import json
import os
import platform
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

from src.demand_forecast.config import load_app_config
from src.demand_forecast.runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_input_file,
    resolve_optional_input_file,
)

BASE_DIR = Path(__file__).resolve().parents[2]
APP_CONFIG = load_app_config()
DEFAULT_MANIFEST = BASE_DIR / APP_CONFIG.paths.data_processed / "baseline_run_manifest.json"

REQUIRED_INPUTS = [
    "all_products_actuals_and_bookings.xlsx",
    "product_catalog_master.xlsx",
    "order_search_summary.xlsx",
    "multi_sku_engine.xlsx",
]

OPTIONAL_INPUTS = [
    "sarima_order_overrides.xlsx",
    "sf_product_reference_key.csv",
    "data/processed/salesforce/Salesforce Pipeline Monthly Summary.xlsx",
    "data/interim/salesforce/Salesforce Pipeline Monthly Summary.xlsx",
]

OUTPUT_PATTERNS = [
    "stats_model_forecasts_*.xlsx",
    "compiled_stats_model_forecasts_*.xlsx",
    "all_products_actuals_and_bookings_revised.xlsx",
    "skipped_products.csv",
]

PIPELINE_GLOB = "data/raw/salesforce/Merged Salesforce Pipeline *.xlsx"


def resolve_optional_manifest_path(rel: str) -> Optional[Path]:
    direct = (BASE_DIR / rel).resolve()
    if direct.exists():
        return direct
    found = resolve_optional_input_file(rel)
    if found is not None and found.exists():
        return found
    return None


def sha256_file(path: Path, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def to_iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def file_entry(path: Path) -> Dict[str, object]:
    return {
        "path": str(path.relative_to(BASE_DIR)),
        "size_bytes": path.stat().st_size,
        "modified_utc": to_iso_utc(path.stat().st_mtime),
        "sha256": sha256_file(path),
    }


def latest_match(pattern: str) -> Optional[Path]:
    processed_dir = BASE_DIR / APP_CONFIG.paths.data_processed.replace("/", os.sep)
    matches = sorted(processed_dir.glob(pattern)) + sorted(BASE_DIR.glob(pattern))
    if not matches:
        return None
    return max(matches, key=lambda p: p.stat().st_mtime)


def count_excel_rows(path: Path, max_sheets: int = 6) -> Dict[str, int]:
    profile: Dict[str, int] = {}
    xls = pd.ExcelFile(path)
    for sheet in xls.sheet_names[:max_sheets]:
        try:
            profile[sheet] = int(len(pd.read_excel(path, sheet_name=sheet)))
        except Exception:
            profile[sheet] = -1
    return profile


def count_csv_rows(path: Path) -> int:
    try:
        return int(len(pd.read_csv(path)))
    except Exception:
        return -1


def detect_git_commit() -> Optional[str]:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=BASE_DIR,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or None
    except Exception:
        return None


def extract_stats_metadata(stats_file: Optional[Path]) -> Dict[str, object]:
    if not stats_file or not stats_file.exists():
        return {}

    try:
        df = pd.read_excel(stats_file, sheet_name="Forecast_Library")
    except Exception:
        return {"stats_file_error": "Could not read Forecast_Library sheet."}

    run_ids = sorted({str(x).strip() for x in df.get("run_id", []) if str(x).strip() and str(x) != "nan"})
    df_month = pd.to_datetime(df.get("forecast_month"), errors="coerce")
    product_col = df.get("product_id")
    bu_col = df.get("bu_id")

    sku_pairs = set()
    if product_col is not None and bu_col is not None:
        tmp = pd.DataFrame({"product_id": product_col, "bu_id": bu_col}).dropna()
        sku_pairs = {
            (str(r["product_id"]).strip(), str(r["bu_id"]).strip())
            for _, r in tmp.iterrows()
            if str(r["product_id"]).strip() and str(r["bu_id"]).strip()
        }

    return {
        "rows_forecast_library": int(len(df)),
        "unique_run_ids": run_ids,
        "unique_product_bu_pairs": int(len(sku_pairs)),
        "forecast_month_min": None if df_month.isna().all() else str(df_month.min().date()),
        "forecast_month_max": None if df_month.isna().all() else str(df_month.max().date()),
    }


def extract_workbook_row_count(path: Path, sheet_name: str) -> int:
    try:
        return int(len(pd.read_excel(path, sheet_name=sheet_name)))
    except Exception:
        return -1


def compute_coverage_summary() -> Dict[str, int]:
    order_file = resolve_optional_input_file("order_search_summary.xlsx")
    multi_file = resolve_optional_input_file("multi_sku_engine.xlsx")
    stats_file = latest_match("stats_model_forecasts_*.xlsx")
    compiled_file = latest_match("compiled_stats_model_forecasts_*.xlsx")

    return {
        "order_search_rows": extract_workbook_row_count(order_file, 0) if order_file and order_file.exists() else -1,
        "multi_model_summary_rows": extract_workbook_row_count(multi_file, "Model_Summary")
        if multi_file and multi_file.exists()
        else -1,
        "multi_recommended_rows": extract_workbook_row_count(multi_file, "recommended_model_summary")
        if multi_file and multi_file.exists()
        else -1,
        "multi_rankings_rows": extract_workbook_row_count(multi_file, "Model_Rankings")
        if multi_file and multi_file.exists()
        else -1,
        "stats_forecast_library_rows": extract_workbook_row_count(stats_file, "Forecast_Library")
        if stats_file and stats_file.exists()
        else -1,
        "compiled_forecast_library_rows": extract_workbook_row_count(compiled_file, "Forecast_Library")
        if compiled_file and compiled_file.exists()
        else -1,
    }


def extract_actuals_metadata(actuals_file: Path) -> Dict[str, object]:
    try:
        df = pd.read_excel(actuals_file)
    except Exception:
        return {"actuals_file_error": "Could not read workbook."}

    month = pd.to_datetime(df.get("Month"), errors="coerce")
    keys = pd.DataFrame(
        {
            "Product": df.get("Product"),
            "Division": df.get("Division"),
            "Month": month,
        }
    )
    keys = keys.dropna()
    unique_key_count = int(keys.drop_duplicates().shape[0])

    return {
        "rows": int(len(df)),
        "unique_product_division_month_keys": unique_key_count,
        "month_min": None if month.isna().all() else str(month.min().date()),
        "month_max": None if month.isna().all() else str(month.max().date()),
    }


def gather_files(
    required: List[str],
    optional: List[str],
    outputs: List[str],
    stats_file: Optional[Path],
    compiled_file: Optional[Path],
) -> Tuple[List[Path], List[Path], List[Path], List[Path], List[str]]:
    errors: List[str] = []

    req_paths = []
    for rel in required:
        try:
            req_paths.append(resolve_input_file(rel))
        except FileNotFoundError:
            req_paths.append(BASE_DIR / rel)
    missing_required = [p for p in req_paths if not p.exists()]
    if missing_required:
        errors.extend([f"Missing required file: {p}" for p in missing_required])

    optional_present: List[Path] = []
    for rel in optional:
        found = resolve_optional_manifest_path(rel)
        if found is not None:
            optional_present.append(found)

    output_files: List[Path] = []
    for pat in outputs:
        m = latest_match(pat)
        if m:
            output_files.append(m)

    if stats_file and stats_file.exists():
        output_files.append(stats_file)
    if compiled_file and compiled_file.exists():
        output_files.append(compiled_file)

    pipeline_files = sorted(BASE_DIR.glob(PIPELINE_GLOB))
    return req_paths, optional_present, output_files, pipeline_files, errors


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Freeze baseline forecast run inputs/outputs into a manifest.")
    ap.add_argument("--manifest-out", default=str(DEFAULT_MANIFEST))
    ap.add_argument("--stats-file", default=None, help="Optional explicit stats workbook path.")
    ap.add_argument("--compiled-file", default=None, help="Optional explicit compiled workbook path.")
    ap.add_argument("--label", default="baseline_excel_run", help="Run label for traceability.")
    ap.add_argument("--notes", default="", help="Optional notes for this baseline.")
    ap.add_argument("--strict", action="store_true", help="Fail if optional inputs are missing.")
    ap.add_argument(
        "--min-recommended-rows",
        type=int,
        default=0,
        help="Fail if recommended_model_summary row count is lower than this.",
    )
    ap.add_argument(
        "--min-order-rows",
        type=int,
        default=0,
        help="Fail if order_search_summary row count is lower than this.",
    )
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    run_dir = create_run_dir("freeze_baseline_run")
    manifest_out = Path(args.manifest_out)
    if not manifest_out.is_absolute():
        manifest_out = (BASE_DIR / manifest_out).resolve()

    stats_file = Path(args.stats_file).resolve() if args.stats_file else latest_match("stats_model_forecasts_*.xlsx")
    compiled_file = (
        Path(args.compiled_file).resolve()
        if args.compiled_file
        else latest_match("compiled_stats_model_forecasts_*.xlsx")
    )
    processed_dir = BASE_DIR / APP_CONFIG.paths.data_processed.replace("/", os.sep)
    if stats_file is None:
        candidates = sorted(processed_dir.glob("stats_model_forecasts_*.xlsx"))
        if candidates:
            stats_file = candidates[-1]
    if compiled_file is None:
        candidates = sorted(processed_dir.glob("compiled_stats_model_forecasts_*.xlsx"))
        if candidates:
            compiled_file = candidates[-1]

    req_paths, optional_present, output_files, pipeline_files, errors = gather_files(
        REQUIRED_INPUTS,
        OPTIONAL_INPUTS,
        OUTPUT_PATTERNS,
        stats_file,
        compiled_file,
    )
    missing_optional = [rel for rel in OPTIONAL_INPUTS if resolve_optional_manifest_path(rel) is None]
    if args.strict and missing_optional:
        errors.extend([f"Missing optional (strict mode): {p}" for p in missing_optional])

    if errors:
        for err in errors:
            print(err)
        return 1

    required_entries = [file_entry(p) for p in req_paths]
    optional_entries = [file_entry(p) for p in optional_present]
    output_entries = [file_entry(p) for p in sorted(set(output_files), key=lambda x: str(x))]
    pipeline_entries = [file_entry(p) for p in pipeline_files]

    file_profiles: Dict[str, object] = {}
    for entry in required_entries + optional_entries + output_entries:
        p = BASE_DIR / entry["path"]
        if p.suffix.lower() == ".xlsx":
            file_profiles[entry["path"]] = {"sheet_row_counts": count_excel_rows(p)}
        elif p.suffix.lower() == ".csv":
            file_profiles[entry["path"]] = {"row_count": count_csv_rows(p)}

    actuals_path = resolve_input_file("all_products_actuals_and_bookings.xlsx")
    actuals_meta = extract_actuals_metadata(actuals_path)
    stats_meta = extract_stats_metadata(stats_file) if stats_file else {}
    coverage = compute_coverage_summary()

    threshold_errors: List[str] = []
    if args.min_recommended_rows and coverage["multi_recommended_rows"] < args.min_recommended_rows:
        threshold_errors.append(
            f"recommended_model_summary rows {coverage['multi_recommended_rows']} < required {args.min_recommended_rows}"
        )
    if args.min_order_rows and coverage["order_search_rows"] < args.min_order_rows:
        threshold_errors.append(
            f"order_search_summary rows {coverage['order_search_rows']} < required {args.min_order_rows}"
        )
    if threshold_errors:
        for err in threshold_errors:
            print(f"Threshold check failed: {err}")
        return 1

    manifest = {
        "manifest_version": 1,
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "label": args.label,
        "notes": args.notes,
        "environment": {
            "python_version": sys.version,
            "platform": platform.platform(),
            "cwd": str(BASE_DIR),
            "git_commit": detect_git_commit(),
        },
        "required_inputs": required_entries,
        "optional_inputs_present": optional_entries,
        "salesforce_pipeline_files": pipeline_entries,
        "output_files_present": output_entries,
        "profiles": file_profiles,
        "summary": {
            "required_input_count": len(required_entries),
            "optional_input_present_count": len(optional_entries),
            "pipeline_file_count": len(pipeline_entries),
            "output_file_count": len(output_entries),
            "missing_optional_files": missing_optional,
            "actuals_metadata": actuals_meta,
            "stats_metadata": stats_meta,
            "coverage_summary": coverage,
        },
    }

    manifest_out.parent.mkdir(parents=True, exist_ok=True)
    manifest_out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    run_manifest = run_dir / manifest_out.name
    run_manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    published_manifest = publish_to_processed(run_manifest, target_name="baseline_run_manifest.json")

    print(f"Baseline manifest written: {manifest_out}")
    print(f"Run artifact manifest written: {run_manifest}")
    print(f"Canonical manifest written: {published_manifest}")
    print(f"Required inputs captured: {len(required_entries)}")
    print(f"Optional inputs present: {len(optional_entries)}")
    print(f"Pipeline files captured: {len(pipeline_entries)}")
    print(f"Output files captured: {len(output_entries)}")
    if missing_optional:
        print("Missing optional files:")
        for m in missing_optional:
            print(f"  - {m}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
