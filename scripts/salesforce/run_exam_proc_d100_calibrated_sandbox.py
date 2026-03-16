"""Run sandbox-only calibrated hazard forecast for D100 exam/procedure tables."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.labels import build_hazard_rows
from src.demand_forecast.salesforce_hazard.model import train_hazard_model
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.sandbox_calibration import (
    build_project_flow_history,
    calibrate_exam_proc_forecast,
    get_exam_proc_d100_scope,
    load_actuals_monthly,
    load_project_flow_monthly_sql,
)
from src.demand_forecast.salesforce_hazard.sandbox_io import (
    DEFAULT_CLOSED_DIR,
    DEFAULT_SNAPSHOT_ZIP,
    DEFAULT_UOM_FILE,
    load_all_sandbox,
)
from src.demand_forecast.salesforce_hazard.score import score_latest_snapshot


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run calibrated sandbox hazard forecast for D100 exam/procedure tables.")
    parser.add_argument("--snapshot-zip", type=Path, default=DEFAULT_SNAPSHOT_ZIP)
    parser.add_argument("--closed-dir", type=Path, default=DEFAULT_CLOSED_DIR)
    parser.add_argument("--uom-file", type=Path, default=DEFAULT_UOM_FILE)
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
    )
    parser.add_argument(
        "--actuals-file",
        type=Path,
        default=REPO_ROOT / "data" / "raw" / "all_products_actuals_and_bookings.xlsx",
    )
    parser.add_argument("--cutoff-month", type=str, default="2025-11")
    parser.add_argument(
        "--model-path",
        type=Path,
        default=REPO_ROOT / "models" / "hazard_model_exam_proc_d100_sandbox.pkl",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "outputs" / "salesforce_hazard_exam_proc_d100",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()
    args.output_dir.mkdir(parents=True, exist_ok=True)

    df_snapshots, df_closed, df_uom = load_all_sandbox(args.snapshot_zip, args.closed_dir, args.uom_file)
    df_clean = add_keys(clean_snapshots(df_snapshots, args.columns_config), kind="snapshot")
    df_closed_clean = add_keys(clean_snapshots(df_closed, args.columns_config), kind="closed")

    project_flow = load_project_flow_monthly_sql()
    actuals = load_actuals_monthly(args.actuals_file)
    scoped_products = get_exam_proc_d100_scope(project_flow, df_uom, business_unit="D100")
    if not scoped_products:
        raise RuntimeError("No scoped D100 exam/procedure products were identified.")

    df_clean = df_clean[
        df_clean["business_unit"].astype(str).eq("D100")
        & df_clean["product_code"].astype(str).isin(scoped_products)
    ].copy()
    df_closed_clean = df_closed_clean[
        df_closed_clean["opportunity_record_type"].astype(str).str.casefold().str.contains("medical", na=False)
        & df_closed_clean["product_code"].astype(str).isin(scoped_products)
    ].copy()

    df_panel = build_panel(df_clean, df_closed=df_closed_clean)
    df_train = build_hazard_rows(df_panel, df_closed_clean, mode="won")
    results = train_hazard_model(df_train, cutoff_month=args.cutoff_month, model_path=args.model_path)
    logging.info("Exam/proc D100 sandbox train rows: %d", results["train_rows"])
    logging.info("Exam/proc D100 sandbox validation rows: %d", results["val_rows"])

    scored = score_latest_snapshot(df_panel, df_uom, model_path=args.model_path, output_dir=args.output_dir)
    history = build_project_flow_history(project_flow, actuals, scoped_products, business_unit="D100")
    calibrated, review = calibrate_exam_proc_forecast(
        scored["forecast_agg"],
        scored["line_scores"],
        history,
        business_unit="D100",
    )

    calibration_path = args.output_dir / "exam_proc_d100_calibration_monthly.csv"
    review_224_path = args.output_dir / "224_D100_calibration_review.csv"
    calibrated.to_csv(calibration_path, index=False)
    review[review["product_code"].astype(str).eq("224")].to_csv(review_224_path, index=False)
    logging.info("Saved calibration monthly review to %s", calibration_path)
    logging.info("Saved 224:D100 calibration review to %s", review_224_path)


if __name__ == "__main__":
    main()
