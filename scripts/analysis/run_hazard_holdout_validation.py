"""Walk-forward holdout validation for the Salesforce close-month hazard model.

Per the validation plan in ``docs/Salesforce_Opp_Shift_Exec_Summary.docx``:
for each historical snapshot date T, train on data on or before T - (lookback+1) months,
score open opportunities at T, reduce the 12-horizon probability vector to a single
``predicted_close_month``, compute three naive baselines, and join all predictions to
actual close dates. The output is per-opp + per-method hit-rate at +/- 0/1/2/3 months.

Usage:
    python -m scripts.analysis.run_hazard_holdout_validation \\
        --snapshots 2024-01-01 2024-04-01 2024-07-01 2024-10-01 \\
                    2025-01-01 2025-04-01 2025-07-01 2025-10-01 \\
        --out outputs/hazard_holdout_full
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
from src.demand_forecast.salesforce_hazard.baselines import fit_stage_median_lookup
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.io_load import load_all
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.validation import (
    build_actuals_table,
    run_walk_forward_validation,
)

LOGGER = logging.getLogger(__name__)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--snapshots",
        nargs="+",
        type=lambda s: pd.Timestamp(s).to_period("M").to_timestamp(),
        required=True,
        help="One or more snapshot months (YYYY-MM-DD) to validate at.",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "outputs" / "hazard_holdout_validation",
    )
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
    )
    parser.add_argument(
        "--train-lookback-months",
        type=int,
        default=12,
        help="Train cutoff = T - (lookback + 1) months. Default 12.",
    )
    parser.add_argument(
        "--data-source",
        choices=["sql", "excel"],
        default="sql",
    )
    return parser.parse_args()


def _build_stage_lookup(df_panel: pd.DataFrame, actuals: pd.DataFrame) -> dict[str, int]:
    if "stage" not in df_panel.columns:
        return {}
    from src.demand_forecast.salesforce_hazard.validation import _attach_actual_close_month

    history = _attach_actual_close_month(df_panel, actuals)
    history = history.dropna(subset=["actual_close_month"])
    if history.empty:
        return {}
    return fit_stage_median_lookup(history)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args()
    args.out.mkdir(parents=True, exist_ok=True)

    df_snapshots, df_closed_raw, df_uom = load_all(data_source=args.data_source)
    df_clean = add_keys(clean_snapshots(df_snapshots, args.columns_config), kind="snapshot")
    df_closed = add_keys(clean_snapshots(df_closed_raw, args.columns_config), kind="closed")
    df_panel = build_panel(df_clean, df_closed=df_closed)

    actuals = build_actuals_table(df_closed)
    stage_lookup = _build_stage_lookup(df_panel, actuals)
    LOGGER.info("Stage median lookup: %s", stage_lookup)

    result = run_walk_forward_validation(
        df_panel=df_panel,
        df_closed=df_closed,
        df_uom=df_uom,
        snapshot_dates=list(args.snapshots),
        output_dir=args.out,
        stage_median_lookup=stage_lookup,
        train_lookback_months=args.train_lookback_months,
    )
    LOGGER.info("Wrote per-opp results to %s", result["per_opp_path"])
    LOGGER.info("Wrote summary to %s", result["summary_path"])


if __name__ == "__main__":
    main()
