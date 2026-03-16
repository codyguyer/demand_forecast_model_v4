"""Run sandbox-only pure opportunity timing forecast for D100 exam/procedure tables."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.labels import build_hazard_rows
from src.demand_forecast.salesforce_hazard.model import (
    train_hazard_model,
    train_hist_gradient_boosting,
    train_lightgbm,
)
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.sandbox_calibration import (
    get_exam_proc_d100_scope,
    load_project_flow_monthly_sql,
)
from src.demand_forecast.salesforce_hazard.sandbox_io import (
    DEFAULT_CLOSED_DIR,
    DEFAULT_SNAPSHOT_ZIP,
    DEFAULT_UOM_FILE,
    load_all_sandbox,
)
from src.demand_forecast.salesforce_hazard.sandbox_timing import build_timing_review
from src.demand_forecast.salesforce_hazard.score import score_latest_snapshot


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run pure timing sandbox hazard forecast for D100 exam/procedure tables.")
    parser.add_argument("--snapshot-zip", type=Path, default=DEFAULT_SNAPSHOT_ZIP)
    parser.add_argument("--closed-dir", type=Path, default=DEFAULT_CLOSED_DIR)
    parser.add_argument("--uom-file", type=Path, default=DEFAULT_UOM_FILE)
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
    )
    parser.add_argument("--cutoff-month", type=str, default="2025-11")
    parser.add_argument("--model-type", choices=["logistic", "lightgbm", "histgb"], default="logistic")
    parser.add_argument(
        "--model-path",
        type=Path,
        default=None,
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
    )
    parser.add_argument("--review-product", type=str, default="224")
    parser.add_argument("--business-unit", type=str, default="D100")
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()
    if args.model_path is None:
        suffix = {"lightgbm": "lgbm", "histgb": "histgb", "logistic": "logistic"}[args.model_type]
        args.model_path = REPO_ROOT / "models" / f"hazard_model_exam_proc_d100_timing_{suffix}_sandbox.pkl"
    if args.output_dir is None:
        suffix = {"lightgbm": "lgbm", "histgb": "histgb", "logistic": "logistic"}[args.model_type]
        args.output_dir = REPO_ROOT / "outputs" / f"salesforce_hazard_exam_proc_d100_timing_{suffix}"
    args.output_dir.mkdir(parents=True, exist_ok=True)

    df_snapshots, df_closed, df_uom = load_all_sandbox(args.snapshot_zip, args.closed_dir, args.uom_file)
    df_clean = add_keys(clean_snapshots(df_snapshots, args.columns_config), kind="snapshot")
    df_closed_clean = add_keys(clean_snapshots(df_closed, args.columns_config), kind="closed")

    project_flow = load_project_flow_monthly_sql()
    scoped_products = get_exam_proc_d100_scope(project_flow, df_uom, business_unit=args.business_unit)
    if not scoped_products:
        raise RuntimeError(f"No scoped {args.business_unit} exam/procedure products were identified.")

    df_clean = df_clean[
        df_clean["business_unit"].astype(str).eq(args.business_unit)
        & df_clean["product_code"].astype(str).isin(scoped_products)
    ].copy()
    df_closed_clean = df_closed_clean[
        df_closed_clean["opportunity_record_type"].astype(str).str.casefold().str.contains("medical", na=False)
        & df_closed_clean["product_code"].astype(str).isin(scoped_products)
    ].copy()

    df_panel = build_panel(df_clean, df_closed=df_closed_clean)
    df_train = build_hazard_rows(df_panel, df_closed_clean, mode="won")
    if args.model_type == "lightgbm":
        results = train_lightgbm(df_train, cutoff_month=args.cutoff_month, model_path=args.model_path)
    elif args.model_type == "histgb":
        results = train_hist_gradient_boosting(df_train, cutoff_month=args.cutoff_month, model_path=args.model_path)
    else:
        results = train_hazard_model(df_train, cutoff_month=args.cutoff_month, model_path=args.model_path)
    logging.info("Pure timing sandbox train rows: %d", results["train_rows"])
    logging.info("Pure timing sandbox validation rows: %d", results["val_rows"])
    logging.info("Pure timing sandbox validation AUC: %.4f", results["auc"])
    logging.info("Pure timing sandbox validation log loss: %.4f", results["log_loss"])

    scored = score_latest_snapshot(df_panel, df_uom, model_path=args.model_path, output_dir=args.output_dir)
    review = build_timing_review(
        scored["line_scores"],
        product_code=args.review_product,
        business_unit=args.business_unit,
    )
    review_path = args.output_dir / f"{args.review_product}_{args.business_unit}_timing_review.csv"
    review.to_csv(review_path, index=False)
    logging.info("Saved %s:%s timing review to %s", args.review_product, args.business_unit, review_path)


if __name__ == "__main__":
    main()
