import warnings
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", message="No frequency information was provided*")
try:
    from statsmodels.tools.sm_exceptions import ConvergenceWarning, ValueWarning as SMValueWarning
    warnings.filterwarnings("ignore", category=SMValueWarning)
    warnings.filterwarnings("ignore", category=ConvergenceWarning)
except Exception:
    pass

import ast
import argparse
from concurrent.futures import ProcessPoolExecutor, as_completed
import io
import json
import logging
import os
import time
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
from statsmodels.tsa.exponential_smoothing.ets import ETSModel
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from statsmodels.tsa.statespace.sarimax import SARIMAX
from sklearn.metrics import mean_squared_error
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
try:
    from prophet import Prophet
    PROPHET_AVAILABLE = True
except Exception:
    Prophet = None
    PROPHET_AVAILABLE = False

os.environ.setdefault("CMDSTANPY_LOG_LEVEL", "WARNING")
os.environ.setdefault("STAN_LOG_LEVEL", "WARNING")
logging.getLogger("cmdstanpy").setLevel(logging.WARNING)
logging.getLogger("cmdstanpy").propagate = False
logging.getLogger("prophet").setLevel(logging.WARNING)
try:
    import cmdstanpy
    cmdstanpy.utils.get_logger().setLevel(logging.WARNING)
except Exception:
    pass

from src.demand_forecast.data_prep import (
    aggregate_monthly_duplicates,
    find_first_active_date,
    load_summary_report,
    mark_prelaunch_actuals_as_missing,
    mask_stale_bookings,
    merge_summary_regressors,
    normalize_code,
)
from src.demand_forecast.exog import (
    build_feature_frame,
    filter_summary_product,
    load_pipeline_history as _load_pipeline_history_shared,
    load_sf_product_reference as _load_sf_product_reference_shared,
    month_start,
    normalize_key,
    parse_close_date,
    parse_snapshot_month,
)
from src.demand_forecast.metrics import (
    compute_wape,
    month_diff,
    rolling_origin_cv_sba,
    safe_mae,
    safe_nanmean,
    safe_rmse,
    sba_forecast_value,
)
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.sql import connect as _connect_sql
from src.demand_forecast.discontinued import exclude_discontinued_rows, load_discontinued_sku_map
from src.demand_forecast.probability_scale import (
    POLICY_FAIL,
    ProbabilityScaleError,
    add_policy_argument as add_probability_scale_policy_argument,
    enforce_probability_scale,
)
from src.demand_forecast.pipeline_zero_line import (
    add_policy_argument as add_pipeline_zero_line_policy_argument,
)
from src.demand_forecast.transition import apply_product_transitions
from src.demand_forecast.contracts import (
    CONTRACT_SCHEMA_VERSION,
    MULTI_SKU_INPUT_CONTRACT,
    ORDER_SUMMARY_CONTRACT,
    validate_dataframe_contract,
)
from src.demand_forecast.preflight import (
    ExcelDependency,
    SqlDependency,
    allows_implicit_excel_fallback,
    check_excel_dependencies,
    check_sql_dependencies,
    required_preflight_passed,
    validate_fallback_policy,
    write_preflight_artifact,
)
from src.demand_forecast.runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_input_file,
    resolve_optional_input_file,
)
from src.demand_forecast.stage_outputs import write_multi_sku_excel
from src.demand_forecast.observability import write_stage_metrics

# ===========================
# 1. CONFIG
# ===========================

BASE_DIR = Path(__file__).resolve().parents[2]
SALESFORCE_RAW_DIR = BASE_DIR / "data" / "raw" / "salesforce"
SALESFORCE_PROCESSED_DIR = BASE_DIR / "data" / "processed" / "salesforce"
SALESFORCE_INTERIM_DIR = BASE_DIR / "data" / "interim" / "salesforce"
LEGACY_SALESFORCE_DIR = BASE_DIR / "salesforce_data"

INPUT_FILE = BASE_DIR / "all_products_actuals_and_bookings.xlsx"  # <--- change to your file
REVISED_ACTUALS_FILE = BASE_DIR / "all_products_actuals_and_bookings_revised.xlsx"
REVISED_ACTUALS_SHEET = "Revised Actuals"
OUTPUT_FILE = BASE_DIR / "multi_sku_engine.xlsx"
OUTPUT_DIR = BASE_DIR / "outputs"
HOLDOUT_TS_CSV = OUTPUT_DIR / "holdout_forecast_actuals.csv"
HOLDOUT_TS_SHEET = "Holdout_Forecast_Actuals"
HOLDOUT_TS_DETAIL_CSV = OUTPUT_DIR / "holdout_forecast_actuals_detail.csv"
HOLDOUT_TS_DETAIL_SHEET = "Holdout_Forecast_Actuals_Detail"
ORDER_FILE = BASE_DIR / "order_search_summary.xlsx"       # per-SKU SARIMA orders
NOTES_FILE = BASE_DIR / "sarima_order_overrides.xlsx"                              # manual order overrides
ENABLE_ML_CHALLENGER = True
ENABLE_PROPHET_CHALLENGER = True
QUIET_MODEL_OUTPUT = True
SKU_SUMMARY_ONLY = True
PIPELINE_FILES = sorted(SALESFORCE_RAW_DIR.glob("Merged Salesforce Pipeline *.xlsx"))
if not PIPELINE_FILES:
    PIPELINE_FILES = sorted(LEGACY_SALESFORCE_DIR.glob("Merged Salesforce Pipeline *.xlsx"))
SUMMARY_REPORT_NAME = "Salesforce Pipeline Monthly Summary.xlsx"
SUMMARY_PATH = SALESFORCE_PROCESSED_DIR / SUMMARY_REPORT_NAME
if not SUMMARY_PATH.exists():
    SUMMARY_PATH = SALESFORCE_INTERIM_DIR / SUMMARY_REPORT_NAME
if not SUMMARY_PATH.exists():
    SUMMARY_PATH = LEGACY_SALESFORCE_DIR / SUMMARY_REPORT_NAME
PRODUCT_CATALOG_PATH = BASE_DIR / "product_catalog_master.xlsx"
SF_PRODUCT_REFERENCE_PATHS = [
    BASE_DIR / "data" / "raw" / "sf_product_reference_key.csv",
    SALESFORCE_RAW_DIR / "sf_product_reference_key.csv",
    LEGACY_SALESFORCE_DIR / "sf_product_reference_key.csv",
    BASE_DIR / "sf_product_reference_key.csv",
    BASE_DIR / "ML_model_testing" / "sf_product_reference_key.csv",
]
PIPELINE_ML_MODEL_NAME = "ML_GBR_PIPELINE"

# Column names - adjust if your master file uses different names
COL_PRODUCT = "Product"
COL_DIVISION = "Division"
COL_DATE = "Month"
COL_ACTUALS = "Actuals"
COL_NEW_OPPORTUNITIES = "New_Opportunities"
COL_OPEN_OPPS = "Open_Opportunities"
COL_BOOKINGS = "Bookings"
COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY = "Median_Months_Since_Last_Activity"
COL_OPEN_NOT_MODIFIED_90_DAYS = "Open_Not_Modified_90_Days"
COL_PCT_OPEN_NOT_MODIFIED_90_DAYS = "Pct_Open_Not_Modified_90_Days"
COL_EARLY_TO_LATE_RATIO = "Early_to_Late_Ratio"

# Evaluation config
TEST_HORIZON = 12       # last 12 months as holdout for Test MAE/RMSE
MIN_TEST_WINDOW = 6     # minimum holdout months for adaptive test window
MIN_OBS_TOTAL = 30      # minimum total points to attempt modeling
ROCV_MIN_OBS = 24       # minimum obs for rolling-origin CV
ROCV_HORIZON = 1        # 1-step ahead in ROCV

# Recommended model selection thresholds
MAE_TOLERANCE = 0.20
RMSE_TOLERANCE = 0.20
ROCV_HARD_MULTIPLIER = 1.50
ROCV_PREFERRED_LOWER = 0.85
ROCV_PREFERRED_UPPER = 1.15
ROCV_TOO_SMOOTH = 0.70
ROCV_TOO_NOISY = 1.5
DA_MIN_PERIODS = 6
DA_IMPROVEMENT_PP = 0.10
DA_CLOSE_MAE_TOL = 0.05
BASELINE_MAE_ZERO_EPS = 1e-9  # treat MAE at or below this as effectively zero
ETS_SEASONAL_PERIODS = 12     # monthly data
SBA_ALPHA = 0.1
BLEND_SOFTMAX_TAU = 0.10
BLEND_EPS = 1e-9
BLEND_MODEL_NAME = "BLENDED_SOFTMAX"
SQL_DEFAULTS = load_sql_defaults()


# ===========================
# 2. HELPER FUNCTIONS
# ===========================

