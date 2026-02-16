from __future__ import annotations

import json
from pathlib import Path
from typing import Optional, Union

import numpy as np
import pandas as pd


HOLDOUT_TS_SHEET = "Holdout_Forecast_Actuals"
HOLDOUT_TS_DETAIL_SHEET = "Holdout_Forecast_Actuals_Detail"
FORECAST_LIBRARY_SHEET = "Forecast_Library"


def build_forecast_output_filename(
    base_name: Union[str, Path],
    first_forecast_dt: Optional[pd.Timestamp],
) -> Path:
    base_path = Path(base_name)
    if first_forecast_dt is None or pd.isna(first_forecast_dt):
        return base_path
    try:
        suffix = first_forecast_dt.strftime("%Y-%b")
    except Exception:
        return base_path
    if base_path.suffix:
        return base_path.with_name(f"{base_path.stem}_{suffix}{base_path.suffix}")
    return base_path.with_name(f"{base_path.name}_{suffix}")


def write_order_summary_excel(summary: pd.DataFrame, output_path: Union[str, Path]) -> Path:
    out = Path(output_path)
    summary.to_excel(out, index=False)
    return out


def write_multi_sku_excel(
    *,
    df_results: pd.DataFrame,
    df_recommended: pd.DataFrame,
    df_rankings: pd.DataFrame,
    holdout_ts: pd.DataFrame,
    holdout_ts_detail: pd.DataFrame,
    skipped_no_order: list[dict],
    output_path: Union[str, Path],
    holdout_sheet: str = HOLDOUT_TS_SHEET,
    holdout_detail_sheet: str = HOLDOUT_TS_DETAIL_SHEET,
) -> Path:
    out = Path(output_path)
    recommended_cols = [
        "Product",
        "Division",
        "Recommended_Model",
        "Reason",
        "baseline_model",
        "baseline_mae",
        "baseline_rmse",
        "baseline_rocv",
        "baseline_DA",
        "mae_cutoff",
        "rmse_cutoff",
        "rocv_hard_max",
        "recommended_mae",
        "recommended_rmse",
        "recommended_rocv",
        "recommended_DA",
    ]

    with pd.ExcelWriter(out) as writer:
        df_results.to_excel(writer, index=False, sheet_name="Model_Summary")
        if not df_recommended.empty:
            df_recommended_out = df_recommended.copy()
            for col in recommended_cols:
                if col not in df_recommended_out.columns:
                    df_recommended_out[col] = np.nan
            df_recommended_out = df_recommended_out[recommended_cols]
            df_recommended_out.to_excel(
                writer,
                index=False,
                sheet_name="recommended_model_summary",
            )
        if not df_rankings.empty:
            df_rankings.to_excel(writer, index=False, sheet_name="Model_Rankings")
        if not holdout_ts.empty:
            holdout_ts.to_excel(writer, index=False, sheet_name=holdout_sheet)
        if not holdout_ts_detail.empty:
            holdout_ts_detail.to_excel(writer, index=False, sheet_name=holdout_detail_sheet)
        if skipped_no_order:
            pd.DataFrame(skipped_no_order).to_excel(
                writer,
                index=False,
                sheet_name="Skipped_No_Order",
            )
    return out


def write_forecast_library_excel(
    forecasts: pd.DataFrame,
    output_path: Union[str, Path],
    *,
    sheet_name: str = FORECAST_LIBRARY_SHEET,
) -> Path:
    out = Path(output_path)
    with pd.ExcelWriter(out, engine="openpyxl") as writer:
        forecasts.to_excel(writer, index=False, sheet_name=sheet_name)
    return out


def load_multi_sku_handoff_parquet(parquet_dir: Union[str, Path]) -> dict[str, pd.DataFrame]:
    pdir = Path(parquet_dir)
    manifest_path = pdir / "manifest.json"
    manifest = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    def _name(key: str, default_name: str) -> str:
        return manifest.get(key, default_name)

    data = {
        "model_summary": pd.read_parquet(pdir / _name("model_summary", "model_summary.parquet")),
        "recommended_model_summary": pd.read_parquet(
            pdir / _name("recommended_model_summary", "recommended_model_summary.parquet")
        ),
        "model_rankings": pd.read_parquet(pdir / _name("model_rankings", "model_rankings.parquet")),
        "holdout_forecast_actuals": pd.read_parquet(
            pdir / _name("holdout_forecast_actuals", "holdout_forecast_actuals.parquet")
        ),
        "holdout_forecast_actuals_detail": pd.read_parquet(
            pdir / _name("holdout_forecast_actuals_detail", "holdout_forecast_actuals_detail.parquet")
        ),
    }
    skipped_path = pdir / _name("skipped_products", "skipped_products.parquet")
    data["skipped_products"] = (
        pd.read_parquet(skipped_path) if skipped_path.exists() else pd.DataFrame()
    )
    return data
