import argparse
import json
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import pandas as pd


REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
RAW_DIR = DATA_DIR / "raw"
PROCESSED_DIR = DATA_DIR / "processed"
ESSBASE_DIR = RAW_DIR / "essbase"
OUTPUTS_DIR = REPO_ROOT / "outputs"

BASELINE_ACTUALS_PATH = RAW_DIR / "all_products_actuals_and_bookings.xlsx"
RAW_ACTUALS_PATH = ESSBASE_DIR / "Actuals_raw_data.xlsx"
RAW_BOOKINGS_PATH = ESSBASE_DIR / "Bookings_raw_data.xlsx"

TARGET_SKU_PAIRS = "M9-050:D100,M11-050:D100"
SCENARIO_NAME = "m9_m11_full_history_blend_sim"
BLEND_YEAR = 2025
FULL_HISTORY_START = pd.Timestamp("2022-01-01")

ACTUALS_SHEETS = (
    ("Essbase_raw_data_qty", 5),
    ("Essbase_raw_data_qty (Division)", 5),
)
BOOKINGS_SHEETS = (
    ("Essbase_raw_data", 3),
    ("Essbase_raw_data (division)", 3),
)
MONTH_MAP = {
    "JAN": 1,
    "FEB": 2,
    "MAR": 3,
    "APR": 4,
    "MAY": 5,
    "JUN": 6,
    "JUL": 7,
    "AUG": 8,
    "SEP": 9,
    "OCT": 10,
    "NOV": 11,
    "DEC": 12,
}
BLEND_SPECS = (
    {
        "target_product": "M9-050",
        "source_raw_product": "ITEM_M9-042",
        "source_product": "M9-042",
        "division": "D100",
    },
    {
        "target_product": "M11-050",
        "source_raw_product": "ITEM_M11-042",
        "source_product": "M11-042",
        "division": "D100",
    },
)


@dataclass
class StageResult:
    name: str
    run_dir: Path
    log_path: Path
    command: List[str]


@dataclass
class BranchResult:
    name: str
    workbook_path: Path
    stage_results: List[StageResult]
    forecast_path: Path


class BackupManager:
    def __init__(self, backup_dir: Path) -> None:
        self.backup_dir = backup_dir
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.records: list[tuple[Path, Path, bool]] = []

    def backup(self, path: Path) -> None:
        rel = path.relative_to(REPO_ROOT)
        backup_path = self.backup_dir / rel
        backup_path.parent.mkdir(parents=True, exist_ok=True)
        existed = path.exists()
        if existed:
            shutil.copy2(path, backup_path)
        self.records.append((path, backup_path, existed))

    def restore_all(self) -> None:
        for path, backup_path, existed in reversed(self.records):
            if existed:
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(backup_path, path)
            elif path.exists():
                path.unlink()


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run fresh baseline vs 2025-only vs full-history M9-042/M11-042 legacy blend simulation."
    )
    parser.add_argument("--label", default="", help="Optional suffix for the scenario output directory.")
    parser.add_argument("--max-workers", type=int, default=None, help="Optional worker override for all stages.")
    parser.add_argument("--disable-ml", action="store_true", help="Pass through to multi-sku and forecast stages.")
    parser.add_argument("--disable-prophet", action="store_true", help="Pass through to multi-sku and forecast stages.")
    parser.add_argument("--disable-salesforce", action="store_true", help="Pass through to multi-sku and forecast stages.")
    return parser.parse_args()


