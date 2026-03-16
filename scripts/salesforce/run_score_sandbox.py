"""Score the sandbox Salesforce won-close hazard model from local files only."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
import pandas as pd

from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.sandbox_io import (
    DEFAULT_CLOSED_DIR,
    DEFAULT_SNAPSHOT_ZIP,
    DEFAULT_UOM_FILE,
    load_all_sandbox,
)
from src.demand_forecast.salesforce_hazard.score import score_latest_snapshot
from scripts.salesforce.run_train_sandbox import _filter_frames


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score sandbox Salesforce won-close hazard model.")
    parser.add_argument("--snapshot-zip", type=Path, default=DEFAULT_SNAPSHOT_ZIP)
    parser.add_argument("--closed-dir", type=Path, default=DEFAULT_CLOSED_DIR)
    parser.add_argument("--uom-file", type=Path, default=DEFAULT_UOM_FILE)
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
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "outputs" / "salesforce_hazard_sandbox",
    )
    parser.add_argument("--business-unit", type=str, default=None, help="Optional BU code filter, e.g. D100.")
    parser.add_argument("--product-code", type=str, default=None, help="Optional product code filter, e.g. 224.")
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()

    df_snapshots, df_closed, df_uom = load_all_sandbox(args.snapshot_zip, args.closed_dir, args.uom_file)
    df_clean = clean_snapshots(df_snapshots, args.columns_config)
    df_clean = add_keys(df_clean, kind="snapshot")
    df_closed = clean_snapshots(df_closed, args.columns_config)
    df_closed = add_keys(df_closed, kind="closed")
    df_clean, df_closed = _filter_frames(df_clean, df_closed, args.business_unit, args.product_code)
    df_panel = build_panel(df_clean, df_closed=df_closed)
    score_latest_snapshot(df_panel, df_uom, model_path=args.model_path, output_dir=args.output_dir)


if __name__ == "__main__":
    main()