def _parse_args():
    parser = argparse.ArgumentParser(description="Multi-SKU SARIMA/SARIMAX/ETS/ML evaluation engine")
    parser.add_argument("--data-source", choices=["auto", "sql", "excel"], default="sql")
    parser.add_argument(
        "--fallback-policy",
        choices=["never", "manual", "auto"],
        default="never",
        help="Controls SQL->Excel fallback behavior when --data-source auto.",
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--model-run-id", default=None, help="Run id for SQL-backed order table.")
    parser.add_argument(
        "--write-mode",
        choices=["db", "excel", "both"],
        default="db",
        help="Output mode: db keeps run artifacts only; excel publishes canonical files; both does both.",
    )
    parser.add_argument(
        "--sku-pairs",
        default="",
        help='Optional comma-separated Product:Division filter, e.g. "204:D100,224:D100".',
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Max worker processes for SARIMAX candidate evaluation. Default uses conservative auto cap.",
    )
    parser.add_argument("--disable-ml", action="store_true", help="Disable ML challenger evaluation")
    parser.add_argument("--disable-prophet", action="store_true", help="Disable Prophet challenger evaluation")
    parser.add_argument(
        "--disable-salesforce",
        action="store_true",
        help="Disable Salesforce summary/pipeline influence for counterfactual experiments.",
    )
    add_probability_scale_policy_argument(parser)
    add_pipeline_zero_line_policy_argument(parser)
    parser.add_argument(
        "--compare-model-selection",
        action="store_true",
        help="Generate old vs new model selection comparison reports after the run.",
    )
    parser.add_argument(
        "--as-of-month",
        default=None,
        help="Point-in-time cutoff YYYY-MM: only input rows with Month strictly before this month are used.",
    )
    parser.add_argument(
        "--min-exog-corr",
        type=float,
        default=0.0,
        help="Minimum |correlation| (max of Pearson/Spearman on train window) for a SARIMAX exog variant "
             "to be evaluated. 0 = no gate (legacy).",
    )
    parser.add_argument(
        "--bias-window",
        choices=["full", "trailing4"],
        default="full",
        help="Bias-override window: full = legacy 12-month holdout bias; trailing4 = last 4 holdout months only.",
    )
    parser.add_argument(
        "--mask-stale-bookings",
        action="store_true",
        help=(
            "Mask pre-2023 Bookings as missing before modeling (the 2026-07 scan showed "
            "2022 bookings are absent-not-zero in fact_actuals_monthly)."
        ),
    )
    parser.add_argument(
        "--bias-streak-relax",
        action="store_true",
        help=(
            "Relax the bias-override gate (improvement ratio 0.70->0.85, MAE tolerance "
            "0.10->0.20) for SKUs whose baseline shows a >=4-month same-sign holdout error "
            "streak at >=20%% trailing bias. Pair with --bias-window trailing4."
        ),
    )
    return parser.parse_args()


def _parse_sku_pairs(raw: str) -> Optional[set]:
    if not raw.strip():
        return None
    pairs = set()
    for token in raw.split(","):
        val = token.strip()
        if not val:
            continue
        if ":" not in val:
            raise ValueError(f"Invalid --sku-pairs token: {val}")
        p, d = val.split(":", 1)
        pairs.add((normalize_code(p), normalize_code(d)))
    return pairs


def _filter_to_sku_pairs(df: pd.DataFrame, sku_filter: Optional[set]) -> pd.DataFrame:
    if not sku_filter or df.empty:
        return df
    out = df.copy()
    out["_prod_norm"] = out[COL_PRODUCT].apply(normalize_code)
    out["_div_norm"] = out[COL_DIVISION].astype(str).apply(normalize_code)
    mask = pd.MultiIndex.from_arrays([out["_prod_norm"], out["_div_norm"]]).isin(sku_filter)
    out = out[mask].drop(columns=["_prod_norm", "_div_norm"])
    return out


@contextmanager
def quiet_output(enabled: bool = True):
    if not enabled:
        yield
        return
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        yield


def sku_log(message: str):
    if not SKU_SUMMARY_ONLY:
        print(message)


def format_sku_summary(idx, total, prod, div, ran=None, skipped=None, chosen=None, note=None):
    ran = ran or []
    skipped = skipped or []
    parts = [f"[{idx}/{total}] {prod}/{div}"]
    if chosen:
        parts.append(f"chosen={chosen}")
    if ran:
        parts.append("ran=" + ",".join(ran))
    if skipped:
        parts.append("skipped=" + ",".join(skipped))
    if note:
        parts.append(f"note={note}")
    return " | ".join(parts)


def last_completed_month(reference_date: Optional[pd.Timestamp] = None) -> pd.Timestamp:
    """Return the last fully completed month based on the reference date."""
    ref = pd.Timestamp(reference_date) if reference_date is not None else pd.Timestamp.today()
    ref = ref.normalize()
    first_of_month = ref.replace(day=1)
    return first_of_month - pd.DateOffset(months=1)


def filter_to_completed_months(
    df: pd.DataFrame,
    date_col: str = COL_DATE,
    cutoff: Optional[pd.Timestamp] = None,
) -> pd.DataFrame:
    """Drop rows after the last fully completed month."""
    df = df.copy()
    if date_col not in df.columns:
        return df
    cutoff = cutoff if cutoff is not None else last_completed_month()
    df[date_col] = pd.to_datetime(df[date_col], errors="coerce")
    return df[df[date_col] <= cutoff].copy()


def _as_of_cutoff_ts(as_of_month: Optional[str]) -> Optional[pd.Timestamp]:
    """First-of-month timestamp for --as-of-month; input rows must be strictly before it."""
    if not as_of_month:
        return None
    return pd.Period(str(as_of_month), freq="M").to_timestamp()


def _filter_month_col_before(
    df: pd.DataFrame,
    as_of_month: Optional[str],
    month_col: str = "Month",
) -> pd.DataFrame:
    """Keep rows whose month_col parses strictly before the as-of month (PIT replay)."""
    cutoff_ts = _as_of_cutoff_ts(as_of_month)
    if cutoff_ts is None or df.empty or month_col not in df.columns:
        return df
    months = pd.to_datetime(df[month_col], errors="coerce")
    return df[months.notna() & (months < cutoff_ts)].copy()


def _add_holdout_horizon(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce")
    df = df.dropna(subset=["Date"])
    df["Horizon"] = (
        df.groupby([COL_PRODUCT, COL_DIVISION])["Date"]
        .rank(method="dense")
        .astype(int)
    )
    return df


def _blend_family(model_name: str) -> Optional[str]:
    if model_name == "SARIMA_baseline":
        return "SARIMA"
    if model_name.startswith("SARIMAX"):
        return "SARIMAX"
    if model_name == "ETS_baseline":
        return "ETS"
    if model_name == "SBA":
        return "SBA"
    if model_name == "PROPHET":
        return "PROPHET"
    if model_name in {"ML_GBR", PIPELINE_ML_MODEL_NAME}:
        return "ML"
    return None


def _softmax_weights_from_wape(wape_by_family: Dict[str, float], tau: float) -> Dict[str, float]:
    if not wape_by_family:
        return {}
    finite = {k: v for k, v in wape_by_family.items() if np.isfinite(v)}
    if not finite:
        return {}
    best = min(finite.values())
    denom = max(best, BLEND_EPS)
    weights = {}
    for fam, wape in finite.items():
        gap = (wape - best) / denom
        weights[fam] = float(np.exp(-gap / max(tau, BLEND_EPS)))
    total = sum(weights.values())
    if total <= BLEND_EPS:
        return {}
    return {fam: w / total for fam, w in weights.items()}


def _build_softmax_blend(
    holdout_df: pd.DataFrame,
    metrics_list: List[dict],
    tau: float = BLEND_SOFTMAX_TAU,
) -> Tuple[Optional[dict], pd.DataFrame, List[dict]]:
    if holdout_df.empty:
        return None, pd.DataFrame(), []

    df = _add_holdout_horizon(holdout_df)
    df["Family"] = df["Model"].apply(_blend_family)
    df = df[df["Family"].notna()]
    if df.empty:
        return None, pd.DataFrame(), []

    # Choose best model per family by overall WAPE on the holdout.
    overall_wape = (
        df.groupby(["Family", "Model"], dropna=False)
        .apply(lambda g: compute_wape(g["Actual"], g["Forecast"]))
        .reset_index(name="WAPE")
    )
    overall_wape = overall_wape[np.isfinite(overall_wape["WAPE"])]
    if overall_wape.empty:
        return None, pd.DataFrame(), []

    selected = {}
    for family, group in overall_wape.groupby("Family"):
        best_row = group.sort_values("WAPE", ascending=True).iloc[0]
        selected[family] = best_row["Model"]

    overall_wape_map = {
        fam: overall_wape.loc[overall_wape["Model"] == model, "WAPE"].min()
        for fam, model in selected.items()
    }
    overall_weights = _softmax_weights_from_wape(overall_wape_map, tau)

    # Per-horizon weights (using chosen model per family).
    weight_rows = []
    weights_by_horizon = {}
    for horizon, h_df in df.groupby("Horizon"):
        wape_by_family = {}
        for family, model in selected.items():
            g = h_df[h_df["Model"] == model]
            if g.empty:
                continue
            wape = compute_wape(g["Actual"], g["Forecast"])
            if np.isfinite(wape):
                wape_by_family[family] = wape
        weights = _softmax_weights_from_wape(wape_by_family, tau)
        if not weights:
            continue
        weights_by_horizon[int(horizon)] = {
            selected[fam]: weight for fam, weight in weights.items()
        }
        for family, weight in weights.items():
            weight_rows.append({
                COL_PRODUCT: h_df[COL_PRODUCT].iloc[0],
                COL_DIVISION: h_df[COL_DIVISION].iloc[0],
                "Horizon": int(horizon),
                "Model_Family": family,
                "Model": selected[family],
                "WAPE": wape_by_family.get(family, np.nan),
                "Weight": weight,
                "Tau": tau,
                "Weight_Source": "holdout_horizon",
            })

    selected_models = list(selected.values())
    df_sel = df[df["Model"].isin(selected_models)]
    if df_sel.empty:
        return None, pd.DataFrame(), weight_rows

    pivot = df_sel.pivot_table(
        index=[COL_PRODUCT, COL_DIVISION, "Date", "Horizon"],
        columns="Model",
        values="Forecast",
        aggfunc="mean",
    )
    actuals = (
        df_sel.groupby([COL_PRODUCT, COL_DIVISION, "Date", "Horizon"])["Actual"]
        .mean()
    )
    blended_rows = []
    for idx, row in pivot.iterrows():
        prod, div, date, horizon = idx
        weights = weights_by_horizon.get(int(horizon))
        if not weights:
            weights = {selected[fam]: w for fam, w in overall_weights.items()}
        if not weights:
            continue
        total = 0.0
        weight_sum = 0.0
        for model_name, weight in weights.items():
            if model_name in row and np.isfinite(row[model_name]):
                total += weight * row[model_name]
                weight_sum += weight
        if weight_sum <= BLEND_EPS:
            continue
        blended_rows.append({
            COL_PRODUCT: prod,
            COL_DIVISION: div,
            "Model": BLEND_MODEL_NAME,
            "Date": pd.to_datetime(date),
            "Actual": actuals.loc[idx],
            "Forecast": total / weight_sum,
        })

    blended_holdout = pd.DataFrame(blended_rows)
    if blended_holdout.empty:
        return None, pd.DataFrame(), weight_rows

    blend_mae = safe_mae(blended_holdout["Actual"].values, blended_holdout["Forecast"].values)
    blend_rmse = safe_rmse(blended_holdout["Actual"].values, blended_holdout["Forecast"].values)
    blend_wape = compute_wape(blended_holdout["Actual"], blended_holdout["Forecast"])

    rocv_map = {m.get("Model"): m.get("ROCV_MAE", np.nan) for m in metrics_list}
    rocv_weight_sum = 0.0
    rocv_total = 0.0
    for family, model_name in selected.items():
        weight = overall_weights.get(family)
        rocv_val = rocv_map.get(model_name, np.nan)
        if weight is None or not np.isfinite(rocv_val):
            continue
        rocv_total += weight * rocv_val
        rocv_weight_sum += weight
    blend_rocv = rocv_total / rocv_weight_sum if rocv_weight_sum > BLEND_EPS else np.nan

    blend_metrics = {
        "Model": BLEND_MODEL_NAME,
        "Test_MAE": blend_mae,
        "Test_RMSE": blend_rmse,
        "ROCV_MAE": blend_rocv,
        "AIC": np.nan,
        "BIC": np.nan,
        "WAPE": blend_wape,
        "Skip_Reason": "",
        "Forecast_valid": True,
    }
    return blend_metrics, blended_holdout, weight_rows


def _build_holdout_df(
    product,
    division,
    model,
    dates,
    actuals,
    forecasts,
    extra_cols: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    df = pd.DataFrame({
        COL_PRODUCT: product,
        COL_DIVISION: division,
        "Model": model,
        "Date": pd.to_datetime(dates, errors="coerce"),
        "Actual": pd.to_numeric(actuals, errors="coerce"),
        "Forecast": pd.to_numeric(forecasts, errors="coerce"),
    })
    if extra_cols is not None and not extra_cols.empty:
        extras = extra_cols.reset_index(drop=True)
        if len(extras) == len(df):
            for col in extras.columns:
                df[col] = extras[col].values
    return df


def _canonicalize_holdout_monthly(df: pd.DataFrame) -> pd.DataFrame:
    """Collapse holdout to one row per Product/Division/Model/Date for fair model comparisons."""
    if df.empty:
        return df
    out = df.copy()
    out["Date"] = pd.to_datetime(out["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    out["Actual"] = pd.to_numeric(out["Actual"], errors="coerce")
    out["Forecast"] = pd.to_numeric(out["Forecast"], errors="coerce")
    out = out.dropna(subset=[COL_PRODUCT, COL_DIVISION, "Model", "Date", "Actual", "Forecast"])
    if out.empty:
        return out
    monthly = (
        out.groupby([COL_PRODUCT, COL_DIVISION, "Model", "Date"], dropna=False, as_index=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
    )
    return monthly[[COL_PRODUCT, COL_DIVISION, "Model", "Date", "Actual", "Forecast"]]


@dataclass
class ModelBundle:
    adjustment_model: Optional[Pipeline]
    adjustment_features: List[str]


def load_feature_mode(product_id: str, division: str, catalog: pd.DataFrame) -> str:
    group_key = (
        catalog["group_key_norm"]
        if "group_key_norm" in catalog.columns
        else catalog["group_key"].astype(str).apply(normalize_code)
    )
    business_unit = (
        catalog["business_unit_code_str"]
        if "business_unit_code_str" in catalog.columns
        else catalog["business_unit_code"].astype(str).apply(normalize_code)
    )
    match = catalog[
        (group_key == normalize_code(product_id))
        & (business_unit == normalize_code(division))
    ]
    if match.empty or "salesforce_feature_mode" not in match.columns:
        raise RuntimeError(
            f"salesforce_feature_mode not found for product {product_id} / {division}."
        )
    mode_raw = str(match.iloc[0]["salesforce_feature_mode"]).strip().lower()
    if mode_raw == "dollars":
        mode_raw = "revenue"
    if mode_raw not in {"quantity", "revenue"}:
        raise RuntimeError(f"Unsupported salesforce_feature_mode: {mode_raw}")
    return mode_raw


def load_sf_product_reference() -> pd.DataFrame:
    return _load_sf_product_reference_shared(SF_PRODUCT_REFERENCE_PATHS)



def load_pipeline_history(
    product_id: str,
    division: str,
    sf_codes: Optional[List[str]] = None,
    pipeline_all: Optional[pd.DataFrame] = None,
    pipeline_preprocessed: bool = False,
    zero_line_policy: Optional[str] = None,
) -> pd.DataFrame:
    return _load_pipeline_history_shared(
        product_id=product_id,
        division=division,
        sf_codes=sf_codes,
        pipeline_all=pipeline_all,
        pipeline_preprocessed=pipeline_preprocessed,
        pipeline_files=PIPELINE_FILES,
        zero_line_policy=zero_line_policy,
    )



def build_baseline_features(y: pd.Series) -> pd.DataFrame:
    y = pd.Series(y).astype(float)
    features = pd.DataFrame(index=y.index)
    features["y_lag1"] = y.shift(1)
    features["y_lag2"] = y.shift(2)
    features["y_lag3"] = y.shift(3)
    if len(y.dropna()) >= 24:
        features["y_lag12"] = y.shift(12)
    features["month_of_year"] = y.index.month
    features["trend_index"] = np.arange(len(y))
    return features


def train_baseline_model(actuals_series: pd.Series):
    features = build_baseline_features(actuals_series)
    df_ml = pd.concat([features, actuals_series.rename("y")], axis=1).dropna()
    if len(df_ml) <= 5:
        raise RuntimeError("Insufficient rows for baseline ML training.")

    model = GradientBoostingRegressor(random_state=42)
    model.fit(df_ml.drop(columns=["y"]), df_ml["y"])
    preds = pd.Series(model.predict(df_ml.drop(columns=["y"])), index=df_ml.index)
    feature_columns = list(df_ml.drop(columns=["y"]).columns)
    return model, feature_columns, preds


def forecast_baseline_recursive(
    model: GradientBoostingRegressor,
    y_history: List[float],
    last_date: pd.Timestamp,
    horizon: int,
    feature_columns: List[str],
) -> pd.Series:
    preds = []
    history = list(y_history)
    start_trend = len(history)
    include_lag12 = "y_lag12" in feature_columns

    for step in range(1, horizon + 1):
        future_date = last_date + pd.DateOffset(months=step)
        if len(history) < 3 or (include_lag12 and len(history) < 12):
            raise RuntimeError("Insufficient history for baseline recursive forecast.")

        row = {
            "y_lag1": history[-1],
            "y_lag2": history[-2],
            "y_lag3": history[-3],
            "month_of_year": future_date.month,
            "trend_index": start_trend + (step - 1),
        }
        if include_lag12:
            row["y_lag12"] = history[-12]

        X_next = pd.DataFrame([row])[feature_columns]
        y_next = float(model.predict(X_next)[0])
        preds.append(y_next)
        history.append(y_next)

    index = pd.date_range(start=last_date + pd.DateOffset(months=1), periods=horizon, freq="MS")
    return pd.Series(preds, index=index)


def baseline_forecast_for_snapshot(
    actuals_series: pd.Series,
    snapshot_month: pd.Timestamp,
    horizon: int,
) -> Optional[pd.Series]:
    snapshot_ts = pd.Timestamp(snapshot_month)
    cutoff = snapshot_ts - pd.DateOffset(months=1)
    history = actuals_series[actuals_series.index <= cutoff].dropna()
    if history.empty or horizon <= 0:
        return None
    try:
        model, feature_cols, _ = train_baseline_model(history)
    except RuntimeError:
        return None
    try:
        forecast = forecast_baseline_recursive(
            model=model,
            y_history=list(history.values),
            last_date=history.index.max(),
            horizon=horizon,
            feature_columns=feature_cols,
        )
    except RuntimeError:
        return None
    return forecast


def train_models(df: pd.DataFrame) -> ModelBundle:
    adjustment_features = [
        "months_ahead",
        "target_month_num",
        "pipeline_primary",
        "pipeline_stage_weighted_primary",
        "delta_pipeline",
        "pct_delta_pipeline",
        "pipeline_coverage",
        "pipeline_slip_adjusted_primary",
        "pipeline_due_1m",
        "pipeline_due_2m",
        "pipeline_due_3m",
        "pipeline_stage_weighted_due_1m",
        "pipeline_stage_weighted_due_2m",
        "pipeline_stage_weighted_due_3m",
        "pipeline_slip_adjusted_due_1m",
        "pipeline_slip_adjusted_due_2m",
        "pipeline_slip_adjusted_due_3m",
        "slippage_months",
        "baseline_pred",
    ]
    summary_feature_prefix = "summary_"
    summary_cols = [col for col in df.columns if col.startswith(summary_feature_prefix)]
    candidate_summary = ["summary_primary", "summary_primary_coverage"] + summary_cols
    summary_available = [col for col in candidate_summary if df[col].notna().any()]
    adjustment_features.extend(summary_available)

    df = df.copy()
    df = df.dropna(subset=["actuals", "baseline_pred"])
    df["residual"] = df["actuals"] - df["baseline_pred"]

    adjustment_model = None
    if df[adjustment_features].notna().any().any():
        adjustment_model = Pipeline(
            steps=[
                ("imputer", SimpleImputer(strategy="median")),
                (
                    "model",
                    GradientBoostingRegressor(
                        n_estimators=250,
                        learning_rate=0.05,
                        max_depth=3,
                        random_state=42,
                    ),
                ),
            ]
        )
        adjustment_model.fit(df[adjustment_features], df["residual"])

    return ModelBundle(
        adjustment_model=adjustment_model,
        adjustment_features=adjustment_features,
    )


def predict_with_models(df: pd.DataFrame, bundle: ModelBundle) -> pd.DataFrame:
    output = df.copy()

    if bundle.adjustment_model is not None:
        output["adjustment_pred"] = bundle.adjustment_model.predict(
            output[bundle.adjustment_features]
        )
    else:
        output["adjustment_pred"] = 0.0

    output["final_pred"] = output["baseline_pred"] + output["adjustment_pred"]
    output["final_pred"] = output["final_pred"].clip(lower=0.0)
    return output


def compute_rolling_cv_mae(training: pd.DataFrame, holdout_months: int) -> float:
    if training.empty:
        return np.nan
    target_months = sorted(training["target_month"].dropna().unique())
    if len(target_months) < holdout_months:
        return np.nan
    holdout_targets = target_months[-holdout_months:]
    fold_mae = []
    for cutoff in holdout_targets:
        train_df = training[training["target_month"] < cutoff].copy()
        test_df = training[training["target_month"] == cutoff].copy()
        if train_df.empty or test_df.empty:
            continue
        bundle = train_models(train_df)
        preds = predict_with_models(test_df, bundle)
        abs_err = (preds["final_pred"] - preds["actuals"]).abs()
        if not abs_err.empty:
            fold_mae.append(float(abs_err.mean()))
    return float(np.mean(fold_mae)) if fold_mae else np.nan


def _compute_test_window(history_months: int) -> int:
    """Adaptive test window: reserve at most half of non-zero history for holdout."""
    if history_months <= 0:
        return TEST_HORIZON
    adaptive = min(TEST_HORIZON, history_months // 2)
    return max(MIN_TEST_WINDOW, adaptive)


def _regressor_failure_metrics(model_name):
    """Consistent fallback metrics when a regressor model cannot be fit."""
    return {
        "Model": model_name,
        "Test_MAE": 1e9,
        "Test_RMSE": 1e9,
        "AIC": np.nan,
        "BIC": np.nan,
        "ROCV_MAE": np.nan,
        "Regressor_coef": np.nan,
        "Regressor_pvalue": np.nan,
        "Regressor_corr_pearson": np.nan,
        "Regressor_corr_spearman": np.nan,
    }


def _compute_regressor_correlations(y_train, exog_train_raw):
    """Return Pearson/Spearman correlations on aligned non-null train rows."""
    y_num = pd.to_numeric(pd.Series(y_train), errors="coerce")
    x_num = pd.to_numeric(pd.Series(exog_train_raw), errors="coerce")
    aligned = pd.concat([y_num.rename("y"), x_num.rename("x")], axis=1).dropna()
    if len(aligned) < 8:
        return np.nan, np.nan
    if aligned["y"].nunique(dropna=True) <= 1 or aligned["x"].nunique(dropna=True) <= 1:
        return np.nan, np.nan
    pearson = aligned["y"].corr(aligned["x"], method="pearson")
    spearman = aligned["y"].corr(aligned["x"], method="spearman")
    return float(pearson) if pd.notna(pearson) else np.nan, float(spearman) if pd.notna(spearman) else np.nan


def build_rocv_spec(y_series, exog_series=None, min_obs=ROCV_MIN_OBS, horizon=ROCV_HORIZON):
    """
    Precompute the rolling-origin windows and cleaned series used in ROCV.
    This avoids recomputing masks/splits for every candidate.
    """
    y_clean = pd.Series(y_series).copy()
    if exog_series is not None:
        exog_clean = pd.Series(exog_series).copy()

        # Drop rows where exog or y are NaN to avoid exog NaN errors
        mask = (~y_clean.isna()) & (~exog_clean.isna())
        y_clean = y_clean[mask]
        exog_clean = exog_clean[mask]
    else:
        y_clean = y_clean.dropna()
        exog_clean = None

    n = len(y_clean)
    origins = []
    if n >= min_obs + horizon:
        for origin in range(min_obs, n - horizon + 1):
            if exog_clean is not None:
                exog_train = exog_clean.iloc[:origin]
                exog_future = exog_clean.iloc[origin:origin + horizon]
                if exog_train.isna().any() or exog_future.isna().any():
                    continue
            origins.append(origin)

    return {
        "y_clean": y_clean,
        "exog_clean": exog_clean,
        "origins": origins,
        "horizon": horizon
    }


def rolling_origin_cv_precomputed(rocv_spec, order=None, seasonal_order=None):
    """
    Rolling-origin cross validation using precomputed splits/cleaned series.
    """
    if rocv_spec is None:
        return np.nan

    y_clean = rocv_spec["y_clean"]
    exog_clean = rocv_spec.get("exog_clean")
    origins = rocv_spec.get("origins", [])
    horizon = rocv_spec.get("horizon", ROCV_HORIZON)

    if not origins:
        return np.nan

    errors = []
    for origin in origins:
        y_train = y_clean.iloc[:origin]
        y_test_point = y_clean.iloc[origin:origin + horizon]

        try:
            if exog_clean is not None:
                exog_train = exog_clean.iloc[:origin]
                exog_future = exog_clean.iloc[origin:origin + horizon]
                res = fit_sarimax(y_train, exog_train, order, seasonal_order)
                preds = res.get_forecast(steps=horizon, exog=exog_future).predicted_mean
            else:
                res = fit_sarima_baseline(y_train, order, seasonal_order)
                preds = res.get_forecast(steps=horizon).predicted_mean
        except Exception:
            continue

        err = safe_mae(y_test_point.values, preds.values)
        if not np.isnan(err):
            errors.append(err)

    if len(errors) == 0:
        return np.nan

    return float(np.mean(errors))


def _series_is_nonnegative(y_series) -> bool:
    """Treat zeros as positive for multiplicative eligibility checks."""
    y_clean = pd.Series(y_series).dropna()
    if y_clean.empty:
        return False
    return (y_clean >= 0).all()


def _ets_candidate_specs(y_series) -> List[dict]:
    """Build a small, industry-standard ETS candidate grid."""
    allow_mul = _series_is_nonnegative(y_series)
    error_opts = ["add"] + (["mul"] if allow_mul else [])
    trend_opts = [None, "add"]
    seasonal_opts = [None, "add"] + (["mul"] if allow_mul else [])

    candidates = []
    for error in error_opts:
        for trend in trend_opts:
            damped_opts = [False] if trend is None else [False, True]
            for damped in damped_opts:
                for seasonal in seasonal_opts:
                    candidates.append({
                        "error": error,
                        "trend": trend,
                        "damped_trend": damped,
                        "seasonal": seasonal,
                        "seasonal_periods": ETS_SEASONAL_PERIODS if seasonal is not None else None,
                    })
    return candidates


def _info_criterion(res) -> float:
    """Prefer AICc when available; fall back to AIC."""
    aicc = getattr(res, "aicc", None)
    if aicc is not None and np.isfinite(aicc):
        return float(aicc)
    aic = getattr(res, "aic", None)
    if aic is not None and np.isfinite(aic):
        return float(aic)
    return np.inf


def _fit_ets_candidate(y_train, spec, use_state_space: bool):
    """Fit a single ETS candidate using the requested backend."""
    if use_state_space:
        model = ETSModel(
            y_train,
            error=spec["error"],
            trend=spec["trend"],
            damped_trend=spec["damped_trend"],
            seasonal=spec["seasonal"],
            seasonal_periods=spec["seasonal_periods"],
            initialization_method="estimated",
        )
        with quiet_output(QUIET_MODEL_OUTPUT):
            return model.fit(disp=False)

    model = ExponentialSmoothing(
        y_train,
        trend=spec["trend"],
        damped_trend=spec["damped_trend"] if spec["trend"] is not None else False,
        seasonal=spec["seasonal"],
        seasonal_periods=spec["seasonal_periods"] if spec["seasonal"] is not None else None,
        initialization_method="estimated",
    )
    with quiet_output(QUIET_MODEL_OUTPUT):
        return model.fit(optimized=True, disp=False)


def _select_best_ets_model(y_train, context: str = ""):
    """Choose the best ETS candidate by AICc (or AIC) within a SKU."""
    best_res = None
    best_spec = None
    best_score = np.inf

    for spec in _ets_candidate_specs(y_train):
        try:
            res = _fit_ets_candidate(y_train, spec, use_state_space=True)
            score = _info_criterion(res)
        except Exception as exc:
            sku_log(f"[WARN] ETSModel failed ({spec}){context}: {exc}")
            continue

        if score < best_score:
            best_res = res
            best_spec = spec
            best_score = score

    if best_res is not None:
        return best_res, best_spec, "ETSModel"

    # Fallback: only if ETSModel cannot fit anything
    for spec in _ets_candidate_specs(y_train):
        if spec["error"] != "add":
            continue
        try:
            res = _fit_ets_candidate(y_train, spec, use_state_space=False)
            score = _info_criterion(res)
        except Exception as exc:
            sku_log(f"[WARN] ExponentialSmoothing failed ({spec}){context}: {exc}")
            continue

        if score < best_score:
            best_res = res
            best_spec = spec
            best_score = score

    if best_res is None:
        return None, None, None
    return best_res, best_spec, "ExponentialSmoothing"


def _forecast_ets(res, steps, index):
    """Forecast ETS model and align to the provided index."""
    mean = None
    try:
        forecast_res = res.get_forecast(steps=steps)
        mean = forecast_res.predicted_mean
    except Exception:
        if hasattr(res, "forecast"):
            mean = res.forecast(steps=steps)

    if mean is None:
        raise ValueError("ETS forecast failed")
    return pd.Series(mean, index=index)


def rolling_origin_cv_ets_precomputed(rocv_spec, ets_spec, impl, horizon=ROCV_HORIZON):
    """Rolling-origin CV for ETS using a fixed spec and backend."""
    if rocv_spec is None:
        return np.nan

    y_clean = rocv_spec["y_clean"]
    origins = rocv_spec.get("origins", [])
    if not origins:
        return np.nan

    errors = []
    for origin in origins:
        y_train = y_clean.iloc[:origin]
        y_test_point = y_clean.iloc[origin:origin + horizon]

        try:
            res = _fit_ets_candidate(y_train, ets_spec, use_state_space=(impl == "ETSModel"))
            preds = _forecast_ets(res, steps=horizon, index=y_test_point.index)
        except Exception:
            continue

        err = safe_mae(y_test_point.values, preds.values)
        if not np.isnan(err):
            errors.append(err)

    if len(errors) == 0:
        return np.nan
    return float(np.mean(errors))


def build_ml_features(df_sku: pd.DataFrame) -> pd.DataFrame:
    """
    Build ML features for a single SKU.
    Features are lagged target, calendar, and optional historical exogenous fields.
    """
    df = df_sku.copy()
    y = df[COL_ACTUALS].astype(float)

    features = pd.DataFrame(index=df.index)
    features["y_lag1"] = y.shift(1)
    features["y_lag2"] = y.shift(2)
    features["y_lag3"] = y.shift(3)
    if len(y.dropna()) >= 24:
        features["y_lag12"] = y.shift(12)

    features["month_of_year"] = features.index.month
    features["trend_index"] = np.arange(len(features))

    # Optional exogenous features (historical only)
    if "New_Quotes" in df.columns:
        features["New_Quotes_l0"] = pd.to_numeric(df["New_Quotes"], errors="coerce")
        features["New_Quotes_l1"] = pd.to_numeric(df["New_Quotes"], errors="coerce").shift(1)
    if COL_OPEN_OPPS in df.columns:
        features["Open_Opportunities_l0"] = pd.to_numeric(df[COL_OPEN_OPPS], errors="coerce")
    if COL_BOOKINGS in df.columns:
        features["Bookings_l0"] = pd.to_numeric(df[COL_BOOKINGS], errors="coerce")
        features["Bookings_l1"] = pd.to_numeric(df[COL_BOOKINGS], errors="coerce").shift(1)

    return features


def _ml_exog_columns(columns: List[str]) -> List[str]:
    prefixes = ("New_Quotes", "Open_Opportunities", "Bookings")
    return [c for c in columns if c.startswith(prefixes)]


def forecast_ml_recursive(
    model: GradientBoostingRegressor,
    y_history: List[float],
    last_date: pd.Timestamp,
    horizon: int,
    feature_columns: List[str],
) -> pd.Series:
    """
    Recursive ML forecast using only lagged target + calendar + trend features.
    """
    preds = []
    history = list(y_history)
    start_trend = len(history)
    include_lag12 = "y_lag12" in feature_columns

    for step in range(1, horizon + 1):
        future_date = last_date + pd.DateOffset(months=step)
        month_of_year = future_date.month
        trend_index = start_trend + (step - 1)

        if len(history) < 3 or (include_lag12 and len(history) < 12):
            raise ValueError("Insufficient history for recursive ML forecast.")

        row = {
            "y_lag1": history[-1],
            "y_lag2": history[-2],
            "y_lag3": history[-3],
            "month_of_year": month_of_year,
            "trend_index": trend_index,
        }
        if include_lag12:
            row["y_lag12"] = history[-12]

        X_next = pd.DataFrame([row])[feature_columns]
        y_next = float(model.predict(X_next)[0])
        preds.append(y_next)
        history.append(y_next)

    index = pd.date_range(start=last_date + pd.DateOffset(months=1), periods=horizon, freq="MS")
    return pd.Series(preds, index=index)


def rolling_origin_cv_ml(
    df_sku: pd.DataFrame,
    min_obs: int = ROCV_MIN_OBS,
    horizon: int = ROCV_HORIZON,
):
    """Rolling-origin CV for ML, rebuilding features up to each origin."""
    y = df_sku[COL_ACTUALS].astype(float)
    base_features = build_ml_features(df_sku)
    df_ml_full = pd.concat([base_features, y.rename("y")], axis=1).dropna()
    if len(df_ml_full) < min_obs + horizon:
        return np.nan, "Insufficient rows for ROCV."

    errors = []
    for origin in range(min_obs, len(df_ml_full) - horizon + 1):
        cutoff_idx = df_ml_full.index[origin + horizon - 1]
        df_subset = df_sku.loc[:cutoff_idx]
        features_subset = build_ml_features(df_subset)
        df_ml_subset = pd.concat(
            [features_subset, df_subset[COL_ACTUALS].astype(float).rename("y")],
            axis=1
        ).dropna()
        if len(df_ml_subset) < origin + horizon:
            continue

        train = df_ml_subset.iloc[:origin]
        test = df_ml_subset.iloc[origin:origin + horizon]
        try:
            model = GradientBoostingRegressor(random_state=42)
            model.fit(train.drop(columns=["y"]), train["y"])
            preds = model.predict(test.drop(columns=["y"]))
            err = safe_mae(test["y"].values, preds)
            if not np.isnan(err):
                errors.append(err)
        except Exception:
            continue

    if not errors:
        return np.nan, "No valid ROCV origins."
    return float(np.mean(errors)), ""


def evaluate_ml_candidate(
    df_sku: pd.DataFrame,
    horizon: int = TEST_HORIZON,
    sku=None,
    bu=None,
    return_holdout: bool = False,
):
    """
    Fit ML challenger and return metrics + skip reasons (if any).
    """
    y = df_sku[COL_ACTUALS].astype(float)
    features = build_ml_features(df_sku)
    df_ml = pd.concat([features, y.rename("y")], axis=1).dropna()

    metrics = {
        "Model": "ML_GBR",
        "Test_MAE": np.nan,
        "Test_RMSE": np.nan,
        "AIC": np.nan,
        "BIC": np.nan,
        "ROCV_MAE": np.nan,
        "Regressor_coef": np.nan,
        "Regressor_pvalue": np.nan,
        "Skip_Reason": "",
        "Requires_Future_Exog": False,
        "Forecast_valid": False,
    }

    if len(df_ml) <= horizon + 5:
        metrics["Skip_Reason"] = "Insufficient ML rows after dropping NaNs."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    train_end = len(df_ml) - horizon
    train = df_ml.iloc[:train_end]
    test = df_ml.iloc[train_end:]

    exog_cols = _ml_exog_columns(list(train.columns))
    exog_nonnull = [c for c in exog_cols if train[c].notna().any()]
    feature_cols = [c for c in train.columns if c != "y"]
    if exog_nonnull:
        # Lag-only fallback when exogenous values exist but future exog isn't available.
        feature_cols = [c for c in feature_cols if c not in exog_nonnull]
    if not feature_cols:
        metrics["Skip_Reason"] = "No usable ML features after exog handling."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    try:
        model = GradientBoostingRegressor(random_state=42)
        model.fit(train[feature_cols], train["y"])
        preds = model.predict(test[feature_cols])
    except Exception as exc:
        metrics["Skip_Reason"] = f"ML fit failed: {exc}"
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    metrics["Test_MAE"] = safe_mae(test["y"].values, preds)
    metrics["Test_RMSE"] = safe_rmse(test["y"].values, preds)

    rocv_mae, rocv_reason = rolling_origin_cv_ml(df_sku)
    metrics["ROCV_MAE"] = rocv_mae
    if rocv_reason and not metrics["Skip_Reason"]:
        metrics["Skip_Reason"] = rocv_reason

    if not metrics["Requires_Future_Exog"]:
        try:
            y_history = list(y.dropna().astype(float).values)
            if y_history:
                feature_columns = list(feature_cols)
                fc = forecast_ml_recursive(
                    model=model,
                    y_history=y_history,
                    last_date=y.dropna().index.max(),
                    horizon=horizon,
                    feature_columns=feature_columns,
                )
                metrics["Forecast_valid"] = (len(fc) == horizon and np.isfinite(fc.values).all())
        except Exception as exc:
            metrics["Skip_Reason"] = metrics["Skip_Reason"] or f"ML forecast failed: {exc}"

    if metrics["Requires_Future_Exog"] and not metrics["Skip_Reason"]:
        metrics["Skip_Reason"] = "ML uses exogenous features; future exog not allowed for recommendation."
    if not return_holdout:
        return metrics
    holdout_df = _build_holdout_df(
        sku,
        bu,
        metrics["Model"],
        test.index,
        test["y"].values,
        preds,
    )
    return metrics, holdout_df


def evaluate_ml_pipeline_candidate(
    actuals_df: pd.DataFrame,
    actuals_series: pd.Series,
    pipeline_history: pd.DataFrame,
    feature_mode: str,
    summary_df: pd.DataFrame,
    holdout_months: int = TEST_HORIZON,
    sku=None,
    bu=None,
    return_holdout: bool = False,
):
    metrics = {
        "Model": PIPELINE_ML_MODEL_NAME,
        "Test_MAE": np.nan,
        "Test_RMSE": np.nan,
        "AIC": np.nan,
        "BIC": np.nan,
        "ROCV_MAE": np.nan,
        "Regressor_coef": np.nan,
        "Regressor_pvalue": np.nan,
        "Skip_Reason": "",
    }

    if pipeline_history.empty:
        metrics["Skip_Reason"] = "No pipeline history rows."
        return (metrics, pd.DataFrame()) if return_holdout else metrics
    if summary_df.empty:
        metrics["Skip_Reason"] = "No summary data for product/BU."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    training = build_feature_frame(
        actuals_df,
        pipeline_history,
        holdout_months,
        feature_mode,
        summary_df=summary_df,
    )
    if training.empty:
        metrics["Skip_Reason"] = "No training rows after assembling pipeline features."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    training["baseline_pred"] = np.nan
    for snapshot in sorted(training["snapshot_month"].dropna().unique()):
        snapshot_rows = training["snapshot_month"] == snapshot
        # Include the max months_ahead target month (months_ahead starts at 0 for snapshot month).
        horizon = int(training.loc[snapshot_rows, "months_ahead"].max()) + 1
        forecast = baseline_forecast_for_snapshot(actuals_series, snapshot, horizon)
        if forecast is None:
            continue
        training.loc[snapshot_rows, "baseline_pred"] = training.loc[
            snapshot_rows, "target_month"
        ].map(forecast)
    training = training.dropna(subset=["baseline_pred"])
    if training.empty:
        metrics["Skip_Reason"] = "No baseline predictions available for pipeline training."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    metrics["ROCV_MAE"] = compute_rolling_cv_mae(training, holdout_months)

    holdout_start = actuals_series.index.max() - pd.DateOffset(months=holdout_months - 1)
    holdout_df = training[training["target_month"] >= holdout_start].copy()
    train_adj_df = training[training["target_month"] < holdout_start].copy()
    if holdout_df.empty or train_adj_df.empty:
        metrics["Skip_Reason"] = "Insufficient pipeline rows for 12-month holdout."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    bundle = train_models(train_adj_df)
    holdout_pred = predict_with_models(holdout_df, bundle)
    abs_err = (holdout_pred["final_pred"] - holdout_pred["actuals"]).abs()
    metrics["Test_MAE"] = float(abs_err.mean()) if not abs_err.empty else np.nan
    metrics["Test_RMSE"] = float(
        np.sqrt(mean_squared_error(holdout_pred["actuals"], holdout_pred["final_pred"]))
    ) if not holdout_pred.empty else np.nan
    if not return_holdout:
        return metrics
    holdout_rows = _build_holdout_df(
        sku,
        bu,
        metrics["Model"],
        holdout_pred["target_month"],
        holdout_pred["actuals"],
        holdout_pred["final_pred"],
        extra_cols=holdout_pred[["snapshot_month", "months_ahead"]]
        if {"snapshot_month", "months_ahead"}.issubset(holdout_pred.columns)
        else None,
    )
    return metrics, holdout_rows


def fit_sarima_baseline(y_train, order, seasonal_order):
    """Fit baseline SARIMA model without exogenous regressors."""
    model = SARIMAX(
        y_train,
        order=order,
        seasonal_order=seasonal_order,
        enforce_stationarity=False,
        enforce_invertibility=False
    )
    with quiet_output(QUIET_MODEL_OUTPUT):
        res = model.fit(disp=False)
    return res


def fit_sarimax(y_train, exog_train, order, seasonal_order):
    """Fit SARIMAX with exogenous regressor."""
    model = SARIMAX(
        y_train,
        exog=exog_train,
        order=order,
        seasonal_order=seasonal_order,
        enforce_stationarity=False,
        enforce_invertibility=False
    )
    with quiet_output(QUIET_MODEL_OUTPUT):
        res = model.fit(disp=False)
    return res


def rolling_origin_cv(y, exog=None, order=None, seasonal_order=None,
                      min_obs=ROCV_MIN_OBS, horizon=ROCV_HORIZON):
    """
    Very simple rolling-origin cross validation for 1-step ahead.
    Returns ROCV MAE (or NaN if not enough usable origins).
    """
    y = pd.Series(y).copy()
    if exog is not None:
        exog = pd.Series(exog).copy()

        # Drop rows where exog or y are NaN to avoid exog NaN errors
        mask = (~y.isna()) & (~exog.isna())
        y = y[mask]
        exog = exog[mask]
    else:
        y = y.dropna()

    n = len(y)
    if n < min_obs + horizon:
        return np.nan

    errors = []
    # origins: we need at least 'min_obs' points to fit
    for origin in range(min_obs, n - horizon + 1):
        y_train = y.iloc[:origin]
        y_test_point = y.iloc[origin:origin + horizon]

        if exog is not None:
            exog_train = exog.iloc[:origin]
            exog_future = exog.iloc[origin:origin + horizon]

            # Require no NaNs in training or future exog for this origin
            if exog_train.isna().any() or exog_future.isna().any():
                continue

            try:
                res = fit_sarimax(y_train, exog_train, order, seasonal_order)
                preds = res.get_forecast(steps=horizon, exog=exog_future).predicted_mean
            except Exception:
                continue
        else:
            try:
                res = fit_sarima_baseline(y_train, order, seasonal_order)
                preds = res.get_forecast(steps=horizon).predicted_mean
            except Exception:
                continue

        err = safe_mae(y_test_point.values, preds.values)
        if not np.isnan(err):
            errors.append(err)

    if len(errors) == 0:
        return np.nan

    return float(np.mean(errors))


def evaluate_single_model(
    y,
    exog=None,
    model_name="SARIMA_baseline",
    horizon=TEST_HORIZON,
    order=None,
    seasonal_order=None,
    sku=None,
    bu=None,
    exog_clean_full=None,
    rocv_spec=None,
    exog_invalid=False,
    return_holdout: bool = False,
):
    """
    Fit model, compute test MAE/RMSE on last 'horizon' points,
    compute ROCV MAE, and return a dict of metrics.
    """
    y = pd.Series(y).astype(float)
    n_total = len(y)

    # If too short, bail with NaNs
    if n_total <= horizon + 5:  # need at least some training
        metrics = {
            "Model": model_name,
            "Test_MAE": np.nan,
            "Test_RMSE": np.nan,
            "AIC": np.nan,
            "BIC": np.nan,
            "ROCV_MAE": np.nan,
            "Regressor_coef": np.nan,
            "Regressor_pvalue": np.nan,
            "Regressor_corr_pearson": np.nan,
            "Regressor_corr_spearman": np.nan,
        }
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    if exog is not None:
        if exog_invalid:
            metrics = _regressor_failure_metrics(model_name)
            return (metrics, pd.DataFrame()) if return_holdout else metrics

        train_end = n_total - horizon
        y_train = y.iloc[:train_end]
        y_test = y.iloc[train_end:]

        exog_clean_full = exog_clean_full if exog_clean_full is not None else pd.Series(exog).astype(float).ffill().bfill()
        exog_train = exog_clean_full.iloc[:train_end]
        exog_test = exog_clean_full.iloc[train_end:]

        # Coverage warning only
        coverage = exog_train.notna().mean()
        if coverage < 0.7:
            sku_txt = f"{sku}/{bu}" if sku or bu else ""
            sku_log(f"[WARN] Low exog coverage ({coverage:.2%}) for {sku_txt}. Proceeding with cleaned exog.")

        # If still all NaN after cleaning, bail with large MAE
        if exog_train.notna().sum() == 0:
            metrics = _regressor_failure_metrics(model_name)
            return (metrics, pd.DataFrame()) if return_holdout else metrics

        # Fit SARIMAX
        try:
            res = fit_sarimax(y_train, exog_train, order=order, seasonal_order=seasonal_order)
        except Exception:
            metrics = _regressor_failure_metrics(model_name)
            return (metrics, pd.DataFrame()) if return_holdout else metrics

        # Forecast
        try:
            forecast_res = res.get_forecast(steps=horizon, exog=exog_test)
            y_pred = forecast_res.predicted_mean
        except Exception:
            y_pred = pd.Series(index=y_test.index, data=np.nan)

        # ROCV
        rocv_mae = rolling_origin_cv_precomputed(rocv_spec, order=order, seasonal_order=seasonal_order)
        corr_pearson, corr_spearman = _compute_regressor_correlations(
            y_train,
            pd.Series(exog).astype(float).iloc[:train_end],
        )

        # Extract regressor coefficient & pvalue (first exog param)
        reg_coef = np.nan
        reg_pval = np.nan
        try:
            # res.params is an ordered index; exog coeffs come first by default
            reg_coef = float(res.params.iloc[0])
            reg_pval = float(res.pvalues.iloc[0])
        except Exception:
            pass

        metrics = {
            "Model": model_name,
            "Test_MAE": safe_mae(y_test.values, y_pred.values) if not y_pred.isna().all() else 1e9,
            "Test_RMSE": safe_rmse(y_test.values, y_pred.values) if not y_pred.isna().all() else 1e9,
            "AIC": float(res.aic),
            "BIC": float(res.bic),
            "ROCV_MAE": float(rocv_mae) if rocv_mae is not None else np.nan,
            "Regressor_coef": reg_coef,
            "Regressor_pvalue": reg_pval,
            "Regressor_corr_pearson": corr_pearson,
            "Regressor_corr_spearman": corr_spearman,
        }
        if not return_holdout:
            return metrics
        holdout_df = _build_holdout_df(
            sku,
            bu,
            model_name,
            y_test.index,
            y_test.values,
            pd.Series(y_pred, index=y_test.index).values,
        )
        return metrics, holdout_df

    else:
        train_end = n_total - horizon
        y_train = y.iloc[:train_end]
        y_test = y.iloc[train_end:]

        # Fit baseline SARIMA
        try:
            res = fit_sarima_baseline(y_train, order=order, seasonal_order=seasonal_order)
        except Exception:
            metrics = {
                "Model": model_name,
                "Test_MAE": np.nan,
                "Test_RMSE": np.nan,
                "AIC": np.nan,
                "BIC": np.nan,
                "ROCV_MAE": np.nan,
                "Regressor_coef": np.nan,
                "Regressor_pvalue": np.nan,
                "Regressor_corr_pearson": np.nan,
                "Regressor_corr_spearman": np.nan,
            }
            return (metrics, pd.DataFrame()) if return_holdout else metrics

        try:
            forecast_res = res.get_forecast(steps=horizon)
            y_pred = forecast_res.predicted_mean
        except Exception:
            y_pred = pd.Series(index=y_test.index, data=np.nan)

        rocv_mae = rolling_origin_cv_precomputed(rocv_spec, order=order, seasonal_order=seasonal_order)

        metrics = {
            "Model": model_name,
            "Test_MAE": safe_mae(y_test.values, y_pred.values),
            "Test_RMSE": safe_rmse(y_test.values, y_pred.values),
            "AIC": float(res.aic),
            "BIC": float(res.bic),
            "ROCV_MAE": float(rocv_mae) if rocv_mae is not None else np.nan,
            "Regressor_coef": np.nan,
            "Regressor_pvalue": np.nan,
            "Regressor_corr_pearson": np.nan,
            "Regressor_corr_spearman": np.nan,
        }
        if not return_holdout:
            return metrics
        holdout_df = _build_holdout_df(
            sku,
            bu,
            model_name,
            y_test.index,
            y_test.values,
            pd.Series(y_pred, index=y_test.index).values,
        )
        return metrics, holdout_df


def evaluate_ets_model(
    y,
    model_name="ETS_baseline",
    horizon=TEST_HORIZON,
    sku=None,
    bu=None,
    rocv_spec=None,
    return_holdout: bool = False,
):
    """
    Fit ETS (best by AICc/AIC), compute test MAE/RMSE on last 'horizon' points,
    compute ROCV MAE, and return a dict of metrics.
    """
    y = pd.Series(y).astype(float)
    y_clean = y.dropna()
    n_total = len(y_clean)

    if n_total <= horizon:
        metrics = {
            "Model": model_name,
            "Test_MAE": np.nan,
            "Test_RMSE": np.nan,
            "AIC": np.nan,
            "BIC": np.nan,
            "ROCV_MAE": np.nan,
            "Regressor_coef": np.nan,
            "Regressor_pvalue": np.nan
        }
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    train_end = n_total - horizon
    y_train = y_clean.iloc[:train_end]
    y_test = y_clean.iloc[train_end:]

    context = f" for {sku}/{bu}" if sku or bu else ""
    ets_res, ets_spec, ets_impl = _select_best_ets_model(y_train, context=context)
    if ets_res is None:
        metrics = {
            "Model": model_name,
            "Test_MAE": np.nan,
            "Test_RMSE": np.nan,
            "AIC": np.nan,
            "BIC": np.nan,
            "ROCV_MAE": np.nan,
            "Regressor_coef": np.nan,
            "Regressor_pvalue": np.nan
        }
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    try:
        y_pred = _forecast_ets(ets_res, steps=horizon, index=y_test.index)
    except Exception:
        y_pred = pd.Series(index=y_test.index, data=np.nan)

    rocv_mae = rolling_origin_cv_ets_precomputed(rocv_spec, ets_spec, ets_impl)

    aic = getattr(ets_res, "aic", np.nan)
    bic = getattr(ets_res, "bic", np.nan)

    metrics = {
        "Model": model_name,
        "Test_MAE": safe_mae(y_test.values, y_pred.values),
        "Test_RMSE": safe_rmse(y_test.values, y_pred.values),
        "AIC": float(aic) if np.isfinite(aic) else np.nan,
        "BIC": float(bic) if np.isfinite(bic) else np.nan,
        "ROCV_MAE": float(rocv_mae) if rocv_mae is not None else np.nan,
        "Regressor_coef": np.nan,
        "Regressor_pvalue": np.nan
    }
    if not return_holdout:
        return metrics
    holdout_df = _build_holdout_df(
        sku,
        bu,
        model_name,
        y_test.index,
        y_test.values,
        pd.Series(y_pred, index=y_test.index).values,
    )
    return metrics, holdout_df


def evaluate_sba_model(
    y,
    model_name="SBA",
    horizon=TEST_HORIZON,
    sku=None,
    bu=None,
    alpha: float = SBA_ALPHA,
    return_holdout: bool = False,
):
    """
    Fit SBA model, compute test MAE/RMSE on last 'horizon' points,
    compute ROCV MAE, and return a dict of metrics.
    """
    y = pd.Series(y).astype(float)
    y_clean = y.dropna()
    n_total = len(y_clean)

    if n_total <= horizon:
        metrics = {
            "Model": model_name,
            "Test_MAE": np.nan,
            "Test_RMSE": np.nan,
            "AIC": np.nan,
            "BIC": np.nan,
            "ROCV_MAE": np.nan,
            "Regressor_coef": np.nan,
            "Regressor_pvalue": np.nan,
        }
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    train_end = n_total - horizon
    y_train = y_clean.iloc[:train_end]
    y_test = y_clean.iloc[train_end:]

    forecast_value = sba_forecast_value(y_train, alpha=alpha)
    y_pred = pd.Series(np.repeat(forecast_value, len(y_test)), index=y_test.index)

    rocv_mae = rolling_origin_cv_sba(y_clean, alpha=alpha, horizon=ROCV_HORIZON, min_obs=ROCV_MIN_OBS)

    metrics = {
        "Model": model_name,
        "Test_MAE": safe_mae(y_test.values, y_pred.values),
        "Test_RMSE": safe_rmse(y_test.values, y_pred.values),
        "AIC": np.nan,
        "BIC": np.nan,
        "ROCV_MAE": float(rocv_mae) if np.isfinite(rocv_mae) else np.nan,
        "Regressor_coef": np.nan,
        "Regressor_pvalue": np.nan,
    }
    if not return_holdout:
        return metrics
    holdout_df = _build_holdout_df(
        sku,
        bu,
        metrics["Model"],
        y_test.index,
        y_test.values,
        y_pred.values,
    )
    return metrics, holdout_df


def _prepare_prophet_df(y_series: pd.Series) -> pd.DataFrame:
    df = pd.DataFrame({
        "ds": pd.to_datetime(y_series.index).tz_localize(None),
        "y": pd.to_numeric(y_series.values, errors="coerce"),
    })
    df = df.dropna(subset=["ds", "y"])
    df = df.sort_values("ds")
    df["ds"] = df["ds"].dt.to_period("M").dt.to_timestamp()
    return df


def _coerce_month_start_series(y_series: pd.Series) -> pd.Series:
    """Normalize index to month starts without dropping valid month-end data."""
    y_clean = pd.Series(y_series).astype(float).dropna()
    if y_clean.empty:
        return y_clean
    idx = pd.to_datetime(y_clean.index).to_period("M").to_timestamp()
    idx = pd.DatetimeIndex(idx)
    y_clean.index = idx
    y_clean = y_clean.groupby(level=0).sum().sort_index()
    return y_clean


def _evaluate_prophet_metrics(y_series, horizon=TEST_HORIZON, sku=None, bu=None, return_holdout: bool = False):
    metrics = {
        "Model": "PROPHET",
        "Test_MAE": np.nan,
        "Test_RMSE": np.nan,
        "AIC": np.nan,
        "BIC": np.nan,
        "ROCV_MAE": np.nan,
        "Regressor_coef": np.nan,
        "Regressor_pvalue": np.nan,
        "Skip_Reason": "",
        "Forecast_valid": False,
    }

    if not PROPHET_AVAILABLE:
        metrics["Skip_Reason"] = "Prophet not installed."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    y_clean = _coerce_month_start_series(y_series)
    if len(y_clean) < 24:
        metrics["Skip_Reason"] = "Insufficient history (<24 months)."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    if len(y_clean) <= horizon + 5:
        metrics["Skip_Reason"] = "Insufficient history after holdout."
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    train_end = len(y_clean) - horizon
    y_train = y_clean.iloc[:train_end]
    y_test = y_clean.iloc[train_end:]

    try:
        train_df = _prepare_prophet_df(y_train)
        if train_df.empty:
            metrics["Skip_Reason"] = "No usable Prophet training data."
            return (metrics, pd.DataFrame()) if return_holdout else metrics

        model = Prophet(
            yearly_seasonality=True,
            weekly_seasonality=False,
            daily_seasonality=False,
            seasonality_mode="additive",
            changepoint_prior_scale=0.05,
        )
        with quiet_output(QUIET_MODEL_OUTPUT):
            model.fit(train_df)

        future_df = pd.DataFrame({"ds": y_test.index})
        future_df["ds"] = pd.to_datetime(future_df["ds"]).dt.tz_localize(None)
        future_df["ds"] = future_df["ds"].dt.to_period("M").dt.to_timestamp()
        forecast = model.predict(future_df)
        y_pred = pd.Series(forecast["yhat"].values, index=y_test.index)

        metrics["Test_MAE"] = safe_mae(y_test.values, y_pred.values)
        metrics["Test_RMSE"] = safe_rmse(y_test.values, y_pred.values)
        metrics["Forecast_valid"] = np.isfinite(y_pred.values).all() and len(y_pred) == len(y_test)
    except Exception as exc:
        sku_txt = f"{sku}/{bu}" if sku or bu else ""
        sku_log(f"Prophet failed for SKU {sku_txt}: {exc}")
        metrics["Skip_Reason"] = f"Prophet failed: {exc}"
        return (metrics, pd.DataFrame()) if return_holdout else metrics

    # ROCV
    try:
        rocv_maes = []
        min_train = max(24, ROCV_MIN_OBS)
        for origin in range(min_train, len(y_clean) - ROCV_HORIZON + 1):
            y_train_rocv = y_clean.iloc[:origin]
            y_test_rocv = y_clean.iloc[origin:origin + ROCV_HORIZON]
            train_df = _prepare_prophet_df(y_train_rocv)
            if train_df.empty:
                continue
            model = Prophet(
                yearly_seasonality=True,
                weekly_seasonality=False,
                daily_seasonality=False,
                seasonality_mode="additive",
                changepoint_prior_scale=0.05,
            )
            with quiet_output(QUIET_MODEL_OUTPUT):
                model.fit(train_df)
            future_df = pd.DataFrame({"ds": y_test_rocv.index})
            future_df["ds"] = pd.to_datetime(future_df["ds"]).dt.tz_localize(None)
            future_df["ds"] = future_df["ds"].dt.to_period("M").dt.to_timestamp()
            forecast = model.predict(future_df)
            preds = pd.Series(forecast["yhat"].values, index=y_test_rocv.index)
            err = safe_mae(y_test_rocv.values, preds.values)
            if not np.isnan(err):
                rocv_maes.append(err)

        if rocv_maes:
            metrics["ROCV_MAE"] = float(np.mean(rocv_maes))
        else:
            metrics["ROCV_MAE"] = np.nan
            if not metrics["Skip_Reason"]:
                metrics["Skip_Reason"] = "No valid ROCV origins."
    except Exception:
        metrics["ROCV_MAE"] = np.nan

    if not return_holdout:
        return metrics
    holdout_df = _build_holdout_df(
        sku,
        bu,
        metrics["Model"],
        y_test.index,
        y_test.values,
        pd.Series(y_pred, index=y_test.index).values,
    )
    return metrics, holdout_df


def _model_tiebreak_key(m):
    mae = m.get("Test_MAE", np.nan)
    rmse = m.get("Test_RMSE", np.nan)
    model_name = str(m.get("Model", ""))
    return (
        mae if np.isfinite(mae) else np.inf,
        rmse if np.isfinite(rmse) else np.inf,
        model_name,
    )


def _model_tiebreak_key_df(row: pd.Series) -> tuple:
    mae = row.get("Test_MAE", np.nan)
    rmse = row.get("Test_RMSE", np.nan)
    model_name = str(row.get("Model", ""))
    return (
        mae if np.isfinite(mae) else np.inf,
        rmse if np.isfinite(rmse) else np.inf,
        model_name,
    )


def compute_directional_accuracy(ts_df: pd.DataFrame, min_periods: int = DA_MIN_PERIODS) -> pd.DataFrame:
    if ts_df.empty:
        return pd.DataFrame(columns=[COL_PRODUCT, COL_DIVISION, "Model", "DA", "DA_Valid_Periods"])

    # Aggregate to unique target months so models with multiple snapshot rows
    # (e.g., pipeline ML) don't inflate directional metrics from duplicated months.
    df = _canonicalize_holdout_monthly(ts_df)
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df = df.dropna(subset=["Date", "Actual", "Forecast"])

    def _group_da(group: pd.DataFrame) -> pd.Series:
        group = group.sort_values("Date")
        if len(group) < 2:
            return pd.Series({"DA": np.nan, "DA_Valid_Periods": 0})
        delta_actual = np.sign(np.diff(group["Actual"].values))
        delta_forecast = np.sign(np.diff(group["Forecast"].values))
        valid = np.isfinite(delta_actual) & np.isfinite(delta_forecast)
        valid_count = int(valid.sum())
        if valid_count < min_periods:
            return pd.Series({"DA": np.nan, "DA_Valid_Periods": valid_count})
        da = float(np.mean(delta_actual[valid] == delta_forecast[valid]))
        return pd.Series({"DA": da, "DA_Valid_Periods": valid_count})

    grouped = df.groupby([COL_PRODUCT, COL_DIVISION, "Model"], dropna=False)
    da_df = grouped.apply(_group_da)
    group_cols = [COL_PRODUCT, COL_DIVISION, "Model"]
    cols_to_drop = [c for c in group_cols if c in da_df.columns]
    if cols_to_drop:
        da_df = da_df.drop(columns=cols_to_drop)
    da_df = da_df.reset_index()
    return da_df


def compute_bias_metrics(ts_df: pd.DataFrame, eps: float = 1e-9) -> pd.DataFrame:
    if ts_df.empty:
        return pd.DataFrame(
            columns=[COL_PRODUCT, COL_DIVISION, "Model", "bias", "abs_bias", "bias_pct", "abs_bias_pct"]
        )

    df = ts_df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["Actual"] = pd.to_numeric(df["Actual"], errors="coerce")
    df["Forecast"] = pd.to_numeric(df["Forecast"], errors="coerce")
    df = df.dropna(subset=["Date", "Actual", "Forecast"])
    if df.empty:
        return pd.DataFrame(
            columns=[COL_PRODUCT, COL_DIVISION, "Model", "bias", "abs_bias", "bias_pct", "abs_bias_pct"]
        )

    # Aggregate to unique target months so models with multiple snapshot rows
    # (e.g., pipeline ML) don't inflate bias from duplicated months.
    monthly = (
        df.groupby([COL_PRODUCT, COL_DIVISION, "Model", "Date"], dropna=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
        .reset_index()
    )

    def _group_bias(group: pd.DataFrame) -> pd.Series:
        actual = group["Actual"].astype(float)
        forecast = group["Forecast"].astype(float)
        diff = forecast - actual
        bias = float(diff.sum())
        abs_bias = float(abs(bias))
        denom = float(actual.sum())
        denom = denom if abs(denom) > eps else eps
        bias_pct = bias / denom
        abs_bias_pct = abs(bias_pct)
        return pd.Series(
            {
                "bias": bias,
                "abs_bias": abs_bias,
                "bias_pct": bias_pct,
                "abs_bias_pct": abs_bias_pct,
            }
        )

    grouped = monthly.groupby([COL_PRODUCT, COL_DIVISION, "Model"], dropna=False)
    bias_df = grouped.apply(_group_bias)
    group_cols = [COL_PRODUCT, COL_DIVISION, "Model"]
    cols_to_drop = [c for c in group_cols if c in bias_df.columns]
    if cols_to_drop:
        bias_df = bias_df.drop(columns=cols_to_drop)
    bias_df = bias_df.reset_index()
    return bias_df


TRAILING_BIAS_WINDOW = 4


def compute_trailing_bias_metrics(
    ts_df: pd.DataFrame,
    window: int = TRAILING_BIAS_WINDOW,
    eps: float = 1e-9,
) -> pd.DataFrame:
    """Bias metrics restricted to each model's last `window` holdout months.

    A recent over/under-forecast streak gets averaged out in the 12-month
    bias metric; this trailing view keeps the streak visible to the
    bias-override gate.
    """
    empty_cols = [
        COL_PRODUCT, COL_DIVISION, "Model",
        "trailing_bias", "trailing_abs_bias", "trailing_bias_pct", "trailing_abs_bias_pct",
    ]
    if ts_df.empty:
        return pd.DataFrame(columns=empty_cols)

    df = ts_df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["Actual"] = pd.to_numeric(df["Actual"], errors="coerce")
    df["Forecast"] = pd.to_numeric(df["Forecast"], errors="coerce")
    df = df.dropna(subset=["Date", "Actual", "Forecast"])
    if df.empty:
        return pd.DataFrame(columns=empty_cols)

    monthly = (
        df.groupby([COL_PRODUCT, COL_DIVISION, "Model", "Date"], dropna=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
        .reset_index()
        .sort_values("Date")
    )
    trailing = (
        monthly.groupby([COL_PRODUCT, COL_DIVISION, "Model"], dropna=False, group_keys=False)
        .tail(window)
    )

    rows = []
    for (prod, div, model), group in trailing.groupby([COL_PRODUCT, COL_DIVISION, "Model"], dropna=False):
        diff = group["Forecast"].astype(float) - group["Actual"].astype(float)
        bias = float(diff.sum())
        denom = float(group["Actual"].astype(float).sum())
        denom = denom if abs(denom) > eps else eps
        rows.append(
            {
                COL_PRODUCT: prod,
                COL_DIVISION: div,
                "Model": model,
                "trailing_bias": bias,
                "trailing_abs_bias": abs(bias),
                "trailing_bias_pct": bias / denom,
                "trailing_abs_bias_pct": abs(bias / denom),
            }
        )
    return pd.DataFrame(rows, columns=empty_cols)


BIAS_STREAK_MIN_ABS_PCT = 0.20
BIAS_RELAX_IMPROVEMENT_RATIO = 0.85
BIAS_RELAX_MAE_CLOSE_TOL = 0.20


def compute_bias_streak_flags(
    ts_df: pd.DataFrame,
    window: int = TRAILING_BIAS_WINDOW,
    min_abs_bias_pct: float = BIAS_STREAK_MIN_ABS_PCT,
) -> pd.DataFrame:
    """Flag models whose last `window` holdout errors share a sign at >= min bias.

    The trailing-4 bias METRIC alone never fired the override because the gate's
    dual challenger constraint binds (30% improvement AND MAE within +10%). The
    streak flag instead identifies when to RELAX those constraints: a sustained
    one-directional miss is exactly when trading a little MAE for a bias fix pays.
    """
    empty_cols = [COL_PRODUCT, COL_DIVISION, "Model", "bias_streak"]
    if ts_df.empty:
        return pd.DataFrame(columns=empty_cols)

    df = ts_df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["Actual"] = pd.to_numeric(df["Actual"], errors="coerce")
    df["Forecast"] = pd.to_numeric(df["Forecast"], errors="coerce")
    df = df.dropna(subset=["Date", "Actual", "Forecast"])
    if df.empty:
        return pd.DataFrame(columns=empty_cols)

    monthly = (
        df.groupby([COL_PRODUCT, COL_DIVISION, "Model", "Date"], dropna=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
        .reset_index()
        .sort_values("Date")
    )
    rows = []
    for (prod, div, model), group in monthly.groupby([COL_PRODUCT, COL_DIVISION, "Model"], dropna=False):
        tail = group.tail(window)
        streak = False
        if len(tail) >= window:
            errs = tail["Forecast"].astype(float).to_numpy() - tail["Actual"].astype(float).to_numpy()
            same_sign = bool(np.all(errs > 0) or np.all(errs < 0))
            denom = float(tail["Actual"].astype(float).sum())
            if same_sign and denom > 0:
                streak = abs(float(errs.sum())) / denom >= min_abs_bias_pct
        rows.append({COL_PRODUCT: prod, COL_DIVISION: div, "Model": model, "bias_streak": streak})
    return pd.DataFrame(rows, columns=empty_cols)


def compute_weighted_holdout_metrics(ts_df: pd.DataFrame, eps: float = 1e-9) -> pd.DataFrame:
    """
    Compute weighted MAE/RMSE and bias on the holdout, emphasizing recent months.
    Weights: most recent 3 months = 55%, months 4-6 = 30%, months 7-12 = 15%.
    """
    if ts_df.empty:
        return pd.DataFrame(
            columns=[
                COL_PRODUCT, COL_DIVISION, "Model",
                "Weighted_MAE", "Weighted_RMSE",
                "bias", "abs_bias", "bias_pct", "abs_bias_pct",
            ]
        )

    df = ts_df.copy()
    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["Actual"] = pd.to_numeric(df["Actual"], errors="coerce")
    df["Forecast"] = pd.to_numeric(df["Forecast"], errors="coerce")
    df = df.dropna(subset=["Date", "Actual", "Forecast"])
    if df.empty:
        return pd.DataFrame(
            columns=[
                COL_PRODUCT, COL_DIVISION, "Model",
                "Weighted_MAE", "Weighted_RMSE",
                "bias", "abs_bias", "bias_pct", "abs_bias_pct",
            ]
        )

    # Aggregate to unique target months so models with multiple snapshot rows
    # (e.g., pipeline ML) don't inflate metrics from duplicated months.
    monthly = (
        df.groupby([COL_PRODUCT, COL_DIVISION, "Model", "Date"], dropna=False)
        .agg({"Actual": "mean", "Forecast": "mean"})
        .reset_index()
    )

    def _assign_recency_weights(dates: pd.Series) -> pd.Series:
        max_date = dates.max()
        months_back = dates.apply(lambda d: month_diff(max_date, d))
        buckets = pd.Series(index=dates.index, dtype="object")
        buckets[months_back <= 2] = "recent"
        buckets[(months_back >= 3) & (months_back <= 5)] = "mid"
        buckets[months_back >= 6] = "old"

        base_weights = {"recent": 0.55, "mid": 0.30, "old": 0.15}
        counts = buckets.value_counts()
        present = {k: v for k, v in base_weights.items() if counts.get(k, 0) > 0}
        total = sum(present.values())
        if total <= 0:
            return pd.Series(np.nan, index=dates.index)

        normalized = {k: v / total for k, v in present.items()}
        weights = pd.Series(index=dates.index, dtype="float64")
        for bucket, weight in normalized.items():
            count = counts.get(bucket, 0)
            if count:
                weights[buckets == bucket] = weight / float(count)
        return weights

    def _group_metrics(group: pd.DataFrame) -> pd.Series:
        weights = _assign_recency_weights(group["Date"])
        actual = group["Actual"].astype(float)
        forecast = group["Forecast"].astype(float)
        err = forecast - actual
        abs_err = err.abs()
        weights = weights.fillna(0.0)

        w_mae = float((weights * abs_err).sum())
        w_rmse = float(np.sqrt((weights * (err ** 2)).sum()))
        bias = float((weights * err).sum())
        abs_bias = float(abs(bias))
        denom = float((weights * actual).sum())
        denom = denom if abs(denom) > eps else eps
        bias_pct = bias / denom
        abs_bias_pct = abs(bias_pct)

        return pd.Series(
            {
                "Weighted_MAE": w_mae,
                "Weighted_RMSE": w_rmse,
                "bias": bias,
                "abs_bias": abs_bias,
                "bias_pct": bias_pct,
                "abs_bias_pct": abs_bias_pct,
            }
        )

    grouped = monthly.groupby([COL_PRODUCT, COL_DIVISION, "Model"], dropna=False)
    metrics_df = grouped.apply(_group_metrics)
    group_cols = [COL_PRODUCT, COL_DIVISION, "Model"]
    cols_to_drop = [c for c in group_cols if c in metrics_df.columns]
    if cols_to_drop:
        metrics_df = metrics_df.drop(columns=cols_to_drop)
    metrics_df = metrics_df.reset_index()
    return metrics_df


def select_recommended_model(
    metrics_df: pd.DataFrame,
    ts_df: pd.DataFrame,
    mae_tolerance: float = MAE_TOLERANCE,
    rmse_tolerance: float = RMSE_TOLERANCE,
    rocv_hard_multiplier: float = ROCV_HARD_MULTIPLIER,
    da_min_periods: int = DA_MIN_PERIODS,
    da_improvement_pp: float = DA_IMPROVEMENT_PP,
    da_close_mae_tol: float = DA_CLOSE_MAE_TOL,
    bias_use_pct: bool = True,
    bias_improvement_ratio: Optional[float] = 0.70,
    bias_improvement_abs_pp: Optional[float] = None,
    mae_close_tol: float = 0.10,
    rmse_close_tol: Optional[float] = None,
    return_rankings: bool = False,
    bias_window: str = "full",
    bias_streak_relax: bool = False,
) -> Union[pd.DataFrame, Tuple[pd.DataFrame, pd.DataFrame]]:
    if metrics_df.empty:
        summary = pd.DataFrame(columns=[
            COL_PRODUCT, COL_DIVISION, "Recommended_Model", "Baseline_Model", "Reason",
            "baseline_mae", "baseline_rmse", "baseline_rocv", "baseline_DA",
            "baseline_abs_bias", "baseline_abs_bias_pct",
            "mae_cutoff", "rmse_cutoff", "rocv_hard_max",
            "recommended_mae", "recommended_rmse", "recommended_rocv", "recommended_DA",
            "recommended_bias", "recommended_abs_bias", "recommended_bias_pct", "recommended_abs_bias_pct",
        ])
        return (summary, pd.DataFrame()) if return_rankings else summary

    metrics = metrics_df.copy()
    metrics["Test_MAE"] = pd.to_numeric(metrics["Test_MAE"], errors="coerce")
    metrics["Test_RMSE"] = pd.to_numeric(metrics["Test_RMSE"], errors="coerce")
    if "ROCV_MAE" in metrics.columns:
        metrics["ROCV_MAE"] = pd.to_numeric(metrics["ROCV_MAE"], errors="coerce")
    else:
        metrics["ROCV_MAE"] = np.nan
    metrics["Model"] = metrics["Model"].astype(str)

    da_df = compute_directional_accuracy(ts_df, min_periods=da_min_periods)
    weighted_df = compute_weighted_holdout_metrics(ts_df)
    metrics = metrics.merge(
        da_df, on=[COL_PRODUCT, COL_DIVISION, "Model"], how="left"
    ).merge(
        weighted_df, on=[COL_PRODUCT, COL_DIVISION, "Model"], how="left"
    )
    if bias_window == "trailing4":
        trailing_df = compute_trailing_bias_metrics(ts_df, window=TRAILING_BIAS_WINDOW)
        metrics = metrics.merge(
            trailing_df, on=[COL_PRODUCT, COL_DIVISION, "Model"], how="left"
        )
    streak_lookup: Dict[Tuple[object, object, str], bool] = {}
    if bias_streak_relax:
        streak_df = compute_bias_streak_flags(ts_df, window=TRAILING_BIAS_WINDOW)
        streak_lookup = {
            (row[COL_PRODUCT], row[COL_DIVISION], row["Model"]): bool(row["bias_streak"])
            for _, row in streak_df.iterrows()
        }
    metrics["Raw_Test_MAE"] = metrics["Test_MAE"]
    metrics["Raw_Test_RMSE"] = metrics["Test_RMSE"]
    metrics["Test_MAE"] = metrics["Weighted_MAE"]
    metrics["Test_RMSE"] = metrics["Weighted_RMSE"]
    metrics["Test_MAE"] = pd.to_numeric(metrics["Test_MAE"], errors="coerce")
    metrics["Test_RMSE"] = pd.to_numeric(metrics["Test_RMSE"], errors="coerce")

    summary_rows = []
    ranking_rows = []

    for (prod, div), group in metrics.groupby([COL_PRODUCT, COL_DIVISION], dropna=False):
        group = group.copy()
        valid = group[np.isfinite(group["Test_MAE"])]
        if valid.empty:
            summary_rows.append({
                COL_PRODUCT: prod,
                COL_DIVISION: div,
                "Recommended_Model": None,
                "Baseline_Model": None,
                "Reason": "No valid model metrics available.",
                "baseline_mae": np.nan,
                "baseline_rmse": np.nan,
                "baseline_rocv": np.nan,
                "baseline_DA": np.nan,
                "mae_cutoff": np.nan,
                "rmse_cutoff": np.nan,
                "rocv_hard_max": np.nan,
                "recommended_mae": np.nan,
                "recommended_rmse": np.nan,
                "recommended_rocv": np.nan,
                "recommended_DA": np.nan,
            })
            continue

        baseline_idx = min(valid.index, key=lambda idx: _model_tiebreak_key_df(valid.loc[idx]))
        baseline = valid.loc[baseline_idx]
        baseline_model = baseline["Model"]
        baseline_mae = baseline["Test_MAE"]
        baseline_rmse = baseline["Test_RMSE"]
        baseline_rocv = baseline["ROCV_MAE"]
        baseline_da = baseline.get("DA", np.nan)
        baseline_abs_bias = baseline.get("abs_bias", np.nan)
        baseline_abs_bias_pct = baseline.get("abs_bias_pct", np.nan)

        mae_cutoff = baseline_mae * (1.0 + mae_tolerance)
        rmse_cutoff = baseline_rmse * (1.0 + rmse_tolerance)

        rocv_checks_enabled = np.isfinite(baseline_rocv) and baseline_rocv > 0
        rocv_hard_max = baseline_rocv * rocv_hard_multiplier if rocv_checks_enabled else np.nan

        def _passes_accuracy(row: pd.Series) -> bool:
            if row["Model"] == baseline_model:
                return True
            return bool(np.isfinite(row["Test_MAE"]) and np.isfinite(row["Test_RMSE"])
                        and row["Test_MAE"] <= mae_cutoff and row["Test_RMSE"] <= rmse_cutoff)

        def _passes_rocv(row: pd.Series) -> bool:
            if row["Model"] == baseline_model:
                return True
            if not rocv_checks_enabled:
                return True
            rocv = row.get("ROCV_MAE", np.nan)
            return bool(np.isfinite(rocv) and rocv <= rocv_hard_max)

        group["passes_accuracy"] = group.apply(_passes_accuracy, axis=1)
        group["passes_rocv_sanity"] = group.apply(_passes_rocv, axis=1)
        group["candidate"] = group["passes_accuracy"] & group["passes_rocv_sanity"]

        candidates = group[group["candidate"]]
        if candidates.empty:
            recommended = baseline
            reason = "Fallback to baseline: no model passed accuracy+ROCV sanity."
        else:
            tentative_idx = min(candidates.index, key=lambda idx: _model_tiebreak_key_df(candidates.loc[idx]))
            recommended = candidates.loc[tentative_idx]
            reason = "Selected best MAE among accuracy-qualified models passing ROCV sanity."

            challengers = candidates[candidates["Model"] != baseline_model].copy()
            if not challengers.empty and np.isfinite(baseline_da):
                challengers["da_valid"] = np.isfinite(challengers["DA"])
                challengers = challengers[challengers["da_valid"]]
                challengers = challengers[
                    challengers["DA"] >= baseline_da + da_improvement_pp
                ]
                challengers = challengers[
                    challengers["Test_MAE"] <= baseline_mae * (1.0 + da_close_mae_tol)
                ]
                if not challengers.empty:
                    best_idx = challengers.sort_values(
                        by=["DA", "Test_MAE", "Test_RMSE", "Model"],
                        ascending=[False, True, True, True],
                    ).index[0]
                    recommended = challengers.loc[best_idx]
                    delta_pp = (recommended["DA"] - baseline_da) * 100.0
                    reason = (
                        "Override: challenger improved directional accuracy by "
                        f"{delta_pp:.1f}pp (DA_challenger vs DA_baseline) "
                        "while within MAE+5% and passing accuracy+ROCV sanity."
                    )
                elif recommended["Model"] == baseline_model:
                    reason = "Baseline wins: best MAE; no challenger improved DA by >=10pp within MAE+5%."
            elif recommended["Model"] == baseline_model:
                reason = "Baseline wins: best MAE; no challenger improved DA by >=10pp within MAE+5%."

        used_bias_override = False
        if bias_window == "trailing4":
            bias_metric = "trailing_abs_bias_pct" if bias_use_pct else "trailing_abs_bias"
        else:
            bias_metric = "abs_bias_pct" if bias_use_pct else "abs_bias"
        baseline_bias_metric = baseline.get(bias_metric, np.nan)

        # Streak-relaxed gate: when the baseline itself is on a sustained
        # one-directional miss, loosen BOTH binding constraints so a
        # bias-fixing challenger can actually win (the strict gate fired
        # zero times across the 2026-06 campaign cutoffs).
        gate_relaxed = bool(streak_lookup.get((prod, div, baseline_model), False))
        effective_bias_ratio = (
            BIAS_RELAX_IMPROVEMENT_RATIO
            if gate_relaxed and bias_improvement_ratio is not None
            else bias_improvement_ratio
        )
        effective_mae_close_tol = BIAS_RELAX_MAE_CLOSE_TOL if gate_relaxed else mae_close_tol

        group["qualifies_mae_close"] = False
        group["qualifies_bias"] = False
        group["qualifies_rmse_close"] = False

        if candidates.empty or bias_improvement_ratio is None:
            bias_challengers = pd.DataFrame()
        else:
            challengers = candidates[candidates["Model"] != baseline_model].copy()
            if challengers.empty:
                bias_challengers = pd.DataFrame()
            else:
                challengers["qualifies_mae_close"] = challengers["Test_MAE"] <= baseline_mae * (1.0 + effective_mae_close_tol)
                if rmse_close_tol is not None and np.isfinite(baseline_rmse):
                    challengers["qualifies_rmse_close"] = (
                        challengers["Test_RMSE"] <= baseline_rmse * (1.0 + rmse_close_tol)
                    )
                else:
                    challengers["qualifies_rmse_close"] = True

                if not np.isfinite(baseline_bias_metric) or baseline_bias_metric <= 0:
                    challengers["qualifies_bias"] = False
                else:
                    challengers["qualifies_bias"] = challengers[bias_metric] <= (
                        baseline_bias_metric * effective_bias_ratio
                    )
                    if bias_improvement_abs_pp is not None:
                        challengers["qualifies_bias"] &= (
                            (baseline_bias_metric - challengers[bias_metric]) >= bias_improvement_abs_pp
                        )

                bias_challengers = challengers[
                    challengers["qualifies_mae_close"]
                    & challengers["qualifies_bias"]
                    & challengers["qualifies_rmse_close"]
                ]

                group.loc[challengers.index, "qualifies_mae_close"] = challengers["qualifies_mae_close"]
                group.loc[challengers.index, "qualifies_bias"] = challengers["qualifies_bias"]
                group.loc[challengers.index, "qualifies_rmse_close"] = challengers["qualifies_rmse_close"]

        if not bias_challengers.empty:
            bias_idx = bias_challengers.sort_values(
                by=[bias_metric, "Test_MAE", "Test_RMSE", "Model"],
                ascending=[True, True, True, True],
            ).index[0]
            bias_selected = bias_challengers.loc[bias_idx]
            recommended = bias_selected
            used_bias_override = True
            reduction = 1.0 - (bias_selected[bias_metric] / baseline_bias_metric)
            window_label = "trailing-4-month " if bias_window == "trailing4" else ""
            mae_tol_label = f"{effective_mae_close_tol * 100:.0f}%"
            relax_label = " (streak-relaxed gate)" if gate_relaxed else ""
            reason = (
                f"Bias override: {window_label}|bias| improved by "
                f"{reduction * 100:.1f}% vs baseline while MAE within +{mae_tol_label} "
                f"and passing accuracy+ROCV sanity{relax_label}."
            )
            if bias_improvement_abs_pp is not None and bias_use_pct:
                reason = (
                    reason.rstrip(".")
                    + f" (>= {bias_improvement_abs_pp:.2%} abs bias pct improvement)."
                )
        else:
            if candidates.empty or bias_improvement_ratio is None:
                pass
            else:
                had_challengers = candidates[candidates["Model"] != baseline_model]
                if had_challengers.empty:
                    pass
                else:
                    any_mae_close = bool(had_challengers["Test_MAE"].le(baseline_mae * (1.0 + effective_mae_close_tol)).any())
                    any_bias_ok = (
                        bool(
                            had_challengers[bias_metric]
                            .le(baseline_bias_metric * effective_bias_ratio)
                            .any()
                        )
                        if np.isfinite(baseline_bias_metric) and baseline_bias_metric > 0
                        else False
                    )
                    if not any_mae_close:
                        reason = reason + " Bias override not applied: no challenger within MAE +10%."
                    elif not any_bias_ok:
                        reason = reason + " Bias override not applied: no challenger met bias-improvement threshold."

        group["baseline_model"] = baseline_model
        group["baseline_mae"] = baseline_mae
        group["baseline_rmse"] = baseline_rmse
        group["baseline_rocv"] = baseline_rocv
        group["baseline_DA"] = baseline_da
        group["baseline_abs_bias"] = baseline_abs_bias
        group["baseline_abs_bias_pct"] = baseline_abs_bias_pct
        group["mae_cutoff"] = mae_cutoff
        group["rmse_cutoff"] = rmse_cutoff
        group["rocv_hard_max"] = rocv_hard_max
        group["recommended_model"] = recommended["Model"]
        group["recommended_by_override"] = recommended["Model"] != baseline_model and reason.startswith("Override:")
        group["used_bias_override"] = used_bias_override
        group["bias_gate_relaxed"] = gate_relaxed

        ranking_rows.append(group)

        summary_rows.append({
            COL_PRODUCT: prod,
            COL_DIVISION: div,
            "Recommended_Model": recommended["Model"],
            "Baseline_Model": baseline_model,
            "Reason": reason,
            "baseline_mae": baseline_mae,
            "baseline_rmse": baseline_rmse,
            "baseline_rocv": baseline_rocv,
            "baseline_DA": baseline_da,
            "baseline_abs_bias": baseline_abs_bias,
            "baseline_abs_bias_pct": baseline_abs_bias_pct,
            "mae_cutoff": mae_cutoff,
            "rmse_cutoff": rmse_cutoff,
            "rocv_hard_max": rocv_hard_max,
            "recommended_mae": recommended["Test_MAE"],
            "recommended_rmse": recommended["Test_RMSE"],
            "recommended_rocv": recommended.get("ROCV_MAE", np.nan),
            "recommended_DA": recommended.get("DA", np.nan),
            "recommended_bias": recommended.get("bias", np.nan),
            "recommended_abs_bias": recommended.get("abs_bias", np.nan),
            "recommended_bias_pct": recommended.get("bias_pct", np.nan),
            "recommended_abs_bias_pct": recommended.get("abs_bias_pct", np.nan),
            "used_bias_override": used_bias_override,
            "bias_gate_relaxed": gate_relaxed,
        })

    summary_df = pd.DataFrame(summary_rows)
    ranking_df = pd.concat(ranking_rows, ignore_index=True) if ranking_rows else pd.DataFrame()

    return (summary_df, ranking_df) if return_rankings else summary_df


def choose_recommended_model(
    metrics_list,
    mae_tolerance: float = MAE_TOLERANCE,
    rmse_tolerance: float = RMSE_TOLERANCE,
    rocv_hard_multiplier: float = ROCV_HARD_MULTIPLIER,
    rocv_preferred_lower: float = ROCV_PREFERRED_LOWER,
    rocv_preferred_upper: float = ROCV_PREFERRED_UPPER,
    rocv_too_smooth: float = ROCV_TOO_SMOOTH,
    rocv_too_noisy: float = ROCV_TOO_NOISY,
):
    """
    We anchor model selection on the most accurate forecast, and only deviate from it
    when another model is similarly accurate and exhibits believable demand variability.
    """
    if not metrics_list:
        return None, None, "No model metrics available.", {}

    valid = [m for m in metrics_list if np.isfinite(m.get("Test_MAE", np.nan))]
    if not valid:
        return None, None, "No model metrics available.", {}

    baseline = min(valid, key=_model_tiebreak_key)
    baseline_mae = baseline.get("Test_MAE", np.nan)
    baseline_rmse = baseline.get("Test_RMSE", np.nan)
    baseline_rocv = baseline.get("ROCV_MAE", np.nan)

    mae_cutoff = baseline_mae * (1.0 + mae_tolerance)
    rmse_cutoff = baseline_rmse * (1.0 + rmse_tolerance)

    decision = {
        "baseline_model": baseline.get("Model"),
        "baseline_mae": baseline_mae,
        "baseline_rmse": baseline_rmse,
        "baseline_rocv": baseline_rocv,
        "mae_cutoff": mae_cutoff,
        "rmse_cutoff": rmse_cutoff,
        "rocv_hard_max": np.nan,
        "rocv_preferred_min": np.nan,
        "rocv_preferred_max": np.nan,
        "flags_by_model": {},
    }

    if np.isnan(baseline_rocv) or baseline_rocv <= 0:
        decision["reason"] = "Baseline ROCV unavailable or zero; selected lowest-MAE baseline."
        for m in valid:
            model_name = m.get("Model")
            decision["flags_by_model"][model_name] = {
                "passes_accuracy": model_name == baseline.get("Model"),
                "passes_rocv_hard": model_name == baseline.get("Model"),
                "in_preferred_band": False,
            }
        return baseline, baseline, decision["reason"], decision

    rocv_hard_max = baseline_rocv * rocv_hard_multiplier
    rocv_preferred_min = baseline_rocv * rocv_preferred_lower
    rocv_preferred_max = baseline_rocv * rocv_preferred_upper
    decision.update({
        "rocv_hard_max": rocv_hard_max,
        "rocv_preferred_min": rocv_preferred_min,
        "rocv_preferred_max": rocv_preferred_max,
    })

    candidates = []
    preferred_candidates = []
    for m in valid:
        model_name = m.get("Model")
        mae = m.get("Test_MAE", np.nan)
        rmse = m.get("Test_RMSE", np.nan)
        rocv = m.get("ROCV_MAE", np.nan)

        passes_accuracy = bool(np.isfinite(mae) and np.isfinite(rmse) and mae <= mae_cutoff and rmse <= rmse_cutoff)
        passes_rocv_hard = bool(np.isfinite(rocv) and rocv <= rocv_hard_max)
        if model_name == baseline.get("Model"):
            passes_accuracy = True
            passes_rocv_hard = True

        in_preferred_band = bool(np.isfinite(rocv) and rocv_preferred_min <= rocv <= rocv_preferred_max)

        decision["flags_by_model"][model_name] = {
            "passes_accuracy": passes_accuracy,
            "passes_rocv_hard": passes_rocv_hard,
            "in_preferred_band": in_preferred_band,
        }

        if passes_accuracy and passes_rocv_hard:
            candidates.append(m)
            if in_preferred_band:
                preferred_candidates.append(m)

    if not candidates:
        decision["reason"] = (
            "No alternative model met accuracy and variability sanity thresholds; "
            "selected lowest-MAE baseline."
        )
        return baseline, baseline, decision["reason"], decision

    if preferred_candidates:
        selected = min(preferred_candidates, key=_model_tiebreak_key)
        decision["reason"] = "Selected among accurate models with variability aligned to the baseline forecast."
    else:
        selected = min(candidates, key=_model_tiebreak_key)
        decision["reason"] = "Selected most accurate model among those passing variability sanity checks."

    if selected.get("Model") != baseline.get("Model"):
        selected_rocv = selected.get("ROCV_MAE", np.nan)
        too_smooth = np.isfinite(selected_rocv) and selected_rocv < baseline_rocv * rocv_too_smooth
        too_noisy = np.isfinite(selected_rocv) and selected_rocv > baseline_rocv * rocv_too_noisy
        if too_smooth or too_noisy:
            if too_smooth and too_noisy:
                decision["reason"] = (
                    "Selected model ROCV was outside acceptable smoothness/noise bounds; "
                    "reverted to lowest-MAE baseline."
                )
            elif too_smooth:
                decision["reason"] = (
                    "Selected model ROCV was too smooth relative to baseline; "
                    "reverted to lowest-MAE baseline."
                )
            else:
                decision["reason"] = (
                    "Selected model ROCV was too noisy relative to baseline; "
                    "reverted to lowest-MAE baseline."
                )
            return baseline, baseline, decision["reason"], decision

    return selected, baseline, decision["reason"], decision


def _model_type(model_name: str) -> str:
    if model_name == "ML_GBR":
        return "ML"
    if model_name == PIPELINE_ML_MODEL_NAME:
        return "ML"
    if model_name == "PROPHET":
        return "PROPHET"
    if model_name == "ETS_baseline":
        return "ETS"
    if model_name == "SBA":
        return "SBA"
    if model_name == BLEND_MODEL_NAME:
        return "BLEND"
    if model_name == "SARIMA_baseline":
        return "SARIMA"
    if model_name.startswith("SARIMAX"):
        return "SARIMAX"
    return "Other"


def engineer_regressors(df_sku):
    """
    Given a single-SKU dataframe (sorted by Month),
    engineer lagged exogenous regressors we want to test.
    NOTE: We intentionally exclude lag-0 regressors; only lags 1-3 are kept.
    """
    df = df_sku.copy()
    # Ensure numeric
    for col in [
        COL_NEW_OPPORTUNITIES,
        COL_OPEN_OPPS,
        COL_BOOKINGS,
        COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY,
        COL_OPEN_NOT_MODIFIED_90_DAYS,
        COL_PCT_OPEN_NOT_MODIFIED_90_DAYS,
        COL_EARLY_TO_LATE_RATIO,
    ]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")

    # Lagged features we are willing to use (1-3 where applicable)
    if COL_NEW_OPPORTUNITIES in df.columns:
        df["New_Opportunities_l1"] = df[COL_NEW_OPPORTUNITIES].shift(1)
        df["New_Opportunities_l2"] = df[COL_NEW_OPPORTUNITIES].shift(2)
        df["New_Opportunities_l3"] = df[COL_NEW_OPPORTUNITIES].shift(3)

    if COL_OPEN_OPPS in df.columns:
        df["Open_Opportunities_l1"] = df[COL_OPEN_OPPS].shift(1)
        df["Open_Opportunities_l2"] = df[COL_OPEN_OPPS].shift(2)
        df["Open_Opportunities_l3"] = df[COL_OPEN_OPPS].shift(3)

    if COL_BOOKINGS in df.columns:
        df["Bookings_l1"] = df[COL_BOOKINGS].shift(1)
        df["Bookings_l2"] = df[COL_BOOKINGS].shift(2)

    if COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY in df.columns:
        df["Median_Months_Since_Last_Activity_l1"] = df[
            COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY
        ].shift(1)
        df["Median_Months_Since_Last_Activity_l2"] = df[
            COL_MEDIAN_MONTHS_SINCE_LAST_ACTIVITY
        ].shift(2)

    if COL_OPEN_NOT_MODIFIED_90_DAYS in df.columns:
        df["Open_Not_Modified_90_Days_l1"] = df[COL_OPEN_NOT_MODIFIED_90_DAYS].shift(1)

    if COL_PCT_OPEN_NOT_MODIFIED_90_DAYS in df.columns:
        df["Pct_Open_Not_Modified_90_Days_l1"] = df[
            COL_PCT_OPEN_NOT_MODIFIED_90_DAYS
        ].shift(1)
        df["Pct_Open_Not_Modified_90_Days_l2"] = df[
            COL_PCT_OPEN_NOT_MODIFIED_90_DAYS
        ].shift(2)

    if COL_EARLY_TO_LATE_RATIO in df.columns:
        df["Early_to_Late_Ratio_l1"] = df[COL_EARLY_TO_LATE_RATIO].shift(1)
        df["Early_to_Late_Ratio_l2"] = df[COL_EARLY_TO_LATE_RATIO].shift(2)

    return df


# ===========================
# 3. MAIN ENGINE
# ===========================

def _parse_order_cell(value, expected_len):
    """Parse order tuple stored in Excel as tuple/list/string."""
    if value is None:
        return None
    if isinstance(value, float) and np.isnan(value):
        return None
    if isinstance(value, str):
        if value.strip() == "":
            return None
        try:
            candidate = ast.literal_eval(value)
        except Exception:
            return None
    elif isinstance(value, (list, tuple)):
        candidate = tuple(value)
    else:
        try:
            candidate = ast.literal_eval(str(value))
        except Exception:
            return None
    if not isinstance(candidate, (list, tuple)):
        return None
    if len(candidate) != expected_len:
        return None
    try:
        return tuple(int(x) for x in candidate)
    except Exception:
        return None


def _load_manual_order_overrides(path=NOTES_FILE):
    """Load manual SARIMA orders from sarima_order_overrides.xlsx if available."""
    if path is None or not os.path.exists(path):
        return {}
    try:
        df_notes = pd.read_excel(path)
    except Exception as exc:
        print(f"Could not read manual overrides from {path}: {exc}")
        return {}

    # Support either the main column names or the sarima_order_overrides.xlsx schema (group_key/BU).
    product_col = COL_PRODUCT if COL_PRODUCT in df_notes.columns else None
    division_col = COL_DIVISION if COL_DIVISION in df_notes.columns else None
    if product_col is None and "group_key" in df_notes.columns:
        product_col = "group_key"
    if division_col is None and "BU" in df_notes.columns:
        division_col = "BU"

    required_cols = {product_col, division_col, "Chosen_Order", "Chosen_Seasonal_Order"}
    if None in required_cols or not required_cols.issubset(df_notes.columns):
        print(f"Manual overrides file {path} is missing required columns; skipping.")
        return {}

    overrides = {}
    for _, row in df_notes.iterrows():
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        prod = row[product_col]
        div = row[division_col]
        overrides[normalize_key(prod, div)] = (order, seas_order)
    return overrides


def _load_manual_order_overrides_sql(conn):
    df_notes = pd.read_sql_query(
        """
        WITH latest AS (
            SELECT group_key, bu_code, chosen_order, chosen_seasonal_order,
                   ROW_NUMBER() OVER (
                     PARTITION BY group_key, bu_code
                     ORDER BY load_dtm DESC, source_row_number DESC
                   ) AS rn
            FROM dbo.fact_sarima_order_overrides_raw
            WHERE group_key IS NOT NULL
              AND bu_code IS NOT NULL
              AND chosen_order IS NOT NULL
              AND chosen_seasonal_order IS NOT NULL
        )
        SELECT group_key, bu_code, chosen_order AS "Chosen_Order", chosen_seasonal_order AS "Chosen_Seasonal_Order"
        FROM latest
        WHERE rn = 1
        """,
        conn,
    )
    overrides = {}
    for _, row in df_notes.iterrows():
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        overrides[normalize_key(row["group_key"], row["bu_code"])] = (order, seas_order)
    return overrides


def load_orders_map(path=ORDER_FILE, overrides_path=None):
    """
    Load per-SKU SARIMA orders from Excel.
    Returns dict keyed by (Product, Division) with (order, seasonal_order) tuples.
    """
    df_orders = pd.read_excel(path)
    df_orders = validate_dataframe_contract(
        df_orders,
        ORDER_SUMMARY_CONTRACT,
        source_name=str(path),
    )

    orders_map = {}
    for _, row in df_orders.iterrows():
        prod = row[COL_PRODUCT]
        div = row[COL_DIVISION]
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        orders_map[normalize_key(prod, div)] = (order, seas_order)

    overrides = _load_manual_order_overrides(overrides_path or NOTES_FILE)
    if overrides:
        orders_map.update(overrides)
        print(f"Applied {len(overrides)} manual order override(s) from {overrides_path or NOTES_FILE}.")
    return orders_map


def _resolve_sql_run_id(conn, explicit_run_id: Optional[str]) -> str:
    if explicit_run_id:
        return explicit_run_id
    df = pd.read_sql_query(
        """
        SELECT TOP 1 run_id
        FROM dbo.fact_pipeline_stage_run
        WHERE stage_name = 'order_selector' AND stage_status = 'SUCCESS'
        ORDER BY stage_finished_at_utc DESC, stage_run_timestamp_utc DESC
        """,
        conn,
    )
    if not df.empty:
        return str(df.iloc[0]["run_id"])
    df = pd.read_sql_query(
        "SELECT TOP 1 run_id FROM dbo.fact_order_search_summary ORDER BY load_dtm DESC",
        conn,
    )
    if not df.empty:
        return str(df.iloc[0]["run_id"])
    df = pd.read_sql_query("SELECT TOP 1 run_id FROM dbo.dim_forecast_run ORDER BY run_created_at DESC", conn)
    if df.empty:
        raise ValueError("Could not resolve SQL run_id. Pass --model-run-id.")
    return str(df.iloc[0]["run_id"])


def _pick_payload_value(payload: Dict[str, object], keys: List[str]) -> object:
    if not isinstance(payload, dict):
        return None
    lowered = {str(k).lower(): v for k, v in payload.items()}
    for k in keys:
        if k in payload:
            return payload[k]
        lk = k.lower()
        if lk in lowered:
            return lowered[lk]
    return None


def _load_sql_actuals_and_summary(
    conn, *, include_salesforce: bool = True, as_of_month: Optional[str] = None
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    df = pd.read_sql_query(
        """
        SELECT product_code AS "Product", bu_code AS "Division", month_start AS "Month",
               CAST(actuals AS FLOAT) AS "Actuals", CAST(bookings AS FLOAT) AS "Bookings"
        FROM dbo.fact_actuals_monthly
        """,
        conn,
    )
    if df.empty:
        raise ValueError("No rows returned from dbo.fact_actuals_monthly.")
    df = aggregate_monthly_duplicates(
        df,
        product_col=COL_PRODUCT,
        division_col=COL_DIVISION,
        date_col=COL_DATE,
        sum_cols=[COL_ACTUALS, COL_BOOKINGS],
    )
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df = _filter_month_col_before(df, as_of_month)

    if not include_salesforce:
        return df, pd.DataFrame()

    sm = pd.read_sql_query(
        "SELECT month_value, group_key, bu_code, row_payload_json FROM dbo.fact_salesforce_monthly_summary_raw",
        conn,
    )
    if sm.empty:
        return df, pd.DataFrame()
    rows = []
    for _, r in sm.iterrows():
        try:
            payload = json.loads(r.get("row_payload_json") or "{}")
        except Exception:
            payload = {}
        rows.append(
            {
                "Month": r.get("month_value"),
                "group_key": normalize_code(r.get("group_key")),
                "BU": normalize_code(r.get("bu_code")),
                "Open_Opportunities": _pick_payload_value(payload, ["Open_Opportunities", "Open Opportunities"]),
                "New_Opportunities": _pick_payload_value(payload, ["New_Opportunities", "New Opportunities"]),
                "Median_Months_Since_Last_Activity": _pick_payload_value(
                    payload, ["Median_Months_Since_Last_Activity", "Median Months Since Last Activity"]
                ),
                "Open_Not_Modified_90_Days": _pick_payload_value(
                    payload, ["Open_Not_Modified_90_Days", "Open Not Modified 90 Days"]
                ),
                "Pct_Open_Not_Modified_90_Days": _pick_payload_value(
                    payload, ["Pct_Open_Not_Modified_90_Days", "Pct Open Not Modified 90 Days"]
                ),
                "Early_to_Late_Ratio": _pick_payload_value(payload, ["Early_to_Late_Ratio", "Early to Late Ratio"]),
            }
        )
    summary_df = pd.DataFrame(rows)
    if summary_df.empty:
        return df, pd.DataFrame()
    summary_df["Month"] = pd.to_datetime(summary_df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    summary_df = _filter_month_col_before(summary_df, as_of_month)
    if summary_df.empty:
        return df, pd.DataFrame()
    for col in [
        "Open_Opportunities",
        "New_Opportunities",
        "Median_Months_Since_Last_Activity",
        "Open_Not_Modified_90_Days",
        "Pct_Open_Not_Modified_90_Days",
        "Early_to_Late_Ratio",
    ]:
        if col in summary_df.columns:
            summary_df[col] = pd.to_numeric(summary_df[col], errors="coerce")
    merged_df = merge_summary_regressors(
        df,
        summary_df,
        product_col=COL_PRODUCT,
        division_col=COL_DIVISION,
        date_col=COL_DATE,
    )
    return merged_df, summary_df


def _load_product_catalog_sql(conn) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT product_code AS group_key,
               business_unit_code,
               salesforce_feature_mode,
               CAST(is_active AS INT) AS is_active,
               CASE WHEN CAST(is_active AS INT) = 0 THEN 'archived' ELSE 'active' END AS forecast_status
        FROM dbo.dim_product
        WHERE product_code IS NOT NULL
        """,
        conn,
    )
    if df.empty:
        return pd.DataFrame(
            columns=["group_key", "business_unit_code", "salesforce_feature_mode", "is_active", "forecast_status"]
        )
    df["group_key_norm"] = df["group_key"].astype(str).apply(normalize_code)
    df["business_unit_code_str"] = df["business_unit_code"].astype(str).apply(normalize_code)
    return df


SARIMAX_FAMILY_SPECS = [
    ("New_Opportunities", [1, 2, 3], "SARIMAX_NewOpp"),
    ("Open_Opportunities", [1, 2, 3], "SARIMAX_OpenOpp"),
    ("Bookings", [1, 2], "SARIMAX_Bookings"),
    ("Median_Months_Since_Last_Activity", [1, 2], "SARIMAX_MedianMo"),
    ("Open_Not_Modified_90_Days", [1], "SARIMAX_Open90"),
    ("Pct_Open_Not_Modified_90_Days", [1, 2], "SARIMAX_PctOpen90"),
    ("Early_to_Late_Ratio", [1, 2], "SARIMAX_EarlyLate"),
]


def _resolve_worker_count(max_workers: Optional[int], task_count: int, n_obs: int) -> int:
    if task_count <= 1:
        return 1
    cpu = os.cpu_count() or 2
    auto_cap = max(1, min(cpu // 2, 6))
    if n_obs > 300:
        auto_cap = min(auto_cap, 3)
    requested = auto_cap if max_workers is None else max_workers
    if requested < 1:
        raise ValueError("--max-workers must be >= 1")
    return max(1, min(requested, task_count))


def _build_sarimax_tasks(
    *,
    df_sku: pd.DataFrame,
    y: pd.Series,
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    test_horizon: int,
    prod: object,
    div: object,
    min_exog_corr: float = 0.0,
) -> tuple[list[dict], list[str], list[str]]:
    tasks: list[dict] = []
    families_ran: list[str] = []
    families_skipped: list[str] = []
    idx = 0
    gate_enabled = bool(min_exog_corr and min_exog_corr > 0)
    y_train_for_corr = (
        y.iloc[:-test_horizon] if (gate_enabled and test_horizon and len(y) > test_horizon) else y
    )
    for reg_name, lags, family_label in SARIMAX_FAMILY_SPECS:
        created = 0
        gated = 0
        for lag in lags:
            col = f"{reg_name}_l{lag}"
            if col not in df_sku.columns:
                continue
            exog_series = df_sku[col].astype(float)
            if gate_enabled:
                exog_train = exog_series.reindex(y_train_for_corr.index)
                pearson, spearman = _compute_regressor_correlations(y_train_for_corr, exog_train)
                corr_candidates = [abs(c) for c in (pearson, spearman) if np.isfinite(c)]
                max_corr = max(corr_candidates) if corr_candidates else np.nan
                if not np.isfinite(max_corr) or max_corr < min_exog_corr:
                    gated += 1
                    continue
            exog_clean_full = exog_series.ffill().bfill()
            non_nan = exog_clean_full.dropna()
            exog_invalid = (len(non_nan) == 0) or (non_nan.nunique() <= 1)
            rocv_spec = None if exog_invalid else build_rocv_spec(y, exog_series=exog_clean_full)
            tasks.append(
                {
                    "idx": idx,
                    "reg_name": reg_name,
                    "lag": lag,
                    "family_label": family_label,
                    "kwargs": {
                        "y": y,
                        "exog": exog_series,
                        "model_name": f"SARIMAX_{col}",
                        "horizon": test_horizon,
                        "order": order,
                        "seasonal_order": seasonal_order,
                        "sku": prod,
                        "bu": div,
                        "exog_clean_full": exog_clean_full,
                        "rocv_spec": rocv_spec,
                        "exog_invalid": exog_invalid,
                        "return_holdout": True,
                    },
                }
            )
            idx += 1
            created += 1
        if created > 0:
            families_ran.append(family_label)
        elif gated > 0:
            families_skipped.append(f"{family_label}(low_corr)")
        else:
            families_skipped.append(f"{family_label}(no_col)")
    return tasks, families_ran, families_skipped


def _execute_sarimax_task(task: dict) -> dict:
    metrics_row, holdout_df = evaluate_single_model(**task["kwargs"])
    return {
        "idx": task["idx"],
        "reg_name": task["reg_name"],
        "lag": task["lag"],
        "family_label": task["family_label"],
        "metrics_row": metrics_row,
        "holdout_df": holdout_df,
    }


def _load_sf_product_reference_sql(conn) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT business_unit_code, salesforce_product_name, group_key
        FROM dbo.fact_sf_product_reference_raw
        WHERE business_unit_code IS NOT NULL AND salesforce_product_name IS NOT NULL AND group_key IS NOT NULL
        """,
        conn,
    )
    if df.empty:
        return pd.DataFrame(columns=["business_unit_code", "salesforce_product_name", "group_key"])
    return df


def _load_pipeline_snapshots_sql(conn, as_of_month: Optional[str] = None) -> pd.DataFrame:
    raw = pd.read_sql_query(
        """
        SELECT source_file, month_value, product_code, business_unit, row_payload_json
        FROM dbo.fact_salesforce_pipeline_snapshot_raw
        """,
        conn,
    )
    if raw.empty:
        return pd.DataFrame()
    rows = []
    for _, r in raw.iterrows():
        try:
            payload = json.loads(r.get("row_payload_json") or "{}")
        except Exception:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        if "Month" not in payload and pd.notna(r.get("month_value")):
            payload["Month"] = str(pd.to_datetime(r.get("month_value")).date())
        if "Product Code" not in payload and pd.notna(r.get("product_code")):
            payload["Product Code"] = r.get("product_code")
        if "Business Unit" not in payload and pd.notna(r.get("business_unit")):
            payload["Business Unit"] = r.get("business_unit")
        payload["_source_file"] = r.get("source_file")
        rows.append(payload)
    return _filter_month_col_before(pd.DataFrame(rows), as_of_month)


def load_orders_map_sql(conn, run_id: str, overrides_path=None):
    df_orders = pd.read_sql_query(
        """
        SELECT product_code AS "Product", bu_code AS "Division", chosen_order AS "Chosen_Order",
               chosen_seasonal_order AS "Chosen_Seasonal_Order"
        FROM dbo.fact_order_search_summary
        WHERE run_id = ?
        """,
        conn,
        params=[run_id],
    )
    if df_orders.empty:
        raise ValueError(f"No order_search_summary rows found for run_id={run_id}")
    df_orders = validate_dataframe_contract(
        df_orders,
        ORDER_SUMMARY_CONTRACT,
        source_name=f"sql_fact_order_search_summary:{run_id}",
    )

    orders_map = {}
    for _, row in df_orders.iterrows():
        prod = row[COL_PRODUCT]
        div = row[COL_DIVISION]
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        orders_map[normalize_key(prod, div)] = (order, seas_order)

    overrides = _load_manual_order_overrides_sql(conn)
    overrides_source = "sql"
    if not overrides and overrides_path:
        overrides = _load_manual_order_overrides(overrides_path)
        overrides_source = "excel"
    if overrides:
        orders_map.update(overrides)
        if overrides_source == "sql":
            print(f"Applied {len(overrides)} manual order override(s) from SQL table dbo.fact_sarima_order_overrides_raw.")
        else:
            print(f"Applied {len(overrides)} manual order override(s) from {overrides_path}.")
    return orders_map



def _resolve_sku_worker_count(max_workers: Optional[int], task_count: int) -> int:
    """Outer per-SKU worker cap: conservative default mirroring stage 1."""
    if task_count <= 1:
        return 1
    if max_workers is not None:
        return max(1, min(int(max_workers), task_count))
    cpu = os.cpu_count() or 2
    return max(1, min(cpu // 2, 6, task_count))


def _worker_failure_result(task: dict, exc: Exception) -> dict:
    """Synthesize a FAILED result when a SKU worker process dies."""
    prod = task["prod"]
    div = task["div"]
    return {
        "idx": task["idx"],
        "prod": prod,
        "div": div,
        "results_rows": [{
            "Product": prod,
            "Division": div,
            "Chosen_Model": "FAILED",
            "Baseline_MAE": np.nan,
            "Baseline_ROCV_MAE": np.nan,
            "Chosen_MAE": np.nan,
            "Chosen_RMSE": np.nan,
            "Chosen_ROCV_MAE": np.nan,
            "MAE_Improvement_Pct": np.nan,
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Coef": np.nan,
            "Regressor_pvalue": np.nan,
            "Baseline_AIC": np.nan,
            "Baseline_BIC": np.nan,
            "Chosen_AIC": np.nan,
            "Chosen_BIC": np.nan,
            "Accepted_by_rules": False,
        }],
        "recommended_rows": [{
            "Product": prod,
            "Division": div,
            "Recommended_Model": "FAILED",
            "Reason": f"Worker failure: {exc}",
            "baseline_model": None,
            "baseline_mae": np.nan,
            "baseline_rocv": np.nan,
            "baseline_abs_bias": np.nan,
            "baseline_abs_bias_pct": np.nan,
            "mae_cutoff": np.nan,
            "rmse_cutoff": np.nan,
            "rocv_hard_max": np.nan,
            "rocv_preferred_min": np.nan,
            "rocv_preferred_max": np.nan,
            "recommended_bias": np.nan,
            "recommended_abs_bias": np.nan,
            "recommended_bias_pct": np.nan,
            "recommended_abs_bias_pct": np.nan,
            "used_bias_override": False,
        }],
        "ranking_rows_all": [],
        "holdout_rows_all": [],
        "blend_weight_rows_all": [],
        "skipped_products": [{
            "Product": prod,
            "Division": div,
            "Model": "ALL",
            "Reason": f"Worker failure: {exc}",
        }],
        "skipped_no_order": [],
        "summary_lines": [format_sku_summary(
            task["idx"],
            task["total_skus"],
            prod,
            div,
            ran=[],
            skipped=["WORKER_ERROR"],
            chosen="FAILED",
            note=str(exc),
        )],
    }


def _evaluate_sku_pair(task: dict) -> dict:
    """Evaluate all candidate model families for one (Product, Division).

    Runs in a worker process when the outer SKU loop is parallelized, so the
    task payload and return value must stay picklable. The returned row lists
    mirror the aggregates main() merges back in idx order, preserving the
    exact output layout of the previous serial loop.
    """
    idx = task["idx"]
    total_skus = task["total_skus"]
    prod = task["prod"]
    div = task["div"]
    df_sku = task["df_sku"]
    order_pair = task["order_pair"]
    summary_product = task["summary_product"]
    feature_mode = task["feature_mode"]
    pipeline_history = task["pipeline_history"]
    pipeline_skip_reason = task["pipeline_skip_reason"]
    enable_ml = task["enable_ml"]
    enable_prophet = task["enable_prophet"]
    inner_max_workers = task["inner_max_workers"]
    min_exog_corr = task.get("min_exog_corr", 0.0)
    bias_window = task.get("bias_window", "full")
    bias_streak_relax = bool(task.get("bias_streak_relax", False))

    results_rows = []
    recommended_rows = []
    ranking_rows_all = []
    holdout_rows_all = []
    blend_weight_rows_all = []
    skipped_products = []
    skipped_no_order = []
    summary_lines = []

    def _result() -> dict:
        return {
            "idx": idx,
            "prod": prod,
            "div": div,
            "results_rows": results_rows,
            "recommended_rows": recommended_rows,
            "ranking_rows_all": ranking_rows_all,
            "holdout_rows_all": holdout_rows_all,
            "blend_weight_rows_all": blend_weight_rows_all,
            "skipped_products": skipped_products,
            "skipped_no_order": skipped_no_order,
            "summary_lines": summary_lines,
        }

    models_ran = []
    models_skipped = []
    sku_log(f"\n=== [{idx}/{total_skus}] {prod} / {div} ===")
    if order_pair is None:
        sku_log("  -> Skipping: no order/seasonal_order found in order_search_summary.xlsx.")
        skipped_no_order.append({"Product": prod, "Division": div, "Reason": "No order in order search summary"})
        skipped_products.append(
            {
                "Product": prod,
                "Division": div,
                "Model": "ALL",
                "Reason": "No order in order search summary.",
            }
        )
        results_rows.append({
            "Product": prod,
            "Division": div,
            "Chosen_Model": "NO_ORDER_IN_FILE",
            "Baseline_MAE": np.nan,
            "Baseline_ROCV_MAE": np.nan,
            "Chosen_MAE": np.nan,
            "Chosen_RMSE": np.nan,
            "Chosen_ROCV_MAE": np.nan,
            "MAE_Improvement_Pct": np.nan,
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Coef": np.nan,
            "Regressor_pvalue": np.nan,
            "Baseline_AIC": np.nan,
            "Baseline_BIC": np.nan,
            "Chosen_AIC": np.nan,
            "Chosen_BIC": np.nan,
            "Accepted_by_rules": False
        })
        recommended_rows.append({
            "Product": prod,
            "Division": div,
            "Recommended_Model": "NO_ORDER_IN_FILE",
            "Reason": "No order in order search summary.",
            "baseline_model": None,
            "baseline_mae": np.nan,
            "baseline_rocv": np.nan,
            "baseline_abs_bias": np.nan,
            "baseline_abs_bias_pct": np.nan,
            "mae_cutoff": np.nan,
            "rmse_cutoff": np.nan,
            "rocv_hard_max": np.nan,
            "rocv_preferred_min": np.nan,
            "rocv_preferred_max": np.nan,
            "recommended_bias": np.nan,
            "recommended_abs_bias": np.nan,
            "recommended_bias_pct": np.nan,
            "recommended_abs_bias_pct": np.nan,
            "used_bias_override": False,
        })
        summary_lines.append(format_sku_summary(
            idx,
            total_skus,
            prod,
            div,
            ran=models_ran,
            skipped=["NO_ORDER_IN_FILE"],
            chosen="NO_ORDER_IN_FILE",
        ))
        return _result()

    order, seasonal_order = order_pair
    df_sku = df_sku.sort_values(COL_DATE).set_index(COL_DATE)


    # Engineer regressors
    df_sku = engineer_regressors(df_sku)

    y = df_sku[COL_ACTUALS].astype(float)
    n = len(y)
    y_nonnull = y.dropna()
    last_actual_dt = y_nonnull.index.max() if not y_nonnull.empty else None
    nonzero_mask = y_nonnull != 0
    first_nonzero_dt = y_nonnull[nonzero_mask].index.min() if nonzero_mask.any() else None
    if first_nonzero_dt is not None and last_actual_dt is not None:
        months_since_first_nonzero = (
            last_actual_dt.to_period("M") - first_nonzero_dt.to_period("M")
        ).n
    else:
        months_since_first_nonzero = -1
    history_months = len(y_nonnull)
    allow_sarima = history_months >= 12 and months_since_first_nonzero >= 11
    allow_sarimax = history_months >= 36 and allow_sarima
    baseline_rocv_spec = build_rocv_spec(y, exog_series=None)
    test_horizon = _compute_test_window(history_months)
    train_len = history_months - test_horizon
    df_ml_len = len(pd.concat([build_ml_features(df_sku), y.rename("y")], axis=1).dropna())
    sku_log(
        "  Debug history: "
        f"history_months={history_months}, "
        f"test_horizon={test_horizon}, "
        f"train_len={train_len}, "
        f"df_ml_len={df_ml_len}, "
        f"allow_sarima={allow_sarima}, "
        f"allow_sarimax={allow_sarimax}"
    )

    if n < MIN_OBS_TOTAL:
        sku_log(f"  -> Skipping (only {n} observations; need at least {MIN_OBS_TOTAL}).")
        skipped_products.append(
            {
                "Product": prod,
                "Division": div,
                "Model": "ALL",
                "Reason": f"Insufficient history (<{MIN_OBS_TOTAL} observations).",
            }
        )
        results_rows.append({
            "Product": prod,
            "Division": div,
            "Chosen_Model": "INSUFFICIENT_HISTORY",
            "Baseline_MAE": np.nan,
            "Baseline_ROCV_MAE": np.nan,
            "Chosen_MAE": np.nan,
            "Chosen_RMSE": np.nan,
            "Chosen_ROCV_MAE": np.nan,
            "MAE_Improvement_Pct": np.nan,
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Coef": np.nan,
            "Regressor_pvalue": np.nan,
            "Baseline_AIC": np.nan,
            "Baseline_BIC": np.nan,
            "Chosen_AIC": np.nan,
            "Chosen_BIC": np.nan,
            "Accepted_by_rules": False
        })
        recommended_rows.append({
            "Product": prod,
            "Division": div,
            "Recommended_Model": "INSUFFICIENT_HISTORY",
            "Reason": f"Insufficient history (<{MIN_OBS_TOTAL} observations).",
            "baseline_model": None,
            "baseline_mae": np.nan,
            "baseline_rocv": np.nan,
            "baseline_abs_bias": np.nan,
            "baseline_abs_bias_pct": np.nan,
            "mae_cutoff": np.nan,
            "rmse_cutoff": np.nan,
            "rocv_hard_max": np.nan,
            "rocv_preferred_min": np.nan,
            "rocv_preferred_max": np.nan,
            "recommended_bias": np.nan,
            "recommended_abs_bias": np.nan,
            "recommended_bias_pct": np.nan,
            "recommended_abs_bias_pct": np.nan,
            "used_bias_override": False,
        })
        summary_lines.append(format_sku_summary(
            idx,
            total_skus,
            prod,
            div,
            ran=models_ran,
            skipped=[f"INSUFFICIENT_HISTORY<{MIN_OBS_TOTAL}"],
            chosen="INSUFFICIENT_HISTORY",
        ))
        return _result()

    metrics_list = []
    ranking_rows = []
    holdout_rows = []

    # --- Baseline model ---
    if allow_sarima:
        models_ran.append("SARIMA")
        sku_log("  Fitting SARIMA_baseline...")
        baseline_metrics, holdout_df = evaluate_single_model(
            y=y,
            exog=None,
            model_name="SARIMA_baseline",
            horizon=test_horizon,
            order=order,
            seasonal_order=seasonal_order,
            sku=prod,
            bu=div,
            rocv_spec=baseline_rocv_spec,
            return_holdout=True,
        )
        if not holdout_df.empty:
            holdout_rows.append(holdout_df)
            holdout_rows_all.append(holdout_df)
        if (
            baseline_metrics is not None
            and not np.isnan(baseline_metrics.get("Test_MAE", np.nan))
            and abs(baseline_metrics["Test_MAE"]) <= BASELINE_MAE_ZERO_EPS
        ):
            sku_log(f"[INFO] Baseline MAE ~0 for {prod}/{div}; treating as perfect baseline.")
        metrics_list.append(baseline_metrics)
        ranking_rows.append({
            "Product": prod,
            "Division": div,
            "Model": baseline_metrics["Model"],
            "Test_MAE": baseline_metrics["Test_MAE"],
            "Test_RMSE": baseline_metrics["Test_RMSE"],
            "ROCV_MAE": baseline_metrics["ROCV_MAE"],
            "AIC": baseline_metrics["AIC"],
            "BIC": baseline_metrics["BIC"],
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Corr_Pearson": np.nan,
            "Regressor_Corr_Spearman": np.nan,
            "Accepted_by_rules": False  # baseline not part of acceptance set
        })
    else:
        models_skipped.append("SARIMA(gated)")
        sku_log("  Skipping SARIMA_baseline: history <12 months or first non-zero <12 months ago.")

    # --- ETS baseline ---
    models_ran.append("ETS")
    sku_log("  Fitting ETS_baseline...")
    ets_metrics, holdout_df = evaluate_ets_model(
        y=y,
        model_name="ETS_baseline",
        horizon=test_horizon,
        sku=prod,
        bu=div,
        rocv_spec=baseline_rocv_spec,
        return_holdout=True,
    )
    if not holdout_df.empty:
        holdout_rows.append(holdout_df)
        holdout_rows_all.append(holdout_df)
    metrics_list.append(ets_metrics)
    ranking_rows.append({
        "Product": prod,
        "Division": div,
        "Model": ets_metrics["Model"],
        "Test_MAE": ets_metrics["Test_MAE"],
        "Test_RMSE": ets_metrics["Test_RMSE"],
        "ROCV_MAE": ets_metrics["ROCV_MAE"],
        "AIC": ets_metrics["AIC"],
        "BIC": ets_metrics["BIC"],
        "Regressor_Name": None,
        "Regressor_Lag": None,
        "Regressor_Corr_Pearson": np.nan,
        "Regressor_Corr_Spearman": np.nan,
        "Accepted_by_rules": False
    })

    # --- SBA challenger ---
    models_ran.append("SBA")
    sku_log("  Fitting SBA...")
    sba_metrics, holdout_df = evaluate_sba_model(
        y=y,
        model_name="SBA",
        horizon=test_horizon,
        sku=prod,
        bu=div,
        return_holdout=True,
    )
    if not holdout_df.empty:
        holdout_rows.append(holdout_df)
        holdout_rows_all.append(holdout_df)
    metrics_list.append(sba_metrics)
    ranking_rows.append({
        "Product": prod,
        "Division": div,
        "Model": sba_metrics["Model"],
        "Test_MAE": sba_metrics["Test_MAE"],
        "Test_RMSE": sba_metrics["Test_RMSE"],
        "ROCV_MAE": sba_metrics["ROCV_MAE"],
        "AIC": sba_metrics["AIC"],
        "BIC": sba_metrics["BIC"],
        "Regressor_Name": None,
        "Regressor_Lag": None,
        "Regressor_Corr_Pearson": np.nan,
        "Regressor_Corr_Spearman": np.nan,
        "Accepted_by_rules": False
    })

    # --- SARIMAX challengers (parallelized by candidate when enabled) ---
    if allow_sarimax:
        sarimax_tasks, sarimax_families_ran, sarimax_families_skipped = _build_sarimax_tasks(
            df_sku=df_sku,
            y=y,
            order=order,
            seasonal_order=seasonal_order,
            test_horizon=test_horizon,
            prod=prod,
            div=div,
            min_exog_corr=min_exog_corr,
        )
        models_ran.extend(sarimax_families_ran)
        models_skipped.extend(sarimax_families_skipped)
        if sarimax_tasks:
            sarimax_workers = _resolve_worker_count(inner_max_workers, len(sarimax_tasks), n)
            sku_log(f"  Evaluating {len(sarimax_tasks)} SARIMAX candidate(s) with {sarimax_workers} worker(s)...")
            sarimax_results = []
            if sarimax_workers <= 1:
                for task in sarimax_tasks:
                    sarimax_results.append(_execute_sarimax_task(task))
            else:
                with ProcessPoolExecutor(max_workers=sarimax_workers) as pool:
                    futures = {pool.submit(_execute_sarimax_task, task): task for task in sarimax_tasks}
                    for future in as_completed(futures):
                        task = futures[future]
                        try:
                            sarimax_results.append(future.result())
                        except Exception as exc:
                            models_skipped.append(f"{task['kwargs']['model_name']}(worker_error)")
                            skipped_products.append(
                                {
                                    "Product": prod,
                                    "Division": div,
                                    "Model": task["kwargs"]["model_name"],
                                    "Reason": f"Worker failure: {exc}",
                                }
                            )

            for result in sorted(sarimax_results, key=lambda r: r["idx"]):
                metrics_row = result["metrics_row"]
                holdout_df = result["holdout_df"]
                reg_name = result["reg_name"]
                lag = result["lag"]
                metrics_list.append(metrics_row)
                if holdout_df is not None and not holdout_df.empty:
                    holdout_rows.append(holdout_df)
                    holdout_rows_all.append(holdout_df)
                ranking_rows.append(
                    {
                        "Product": prod,
                        "Division": div,
                        "Model": metrics_row["Model"],
                        "Test_MAE": metrics_row["Test_MAE"],
                        "Test_RMSE": metrics_row["Test_RMSE"],
                        "ROCV_MAE": metrics_row["ROCV_MAE"],
                        "AIC": metrics_row["AIC"],
                        "BIC": metrics_row["BIC"],
                        "Regressor_Name": reg_name,
                        "Regressor_Lag": lag,
                        "Regressor_Corr_Pearson": metrics_row.get("Regressor_corr_pearson", np.nan),
                        "Regressor_Corr_Spearman": metrics_row.get("Regressor_corr_spearman", np.nan),
                        "Accepted_by_rules": False,
                    }
                )
    else:
        models_skipped.extend(
            [
                "SARIMAX_NewOpp(gated)",
                "SARIMAX_OpenOpp(gated)",
                "SARIMAX_Bookings(gated)",
                "SARIMAX_MedianMo(gated)",
                "SARIMAX_Open90(gated)",
                "SARIMAX_PctOpen90(gated)",
                "SARIMAX_EarlyLate(gated)",
            ]
        )
        sku_log("  Skipping SARIMAX challengers: history <36 months or SARIMA gate not met.")

    # --- ML challenger (GradientBoostingRegressor) ---
    if enable_ml:
        use_pipeline_ml = False
        ml_metrics = None
        pipeline_reason = pipeline_skip_reason
        if summary_product.empty and not pipeline_reason:
            pipeline_reason = "No summary data for product/BU."
        if pipeline_history.empty and not pipeline_reason:
            pipeline_reason = "No pipeline history rows."

        if not pipeline_reason and feature_mode is not None:
            models_ran.append("ML_PIPE")
            sku_log(f"  Evaluating {PIPELINE_ML_MODEL_NAME}...")
            actuals_df = df_sku.reset_index()[[COL_DATE, COL_ACTUALS]].copy()
            actuals_df = actuals_df.rename(columns={COL_DATE: "Month", COL_ACTUALS: "Actuals"})
            actuals_df["Month"] = month_start(actuals_df["Month"])
            actuals_series = actuals_df.set_index("Month")["Actuals"].sort_index()
            ml_metrics, holdout_df = evaluate_ml_pipeline_candidate(
                actuals_df=actuals_df,
                actuals_series=actuals_series,
                pipeline_history=pipeline_history,
                feature_mode=feature_mode,
                summary_df=summary_product,
                holdout_months=test_horizon,
                sku=prod,
                bu=div,
                return_holdout=True,
            )
            if not holdout_df.empty:
                holdout_rows.append(holdout_df)
                holdout_rows_all.append(holdout_df)
            if ml_metrics.get("Skip_Reason"):
                pipeline_reason = ml_metrics["Skip_Reason"]
            else:
                use_pipeline_ml = True

        if pipeline_reason:
            models_skipped.append("ML_PIPE(skip)")
            skipped_products.append(
                {
                    "Product": prod,
                    "Division": div,
                    "Model": PIPELINE_ML_MODEL_NAME,
                    "Reason": pipeline_reason,
                }
            )

        if not use_pipeline_ml:
            models_ran.append("ML_GBR")
            sku_log("  Evaluating ML_GBR...")
            ml_metrics, holdout_df = evaluate_ml_candidate(
                df_sku,
                horizon=test_horizon,
                sku=prod,
                bu=div,
                return_holdout=True,
            )
            if not holdout_df.empty:
                holdout_rows.append(holdout_df)
                holdout_rows_all.append(holdout_df)

        metrics_list.append(ml_metrics)
        if ml_metrics.get("Skip_Reason"):
            models_skipped.append("ML_GBR(skip)")
            sku_log(f"  -> ML skipped: {ml_metrics['Skip_Reason']}")
        ranking_rows.append({
            "Product": prod,
            "Division": div,
            "Model": ml_metrics["Model"],
            "Model_Type": _model_type(ml_metrics["Model"]),
            "Test_MAE": ml_metrics["Test_MAE"],
            "Test_RMSE": ml_metrics["Test_RMSE"],
            "ROCV_MAE": ml_metrics["ROCV_MAE"],
            "AIC": ml_metrics["AIC"],
            "BIC": ml_metrics["BIC"],
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Corr_Pearson": np.nan,
            "Regressor_Corr_Spearman": np.nan,
            "Accepted_by_rules": False,
            "Skip_Reason": ml_metrics.get("Skip_Reason", ""),
        })

    # --- Prophet challenger ---
    if enable_prophet:
        models_ran.append("PROPHET")
        sku_log("  Evaluating PROPHET...")
        prophet_metrics, holdout_df = _evaluate_prophet_metrics(
            y, horizon=test_horizon, sku=prod, bu=div, return_holdout=True
        )
        metrics_list.append(prophet_metrics)
        if not holdout_df.empty:
            holdout_rows.append(holdout_df)
            holdout_rows_all.append(holdout_df)
        if prophet_metrics.get("Skip_Reason"):
            models_skipped.append("PROPHET(skip)")
            sku_log(f"  -> Prophet skipped: {prophet_metrics['Skip_Reason']}")
        ranking_rows.append({
            "Product": prod,
            "Division": div,
            "Model": prophet_metrics["Model"],
            "Model_Type": _model_type(prophet_metrics["Model"]),
            "Test_MAE": prophet_metrics["Test_MAE"],
            "Test_RMSE": prophet_metrics["Test_RMSE"],
            "ROCV_MAE": prophet_metrics["ROCV_MAE"],
            "AIC": prophet_metrics["AIC"],
            "BIC": prophet_metrics["BIC"],
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Corr_Pearson": np.nan,
            "Regressor_Corr_Spearman": np.nan,
            "Accepted_by_rules": False,
            "Skip_Reason": prophet_metrics.get("Skip_Reason", ""),
        })

    holdout_df_raw = pd.concat(holdout_rows, ignore_index=True) if holdout_rows else pd.DataFrame()
    holdout_df = _canonicalize_holdout_monthly(holdout_df_raw)
    blend_metrics, blend_holdout, weight_rows = _build_softmax_blend(
        holdout_df,
        metrics_list,
        tau=BLEND_SOFTMAX_TAU,
    )
    if blend_metrics is not None and not blend_holdout.empty:
        metrics_list.append(blend_metrics)
        holdout_rows.append(blend_holdout)
        holdout_rows_all.append(blend_holdout)
        blend_weight_rows_all.extend(weight_rows)
        ranking_rows.append({
            "Product": prod,
            "Division": div,
            "Model": blend_metrics["Model"],
            "Model_Type": _model_type(blend_metrics["Model"]),
            "Test_MAE": blend_metrics["Test_MAE"],
            "Test_RMSE": blend_metrics["Test_RMSE"],
            "ROCV_MAE": blend_metrics["ROCV_MAE"],
            "AIC": blend_metrics["AIC"],
            "BIC": blend_metrics["BIC"],
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Corr_Pearson": np.nan,
            "Regressor_Corr_Spearman": np.nan,
            "Accepted_by_rules": False,
            "Skip_Reason": "",
        })
        holdout_df = _canonicalize_holdout_monthly(pd.concat(holdout_rows, ignore_index=True))

    if not holdout_df.empty:
        wape_by_model = (
            holdout_df.groupby("Model", dropna=False)
            .apply(lambda g: compute_wape(g["Actual"], g["Forecast"]))
            .to_dict()
        )
        for row in ranking_rows:
            row["WAPE"] = wape_by_model.get(row["Model"], np.nan)

    # --- Choose best model using recommended logic ---
    metrics_df = pd.DataFrame(ranking_rows)
    selection_summary, ranking_df = select_recommended_model(
        metrics_df,
        holdout_df,
        mae_tolerance=MAE_TOLERANCE,
        rmse_tolerance=RMSE_TOLERANCE,
        rocv_hard_multiplier=ROCV_HARD_MULTIPLIER,
        da_min_periods=DA_MIN_PERIODS,
        da_improvement_pp=DA_IMPROVEMENT_PP,
        da_close_mae_tol=DA_CLOSE_MAE_TOL,
        return_rankings=True,
        bias_window=bias_window,
        bias_streak_relax=bias_streak_relax,
    )
    summary_row = selection_summary.iloc[0] if not selection_summary.empty else {}
    selection_reason = summary_row.get("Reason", "No valid model metrics available.")
    recommended_model_name = summary_row.get("Recommended_Model")
    baseline_model_name = summary_row.get("Baseline_Model")
    best_model = next((m for m in metrics_list if m.get("Model") == recommended_model_name), None)
    baseline = next((m for m in metrics_list if m.get("Model") == baseline_model_name), None)

    if not ranking_df.empty:
        ranking_lookup = ranking_df.set_index("Model")
        for row in ranking_rows:
            if row["Model"] in ranking_lookup.index:
                flags = ranking_lookup.loc[row["Model"]]
                row["passes_accuracy"] = bool(flags.get("passes_accuracy"))
                row["passes_rocv_sanity"] = bool(flags.get("passes_rocv_sanity"))
                row["candidate"] = bool(flags.get("candidate"))
                row["qualifies_mae_close"] = bool(flags.get("qualifies_mae_close"))
                row["qualifies_bias"] = bool(flags.get("qualifies_bias"))
                row["qualifies_rmse_close"] = bool(flags.get("qualifies_rmse_close"))
                row["used_bias_override"] = bool(flags.get("used_bias_override"))
                row["DA"] = flags.get("DA", np.nan)
                row["DA_Valid_Periods"] = flags.get("DA_Valid_Periods", np.nan)
                row["bias"] = flags.get("bias", np.nan)
                row["abs_bias"] = flags.get("abs_bias", np.nan)
                row["bias_pct"] = flags.get("bias_pct", np.nan)
                row["abs_bias_pct"] = flags.get("abs_bias_pct", np.nan)
                row["Accepted_by_rules"] = bool(flags.get("candidate"))

    # Identify best SARIMAX candidate by Test_MAE for regressor fallback.
    sarimax_candidates = [
        m for m in metrics_list
        if isinstance(m.get("Model"), str) and m["Model"].startswith("SARIMAX")
        and not np.isnan(m.get("Test_MAE", np.nan))
    ]
    def mae_rmse_key_local(m):
        mae = m.get("Test_MAE", np.nan)
        rmse = m.get("Test_RMSE", np.nan)
        model_name = str(m.get("Model", ""))
        return (
            mae if np.isfinite(mae) else np.inf,
            rmse if np.isfinite(rmse) else np.inf,
            model_name,
        )

    best_nonbaseline = None
    if sarimax_candidates:
        best_nonbaseline = min(sarimax_candidates, key=mae_rmse_key_local)

    if best_model is None:
        sku_log("  -> No valid model metrics; marking as FAILED.")
        results_rows.append({
            "Product": prod,
            "Division": div,
            "Chosen_Model": "FAILED",
            "Best_NonBaseline_Model": None,
            "Best_NonBaseline_Regressor_Name": None,
            "Best_NonBaseline_Regressor_Lag": None,
            "Baseline_MAE": np.nan,
            "Baseline_ROCV_MAE": np.nan,
            "Chosen_MAE": np.nan,
            "Chosen_RMSE": np.nan,
            "Chosen_ROCV_MAE": np.nan,
            "MAE_Improvement_Pct": np.nan,
            "Regressor_Name": None,
            "Regressor_Lag": None,
            "Regressor_Coef": np.nan,
            "Regressor_pvalue": np.nan,
            "Baseline_AIC": np.nan,
            "Baseline_BIC": np.nan,
            "Chosen_AIC": np.nan,
            "Chosen_BIC": np.nan,
            "Accepted_by_rules": False
        })
        recommended_rows.append({
            "Product": prod,
            "Division": div,
            "Recommended_Model": "FAILED",
            "Reason": "No valid model metrics available.",
            "baseline_model": None,
            "baseline_mae": np.nan,
            "baseline_rocv": np.nan,
            "baseline_abs_bias": np.nan,
            "baseline_abs_bias_pct": np.nan,
            "mae_cutoff": np.nan,
            "rmse_cutoff": np.nan,
            "rocv_hard_max": np.nan,
            "rocv_preferred_min": np.nan,
            "rocv_preferred_max": np.nan,
            "recommended_bias": np.nan,
            "recommended_abs_bias": np.nan,
            "recommended_bias_pct": np.nan,
            "recommended_abs_bias_pct": np.nan,
            "used_bias_override": False,
        })
        summary_lines.append(format_sku_summary(
            idx,
            total_skus,
            prod,
            div,
            ran=models_ran,
            skipped=models_skipped,
            chosen="FAILED",
            note="No valid model metrics",
        ))
        return _result()

    # Baseline info
    baseline_mae = baseline["Test_MAE"] if baseline is not None else np.nan
    baseline_rmse = baseline["Test_RMSE"] if baseline is not None else np.nan
    baseline_rocv = baseline["ROCV_MAE"] if baseline is not None else np.nan
    baseline_da = summary_row.get("baseline_DA", np.nan) if isinstance(summary_row, pd.Series) else np.nan

    chosen_mae = best_model["Test_MAE"]
    chosen_rmse = best_model["Test_RMSE"]
    chosen_rocv = best_model["ROCV_MAE"]
    chosen_aic = best_model["AIC"]
    chosen_bic = best_model["BIC"]

    # Improvement %
    if not np.isnan(baseline_mae) and not np.isnan(chosen_mae):
        if abs(baseline_mae) <= BASELINE_MAE_ZERO_EPS:
            mae_improvement_pct = np.nan
        else:
            mae_improvement_pct = (baseline_mae - chosen_mae) / baseline_mae
    else:
        mae_improvement_pct = np.nan

    # Determine regressor name + lag
    regressor_name = None
    regressor_lag = None
    if best_model["Model"].startswith("SARIMAX"):
        if "New_Opportunities" in best_model["Model"]:
            regressor_name = "New_Opportunities"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])
        elif "Open_Opportunities" in best_model["Model"]:
            regressor_name = "Open_Opportunities"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])
        elif "Bookings" in best_model["Model"]:
            regressor_name = "Bookings"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])
        elif "Median_Months_Since_Last_Activity" in best_model["Model"]:
            regressor_name = "Median_Months_Since_Last_Activity"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])
        elif "Open_Not_Modified_90_Days" in best_model["Model"]:
            regressor_name = "Open_Not_Modified_90_Days"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])
        elif "Pct_Open_Not_Modified_90_Days" in best_model["Model"]:
            regressor_name = "Pct_Open_Not_Modified_90_Days"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])
        elif "Early_to_Late_Ratio" in best_model["Model"]:
            regressor_name = "Early_to_Late_Ratio"
            if "_l" in best_model["Model"]:
                regressor_lag = int(best_model["Model"].split("_l")[-1])

    # Best non-baseline info
    best_nonbaseline_model = best_nonbaseline["Model"] if best_nonbaseline is not None else None
    best_nonbaseline_reg_name = None
    best_nonbaseline_reg_lag = None
    if best_nonbaseline_model is not None and best_nonbaseline_model.startswith("SARIMAX"):
        if "New_Opportunities" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "New_Opportunities"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])
        elif "Open_Opportunities" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "Open_Opportunities"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])
        elif "Bookings" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "Bookings"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])
        elif "Median_Months_Since_Last_Activity" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "Median_Months_Since_Last_Activity"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])
        elif "Open_Not_Modified_90_Days" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "Open_Not_Modified_90_Days"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])
        elif "Pct_Open_Not_Modified_90_Days" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "Pct_Open_Not_Modified_90_Days"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])
        elif "Early_to_Late_Ratio" in best_nonbaseline_model:
            best_nonbaseline_reg_name = "Early_to_Late_Ratio"
            if "_l" in best_nonbaseline_model:
                best_nonbaseline_reg_lag = int(best_nonbaseline_model.split("_l")[-1])

    accepted_by_rules = bool(baseline is not None and best_model["Model"] != baseline.get("Model"))

    sku_log(f"  -> Chosen model: {best_model['Model']}")
    sku_log(
        f"     Baseline MAE: {baseline_mae:.3f} | Chosen MAE: {chosen_mae:.3f} | "
        f"Improvement: {mae_improvement_pct * 100 if not np.isnan(mae_improvement_pct) else np.nan:.2f}%"
    )

    model_type = _model_type(best_model["Model"]) if (enable_ml or enable_prophet) else None
    recommended_rows.append({
        "Product": prod,
        "Division": div,
        "Recommended_Model": best_model["Model"],
        "Reason": selection_reason,
        "baseline_model": summary_row.get("Baseline_Model"),
        "baseline_mae": summary_row.get("baseline_mae"),
        "baseline_rmse": summary_row.get("baseline_rmse"),
        "baseline_rocv": summary_row.get("baseline_rocv"),
        "baseline_DA": summary_row.get("baseline_DA"),
        "baseline_abs_bias": summary_row.get("baseline_abs_bias"),
        "baseline_abs_bias_pct": summary_row.get("baseline_abs_bias_pct"),
        "mae_cutoff": summary_row.get("mae_cutoff"),
        "rmse_cutoff": summary_row.get("rmse_cutoff"),
        "rocv_hard_max": summary_row.get("rocv_hard_max"),
        "recommended_mae": summary_row.get("recommended_mae"),
        "recommended_rmse": summary_row.get("recommended_rmse"),
        "recommended_rocv": summary_row.get("recommended_rocv"),
        "recommended_DA": summary_row.get("recommended_DA"),
        "recommended_bias": summary_row.get("recommended_bias"),
        "recommended_abs_bias": summary_row.get("recommended_abs_bias"),
        "recommended_bias_pct": summary_row.get("recommended_bias_pct"),
        "recommended_abs_bias_pct": summary_row.get("recommended_abs_bias_pct"),
        "used_bias_override": summary_row.get("used_bias_override"),
    })
    regressor_coef = best_model.get("Regressor_coef", best_model.get("Regressor_Coef", np.nan))
    regressor_pvalue = best_model.get("Regressor_pvalue", best_model.get("Regressor_Pvalue", np.nan))
    results_rows.append({
        "Product": prod,
        "Division": div,
        "Chosen_Model": best_model["Model"],
        **({"Model_Type": model_type} if (enable_ml or enable_prophet) else {}),
        "Best_NonBaseline_Model": best_nonbaseline_model,
        "Best_NonBaseline_Regressor_Name": best_nonbaseline_reg_name,
        "Best_NonBaseline_Regressor_Lag": best_nonbaseline_reg_lag,
        "Baseline_MAE": baseline_mae,
        "Baseline_RMSE": baseline_rmse,
        "Baseline_ROCV_MAE": baseline_rocv,
        "Baseline_DA": baseline_da,
        "Chosen_MAE": chosen_mae,
        "Chosen_RMSE": chosen_rmse,
        "Chosen_ROCV_MAE": chosen_rocv,
        "Chosen_DA": summary_row.get("recommended_DA") if isinstance(summary_row, pd.Series) else np.nan,
        "MAE_Improvement_Pct": mae_improvement_pct,
        "Regressor_Name": regressor_name,
        "Regressor_Lag": regressor_lag,
        "Regressor_Coef": regressor_coef,
        "Regressor_pvalue": regressor_pvalue,
        "Baseline_AIC": baseline["AIC"] if baseline is not None else np.nan,
        "Baseline_BIC": baseline["BIC"] if baseline is not None else np.nan,
        "Chosen_AIC": chosen_aic,
        "Chosen_BIC": chosen_bic,
        "Accepted_by_rules": accepted_by_rules
    })

    ranking_rows_all.extend(ranking_rows)
    summary_lines.append(format_sku_summary(
        idx,
        total_skus,
        prod,
        div,
        ran=models_ran,
        skipped=models_skipped,
        chosen=best_model["Model"],
    ))

    return _result()


