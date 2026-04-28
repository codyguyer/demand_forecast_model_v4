"""Walk-forward ML regression validation — does the model beat the rule?

For each test snapshot T:
  1. Train one regressor per variant on history with snapshot_month < T - 1mo
     and a known actual close.
  2. Score every opp open at T.
  3. Compute the three rule baselines on the same opps.
  4. Join to actuals and compute hit rate at +/- 0/1/2/3 months and MAE.

Two variants are compared:
  - ``rich``: includes the salesperson's stated horizon as a feature.
  - ``behavior_only``: drops it; ML must predict from opp behavior alone.

Usage:
    python -m scripts.analysis.run_regression_validation \\
        --snapshots 2025-04-01 2025-07-01 2025-10-01 2026-01-01 \\
        --variant both \\
        --out outputs/regression_validation_v3
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.io_load import load_all
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.sandbox_io import load_daily_snapshot_zip
from src.demand_forecast.salesforce_hazard.validation import run_regression_validation

DEFAULT_OPEN_PIPELINE_ZIP = (
    REPO_ROOT.parent.parent.parent
    / "Reporting"
    / "Ad Hoc Reports"
    / "Salesforce Reports"
    / "Open Pipeline History.zip"
)

LOGGER = logging.getLogger(__name__)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshots",
        nargs="+",
        type=lambda s: pd.Timestamp(s).to_period("M").to_timestamp(),
        required=True,
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "outputs" / "regression_validation_v3",
    )
    parser.add_argument(
        "--variant",
        choices=["rich", "behavior_only", "both"],
        default="both",
    )
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
    )
    parser.add_argument(
        "--data-source",
        choices=["sql", "excel", "excel-zip"],
        default="excel-zip",
    )
    parser.add_argument(
        "--snapshot-zip",
        type=Path,
        default=DEFAULT_OPEN_PIPELINE_ZIP,
    )
    parser.add_argument(
        "--families",
        nargs="+",
        default=["hgb", "lightgbm", "ridge"],
        help="Regressor families to fit per variant. Best is picked by inner-validation MAE.",
    )
    parser.add_argument(
        "--train-buffer-months",
        type=int,
        default=1,
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    if args.data_source == "excel-zip":
        LOGGER.info("Loading snapshots from %s", args.snapshot_zip)
        df_snapshots = load_daily_snapshot_zip(args.snapshot_zip)
        _, df_closed_raw, _ = load_all(data_source="sql")
    else:
        df_snapshots, df_closed_raw, _ = load_all(data_source=args.data_source)

    df_clean = add_keys(clean_snapshots(df_snapshots, args.columns_config), kind="snapshot")
    df_closed = add_keys(clean_snapshots(df_closed_raw, args.columns_config), kind="closed")
    df_panel = build_panel(df_clean, df_closed=df_closed)

    LOGGER.info("Panel rows: %d", len(df_panel))
    LOGGER.info("Closed rows: %d", len(df_closed))

    if args.variant == "both":
        variants = ["rich", "behavior_only"]
    else:
        variants = [args.variant]

    result = run_regression_validation(
        df_panel=df_panel,
        df_closed=df_closed,
        snapshot_dates=list(args.snapshots),
        output_dir=args.out,
        variants=variants,
        families=args.families,
        train_buffer_months=args.train_buffer_months,
    )

    LOGGER.info("Wrote per-opp results to %s", result["per_opp_path"])
    LOGGER.info("Wrote summary to %s", result["summary_path"])

    summary = result["summary"]
    if not summary.empty:
        agg = (
            summary.groupby("method")
            .agg(
                n_total=("n", "sum"),
                hit_pm0_avg=("hit_rate_pm_0", "mean"),
                hit_pm1_avg=("hit_rate_pm_1", "mean"),
                hit_pm2_avg=("hit_rate_pm_2", "mean"),
                hit_pm3_avg=("hit_rate_pm_3", "mean"),
                mae_avg=("mae_months", "mean"),
                snapshots=("snapshot_T", "nunique"),
            )
            .round(3)
        )
        agg.to_csv(args.out / "validation_aggregate.csv")
        LOGGER.info("\n%s", agg.to_string())


if __name__ == "__main__":
    main()