def _scenario_run_dir(label: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    suffix = f"_{label.strip().replace(' ', '_')}" if label.strip() else ""
    run_dir = OUTPUTS_DIR / f"{stamp}_{SCENARIO_NAME}{suffix}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


def _parse_fiscal_year(value: object) -> Optional[int]:
    if pd.isna(value):
        return None
    digits = "".join(ch for ch in str(value) if ch.isdigit())
    if not digits:
        return None
    year_num = int(digits)
    return 2000 + year_num if year_num < 100 else year_num


def _parse_month_year(month_value: object, fy_value: object) -> pd.Timestamp:
    month_token = str(month_value).strip().upper()[:3]
    year = _parse_fiscal_year(fy_value)
    month = MONTH_MAP.get(month_token)
    if year is None or month is None:
        return pd.NaT
    return pd.Timestamp(year=year, month=month, day=1)


def _load_raw_series(workbook_path: Path, sheets: Iterable[tuple[str, int]], value_name: str) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []
    for sheet_name, skiprows in sheets:
        df = pd.read_excel(
            workbook_path,
            sheet_name=sheet_name,
            header=None,
            skiprows=skiprows,
            usecols=[0, 1, 2, 3, 4],
        )
        df.columns = ["raw_product", "Division", "raw_month", "raw_fy", value_name]
        df["Month"] = [_parse_month_year(m, fy) for m, fy in zip(df["raw_month"], df["raw_fy"])]
        df[value_name] = pd.to_numeric(df[value_name], errors="coerce")
        df["raw_product"] = df["raw_product"].astype(str).str.strip().str.upper()
        df["Division"] = df["Division"].astype(str).str.strip().str.upper()
        df = df.dropna(subset=["Month"])
        frames.append(df[["raw_product", "Division", "Month", value_name]])
    combined = pd.concat(frames, ignore_index=True)
    return (
        combined.groupby(["raw_product", "Division", "Month"], as_index=False)[value_name]
        .sum(min_count=1)
        .sort_values(["raw_product", "Division", "Month"])
        .reset_index(drop=True)
    )


def _extract_literal_source() -> pd.DataFrame:
    actuals = _load_raw_series(RAW_ACTUALS_PATH, ACTUALS_SHEETS, "source_actuals")
    bookings = _load_raw_series(RAW_BOOKINGS_PATH, BOOKINGS_SHEETS, "source_bookings")
    combined = actuals.merge(bookings, on=["raw_product", "Division", "Month"], how="outer")
    combined["source_actuals"] = pd.to_numeric(combined["source_actuals"], errors="coerce").fillna(0.0)
    combined["source_bookings"] = pd.to_numeric(combined["source_bookings"], errors="coerce").fillna(0.0)
    frames: list[pd.DataFrame] = []
    for spec in BLEND_SPECS:
        mask = (
            (combined["raw_product"] == spec["source_raw_product"])
            & (combined["Division"] == spec["division"])
            & (combined["Month"] >= FULL_HISTORY_START)
        )
        source_df = combined.loc[mask, ["Month", "source_actuals", "source_bookings"]].copy()
        source_df["source_product"] = spec["source_product"]
        source_df["target_product"] = spec["target_product"]
        source_df["Division"] = spec["division"]
        if source_df.empty:
            raise RuntimeError(f"No literal source rows found from 2022 onward for {spec['source_product']}.")
        frames.append(source_df)
    return pd.concat(frames, ignore_index=True).sort_values(["target_product", "Month"]).reset_index(drop=True)


def _values_differ(left: pd.Series, right: pd.Series) -> pd.Series:
    left_num = pd.to_numeric(left, errors="coerce")
    right_num = pd.to_numeric(right, errors="coerce")
    return ~((left_num == right_num) | (left_num.isna() & right_num.isna()))


def _build_branch_workbook(
    baseline: pd.DataFrame,
    source_df: pd.DataFrame,
    branch_name: str,
    run_dir: Path,
    month_filter: pd.Series,
) -> tuple[Path, pd.DataFrame]:
    scenario = baseline.copy()
    validation_frames: list[pd.DataFrame] = []

    for spec in BLEND_SPECS:
        target_mask = (
            (scenario["Product"].astype(str).str.upper() == spec["target_product"])
            & (scenario["Division"].astype(str).str.upper() == spec["division"])
            & month_filter
        )
        target_rows = scenario.loc[target_mask, ["Month", "Actuals", "Bookings"]].copy()
        selected_source = source_df.loc[
            (source_df["target_product"] == spec["target_product"])
            & (source_df["Month"].isin(target_rows["Month"])),
            ["Month", "source_product", "source_actuals", "source_bookings"],
        ].copy()
        merged = target_rows.merge(selected_source, on="Month", how="left")
        if merged["source_actuals"].isna().any() or merged["source_bookings"].isna().any():
            missing_months = merged.loc[merged["source_actuals"].isna(), "Month"].dt.strftime("%Y-%m").tolist()
            raise RuntimeError(f"Missing source months for {branch_name} {spec['target_product']}: {missing_months}")

        merged["scenario_actuals"] = merged["Actuals"] + merged["source_actuals"]
        merged["scenario_bookings"] = merged["Bookings"] + merged["source_bookings"]
        scenario.loc[target_mask, "Actuals"] = merged["scenario_actuals"].to_numpy()
        scenario.loc[target_mask, "Bookings"] = merged["scenario_bookings"].to_numpy()

        validation_frames.append(
            merged.rename(columns={"Actuals": "baseline_actuals", "Bookings": "baseline_bookings"})[
                [
                    "Month",
                    "source_product",
                    "baseline_actuals",
                    "source_actuals",
                    "scenario_actuals",
                    "baseline_bookings",
                    "source_bookings",
                    "scenario_bookings",
                ]
            ].assign(target_product=spec["target_product"], division=spec["division"])
        )

    compare_cols = ["Product", "Division", "Month", "Actuals", "Bookings"]
    baseline_cmp = baseline[compare_cols].copy().rename(columns={"Actuals": "baseline_actuals", "Bookings": "baseline_bookings"})
    scenario_cmp = scenario[compare_cols].copy().rename(columns={"Actuals": "scenario_actuals", "Bookings": "scenario_bookings"})
    full_compare = baseline_cmp.merge(scenario_cmp, on=["Product", "Division", "Month"], how="inner")
    target_pairs = {(spec["target_product"], spec["division"]) for spec in BLEND_SPECS}
    is_target = pd.MultiIndex.from_arrays(
        [full_compare["Product"].astype(str).str.upper(), full_compare["Division"].astype(str).str.upper()]
    ).isin(target_pairs)
    actuals_changed = _values_differ(full_compare["baseline_actuals"], full_compare["scenario_actuals"])
    bookings_changed = _values_differ(full_compare["baseline_bookings"], full_compare["scenario_bookings"])
    if not full_compare.loc[(~is_target) & (actuals_changed | bookings_changed)].empty:
        raise RuntimeError(f"{branch_name} changed non-target rows.")
    for spec in BLEND_SPECS:
        target_changed = full_compare.loc[
            (full_compare["Product"].astype(str).str.upper() == spec["target_product"])
            & (full_compare["Division"].astype(str).str.upper() == spec["division"])
            & (actuals_changed | bookings_changed),
            "Month",
        ]
        changed_months = set(pd.to_datetime(target_changed, errors="coerce").dropna())
        expected_months = set(
            pd.to_datetime(
                scenario.loc[
                    (scenario["Product"].astype(str).str.upper() == spec["target_product"])
                    & (scenario["Division"].astype(str).str.upper() == spec["division"])
                    & month_filter,
                    "Month",
                ],
                errors="coerce",
            ).dropna()
        )
        if not changed_months.issubset(expected_months):
            raise RuntimeError(f"{branch_name} changed unexpected target months for {spec['target_product']}.")

    validation = pd.concat(validation_frames, ignore_index=True).sort_values(["target_product", "Month"])
    workbook_path = run_dir / f"{branch_name}_actuals_bookings.xlsx"
    scenario.to_excel(workbook_path, index=False)
    return workbook_path, validation


def _build_workbooks(source_df: pd.DataFrame, run_dir: Path) -> tuple[Path, Path, Path, pd.DataFrame, pd.DataFrame]:
    baseline = pd.read_excel(BASELINE_ACTUALS_PATH)
    baseline["Month"] = pd.to_datetime(baseline["Month"], errors="coerce")
    required_cols = {"Product", "Division", "Month", "Actuals", "Bookings"}
    missing = required_cols - set(baseline.columns)
    if missing:
        raise RuntimeError(f"Baseline workbook missing required columns: {sorted(missing)}")

    baseline_path = run_dir / "baseline_current_actuals_bookings.xlsx"
    baseline.to_excel(baseline_path, index=False)

    latest_target_month = pd.to_datetime(
        baseline.loc[
            baseline["Product"].astype(str).str.upper().isin([spec["target_product"] for spec in BLEND_SPECS])
            & (baseline["Division"].astype(str).str.upper() == "D100"),
            "Month",
        ],
        errors="coerce",
    ).max()
    if pd.isna(latest_target_month):
        raise RuntimeError("Could not determine latest target month for target SKUs.")

    months_2025 = (
        (baseline["Month"].dt.year == BLEND_YEAR)
        & (baseline["Month"].isin(source_df["Month"]))
    )
    months_full = (
        (baseline["Month"] >= FULL_HISTORY_START)
        & (baseline["Month"] <= latest_target_month)
        & (baseline["Month"].isin(source_df["Month"]))
    )

    scenario_2025_path, validation_2025 = _build_branch_workbook(
        baseline=baseline,
        source_df=source_df,
        branch_name="scenario_2025_blend",
        run_dir=run_dir,
        month_filter=months_2025,
    )
    scenario_full_path, validation_full = _build_branch_workbook(
        baseline=baseline,
        source_df=source_df,
        branch_name="scenario_full_history_blend",
        run_dir=run_dir,
        month_filter=months_full,
    )
    return baseline_path, scenario_2025_path, scenario_full_path, validation_2025, validation_full


def _new_stage_dir(stage_name: str, before: set[Path]) -> Path:
    after = {p for p in OUTPUTS_DIR.glob(f"*_{stage_name}") if p.is_dir()}
    created = sorted(after - before)
    if not created:
        raise RuntimeError(f"Could not locate new output dir for stage {stage_name}.")
    return created[-1]


def _run_stage(*, name: str, module: str, stage_dir_name: str, args: List[str], run_dir: Path) -> StageResult:
    before = {p for p in OUTPUTS_DIR.glob(f"*_{stage_dir_name}") if p.is_dir()}
    log_path = run_dir / f"{name}.log"
    command = [sys.executable, "-m", module, *args]
    proc = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    log_path.write_text(
        "\n".join([f"COMMAND: {' '.join(command)}", "", "STDOUT:", proc.stdout, "", "STDERR:", proc.stderr]),
        encoding="utf-8",
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Stage {name} failed. See log: {log_path}")
    return StageResult(name=name, run_dir=_new_stage_dir(stage_dir_name, before), log_path=log_path, command=command)


def _load_forecast_output(path: Path) -> pd.DataFrame:
    df = pd.read_parquet(path) if path.suffix.lower() == ".parquet" else pd.read_excel(path)
    df["forecast_month"] = pd.to_datetime(df["forecast_month"], errors="coerce")
    return df


def _find_stage_forecast_file(stage_dir: Path) -> Path:
    xlsx_candidates = sorted(stage_dir.glob("stats_model_forecasts_*.xlsx"))
    if xlsx_candidates:
        return xlsx_candidates[-1]
    parquet_path = stage_dir / "forecast_library.parquet"
    if parquet_path.exists():
        return parquet_path
    raise FileNotFoundError(f"No forecast output found in {stage_dir}")


def _filter_targets(df: pd.DataFrame) -> pd.DataFrame:
    target_pairs = {(spec["target_product"], spec["division"]) for spec in BLEND_SPECS}
    mask = pd.MultiIndex.from_arrays(
        [df["product_id"].astype(str).str.upper(), df["bu_id"].astype(str).str.upper()]
    ).isin(target_pairs)
    return df.loc[mask].copy()


def _build_three_way_comparison(branches: List[BranchResult], run_dir: Path) -> Path:
    by_name = {branch.name: branch for branch in branches}
    keep_cols = ["product_id", "bu_id", "forecast_month", "model_type", "recommended_model", "forecast_value", "run_id"]

    def _prep(branch_name: str, value_col: str, run_col: str) -> pd.DataFrame:
        df = _filter_targets(_load_forecast_output(by_name[branch_name].forecast_path))
        return df[keep_cols].rename(columns={"forecast_value": value_col, "run_id": run_col})

    baseline = _prep("baseline_current", "baseline_forecast_value", "baseline_run_id")
    blend_2025 = _prep("scenario_2025_blend", "blend_2025_forecast_value", "blend_2025_run_id")
    blend_full = _prep("scenario_full_history_blend", "blend_full_history_forecast_value", "blend_full_history_run_id")

    keys = ["product_id", "bu_id", "forecast_month", "model_type", "recommended_model"]
    comparison = baseline.merge(blend_2025, on=keys, how="outer").merge(blend_full, on=keys, how="outer")
    comparison["delta_2025_vs_baseline"] = comparison["blend_2025_forecast_value"] - comparison["baseline_forecast_value"]
    comparison["delta_full_vs_baseline"] = comparison["blend_full_history_forecast_value"] - comparison["baseline_forecast_value"]
    comparison["delta_full_vs_2025"] = comparison["blend_full_history_forecast_value"] - comparison["blend_2025_forecast_value"]
    comparison = comparison.sort_values(keys).reset_index(drop=True)
    out_path = run_dir / "baseline_vs_2025_vs_full_history_forecast_comparison.csv"
    comparison.to_csv(out_path, index=False)
    return out_path


def _build_stage_args(args: argparse.Namespace) -> Dict[str, List[str]]:
    common = ["--data-source", "excel", "--sku-pairs", TARGET_SKU_PAIRS]
    if args.max_workers:
        common.extend(["--max-workers", str(args.max_workers)])
    order_args = [*common, "--write-mode", "excel"]
    multi_args = [*common, "--write-mode", "excel"]
    forecast_args = [*common, "--write-mode", "db"]
    if args.disable_ml:
        multi_args.append("--disable-ml")
        forecast_args.append("--disable-ml")
    if args.disable_prophet:
        multi_args.append("--disable-prophet")
        forecast_args.append("--disable-prophet")
    if args.disable_salesforce:
        multi_args.append("--disable-salesforce")
        forecast_args.append("--disable-salesforce")
    return {"order_selector": order_args, "multi_sku_engine": multi_args, "run_forecasts": forecast_args}


def _write_summary(
    *,
    run_dir: Path,
    baseline_workbook_path: Path,
    scenario_2025_workbook_path: Path,
    scenario_full_workbook_path: Path,
    source_extract_path: Path,
    validation_2025_path: Path,
    validation_full_path: Path,
    comparison_path: Path,
    branches: List[BranchResult],
) -> None:
    payload = {
        "scenario_name": SCENARIO_NAME,
        "sku_pairs": TARGET_SKU_PAIRS,
        "baseline_workbook": str(baseline_workbook_path),
        "scenario_2025_workbook": str(scenario_2025_workbook_path),
        "scenario_full_history_workbook": str(scenario_full_workbook_path),
        "source_extract_csv": str(source_extract_path),
        "validation_2025_csv": str(validation_2025_path),
        "validation_full_history_csv": str(validation_full_path),
        "forecast_comparison_csv": str(comparison_path),
        "branches": [
            {
                "name": branch.name,
                "workbook_path": str(branch.workbook_path),
                "forecast_path": str(branch.forecast_path),
                "stages": [
                    {
                        "name": result.name,
                        "run_dir": str(result.run_dir),
                        "log_path": str(result.log_path),
                        "command": result.command,
                    }
                    for result in branch.stage_results
                ],
            }
            for branch in branches
        ],
    }
    (run_dir / "scenario_summary.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _run_branch(*, branch_name: str, workbook_path: Path, stage_args: Dict[str, List[str]], run_dir: Path, backup_manager: BackupManager) -> BranchResult:
    branch_dir = run_dir / branch_name
    branch_dir.mkdir(parents=True, exist_ok=True)
    backup_manager.restore_all()
    shutil.copy2(workbook_path, BASELINE_ACTUALS_PATH)
    stage_results = [
        _run_stage(name="run_order_selector", module="scripts.forecast.run_order_selector", stage_dir_name="run_order_selector", args=stage_args["order_selector"], run_dir=branch_dir),
        _run_stage(name="run_multi_sku_engine", module="scripts.forecast.run_multi_sku_engine", stage_dir_name="run_multi_sku_engine", args=stage_args["multi_sku_engine"], run_dir=branch_dir),
        _run_stage(name="run_forecasts", module="scripts.forecast.run_forecasts", stage_dir_name="run_forecasts", args=stage_args["run_forecasts"], run_dir=branch_dir),
    ]
    return BranchResult(
        name=branch_name,
        workbook_path=workbook_path,
        stage_results=stage_results,
        forecast_path=_find_stage_forecast_file(stage_results[-1].run_dir),
    )


def main() -> None:
    args = _parse_args()
    run_dir = _scenario_run_dir(args.label)
    backups_dir = run_dir / "_b"

    source_df = _extract_literal_source()
    source_extract_path = run_dir / "literal_m9_m11_042_source_extract.csv"
    source_df.to_csv(source_extract_path, index=False)

    baseline_workbook_path, scenario_2025_path, scenario_full_path, validation_2025, validation_full = _build_workbooks(source_df, run_dir)
    validation_2025_path = run_dir / "scenario_2025_blend_validation.csv"
    validation_full_path = run_dir / "scenario_full_history_blend_validation.csv"
    validation_2025.to_csv(validation_2025_path, index=False)
    validation_full.to_csv(validation_full_path, index=False)

    restore_targets = [
        BASELINE_ACTUALS_PATH,
        PROCESSED_DIR / "order_search_summary.xlsx",
        PROCESSED_DIR / "multi_sku_engine.xlsx",
        PROCESSED_DIR / "holdout_forecast_actuals.csv",
        PROCESSED_DIR / "holdout_forecast_actuals_detail.csv",
        PROCESSED_DIR / "skipped_products.csv",
        PROCESSED_DIR / "all_products_actuals_and_bookings_revised.xlsx",
    ]
    stage_args = _build_stage_args(args)
    backup_manager = BackupManager(backups_dir)
    for path in restore_targets:
        backup_manager.backup(path)

    branches: list[BranchResult] = []
    try:
        branches.append(_run_branch(branch_name="baseline_current", workbook_path=baseline_workbook_path, stage_args=stage_args, run_dir=run_dir, backup_manager=backup_manager))
        branches.append(_run_branch(branch_name="scenario_2025_blend", workbook_path=scenario_2025_path, stage_args=stage_args, run_dir=run_dir, backup_manager=backup_manager))
        branches.append(_run_branch(branch_name="scenario_full_history_blend", workbook_path=scenario_full_path, stage_args=stage_args, run_dir=run_dir, backup_manager=backup_manager))
    finally:
        backup_manager.restore_all()

    comparison_path = _build_three_way_comparison(branches, run_dir)
    _write_summary(
        run_dir=run_dir,
        baseline_workbook_path=baseline_workbook_path,
        scenario_2025_workbook_path=scenario_2025_path,
        scenario_full_workbook_path=scenario_full_path,
        source_extract_path=source_extract_path,
        validation_2025_path=validation_2025_path,
        validation_full_path=validation_full_path,
        comparison_path=comparison_path,
        branches=branches,
    )

    print(f"Scenario run directory: {run_dir}")
    print(f"Comparison file: {comparison_path}")


if __name__ == "__main__":
    main()