def main():
    start_time = time.perf_counter()
    args = _parse_args()
    # Tolerate hand-built Namespaces (tests, callers) that predate this flag.
    args.as_of_month = getattr(args, "as_of_month", None)
    fallback_policy = validate_fallback_policy(args.data_source, args.fallback_policy)
    allow_auto_fallback = allows_implicit_excel_fallback(args.data_source, fallback_policy)
    sku_filter = _parse_sku_pairs(args.sku_pairs)
    enable_ml = ENABLE_ML_CHALLENGER and (not args.disable_ml)
    enable_prophet = ENABLE_PROPHET_CHALLENGER and (not args.disable_prophet)
    if args.disable_salesforce:
        print("Salesforce influence disabled - skipping Salesforce summary/pipeline inputs.")
    if enable_ml:
        print("ML challenger enabled - evaluating ML_GBR candidate.")
    else:
        print("ML challenger disabled (ENABLE_ML_CHALLENGER=False) - skipping ML candidate evaluation.")
    if enable_prophet:
        if PROPHET_AVAILABLE:
            print("Prophet challenger enabled - evaluating PROPHET candidate.")
        else:
            print("Prophet not installed; skipping Prophet challenger.")
            enable_prophet = False
    else:
        print("Prophet challenger disabled (ENABLE_PROPHET_CHALLENGER=False) - skipping Prophet candidate evaluation.")

    print(f"Loading data (source={args.data_source})...")
    run_dir = create_run_dir("run_multi_sku_engine")
    preflight_checks = []

    if args.data_source in {"excel", "auto"}:
        actuals_candidate = resolve_optional_input_file("all_products_actuals_and_bookings.xlsx") or INPUT_FILE
        order_candidate = resolve_optional_input_file("order_search_summary.xlsx") or ORDER_FILE
        catalog_candidate = resolve_optional_input_file("product_catalog_master.xlsx") or PRODUCT_CATALOG_PATH
        summary_candidate = resolve_optional_input_file(
            SUMMARY_REPORT_NAME,
            search_dirs=[SALESFORCE_PROCESSED_DIR, SALESFORCE_INTERIM_DIR, LEGACY_SALESFORCE_DIR],
        ) or SUMMARY_PATH
        notes_candidate = resolve_optional_input_file("sarima_order_overrides.xlsx") or NOTES_FILE
        preflight_checks.extend(
            check_excel_dependencies(
                [
                    ExcelDependency(
                        name="actuals_workbook",
                        path=actuals_candidate,
                        required=(args.data_source == "excel"),
                        required_columns=[COL_PRODUCT, COL_DIVISION, COL_DATE, COL_ACTUALS],
                    ),
                    ExcelDependency(
                        name="order_summary_workbook",
                        path=order_candidate,
                        required=(args.data_source == "excel"),
                        required_columns=[COL_PRODUCT, COL_DIVISION, "Chosen_Order", "Chosen_Seasonal_Order"],
                    ),
                    ExcelDependency(
                        name="product_catalog_workbook",
                        path=catalog_candidate,
                        required=(args.data_source == "excel" and (not args.disable_salesforce) and enable_ml),
                    ),
                    ExcelDependency(
                        name="summary_workbook_optional",
                        path=summary_candidate,
                        required=False,
                    ),
                    ExcelDependency(
                        name="order_override_optional",
                        path=notes_candidate,
                        required=False,
                    ),
                ]
            )
        )

    if args.data_source in {"sql", "auto"}:
        sql_required = not allow_auto_fallback
        sql_conn = None
        try:
            sql_conn = _connect_sql(args.server, args.database, args.driver)
            preflight_checks.extend(
                check_sql_dependencies(
                    sql_conn,
                    [
                        SqlDependency(
                            table="dbo.fact_actuals_monthly",
                            required_columns=["product_code", "bu_code", "month_start", "actuals", "bookings"],
                            required=sql_required,
                        ),
                        SqlDependency(
                            table="dbo.fact_order_search_summary",
                            required_columns=["run_id", "product_code", "bu_code", "chosen_order", "chosen_seasonal_order"],
                            required=sql_required,
                        ),
                        SqlDependency(
                            table="dbo.dim_product",
                            required_columns=["product_code", "business_unit_code", "salesforce_feature_mode"],
                            required=sql_required and (not args.disable_salesforce) and enable_ml,
                        ),
                        SqlDependency(
                            table="dbo.fact_sf_product_reference_raw",
                            required_columns=["group_key", "business_unit_code", "salesforce_product_name"],
                            required=sql_required and (not args.disable_salesforce) and enable_ml,
                        ),
                        SqlDependency(
                            table="dbo.fact_salesforce_pipeline_snapshot_raw",
                            required_columns=["source_file", "month_value", "product_code", "business_unit", "row_payload_json"],
                            required=sql_required and (not args.disable_salesforce) and enable_ml,
                        ),
                        SqlDependency(
                            table="dbo.fact_pipeline_stage_run",
                            required_columns=["run_id", "stage_name", "stage_status"],
                            required=False,
                        ),
                        SqlDependency(
                            table="dbo.dim_forecast_run",
                            required_columns=["run_id", "run_created_at"],
                            required=False,
                        ),
                    ],
                )
            )
        except Exception as exc:
            preflight_checks.append(
                {
                    "kind": "sql",
                    "name": "connection",
                    "required": sql_required,
                    "status": "error",
                    "message": f"SQL connection failed: {exc}",
                    "missing": [],
                    "details": {"server": args.server, "database": args.database},
                }
            )
        finally:
            if sql_conn is not None:
                sql_conn.close()

    write_preflight_artifact(
        run_dir=run_dir,
        stage_name="run_multi_sku_engine",
        data_source=args.data_source,
        fallback_policy=fallback_policy,
        checks=preflight_checks,
        contract_schema_version=CONTRACT_SCHEMA_VERSION,
    )
    print(f"Wrote preflight artifact: {run_dir / 'preflight.json'}")
    if not required_preflight_passed(preflight_checks):
        raise RuntimeError(f"Preflight failed for run_multi_sku_engine. See {run_dir / 'preflight.json'}")

    product_catalog_file = None
    notes_file = None
    if args.data_source in {"excel", "auto"}:
        product_catalog_file = resolve_input_file("product_catalog_master.xlsx")
        notes_file = resolve_optional_input_file("sarima_order_overrides.xlsx")
    df_all = pd.DataFrame()
    summary_full = pd.DataFrame()
    catalog = pd.DataFrame()
    pipeline_all = pd.DataFrame()
    sf_reference = pd.DataFrame()
    orders_map = {}
    source_used = None
    if args.data_source in {"auto", "sql"}:
        sql_conn = None
        try:
            sql_conn = _connect_sql(args.server, args.database, args.driver)
            sql_run_id = _resolve_sql_run_id(sql_conn, args.model_run_id)
            print(f"Using SQL run_id={sql_run_id}")
            df_all, summary_full = _load_sql_actuals_and_summary(
                sql_conn,
                include_salesforce=(not args.disable_salesforce),
                as_of_month=args.as_of_month,
            )
            orders_map = load_orders_map_sql(sql_conn, sql_run_id, overrides_path=notes_file)
            # The catalog also drives the archive screen, so it loads with Salesforce off too.
            catalog = _load_product_catalog_sql(sql_conn)
            if not args.disable_salesforce:
                pipeline_all = _load_pipeline_snapshots_sql(sql_conn, as_of_month=args.as_of_month)
                sf_reference = _load_sf_product_reference_sql(sql_conn)
            source_used = "sql"
        except Exception as exc:
            if args.data_source == "sql" or not allow_auto_fallback:
                raise RuntimeError(
                    "SQL input load failed and implicit fallback is disabled. "
                    "Use --data-source excel for explicit Excel mode, or enable "
                    "--fallback-policy auto with --data-source auto."
                ) from exc
            print(f"[WARN] SQL input load failed ({exc}); falling back to Excel inputs.")
        finally:
            if sql_conn is not None:
                sql_conn.close()

    if source_used is None:
        if args.data_source == "auto" and not allow_auto_fallback:
            raise RuntimeError(
                "SQL input load did not succeed and fallback policy does not allow implicit Excel fallback."
            )
        input_file = resolve_input_file("all_products_actuals_and_bookings.xlsx")
        order_file = resolve_input_file("order_search_summary.xlsx")
        df_all = pd.read_excel(input_file)
        df_all = aggregate_monthly_duplicates(
            df_all,
            product_col=COL_PRODUCT,
            division_col=COL_DIVISION,
            date_col=COL_DATE,
            sum_cols=[COL_ACTUALS, COL_BOOKINGS],
        )
        if not args.disable_salesforce:
            if SUMMARY_PATH.exists():
                summary_full = load_summary_report(SUMMARY_PATH)
            else:
                print(f"[WARN] Summary file not found: {SUMMARY_PATH}")
            df_all = merge_summary_regressors(
                df_all,
                summary_full,
                product_col=COL_PRODUCT,
                division_col=COL_DIVISION,
                date_col=COL_DATE,
            )
        print(f"Loading per-SKU SARIMA orders from {order_file}...")
        orders_map = load_orders_map(order_file, overrides_path=notes_file)
        if not args.disable_salesforce:
            catalog = pd.read_excel(product_catalog_file)
            if PIPELINE_FILES:
                pipeline_frames = []
                for path in PIPELINE_FILES:
                    df = pd.read_excel(path)
                    df["_source_file"] = path.name
                    pipeline_frames.append(df)
                pipeline_all = pd.concat(pipeline_frames, ignore_index=True)
            sf_reference = load_sf_product_reference()
        source_used = "excel"
    print(f"Using input source: {source_used}")
    if args.as_of_month:
        summary_full = _filter_month_col_before(summary_full, args.as_of_month)
        pipeline_all = _filter_month_col_before(pipeline_all, args.as_of_month)
        print(f"PIT replay: inputs restricted to months strictly before {args.as_of_month}.")
    df_all = validate_dataframe_contract(
        df_all,
        MULTI_SKU_INPUT_CONTRACT,
        source_name=f"{source_used}_actuals",
    )
    if getattr(args, "mask_stale_bookings", False):
        df_all = mask_stale_bookings(df_all)
    transition_metrics = {}
    if source_used == "sql":
        trans_conn = None
        try:
            trans_conn = _connect_sql(args.server, args.database, args.driver)
            df_all, transition_report = apply_product_transitions(df_all, trans_conn, sql_run_id)
            transition_metrics = {k: v for k, v in transition_report.items() if k != "blend_log"}
        finally:
            if trans_conn is not None:
                trans_conn.close()

    if args.as_of_month:
        cutoff = last_completed_month(_as_of_cutoff_ts(args.as_of_month))
    else:
        cutoff = last_completed_month()
    df_all = filter_to_completed_months(df_all, cutoff=cutoff)
    print(f"Filtering actuals/bookings to completed months through {cutoff.date()}.")
    if sku_filter:
        pre_filter_rows = len(df_all)
        df_all = _filter_to_sku_pairs(df_all, sku_filter)
        print(f"Applied --sku-pairs filter: kept {len(df_all):,} of {pre_filter_rows:,} input rows.")
    discontinued_map = load_discontinued_sku_map(BASE_DIR, catalog_df=catalog)
    df_all, excluded_pairs = exclude_discontinued_rows(
        df_all,
        product_col=COL_PRODUCT,
        division_col=COL_DIVISION,
        discontinued_map=discontinued_map,
    )
    if excluded_pairs:
        excluded_rows = sum(int(p["row_count"]) for p in excluded_pairs)
        excluded_skus = ", ".join(
            f"{p['product']}:{p['division']} ({p['reason']})" for p in excluded_pairs
        )
        print(
            f"Excluded {excluded_rows:,} rows for {len(excluded_pairs)} discontinued SKU pair(s): {excluded_skus}"
        )
    revised_actuals_run = run_dir / "all_products_actuals_and_bookings_revised.xlsx"
    df_all = mark_prelaunch_actuals_as_missing(
        df_all,
        output_excel_path=str(revised_actuals_run),
        output_sheet=REVISED_ACTUALS_SHEET,
    )
    revised_actuals_processed = publish_to_processed(
        revised_actuals_run,
        target_name="all_products_actuals_and_bookings_revised.xlsx",
    ) if args.write_mode in {"excel", "both"} else None
    if "group_key" in catalog.columns:
        catalog["group_key_norm"] = catalog["group_key"].apply(normalize_code)
    if "business_unit_code" in catalog.columns:
        catalog["business_unit_code_str"] = catalog["business_unit_code"].astype(str).apply(normalize_code)

    if not pipeline_all.empty:
        if "Month" in pipeline_all.columns and "snapshot_month" not in pipeline_all.columns:
            pipeline_all["snapshot_month"] = parse_snapshot_month(pipeline_all["Month"])
        if "Close Date" in pipeline_all.columns and "target_month" not in pipeline_all.columns:
            pipeline_all["target_month"] = parse_close_date(pipeline_all["Close Date"])
        numeric_cols = [
            "Quantity",
            "Quantity W/ Decimal",
            "Probability",
            "Total Price",
            "Factored Quantity",
            "Factored Revenue",
        ]
        for col in numeric_cols:
            if col in pipeline_all.columns:
                pipeline_all[col] = pd.to_numeric(pipeline_all[col], errors="coerce")
        # Stop the run if a monthly export arrived on the 0-100 percent scale instead of
        # the expected 0-1 fraction (see src/demand_forecast/probability_scale.py).
        enforce_probability_scale(
            pipeline_all,
            policy=getattr(args, "probability_scale_policy", POLICY_FAIL),
            context=f"{source_used} pipeline snapshots",
        )
        if "Product Code" in pipeline_all.columns:
            pipeline_all["Product_Code_num"] = pd.to_numeric(
                pipeline_all["Product Code"], errors="coerce"
            )
            pipeline_all["Product_Code_norm"] = pipeline_all["Product Code"].apply(
                normalize_code
            )
        if "Current OSC Product Name" in pipeline_all.columns:
            pipeline_all["Current_OSC_Product_Name_norm"] = pipeline_all[
                "Current OSC Product Name"
            ].apply(normalize_code)
    pipeline_preprocessed = (
        not pipeline_all.empty
        and "snapshot_month" in pipeline_all.columns
        and "target_month" in pipeline_all.columns
    )

    sf_code_map: Dict[Tuple[str, str], List[str]] = {}
    if not sf_reference.empty:
        sf_reference = sf_reference.copy()
        sf_reference["salesforce_product_name"] = sf_reference[
            "salesforce_product_name"
        ].astype(str)
        grouped = sf_reference.groupby(["group_key", "business_unit_code"])
        sf_code_map = {
            (normalize_code(group_key), normalize_code(div)): list(
                group["salesforce_product_name"].unique()
            )
            for (group_key, div), group in grouped
        }

    # Basic cleaning
    df_all[COL_DATE] = pd.to_datetime(df_all[COL_DATE])
    df_all = df_all.sort_values([COL_PRODUCT, COL_DIVISION, COL_DATE])

    results_rows = []
    recommended_rows = []
    ranking_rows_all = []
    holdout_rows_all = []
    blend_weight_rows_all = []
    skipped_no_order = []
    skipped_products = []
    for excluded in excluded_pairs:
        skipped_products.append(
            {
                "Product": excluded["product"],
                "Division": excluded["division"],
                "Model": "ALL",
                "Reason": f"Discontinued SKU ({excluded['reason']}).",
            }
        )

    # Loop over SKUs (by Product + Division)
    sku_groups = df_all.groupby([COL_PRODUCT, COL_DIVISION], dropna=False)
    total_skus = len(sku_groups)
    print(f"Found {total_skus} product+division combinations.")
    if total_skus == 0:
        raise ValueError("No SKU rows available after applying filters and completed-month cutoff.")

    sku_tasks = []
    for idx, ((prod, div), df_sku) in enumerate(sku_groups, start=1):
        order_pair = orders_map.get(normalize_key(prod, div))
        summary_product = filter_summary_product(summary_full, prod, div)
        feature_mode = None
        pipeline_history = pd.DataFrame()
        pipeline_skip_reason = ""
        if enable_ml and (not args.disable_salesforce):
            try:
                feature_mode = load_feature_mode(prod, str(div), catalog=catalog)
            except RuntimeError as exc:
                pipeline_skip_reason = str(exc)
            sf_codes = sf_code_map.get((normalize_code(prod), normalize_code(div)), [])
            if not pipeline_all.empty:
                pipeline_history = load_pipeline_history(
                    prod,
                    str(div),
                    sf_codes=sf_codes,
                    pipeline_all=pipeline_all,
                    pipeline_preprocessed=pipeline_preprocessed,
                    zero_line_policy=getattr(args, "pipeline_zero_line_policy", None),
                )
            else:
                pipeline_skip_reason = pipeline_skip_reason or "No pipeline files available."
        elif enable_ml and args.disable_salesforce:
            pipeline_skip_reason = "Salesforce influence disabled."
        sku_tasks.append({
            "idx": idx,
            "total_skus": total_skus,
            "prod": prod,
            "div": div,
            "df_sku": df_sku,
            "order_pair": order_pair,
            "summary_product": summary_product,
            "feature_mode": feature_mode,
            "pipeline_history": pipeline_history,
            "pipeline_skip_reason": pipeline_skip_reason,
            "enable_ml": enable_ml,
            "enable_prophet": enable_prophet,
            "inner_max_workers": None,
            "min_exog_corr": args.min_exog_corr,
            "bias_window": args.bias_window,
            "bias_streak_relax": bool(getattr(args, "bias_streak_relax", False)),
        })

    outer_workers = _resolve_sku_worker_count(args.max_workers, len(sku_tasks))
    if outer_workers > 1:
        # Flatten nested pools: outer SKU-level parallelism, inner SARIMAX serial.
        for task in sku_tasks:
            task["inner_max_workers"] = 1
    else:
        for task in sku_tasks:
            task["inner_max_workers"] = args.max_workers

    sku_results = []
    if outer_workers <= 1:
        for task in sku_tasks:
            sku_results.append(_evaluate_sku_pair(task))
    else:
        print(f"Evaluating {len(sku_tasks)} SKUs with {outer_workers} worker process(es)...")
        with ProcessPoolExecutor(max_workers=outer_workers) as pool:
            futures = {pool.submit(_evaluate_sku_pair, task): task for task in sku_tasks}
            for future in as_completed(futures):
                task = futures[future]
                try:
                    sku_results.append(future.result())
                except Exception as exc:
                    print(f"[WARN] SKU worker failed for {task['prod']}/{task['div']}: {exc}")
                    sku_results.append(_worker_failure_result(task, exc))

    for sku_result in sorted(sku_results, key=lambda r: r["idx"]):
        results_rows.extend(sku_result["results_rows"])
        recommended_rows.extend(sku_result["recommended_rows"])
        ranking_rows_all.extend(sku_result["ranking_rows_all"])
        holdout_rows_all.extend(sku_result["holdout_rows_all"])
        blend_weight_rows_all.extend(sku_result["blend_weight_rows_all"])
        skipped_products.extend(sku_result["skipped_products"])
        skipped_no_order.extend(sku_result["skipped_no_order"])
        for line in sku_result["summary_lines"]:
            print(line)

    # ===========================
    # 4. EXPORT RESULTS
    # ===========================
    print("\nWriting Excel summary...")
    df_results = pd.DataFrame(results_rows)
    df_recommended = pd.DataFrame(recommended_rows)

    # Nice ordering of columns
    col_order = [
        "Product", "Division",
        "Chosen_Model",
    ]
    if enable_ml or enable_prophet:
        col_order.append("Model_Type")
    col_order.extend([
        "Best_NonBaseline_Model", "Accepted_by_rules",
        "Baseline_MAE", "Baseline_RMSE", "Baseline_ROCV_MAE", "Baseline_DA",
        "Chosen_MAE", "Chosen_RMSE", "Chosen_ROCV_MAE", "Chosen_DA",
        "MAE_Improvement_Pct",
        "Regressor_Name", "Regressor_Lag",
        "Best_NonBaseline_Regressor_Name", "Best_NonBaseline_Regressor_Lag",
        "Regressor_Coef", "Regressor_pvalue",
        "Baseline_AIC", "Baseline_BIC",
        "Chosen_AIC", "Chosen_BIC"
    ])
    # Ensure any missing columns exist (e.g., when rows were skipped or failed early)
    for col in col_order:
        if col not in df_results.columns:
            df_results[col] = np.nan
    df_results = df_results[col_order]

    # Build ranking table (one row per model candidate) if available
    df_rankings = pd.DataFrame(ranking_rows_all)
    if not df_rankings.empty:
        if enable_ml or enable_prophet:
            if "Model_Type" not in df_rankings.columns:
                df_rankings["Model_Type"] = df_rankings["Model"].apply(_model_type)
            if "Skip_Reason" not in df_rankings.columns:
                df_rankings["Skip_Reason"] = ""
        # rank within SKU by Test_MAE (ascending)
        df_rankings["Rank_by_Test_MAE"] = (
            df_rankings.groupby(["Product", "Division"])["Test_MAE"]
            .rank(method="first")
        )

    holdout_ts_detail = pd.concat(holdout_rows_all, ignore_index=True) if holdout_rows_all else pd.DataFrame()
    holdout_ts = _canonicalize_holdout_monthly(holdout_ts_detail)
    if not holdout_ts.empty:
        holdout_ts["Date"] = pd.to_datetime(holdout_ts["Date"], errors="coerce")
        holdout_run = run_dir / "holdout_forecast_actuals.csv"
        holdout_ts.to_csv(holdout_run, index=False)
        holdout_processed = (
            publish_to_processed(holdout_run, target_name="holdout_forecast_actuals.csv")
            if args.write_mode in {"excel", "both"}
            else None
        )
    else:
        holdout_processed = None
    if not holdout_ts_detail.empty:
        holdout_ts_detail["Date"] = pd.to_datetime(holdout_ts_detail["Date"], errors="coerce")
        if "snapshot_month" in holdout_ts_detail.columns:
            holdout_ts_detail["snapshot_month"] = pd.to_datetime(
                holdout_ts_detail["snapshot_month"], errors="coerce"
            )
        holdout_detail_run = run_dir / "holdout_forecast_actuals_detail.csv"
        holdout_ts_detail.to_csv(holdout_detail_run, index=False)
        holdout_detail_processed = (
            publish_to_processed(holdout_detail_run, target_name="holdout_forecast_actuals_detail.csv")
            if args.write_mode in {"excel", "both"}
            else None
        )
    else:
        holdout_detail_processed = None

    parquet_dir = run_dir / "multi_sku_parquet"
    parquet_dir.mkdir(parents=True, exist_ok=True)
    parquet_manifest = {
        "model_summary": str((parquet_dir / "model_summary.parquet").name),
        "recommended_model_summary": str((parquet_dir / "recommended_model_summary.parquet").name),
        "model_rankings": str((parquet_dir / "model_rankings.parquet").name),
        "holdout_forecast_actuals": str((parquet_dir / "holdout_forecast_actuals.parquet").name),
        "holdout_forecast_actuals_detail": str((parquet_dir / "holdout_forecast_actuals_detail.parquet").name),
        "skipped_products": str((parquet_dir / "skipped_products.parquet").name),
    }
    df_results.to_parquet(parquet_dir / "model_summary.parquet", index=False)
    df_recommended.to_parquet(parquet_dir / "recommended_model_summary.parquet", index=False)
    df_rankings.to_parquet(parquet_dir / "model_rankings.parquet", index=False)
    holdout_ts.to_parquet(parquet_dir / "holdout_forecast_actuals.parquet", index=False)
    holdout_ts_detail.to_parquet(parquet_dir / "holdout_forecast_actuals_detail.parquet", index=False)
    pd.DataFrame(skipped_products).to_parquet(parquet_dir / "skipped_products.parquet", index=False)
    (parquet_dir / "manifest.json").write_text(json.dumps(parquet_manifest, indent=2), encoding="utf-8")
    print(f"Saved multi-sku parquet handoff artifacts to: {parquet_dir}")

    output_run = run_dir / "multi_sku_engine.xlsx"
    write_multi_sku_excel(
        df_results=df_results,
        df_recommended=df_recommended,
        df_rankings=df_rankings,
        holdout_ts=holdout_ts,
        holdout_ts_detail=holdout_ts_detail,
        skipped_no_order=skipped_no_order,
        output_path=output_run,
        holdout_sheet=HOLDOUT_TS_SHEET,
        holdout_detail_sheet=HOLDOUT_TS_DETAIL_SHEET,
    )

    if skipped_products:
        skipped_run = run_dir / "skipped_products.csv"
        pd.DataFrame(skipped_products).to_csv(skipped_run, index=False)
        skipped_processed = (
            publish_to_processed(skipped_run, target_name="skipped_products.csv")
            if args.write_mode in {"excel", "both"}
            else None
        )
    else:
        skipped_processed = None

    output_processed = (
        publish_to_processed(output_run, target_name="multi_sku_engine.xlsx")
        if args.write_mode in {"excel", "both"}
        else None
    )

    if skipped_no_order:
        print("\nSkipped SKUs (no order found):")
        for row in skipped_no_order:
            print(f"  - Product: {row['Product']}, Division: {row['Division']}")

    if not holdout_ts.empty:
        print(f"Holdout forecast-vs-actuals run artifact: {holdout_run}")
        if holdout_processed is not None:
            print(f"Holdout forecast-vs-actuals canonical: {holdout_processed}")
    if holdout_detail_processed is not None:
        print(f"Holdout detail canonical: {holdout_detail_processed}")
    if skipped_processed is not None:
        print(f"Skipped products canonical: {skipped_processed}")
    if revised_actuals_processed is not None:
        print(f"Revised actuals canonical: {revised_actuals_processed}")

    if args.compare_model_selection:
        try:
            import compare_model_selection
            compare_model_selection.main()
        except Exception as exc:
            print(f"[WARN] Model selection comparison failed: {exc}")

    print(f"\nDone. Summary run artifact written to: {output_run}")
    if output_processed is not None:
        print(f"Done. Summary canonical written to: {output_processed}")
    else:
        print("DB write mode: skipped publish to data/processed for multi-sku outputs.")
    elapsed = time.perf_counter() - start_time
    skip_reason_counts: Dict[str, int] = {}
    for row in skipped_products:
        reason = str(row.get("Reason", "Unknown") or "Unknown")
        skip_reason_counts[reason] = skip_reason_counts.get(reason, 0) + 1
    model_family_utilization = {}
    if "Recommended_Model" in df_recommended.columns and not df_recommended.empty:
        model_family_utilization = (
            df_recommended["Recommended_Model"]
            .fillna("UNKNOWN")
            .astype(str)
            .str.split("_")
            .str[0]
            .value_counts()
            .to_dict()
        )
    write_stage_metrics(
        run_dir=run_dir,
        stage_name="run_multi_sku_engine",
        runtime_seconds=elapsed,
        metrics={
            "input_rows": int(len(df_all)),
            "output_rows": int(len(df_results)),
            "sku_pairs_total": int(len(df_results[["Product", "Division"]].drop_duplicates()))
            if not df_results.empty and {"Product", "Division"}.issubset(df_results.columns)
            else 0,
            "skipped_sku_count": int(len(skipped_products)),
            "skip_reasons": skip_reason_counts,
            "model_family_utilization": model_family_utilization,
            "transition_mappings": transition_metrics,
            "row_counts": {
                "model_summary": int(len(df_results)),
                "recommended_model_summary": int(len(df_recommended)),
                "model_rankings": int(len(df_rankings)),
                "holdout_forecast_actuals": int(len(holdout_ts)),
                "holdout_forecast_actuals_detail": int(len(holdout_ts_detail)),
                "skipped_products": int(len(skipped_products)),
            },
        },
        artifacts={
            "parquet_dir": str(parquet_dir),
            "excel_run": str(output_run),
        },
    )
    minutes = elapsed / 60.0
    print(f"\nTotal runtime: {elapsed:,.2f} seconds ({minutes:,.2f} minutes)")
    return 0




def _run_with_probability_scale_gate(runner):
    """Turn a probability-scale stop into a clean, actionable operator message."""
    try:
        return runner()
    except ProbabilityScaleError as exc:
        print("")
        print("=" * 78)
        print("FORECAST RUN STOPPED -- Salesforce input failed the probability scale gate")
        print("=" * 78)
        print(str(exc))
        print("=" * 78)
        return 3


if __name__ == "__main__":
    raise SystemExit(_run_with_probability_scale_gate(main))
