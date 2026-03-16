"""Train the sandbox Salesforce won-close hazard model from local files only."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import pandas as pd

from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.labels import build_hazard_rows
from src.demand_forecast.salesforce_hazard.model import train_hazard_model
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.sandbox_io import (
    DEFAULT_CLOSED_DIR,
    DEFAULT_SNAPSHOT_ZIP,
    load_all_sandbox,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Train sandbox Salesforce won-close hazard model.")
    parser.add_argument("--snapshot-zip", type=Path, default=DEFAULT_SNAPSHOT_ZIP)
    parser.add_argument("--closed-dir", type=Path, default=DEFAULT_CLOSED_DIR)
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
    )
    parser.add_argument(
        "--model-path",
        type=Path,
        default=REPO_ROOT / "models" / "hazard_model_sandbox.pkl",
    )
    parser.add_argument(
        "--cutoff-month",
        type=str,
        required=True,
        help="Cutoff month (YYYY-MM) for the train/validation split.",
    )
    parser.add_argument("--business-unit", type=str, default=None, help="Optional BU code filter, e.g. D100.")
    parser.add_argument("--product-code", type=str, default=None, help="Optional product code filter, e.g. 224.")
    return parser.parse_args()


def _filter_frames(
    df_snapshots: pd.DataFrame,
    df_closed: pd.DataFrame,
    business_unit: str | None,
    product_code: str | None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
    snap = df_snapshots.copy()
    closed = df_closed.copy()
    if business_unit:
        snap = snap[snap.get("business_unit").astype(str).eq(business_unit)].copy()
        if "opportunity_record_type" in closed.columns:
            bu_map = {"D100": "medical", "D200": "dental", "D300": "animal health"}
            token = bu_map.get(business_unit, business_unit).casefold()
            closed = closed[
                closed["opportunity_record_type"].astype(str).str.casefold().str.contains(token, na=False)
            ].copy()
    if product_code:
        product_str = str(product_code)
        snap = snap[snap.get("product_code").astype(str).eq(product_str)].copy()
        if "product_code" in closed.columns:
            closed = closed[closed["product_code"].astype(str).eq(product_str)].copy()
    return snap, closed


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()

    df_snapshots, df_closed, _ = load_all_sandbox(args.snapshot_zip, args.closed_dir)
    df_clean = clean_snapshots(df_snapshots, args.columns_config)
    df_clean = add_keys(df_clean, kind="snapshot")
    df_closed = clean_snapshots(df_closed, args.columns_config)
    df_closed = add_keys(df_closed, kind="closed")
    df_clean, df_closed = _filter_frames(df_clean, df_closed, args.business_unit, args.product_code)
    df_panel = build_panel(df_clean, df_closed=df_closed)
    df_train = build_hazard_rows(df_panel, df_closed, mode="won")
    results = train_hazard_model(df_train, cutoff_month=args.cutoff_month, model_path=args.model_path)
    logging.info("Sandbox train rows: %d", results["train_rows"])
    logging.info("Sandbox validation rows: %d", results["val_rows"])


if __name__ == "__main__":
    main()
