from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]

from src.demand_forecast.stage_outputs import (  # noqa: E402
    build_forecast_output_filename,
    load_multi_sku_handoff_parquet,
    write_forecast_library_excel,
    write_multi_sku_excel,
    write_order_summary_excel,
)


def _resolve_latest(glob_pattern: str) -> Path:
    matches = sorted(REPO_ROOT.glob(glob_pattern))
    if not matches:
        raise FileNotFoundError(f"No files matched: {glob_pattern}")
    return matches[-1]


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Rebuild canonical Excel artifacts from Parquet handoff outputs."
    )
    ap.add_argument("--order-parquet-file", default=None)
    ap.add_argument("--multi-parquet-dir", default=None)
    ap.add_argument("--forecast-parquet-file", default=None)
    ap.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / "data" / "processed"),
        help="Directory for rebuilt canonical Excel outputs.",
    )
    return ap.parse_args()


def main() -> int:
    args = parse_args()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    order_parquet = (
        Path(args.order_parquet_file).resolve()
        if args.order_parquet_file
        else _resolve_latest("outputs/*_run_order_selector/order_search_summary.parquet")
    )
    order_df = pd.read_parquet(order_parquet)
    order_out = output_dir / "order_search_summary.xlsx"
    write_order_summary_excel(order_df, order_out)
    print(f"Rebuilt order summary workbook: {order_out}")

    multi_parquet_dir = (
        Path(args.multi_parquet_dir).resolve()
        if args.multi_parquet_dir
        else _resolve_latest("outputs/*_run_multi_sku_engine/multi_sku_parquet")
    )
    multi = load_multi_sku_handoff_parquet(multi_parquet_dir)
    skipped_no_order = []
    skipped_df = multi["skipped_products"]
    if (
        not skipped_df.empty
        and {"Product", "Division", "Reason", "Recommended_Model"}.issubset(skipped_df.columns)
    ):
        skipped_no_order = skipped_df[
            skipped_df["Recommended_Model"].fillna("").astype(str).eq("NO_ORDER_IN_FILE")
        ][["Product", "Division", "Reason"]].to_dict("records")
    multi_out = output_dir / "multi_sku_engine.xlsx"
    write_multi_sku_excel(
        df_results=multi["model_summary"],
        df_recommended=multi["recommended_model_summary"],
        df_rankings=multi["model_rankings"],
        holdout_ts=multi["holdout_forecast_actuals"],
        holdout_ts_detail=multi["holdout_forecast_actuals_detail"],
        skipped_no_order=skipped_no_order,
        output_path=multi_out,
    )
    print(f"Rebuilt multi-sku workbook: {multi_out}")

    forecast_parquet = (
        Path(args.forecast_parquet_file).resolve()
        if args.forecast_parquet_file
        else _resolve_latest("outputs/*_run_forecasts/forecast_library.parquet")
    )
    forecast_df = pd.read_parquet(forecast_parquet)
    first_fc_dt = pd.to_datetime(forecast_df["forecast_month"], errors="coerce").min()
    forecast_name = build_forecast_output_filename("stats_model_forecasts.xlsx", first_fc_dt).name
    forecast_out = output_dir / forecast_name
    write_forecast_library_excel(forecast_df, forecast_out)
    print(f"Rebuilt forecast workbook: {forecast_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
