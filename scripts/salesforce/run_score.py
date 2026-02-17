"""Score latest snapshot with a trained hazard model."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from src.demand_forecast.paths import REPO_ROOT
from src.demand_forecast.salesforce_hazard.add_keys import add_keys
from src.demand_forecast.salesforce_hazard.clean import clean_snapshots
from src.demand_forecast.salesforce_hazard.io_load import DEFAULT_SF_ROOT, load_all
from src.demand_forecast.salesforce_hazard.panel import build_panel
from src.demand_forecast.salesforce_hazard.score import score_latest_snapshot


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score latest snapshot.")
    parser.add_argument(
        "--root",
        type=Path,
        default=DEFAULT_SF_ROOT,
        help="Root folder with snapshot files and reference data.",
    )
    parser.add_argument(
        "--columns-config",
        type=Path,
        default=REPO_ROOT / "config" / "salesforce_hazard_columns.yaml",
        help="Path to columns.yaml mapping.",
    )
    parser.add_argument(
        "--data-source",
        choices=["sql", "excel"],
        default="sql",
        help="Data source for snapshots/closed-opps/reference inputs.",
    )
    parser.add_argument(
        "--fallback-to-excel",
        action="store_true",
        help="Allow SQL load failures to fall back to Excel files under --root.",
    )
    parser.add_argument(
        "--model-path",
        type=Path,
        default=REPO_ROOT / "models" / "hazard_model.pkl",
        help="Path to trained model.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=REPO_ROOT / "outputs" / "salesforce_hazard",
        help="Directory for CSV outputs.",
    )
    parser.add_argument(
        "--max-rows",
        type=int,
        default=None,
        help="Optional max rows for quick testing (applied after keys are added).",
    )
    parser.add_argument(
        "--sample-by-month",
        action="store_true",
        help="Sample evenly across snapshot_month when --max-rows is set.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=None,
        help="Limit number of snapshot files to read (newest first).",
    )
    parser.add_argument(
        "--years",
        type=str,
        default=None,
        help="Comma-separated list of years to include (e.g., 2024,2025).",
    )
    parser.add_argument(
        "--use-cache",
        action="store_true",
        help="Use cached merged snapshots parquet if available.",
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help="Ignore cache and rebuild snapshots parquet.",
    )
    return parser.parse_args()


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()

    years = None
    if args.years:
        years = [int(y.strip()) for y in args.years.split(",") if y.strip()]
    if args.max_files is None and years is None:
        args.max_files = 1 if args.sample_by_month or args.max_rows or args.use_cache else None

    df_snapshots, _, df_uom = load_all(
        args.root,
        max_files=args.max_files,
        years=years,
        use_cache=args.use_cache,
        force_refresh=args.force_refresh,
        data_source=args.data_source,
        fallback_to_excel=args.fallback_to_excel,
    )
    df_clean = clean_snapshots(df_snapshots, args.columns_config)
    df_clean = add_keys(df_clean, kind="snapshot")
    if args.max_rows:
        if args.sample_by_month and "snapshot_month" in df_clean.columns:
            months = df_clean["snapshot_month"].dropna().unique()
            num_months = len(months)
            if num_months:
                per_month = int((args.max_rows + num_months - 1) / num_months)
                df_clean = (
                    df_clean.groupby("snapshot_month", dropna=False)
                    .sample(n=per_month, random_state=42)
                    .reset_index(drop=True)
                )
            df_clean = df_clean.sample(
                n=min(args.max_rows, len(df_clean)), random_state=42
            ).reset_index(drop=True)
        else:
            df_clean = df_clean.sample(
                n=min(args.max_rows, len(df_clean)), random_state=42
            ).reset_index(drop=True)
    df_panel = build_panel(df_clean)
    score_latest_snapshot(
        df_panel,
        df_uom,
        model_path=args.model_path,
        output_dir=args.output_dir,
    )


if __name__ == "__main__":
    main()
