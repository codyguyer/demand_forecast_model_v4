import warnings
warnings.filterwarnings("ignore", category=FutureWarning)
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", message="Mean of empty slice", category=RuntimeWarning)

import argparse
import ast
import io
import json
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
from pandas.tseries.frequencies import to_offset
from statsmodels.tsa.exponential_smoothing.ets import ETSModel
from statsmodels.tsa.holtwinters import ExponentialSmoothing
from statsmodels.tsa.statespace.sarimax import SARIMAX
from sklearn.ensemble import GradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
try:
    from prophet import Prophet
    PROPHET_AVAILABLE = True
except Exception:
    Prophet = None
    PROPHET_AVAILABLE = False

from src.demand_forecast.data_prep import (
    find_first_active_date,
    load_summary_report as _load_summary_report_shared,
    mark_prelaunch_actuals_as_missing,
    mask_stale_bookings,
    merge_summary_regressors as _merge_summary_regressors_shared,
    normalize_code,
)
from src.demand_forecast.exog import (
    build_feature_frame,
    build_future_frame,
    filter_pipeline_product,
    filter_summary_product,
    load_pipeline_history as _load_pipeline_history_shared,
    load_sf_product_reference as _load_sf_product_reference_shared,
    month_start,
    normalize_key,
    parse_close_date,
    parse_snapshot_month,
)
from src.demand_forecast.metrics import compute_wape, month_diff, safe_nanmean
from src.demand_forecast.forward_plausibility import evaluate_forward_path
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
    FORECAST_INPUT_CONTRACT,
    MODEL_SUMMARY_CONTRACT,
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
from src.demand_forecast.run_ids import generate_run_id
from src.demand_forecast.runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_input_file,
    resolve_optional_input_file,
)
from src.demand_forecast.stage_outputs import (
    build_forecast_output_filename as _build_forecast_output_filename_shared,
    write_forecast_library_excel,
)
from src.demand_forecast.observability import write_stage_metrics


# ===========================
# CONFIG
# ===========================

BASE_DIR = Path(__file__).resolve().parents[2]
SALESFORCE_RAW_DIR = BASE_DIR / "data" / "raw" / "salesforce"
SALESFORCE_PROCESSED_DIR = BASE_DIR / "data" / "processed" / "salesforce"
SALESFORCE_INTERIM_DIR = BASE_DIR / "data" / "interim" / "salesforce"
LEGACY_SALESFORCE_DIR = BASE_DIR / "salesforce_data"

INPUT_FILE = BASE_DIR / "all_products_actuals_and_bookings.xlsx"
REVISED_ACTUALS_FILE = BASE_DIR / "all_products_actuals_and_bookings_revised.xlsx"
REVISED_ACTUALS_SHEET = "Revised Actuals"
SUMMARY_FILE = BASE_DIR / "multi_sku_engine.xlsx"                  # chosen model per SKU
ORDER_FILE = BASE_DIR / "order_search_summary.xlsx"                # chosen (p,d,q)(P,D,Q,s) per SKU
NOTES_FILE = BASE_DIR / "sarima_order_overrides.xlsx"                               # manual order overrides
OUTPUT_FILE_BASE = BASE_DIR / "stats_model_forecasts.xlsx"
# If a chosen regressor has lag 0, we fall back to baseline (no exog).
# If future exogenous values are missing, we do NOT fill; the SKU will fall back to baseline instead.
FILL_MISSING_FUTURE_EXOG_WITH_LAST = True
ENABLE_ML_CHALLENGER = True
ENABLE_PROPHET_CHALLENGER = True
QUIET_MODEL_OUTPUT = True
QUIET_MODEL_WARNINGS = True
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

FORECAST_HORIZON_DEFAULT = 12
FORECAST_HORIZON_MAX = 36
# Months forecast per SKU. Production always runs the default; --forecast-horizon overrides it for
# long-range planning runs (e.g. the 24-month 0+12 planning file). Spawned workers re-import this
# module, so the value travels in each task dict and is re-applied by _apply_forecast_horizon.
FORECAST_HORIZON = FORECAST_HORIZON_DEFAULT
FORECAST_FLOOR = 0.0
ETS_MAX_SCALE_MULTIPLIER = 20.0
ETS_STABILITY_EPS = 1e-6
TEST_HORIZON_DEFAULT = 12
MIN_TEST_WINDOW = 6
ROCV_HORIZON = 12
ROCV_MAX_ORIGINS = 12
EPSILON_IMPROVEMENT_ABS = 10.0
IMPROVEMENT_PCT = 0.05
ROCV_TOLERANCE_PCT = 0.10
SBA_ALPHA = 0.1
BLEND_SOFTMAX_TAU = 0.10
BLEND_EPS = 1e-9
BLEND_MODEL_NAME = "BLENDED_SOFTMAX"
HOLDOUT_TS_CSV = BASE_DIR / "data" / "processed" / "holdout_forecast_actuals.csv"
OUTPUT_ONLY_WINNING_AND_BLEND = True
BLEND_PARAM_CAP = 1e3
BLEND_MAX_SCALE_MULTIPLIER = 10.0
BLEND_MIN_SCALE_MULTIPLIER = 0.10
BLEND_STABLE_ZERO_SHARE_MAX = 0.10

# Blend-weight robustness (all inert at defaults; enabled via CLI flags).
BLEND_WEIGHT_SHRINKAGE_DEFAULT = 0.0  # lambda toward full-window weights in bucket mode
BLEND_WEIGHT_FLOOR_DEFAULT = 0.0
BLEND_WEIGHT_CAP_DEFAULT = 1.0

# Bias-streak post-blend corrector (inert unless --bias-corrector on).
BIAS_STREAK_MIN_MONTHS = 4
BIAS_STREAK_MIN_ABS_PCT = 0.20
BIAS_CORRECTOR_SHRINK = 0.5
BIAS_CORRECTOR_CAP = 0.15
BIAS_DISENGAGE_BAND = 0.10

# Long-horizon (h7-12) damping toward a seasonal anchor (inert at 0.0).
BLEND_LONGH_DAMPING_DEFAULT = 0.0
BLEND_LONGH_START = 7
SQL_DEFAULTS = load_sql_defaults()

# Labels for outward-facing model descriptions
MODEL_LABELS = {
    "baseline_sarima": "Seasonal Baseline",
    "baseline_ets": "ETS Baseline",
    "sba": "SBA",
    "ml_gbr": "ML GBR",
    "ml_gbr_pipeline": "ML GBR Pipeline",
    "prophet": "PROPHET",
    BLEND_MODEL_NAME: "Blended (Softmax)",
}

# Plain-language model descriptions for output storytelling.
MODEL_DESCRIPTIONS = {
    "baseline_sarima": "Repeats stable seasonal patterns from history; best when seasonality holds.",
    "baseline_ets": "Smooths recent level and trend; best for steady demand with gradual change.",
    "sba": "Designed for intermittent demand with long gaps between orders.",
    "with_regressor": "Uses an external driver to adjust the seasonal forecast; shines when the driver leads demand.",
    "ml_gbr": "Learns patterns from recent history; useful when demand shifts in non-linear ways.",
    "ml_gbr_pipeline": "Learns patterns from history and pipeline signals; best when pipeline leads demand.",
    "prophet": "Captures trend shifts and seasonality; useful when growth or decline changes over time.",
}

FAMILY_STORY_SNIPPETS = {
    "SARIMA": "seasonal baselines",
    "SARIMAX": "seasonality plus drivers",
    "ETS": "smooth trends",
    "SBA": "intermittent demand",
    "ML": "pattern learning",
    "PROPHET": "trend shifts",
}


def _build_output_filename(base_name: Union[str, Path], first_forecast_dt: Optional[pd.Timestamp]) -> Path:
    return _build_forecast_output_filename_shared(base_name, first_forecast_dt)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Generate forecast variants per SKU.")
    parser.add_argument("--data-source", choices=["auto", "excel", "sql"], default="sql")
    parser.add_argument(
        "--fallback-policy",
        choices=["never", "manual", "auto"],
        default="never",
        help="Controls SQL->Excel fallback behavior when --data-source auto.",
    )
    parser.add_argument(
        "--write-mode",
        choices=["db", "excel", "both"],
        default="db",
        help="Output mode: db keeps run artifacts only; excel publishes canonical workbook; both does both.",
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument("--model-run-id", default=None, help="Run id for SQL-backed model/holdout/order tables.")
    parser.add_argument(
        "--model-summary-file",
        default=None,
        help="Optional model summary override (.xlsx or .parquet) used instead of SQL fact_model_summary.",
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
        help="Max worker processes for per-SKU forecast generation. Default uses a conservative auto cap.",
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
        "--input-model-run-id",
        default=None,
        help="Run id to READ stage-1/2 SQL inputs from when it differs from --model-run-id (shadow runs).",
    )
    parser.add_argument(
        "--as-of-month",
        default=None,
        help="Point-in-time cutoff YYYY-MM: only input rows with Month strictly before this month are used.",
    )
    parser.add_argument(
        "--blend-tau",
        type=float,
        default=BLEND_SOFTMAX_TAU,
        help="Softmax temperature for blend weights (default 0.10; larger = softer weights).",
    )
    parser.add_argument(
        "--blend-weight-mode",
        choices=["horizon", "bucket"],
        default="horizon",
        help="horizon = legacy per-horizon weights; bucket = pool holdout rows in h1-3/h4-6/h7-12 buckets.",
    )
    parser.add_argument(
        "--blend-bounds",
        choices=["legacy", "seasonal"],
        default="legacy",
        help="legacy = scale-multiple bounds; seasonal = additionally cap each horizon by same-calendar-month history.",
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
        "--ignore-manual-overrides",
        action="store_true",
        help=(
            "Skip the manual SARIMA order override workbook/table entirely. For Run-B style "
            "backtests proving the forward veto can replace the overrides; not for production."
        ),
    )
    parser.add_argument(
        "--forward-veto",
        choices=["off", "on"],
        default="off",
        help=(
            "on = screen each family's full 12-month forward PATH against recent history and "
            "exclude explosive families from the blend (weights renormalized; fails open if "
            "every family is vetoed). off = legacy per-point bounds only."
        ),
    )
    parser.add_argument(
        "--blend-weight-shrinkage",
        type=float,
        default=BLEND_WEIGHT_SHRINKAGE_DEFAULT,
        help=(
            "Bucket mode only: shrink each bucket's softmax weights toward the full-window "
            "weights by this lambda (0 = off). Pools information so one bad recent holdout "
            "point cannot zero out a correct family."
        ),
    )
    parser.add_argument(
        "--blend-weight-floor",
        type=float,
        default=BLEND_WEIGHT_FLOOR_DEFAULT,
        help="Minimum blend weight per surviving family after shrinkage (0 = off).",
    )
    parser.add_argument(
        "--blend-weight-cap",
        type=float,
        default=BLEND_WEIGHT_CAP_DEFAULT,
        help="Maximum blend weight per family after shrinkage (1 = off).",
    )
    parser.add_argument(
        "--bias-corrector",
        choices=["off", "on"],
        default="off",
        help=(
            "on = damped post-blend level correction when the blend's reconstructed holdout "
            "forecasts show a >=4-month same-sign error streak with trailing-4 |bias| >= 20%% "
            "(factor capped at +/-15%%, audited in the blend weight rows). off = no correction."
        ),
    )
    parser.add_argument(
        "--blend-longh-damping",
        type=float,
        default=BLEND_LONGH_DAMPING_DEFAULT,
        help=(
            "Lambda in [0,1) shrinking h7-12 blend values toward a seasonal anchor "
            "(same-calendar-month trailing actuals, else trailing-12 mean). 0 = off."
        ),
    )
    parser.add_argument(
        "--forecast-horizon",
        type=int,
        default=FORECAST_HORIZON_DEFAULT,
        help=(
            f"Months to forecast per SKU (1-{FORECAST_HORIZON_MAX}, default {FORECAST_HORIZON_DEFAULT}). "
            "Horizons past the holdout window reuse the SKU's longest-horizon blend weights. "
            "Production runs use the default; longer horizons are for planning runs loaded to a non-prod table."
        ),
    )
    return parser.parse_args()


def _apply_forecast_horizon(value) -> int:
    """Validate and set the module-level FORECAST_HORIZON; returns the value in effect."""
    global FORECAST_HORIZON
    horizon = FORECAST_HORIZON_DEFAULT if value is None else int(value)
    if not 1 <= horizon <= FORECAST_HORIZON_MAX:
        raise ValueError(f"--forecast-horizon must be between 1 and {FORECAST_HORIZON_MAX}, got {horizon}")
    FORECAST_HORIZON = horizon
    return horizon


# ===========================
# HELPERS
# ===========================

@contextmanager
def quiet_output(enabled: bool = True):
    if not enabled:
        yield
        return
    with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
        yield


def warn_log(message: str):
    if not QUIET_MODEL_WARNINGS:
        print(message)

def aggregate_monthly_duplicates(
    df: pd.DataFrame,
    product_col: str = COL_PRODUCT,
    division_col: str = COL_DIVISION,
    date_col: str = COL_DATE,
    sum_cols: Optional[List[str]] = None,
) -> pd.DataFrame:
    """
    Collapse duplicate Product/Division/Month rows by summing key numeric fields.
    Preserves any extra columns by taking the first value within each group.
    """
    df = df.copy()
    if date_col in df.columns:
        df[date_col] = pd.to_datetime(df[date_col])

    # Only sum true additive series; keep others (e.g., opportunities, bookings) as first.
    sum_cols = sum_cols or [COL_ACTUALS]
    present_sum_cols = [c for c in sum_cols if c in df.columns]

    group_cols = [c for c in [product_col, division_col, date_col] if c in df.columns]
    agg_dict = {col: "sum" for col in present_sum_cols}
    for col in df.columns:
        if col in group_cols or col in agg_dict:
            continue
        agg_dict[col] = "first"

    aggregated = (
        df.groupby(group_cols, dropna=False, as_index=False)
        .agg(agg_dict)
        .sort_values(group_cols)
    )
    return aggregated


def last_completed_month(reference_date: Optional[pd.Timestamp] = None) -> pd.Timestamp:
    """Return the last fully completed month based on the reference date."""
    ref = pd.Timestamp(reference_date) if reference_date is not None else pd.Timestamp.today()
    ref = ref.normalize()
    first_of_month = ref.replace(day=1)
    return first_of_month - pd.DateOffset(months=1)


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


@dataclass
class ModelBundle:
    adjustment_model: Optional[Pipeline]
    adjustment_features: List[str]


def _blend_family_from_holdout(model_name: str) -> Optional[str]:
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


def _load_holdout_ts() -> pd.DataFrame:
    multi_path = resolve_optional_input_file("multi_sku_engine.xlsx")
    if multi_path is not None and multi_path.exists():
        try:
            xls = pd.ExcelFile(multi_path)
            if "Holdout_Forecast_Actuals_Monthly" in xls.sheet_names:
                return pd.read_excel(multi_path, sheet_name="Holdout_Forecast_Actuals_Monthly")
            if "Holdout_Forecast_Actuals" in xls.sheet_names:
                df = pd.read_excel(multi_path, sheet_name="Holdout_Forecast_Actuals")
                if not df.empty:
                    df["Date"] = pd.to_datetime(df["Date"], errors="coerce").dt.to_period("M").dt.to_timestamp()
                    return (
                        df.groupby([COL_PRODUCT, COL_DIVISION, "Model", "Date"], dropna=False, as_index=False)
                        .agg({"Actual": "mean", "Forecast": "mean"})
                    )
        except Exception:
            pass
    holdout_file = resolve_optional_input_file("holdout_forecast_actuals.csv")
    if holdout_file is not None and holdout_file.exists():
        return pd.read_csv(holdout_file)
    if HOLDOUT_TS_CSV.exists():
        return pd.read_csv(HOLDOUT_TS_CSV)
    return pd.DataFrame()


def _resolve_sql_run_id(conn, explicit_run_id: Optional[str]) -> str:
    if explicit_run_id:
        return explicit_run_id
    df = pd.read_sql_query(
        """
        SELECT TOP 1 run_id
        FROM dbo.fact_pipeline_stage_run
        WHERE stage_name = 'multi_sku_engine' AND stage_status = 'SUCCESS'
        ORDER BY stage_finished_at_utc DESC, stage_run_timestamp_utc DESC
        """,
        conn,
    )
    if not df.empty:
        return str(df.iloc[0]["run_id"])
    df = pd.read_sql_query(
        "SELECT TOP 1 run_id FROM dbo.fact_recommended_model_summary ORDER BY load_dtm DESC",
        conn,
    )
    if not df.empty:
        return str(df.iloc[0]["run_id"])
    df = pd.read_sql_query(
        "SELECT TOP 1 run_id FROM dbo.fact_model_summary ORDER BY load_dtm DESC",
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
        return df, pd.DataFrame()
    df = aggregate_monthly_duplicates(df)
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
    return merge_summary_regressors(df, summary_df), summary_df


def _load_holdout_ts_sql(conn, run_id: str) -> pd.DataFrame:
    df = pd.read_sql_query(
        """
        SELECT product_code AS "Product", bu_code AS "Division", model AS "Model",
               forecast_date AS "Date", CAST(actual AS FLOAT) AS "Actual", CAST(forecast AS FLOAT) AS "Forecast"
        FROM dbo.fact_holdout_forecast_actuals
        WHERE run_id = ?
        """,
        conn,
        params=[run_id],
    )
    return df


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


BLEND_HORIZON_BUCKETS = [(1, 3), (4, 6), (7, 12)]


def _blend_bucket_for_horizon(horizon: int) -> Tuple[int, int]:
    for lo, hi in BLEND_HORIZON_BUCKETS:
        if lo <= horizon <= hi:
            return (lo, hi)
    return (BLEND_HORIZON_BUCKETS[-1][0], BLEND_HORIZON_BUCKETS[-1][1])


def _apply_weight_floor_cap(
    weights: Dict[str, float],
    floor: float,
    cap: float,
) -> Dict[str, float]:
    """Clip normalized weights to [floor, cap] and renormalize (iteratively).

    The floor keeps a correct-but-recently-unlucky family alive in the blend;
    the cap stops any single family from dominating a bucket. Degenerate
    configurations (floor*n >= 1, cap*n <= 1) fall back to equal weights or an
    uncapped pass so the result always sums to 1.
    """
    if not weights or (floor <= 0.0 and cap >= 1.0):
        return weights
    n = len(weights)
    if floor * n >= 1.0:
        return {fam: 1.0 / n for fam in weights}
    effective_cap = cap if cap * n > 1.0 else 1.0
    adjusted = dict(weights)
    for _ in range(50):
        adjusted = {fam: min(max(w, floor), effective_cap) for fam, w in adjusted.items()}
        total = sum(adjusted.values())
        if total <= BLEND_EPS:
            return {fam: 1.0 / n for fam in adjusted}
        adjusted = {fam: w / total for fam, w in adjusted.items()}
        if all(floor - 1e-9 <= w <= effective_cap + 1e-9 for w in adjusted.values()):
            break
    return adjusted


def _shrink_bucket_weights(
    bucket_weights: Dict[str, float],
    overall_weights: Dict[str, float],
    shrinkage: float,
) -> Dict[str, float]:
    """Convex-combine bucket weights with full-window weights (lambda=shrinkage)."""
    if shrinkage <= 0.0 or not overall_weights:
        return bucket_weights
    families = set(bucket_weights) | set(overall_weights)
    combined = {
        fam: (1.0 - shrinkage) * bucket_weights.get(fam, 0.0)
        + shrinkage * overall_weights.get(fam, 0.0)
        for fam in families
    }
    combined = {fam: w for fam, w in combined.items() if w > BLEND_EPS}
    total = sum(combined.values())
    if total <= BLEND_EPS:
        return bucket_weights
    return {fam: w / total for fam, w in combined.items()}


def _compute_holdout_weights(
    holdout_df: pd.DataFrame,
    product_id: str,
    bu_id: str,
    tau: float = BLEND_SOFTMAX_TAU,
    weight_mode: str = "horizon",
    weight_shrinkage: float = BLEND_WEIGHT_SHRINKAGE_DEFAULT,
    weight_floor: float = BLEND_WEIGHT_FLOOR_DEFAULT,
    weight_cap: float = BLEND_WEIGHT_CAP_DEFAULT,
) -> Tuple[Dict[int, Dict[str, float]], Dict[str, float], List[dict]]:
    if holdout_df.empty:
        return {}, {}, []

    prod_norm, div_norm = normalize_key(product_id, bu_id)
    sku_df = holdout_df.copy()
    sku_df["_prod_norm"] = sku_df[COL_PRODUCT].apply(normalize_code)
    sku_df["_div_norm"] = sku_df[COL_DIVISION].apply(normalize_code)
    sku_df = sku_df[(sku_df["_prod_norm"] == prod_norm) & (sku_df["_div_norm"] == div_norm)].copy()
    if sku_df.empty:
        return {}, {}, []

    sku_df = _add_holdout_horizon(sku_df)
    sku_df["Family"] = sku_df["Model"].apply(_blend_family_from_holdout)
    sku_df = sku_df[sku_df["Family"].notna()]
    if sku_df.empty:
        return {}, {}, []

    # Overall WAPE by family (best model within family).
    overall_wape = (
        sku_df.groupby(["Family", "Model"], dropna=False)
        .apply(lambda g: compute_wape(g["Actual"], g["Forecast"]))
        .reset_index(name="WAPE")
    )
    overall_wape = overall_wape[np.isfinite(overall_wape["WAPE"])]
    if overall_wape.empty:
        return {}, {}, []

    best_by_family = (
        overall_wape.sort_values("WAPE")
        .groupby("Family", as_index=False)
        .first()
    )
    selected_models = set(best_by_family["Model"].tolist())
    family_to_model = dict(zip(best_by_family["Family"], best_by_family["Model"]))
    overall_wape_map = {
        row["Family"]: row["WAPE"] for _, row in best_by_family.iterrows()
    }
    overall_weights = _softmax_weights_from_wape(overall_wape_map, tau)

    weights_by_horizon = {}
    weight_rows = []
    sku_selected = sku_df[sku_df["Model"].isin(selected_models)]

    if weight_mode == "bucket":
        # Pool holdout rows within horizon buckets (h1-3/h4-6/h7-12) before
        # computing per-family WAPE: ~3x rows per weight = lower variance than
        # single-horizon weights, then expand back to per-horizon entries.
        sku_selected = sku_selected.copy()
        sku_selected["_bucket"] = sku_selected["Horizon"].astype(int).apply(_blend_bucket_for_horizon)
        robust_weights = weight_shrinkage > 0.0 or weight_floor > 0.0 or weight_cap < 1.0
        for bucket, b_df in sku_selected.groupby("_bucket"):
            wape_by_family = {}
            for family, g_family in b_df.groupby("Family"):
                best_wape = compute_wape(g_family["Actual"], g_family["Forecast"])
                if np.isfinite(best_wape):
                    wape_by_family[family] = best_wape
            weights = _softmax_weights_from_wape(wape_by_family, tau)
            if not weights:
                continue
            weights = _shrink_bucket_weights(weights, overall_weights, weight_shrinkage)
            weights = _apply_weight_floor_cap(weights, weight_floor, weight_cap)
            lo, hi = bucket
            source_label = f"holdout_bucket_h{lo}-{hi}" + ("_robust" if robust_weights else "")
            for horizon in range(lo, hi + 1):
                weights_by_horizon[int(horizon)] = weights
                for family, weight in weights.items():
                    weight_rows.append({
                        COL_PRODUCT: product_id,
                        COL_DIVISION: bu_id,
                        "Horizon": int(horizon),
                        "Model_Family": family,
                        "Model": family_to_model.get(family),
                        "WAPE": wape_by_family.get(family, np.nan),
                        "Weight": weight,
                        "Tau": tau,
                        "Weight_Source": source_label,
                    })
        return weights_by_horizon, overall_weights, weight_rows

    for horizon, h_df in sku_selected.groupby("Horizon"):
        wape_by_family = {}
        for family, g_family in h_df.groupby("Family"):
            best_wape = compute_wape(g_family["Actual"], g_family["Forecast"])
            if np.isfinite(best_wape):
                wape_by_family[family] = best_wape
        weights = _softmax_weights_from_wape(wape_by_family, tau)
        if not weights:
            continue
        weights_by_horizon[int(horizon)] = weights
        for family, weight in weights.items():
            weight_rows.append({
                COL_PRODUCT: product_id,
                COL_DIVISION: bu_id,
                "Horizon": int(horizon),
                "Model_Family": family,
                "Model": family_to_model.get(family),
                "WAPE": wape_by_family.get(family, np.nan),
                "Weight": weight,
                "Tau": tau,
                "Weight_Source": "holdout_horizon",
            })

    return weights_by_horizon, overall_weights, weight_rows


def _blend_holdout_history(
    holdout_df: pd.DataFrame,
    product_id: str,
    bu_id: str,
    weights_by_horizon: Dict[int, Dict[str, float]],
    overall_weights: Dict[str, float],
    excluded_families: Optional[Dict[str, str]] = None,
) -> pd.DataFrame:
    """Reconstruct what the blend would have forecast on each holdout month.

    Weights each family's best holdout model with the same per-horizon weights
    the forward blend uses, giving a point-in-time-safe published-vs-actual
    proxy for streak/bias detection (works inside as-of backtests where no
    prior published runs exist).
    """
    if holdout_df is None or holdout_df.empty:
        return pd.DataFrame()

    prod_norm, div_norm = normalize_key(product_id, bu_id)
    sku_df = holdout_df.copy()
    sku_df["_prod_norm"] = sku_df[COL_PRODUCT].apply(normalize_code)
    sku_df["_div_norm"] = sku_df[COL_DIVISION].apply(normalize_code)
    sku_df = sku_df[(sku_df["_prod_norm"] == prod_norm) & (sku_df["_div_norm"] == div_norm)].copy()
    if sku_df.empty:
        return pd.DataFrame()

    sku_df = _add_holdout_horizon(sku_df)
    sku_df["Family"] = sku_df["Model"].apply(_blend_family_from_holdout)
    sku_df = sku_df[sku_df["Family"].notna()]
    if sku_df.empty:
        return pd.DataFrame()

    overall_wape = (
        sku_df.groupby(["Family", "Model"], dropna=False)
        .apply(lambda g: compute_wape(g["Actual"], g["Forecast"]))
        .reset_index(name="WAPE")
    )
    overall_wape = overall_wape[np.isfinite(overall_wape["WAPE"])]
    if overall_wape.empty:
        return pd.DataFrame()
    best_by_family = overall_wape.sort_values("WAPE").groupby("Family", as_index=False).first()
    sku_selected = sku_df[sku_df["Model"].isin(set(best_by_family["Model"]))]

    rows = []
    for date_val, d_df in sku_selected.groupby("Date"):
        horizon = int(d_df["Horizon"].iloc[0])
        weights = weights_by_horizon.get(horizon) or overall_weights
        if not weights:
            continue
        actual = pd.to_numeric(d_df["Actual"], errors="coerce").iloc[0]
        num = 0.0
        den = 0.0
        for family, g_family in d_df.groupby("Family"):
            if excluded_families and family in excluded_families:
                continue
            weight = weights.get(family)
            if weight is None or not np.isfinite(weight) or weight <= 0:
                continue
            fc_val = pd.to_numeric(g_family["Forecast"], errors="coerce").iloc[0]
            if not np.isfinite(fc_val):
                continue
            num += weight * float(fc_val)
            den += weight
        if den <= 0 or not np.isfinite(actual):
            continue
        rows.append({"Date": date_val, "Actual": float(actual), "Blend": num / den})
    return pd.DataFrame(rows).sort_values("Date").reset_index(drop=True)


def _bias_corrector_factor(
    blend_holdout: pd.DataFrame,
    streak_months: int = BIAS_STREAK_MIN_MONTHS,
    min_abs_bias: float = BIAS_STREAK_MIN_ABS_PCT,
    shrink: float = BIAS_CORRECTOR_SHRINK,
    cap: float = BIAS_CORRECTOR_CAP,
    disengage_band: float = BIAS_DISENGAGE_BAND,
) -> Tuple[float, str]:
    """Damped level-correction factor from a same-sign holdout error streak.

    Engages only when the trailing `streak_months` blend errors share a sign
    AND their aggregate |bias| >= min_abs_bias. Hysteresis: stands down when
    the two most recent months are each back inside +/-disengage_band, so a
    streak that is already resolving does not get double-corrected. The
    correction recovers ~half the measured bias (shrink) and is capped.
    """
    if blend_holdout is None or blend_holdout.empty or len(blend_holdout) < streak_months:
        return 1.0, "insufficient_holdout"
    tail = blend_holdout.tail(streak_months)
    errs = tail["Blend"].astype(float).to_numpy() - tail["Actual"].astype(float).to_numpy()
    if not (np.all(errs > 0) or np.all(errs < 0)):
        return 1.0, "no_streak"
    actual_sum = float(tail["Actual"].sum())
    if actual_sum <= 0:
        return 1.0, "no_actuals"
    bias_frac = float((float(tail["Blend"].sum()) - actual_sum) / actual_sum)
    if abs(bias_frac) < min_abs_bias:
        return 1.0, "below_threshold"
    recent = blend_holdout.tail(2)
    if len(recent) == 2:
        in_band = []
        for _, row in recent.iterrows():
            actual = float(row["Actual"])
            if actual <= 0:
                in_band.append(False)
                continue
            in_band.append(abs(float(row["Blend"]) - actual) / actual <= disengage_band)
        if all(in_band):
            return 1.0, "hysteresis_disengaged"
    factor = 1.0 / (1.0 + shrink * bias_frac)
    factor = float(min(max(factor, 1.0 - cap), 1.0 + cap))
    return factor, f"streak{streak_months}_bias{bias_frac:+.2f}"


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


def load_summary_report(path: Path) -> pd.DataFrame:
    return _load_summary_report_shared(path)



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


def merge_summary_regressors(df_all: pd.DataFrame, summary_full: pd.DataFrame) -> pd.DataFrame:
    return _merge_summary_regressors_shared(
        df_all,
        summary_full,
        product_col=COL_PRODUCT,
        division_col=COL_DIVISION,
        date_col=COL_DATE,
    )
def _friendly_regressor_name(reg_name: Optional[str]) -> str:
    """Return a natural-language regressor name."""
    if reg_name is None:
        return "Regressor"
    mapping = {
        "New_Opportunities": "Salesforce",
        "Open_Opportunities": "Salesforce",
        "Bookings": "Bookings",
        "Median_Months_Since_Last_Activity": "Median Months Since Last Activity",
        "Open_Not_Modified_90_Days": "Open Not Modified 90 Days",
        "Pct_Open_Not_Modified_90_Days": "Pct Open Not Modified 90 Days",
        "Early_to_Late_Ratio": "Early to Late Ratio",
    }
    return mapping.get(reg_name, reg_name.replace("_", " "))


def _natural_model_label(model_group: str,
                         regressor_name: Optional[str] = None,
                         regressor_lag: Optional[int] = None) -> str:
    """Map model group to a natural-language label."""
    if model_group in MODEL_LABELS:
        return MODEL_LABELS[model_group]

    if model_group == "with_regressor":
        base = _friendly_regressor_name(regressor_name)
        lag_part = f"Lag{regressor_lag}" if regressor_lag is not None else ""
        # e.g., "Salesforce Lag1 Regressor"
        pieces = [base, lag_part, "Regressor"]
        return " ".join([p for p in pieces if p])

    return model_group


def _model_group_from_choice(choice: dict) -> Optional[str]:
    """Map the chosen model from the summary file to a forecast model_group."""
    if not choice:
        return None
    model_name = choice.get("model")
    if not isinstance(model_name, str):
        return None
    model_name = model_name.strip()
    if model_name == "SARIMA_baseline":
        return "baseline_sarima"
    if model_name == "ETS_baseline":
        return "baseline_ets"
    if model_name == "SBA":
        return "sba"
    if model_name.startswith("SARIMAX"):
        return "with_regressor"
    if model_name == "ML_GBR":
        return "ml_gbr"
    if model_name == PIPELINE_ML_MODEL_NAME:
        return "ml_gbr_pipeline"
    if model_name == "PROPHET":
        return "prophet"
    if model_name == "BLENDED_SOFTMAX":
        return BLEND_MODEL_NAME
    return None


def _forward_vetoed_model_groups(fc_df: pd.DataFrame, y_history: pd.Series) -> Dict[str, str]:
    """Screen every candidate model_group's full forward PATH against history.

    The blend-level veto alone is insufficient: the published series follows the
    RECOMMENDED model, which can be a single family whose regenerated forward
    path explodes (626_S_WS/D100 at the 2025-11 cutoff hit 2.5e11 via a
    recommended SARIMAX that the blend screen never saw). BLENDED_SOFTMAX is
    excluded here — it has its own screen at build time.
    """
    vetoed: Dict[str, str] = {}
    ok_rows = fc_df[(fc_df["model_status"] == "ok") & (fc_df["model_group"] != BLEND_MODEL_NAME)]
    for model_group, g_df in ok_rows.groupby("model_group"):
        path = (
            g_df.sort_values("horizon_months_ahead")["forecast_value"]
            .pipe(pd.to_numeric, errors="coerce")
            .tolist()
        )
        is_vetoed, reason = evaluate_forward_path(path, y_history)
        if is_vetoed:
            vetoed[str(model_group)] = reason
    return vetoed


def _apply_recommended_model_flags(
    fc_df: pd.DataFrame,
    preferred_group: Optional[str],
    vetoed_groups: Optional[Dict[str, str]] = None,
) -> pd.DataFrame:
    """
    Mark recommended_model only when the model_status is ok and forecast outputs are finite.
    If the preferred group failed validation, fall back to the best available validated group.
    Forward-vetoed groups are skipped; when the preferred group is vetoed, the blend (which
    carries its own path screen) is the first fallback. Fails open to legacy behavior when
    every group is vetoed.
    """
    fc_df = fc_df.copy()
    fc_df["recommended_model"] = False
    selectable_mask = _selectable_ok_mask(fc_df)
    vetoed_groups = vetoed_groups or {}

    priority = []
    if preferred_group:
        priority.append(preferred_group)
    if vetoed_groups and BLEND_MODEL_NAME not in priority:
        # Path-screened blend is the safest fallback when a family is vetoed.
        priority.append(BLEND_MODEL_NAME)
    priority.extend(
        g
        for g in [
            "baseline_sarima",
            "with_regressor",
            "baseline_ets",
            "sba",
            "ml_gbr_pipeline",
            "ml_gbr",
            "prophet",
        ]
        if g not in priority
    )

    def _pick(groups: List[str], skip_vetoed: bool) -> Optional[str]:
        for model_group in groups:
            if skip_vetoed and model_group in vetoed_groups:
                continue
            ok_rows = fc_df[(fc_df["model_group"] == model_group) & selectable_mask]
            if not ok_rows.empty:
                return model_group
        return None

    chosen_group = _pick(priority, skip_vetoed=True)
    if chosen_group is None:
        chosen_group = _pick(priority, skip_vetoed=False)

    if chosen_group is None:
        ok_any = fc_df[selectable_mask]
        if not ok_any.empty:
            chosen_group = ok_any.iloc[0]["model_group"]

    if chosen_group is not None:
        idx = fc_df[(fc_df["model_group"] == chosen_group) & selectable_mask].index
        fc_df.loc[idx, "recommended_model"] = True

    return fc_df


def _apply_recommended_flags_all(
    all_forecasts: pd.DataFrame,
    model_choices: Dict[Tuple[str, str], dict],
    vetoed_groups_by_sku: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None,
) -> pd.DataFrame:
    """Re-derive recommended flags across the collected library.

    Must honor each SKU's forward-vetoed groups: this re-derivation runs AFTER
    the per-SKU tasks, and without the veto map it silently re-promotes an
    explosive family the task-level fallback had demoted (626_S_WS/D100 at the
    2025-11 backtest cutoff republished a 2.5e11 SARIMAX path this way).
    """
    all_forecasts = all_forecasts.copy()
    all_forecasts["recommended_model"] = False
    vetoed_groups_by_sku = vetoed_groups_by_sku or {}
    for (prod, div), idx in all_forecasts.groupby(["product_id", "bu_id"]).groups.items():
        choice = model_choices.get(normalize_key(prod, div))
        preferred_group = _model_group_from_choice(choice)
        flagged = _apply_recommended_model_flags(
            all_forecasts.loc[idx],
            preferred_group,
            vetoed_groups=vetoed_groups_by_sku.get(normalize_key(prod, div)),
        )
        all_forecasts.loc[idx, "recommended_model"] = flagged["recommended_model"].values
    return all_forecasts


def _parse_order_cell(value, expected_len: int) -> Optional[Tuple[int, ...]]:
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


def _load_manual_order_overrides(path: str) -> Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]]:
    """Load manual SARIMA order overrides from sarima_order_overrides.xlsx if present."""
    if path is None or not os.path.exists(path):
        return {}
    try:
        df_notes = pd.read_excel(path)
    except Exception as exc:
        print(f"Could not read manual overrides from {path}: {exc}")
        return {}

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

    overrides: Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]] = {}
    for _, row in df_notes.iterrows():
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        prod = row[product_col]
        div = row[division_col]
        overrides[normalize_key(prod, div)] = (order, seas_order)
    return overrides


def _load_manual_order_overrides_sql(conn) -> Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]]:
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
    overrides: Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]] = {}
    for _, row in df_notes.iterrows():
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        overrides[normalize_key(row["group_key"], row["bu_code"])] = (order, seas_order)
    return overrides


def load_orders_map(
    path: str,
    overrides_path: Optional[str] = None,
    apply_overrides: bool = True,
) -> Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]]:
    """Load per-SKU SARIMA orders from Excel."""
    df_orders = pd.read_excel(path)
    df_orders = validate_dataframe_contract(
        df_orders,
        ORDER_SUMMARY_CONTRACT,
        source_name=str(path),
    )

    orders_map: Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]] = {}
    for _, row in df_orders.iterrows():
        prod = row[COL_PRODUCT]
        div = row[COL_DIVISION]
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        orders_map[normalize_key(prod, div)] = (order, seas_order)

    if not apply_overrides:
        print("Manual order overrides IGNORED (--ignore-manual-overrides).")
        return orders_map
    overrides = _load_manual_order_overrides(overrides_path or NOTES_FILE)
    if overrides:
        orders_map.update(overrides)
        print(f"Applied {len(overrides)} manual order override(s) from {overrides_path or NOTES_FILE}.")
    return orders_map


def load_orders_map_sql(
    conn,
    run_id: str,
    overrides_path: Optional[str] = None,
    apply_overrides: bool = True,
) -> Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]]:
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

    orders_map: Dict[Tuple[str, str], Tuple[Tuple[int, ...], Tuple[int, ...]]] = {}
    for _, row in df_orders.iterrows():
        prod = row["Product"]
        div = row["Division"]
        order = _parse_order_cell(row["Chosen_Order"], 3)
        seas_order = _parse_order_cell(row["Chosen_Seasonal_Order"], 4)
        if order is None or seas_order is None:
            continue
        orders_map[normalize_key(prod, div)] = (order, seas_order)

    if not apply_overrides:
        print("Manual order overrides IGNORED (--ignore-manual-overrides).")
        return orders_map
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


def _infer_regressor_from_model_name(model_name: str) -> Tuple[Optional[str], Optional[int]]:
    if not isinstance(model_name, str):
        return None, None
    model_name = model_name.strip()
    if model_name in {"SARIMA_baseline", "ETS_baseline"}:
        return None, None
    if "New_Opportunities" in model_name:
        return "New_Opportunities", 1
    if "Open_Opportunities" in model_name:
        return "Open_Opportunities", 0
    if "Bookings" in model_name and "_l1" in model_name:
        return "Bookings", 1
    if "Bookings" in model_name:
        return "Bookings", 0
    if "Median_Months_Since_Last_Activity" in model_name:
        lag = int(model_name.split("_l")[-1]) if "_l" in model_name else 1
        return "Median_Months_Since_Last_Activity", lag
    if "Open_Not_Modified_90_Days" in model_name:
        lag = int(model_name.split("_l")[-1]) if "_l" in model_name else 1
        return "Open_Not_Modified_90_Days", lag
    if "Pct_Open_Not_Modified_90_Days" in model_name:
        lag = int(model_name.split("_l")[-1]) if "_l" in model_name else 1
        return "Pct_Open_Not_Modified_90_Days", lag
    if "Early_to_Late_Ratio" in model_name:
        lag = int(model_name.split("_l")[-1]) if "_l" in model_name else 1
        return "Early_to_Late_Ratio", lag
    return None, None


def _build_model_choices(
    model_summary_df: pd.DataFrame,
    recommended_map: Dict[Tuple[str, str], object],
) -> Dict[Tuple[str, str], dict]:
    choices: Dict[Tuple[str, str], dict] = {}
    for _, row in model_summary_df.iterrows():
        prod = row[COL_PRODUCT]
        div = row[COL_DIVISION]
        model_name = row["Chosen_Model"]
        key = normalize_key(prod, div)
        recommended_name = recommended_map.get(key)
        if recommended_name is not None and not pd.isna(recommended_name):
            model_name = recommended_name
        best_non_model = row.get("Best_NonBaseline_Model")
        best_non_reg_name = row.get("Best_NonBaseline_Regressor_Name")
        best_non_reg_lag = row.get("Best_NonBaseline_Regressor_Lag")
        reg_name = row.get("Regressor_Name")
        reg_lag = row.get("Regressor_Lag")

        # Normalize regressor info
        if pd.isna(reg_name):
            reg_name = None
        if pd.isna(reg_lag):
            reg_lag = None
        if pd.isna(best_non_reg_name):
            best_non_reg_name = None
        if pd.isna(best_non_reg_lag):
            best_non_reg_lag = None
        if reg_lag is not None:
            try:
                reg_lag = int(reg_lag)
            except Exception:
                reg_lag = None
        if best_non_reg_lag is not None:
            try:
                best_non_reg_lag = int(best_non_reg_lag)
            except Exception:
                best_non_reg_lag = None

        if reg_name is None or reg_lag is None:
            reg_name, reg_lag = _infer_regressor_from_model_name(str(model_name))

        # Choose regressor details for the SARIMAX variant without overriding the chosen model.
        sarimax_reg_name = reg_name
        sarimax_reg_lag = reg_lag
        if not (isinstance(model_name, str) and model_name.startswith("SARIMAX")):
            if isinstance(best_non_model, str) and best_non_model.startswith("SARIMAX"):
                sarimax_reg_name = best_non_reg_name
                sarimax_reg_lag = best_non_reg_lag

        # Drop any lag-0 regressor: leave model choice untouched
        if sarimax_reg_lag == 0:
            sarimax_reg_name = None
            sarimax_reg_lag = None

        choices[key] = {
            "model": str(model_name),
            "reg_name": sarimax_reg_name,
            "reg_lag": sarimax_reg_lag,
            "best_nonbaseline_model": best_non_model,
            "best_nonbaseline_reg_name": best_non_reg_name,
            "best_nonbaseline_reg_lag": best_non_reg_lag,
        }
    return choices


def load_model_choices(path: str) -> Dict[Tuple[str, str], dict]:
    """
    Load chosen model summary per SKU from .xlsx or .parquet.
    Returns {(Product, Division): {"model": str, "reg_name": str|None, "reg_lag": int|None, "best_nonbaseline": {...}}}
    """
    src = Path(path)
    if src.suffix.lower() == ".parquet":
        df = pd.read_parquet(src)
        df = validate_dataframe_contract(
            df,
            MODEL_SUMMARY_CONTRACT,
            source_name=str(src),
        )
        return _build_model_choices(df, recommended_map={})

    xls = pd.ExcelFile(src)
    if "Model_Summary" not in xls.sheet_names:
        raise ValueError(f"Missing required sheet 'Model_Summary' in {src}")
    df = pd.read_excel(xls, sheet_name="Model_Summary")

    recommended_map: Dict[Tuple[str, str], object] = {}
    if "recommended_model_summary" in xls.sheet_names:
        df_rec = pd.read_excel(xls, sheet_name="recommended_model_summary")
        rec_cols = {COL_PRODUCT, COL_DIVISION, "Recommended_Model"}
        if rec_cols.issubset(df_rec.columns):
            recommended_map = {
                normalize_key(row[COL_PRODUCT], row[COL_DIVISION]): row["Recommended_Model"]
                for _, row in df_rec.iterrows()
            }
    df = validate_dataframe_contract(
        df,
        MODEL_SUMMARY_CONTRACT,
        source_name=f"{src}:Model_Summary",
    )
    return _build_model_choices(df, recommended_map=recommended_map)


def load_model_choices_sql(conn, run_id: str) -> Dict[Tuple[str, str], dict]:
    ms = pd.read_sql_query(
        """
        SELECT product_code, bu_code, chosen_model, regressor_name, regressor_lag,
               best_nonbaseline_model, best_nonbaseline_regressor_name, best_nonbaseline_regressor_lag
        FROM dbo.fact_model_summary
        WHERE run_id = ?
        """,
        conn,
        params=[run_id],
    )
    if ms.empty:
        raise ValueError(f"No model_summary rows found for run_id={run_id}")
    ms = validate_dataframe_contract(
        ms.rename(
            columns={
                "product_code": "Product",
                "bu_code": "Division",
                "chosen_model": "Chosen_Model",
            }
        ),
        MODEL_SUMMARY_CONTRACT,
        source_name=f"sql_fact_model_summary:{run_id}",
    ).rename(
        columns={
            "Product": "product_code",
            "Division": "bu_code",
            "Chosen_Model": "chosen_model",
        }
    )
    rec = pd.read_sql_query(
        "SELECT product_code, bu_code, recommended_model FROM dbo.fact_recommended_model_summary WHERE run_id = ?",
        conn,
        params=[run_id],
    )
    rec_map: Dict[Tuple[str, str], object] = {
        normalize_key(r["product_code"], r["bu_code"]): r["recommended_model"]
        for _, r in rec.iterrows()
        if r.get("recommended_model") is not None
    }
    ms_for_choices = ms.rename(
        columns={
            "product_code": COL_PRODUCT,
            "bu_code": COL_DIVISION,
            "chosen_model": "Chosen_Model",
            "regressor_name": "Regressor_Name",
            "regressor_lag": "Regressor_Lag",
            "best_nonbaseline_model": "Best_NonBaseline_Model",
            "best_nonbaseline_regressor_name": "Best_NonBaseline_Regressor_Name",
            "best_nonbaseline_regressor_lag": "Best_NonBaseline_Regressor_Lag",
        }
    )
    return _build_model_choices(ms_for_choices, recommended_map=rec_map)


def engineer_regressors(df_sku: pd.DataFrame) -> pd.DataFrame:
    """Create lagged regressor features used by SARIMAX candidates."""
    df = df_sku.copy()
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

    if COL_NEW_OPPORTUNITIES in df.columns:
        df["New_Opportunities_l1"] = df[COL_NEW_OPPORTUNITIES].shift(1)
        df["New_Opportunities_l2"] = df[COL_NEW_OPPORTUNITIES].shift(2)
        df["New_Opportunities_l3"] = df[COL_NEW_OPPORTUNITIES].shift(3)
    if COL_OPEN_OPPS in df.columns:
        df["Open_Opportunities_l0"] = df[COL_OPEN_OPPS]
        df["Open_Opportunities_l1"] = df[COL_OPEN_OPPS].shift(1)
        df["Open_Opportunities_l2"] = df[COL_OPEN_OPPS].shift(2)
        df["Open_Opportunities_l3"] = df[COL_OPEN_OPPS].shift(3)
    if COL_BOOKINGS in df.columns:
        df["Bookings_l0"] = df[COL_BOOKINGS]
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


def get_exog_series(df: pd.DataFrame, reg_name: Optional[str], reg_lag: Optional[int]) -> Optional[pd.Series]:
    """Return the appropriate regressor series (with lag applied)."""
    if reg_name is None:
        return None

    col_map = {
        ("New_Opportunities", 1): "New_Opportunities_l1",
        ("New_Opportunities", 2): "New_Opportunities_l2",
        ("New_Opportunities", 3): "New_Opportunities_l3",
        ("Open_Opportunities", 0): "Open_Opportunities_l0",
        ("Open_Opportunities", 1): "Open_Opportunities_l1",
        ("Open_Opportunities", 2): "Open_Opportunities_l2",
        ("Open_Opportunities", 3): "Open_Opportunities_l3",
        ("Bookings", 0): "Bookings_l0",
        ("Bookings", 1): "Bookings_l1",
        ("Bookings", 2): "Bookings_l2",
        ("Median_Months_Since_Last_Activity", 1): "Median_Months_Since_Last_Activity_l1",
        ("Median_Months_Since_Last_Activity", 2): "Median_Months_Since_Last_Activity_l2",
        ("Open_Not_Modified_90_Days", 1): "Open_Not_Modified_90_Days_l1",
        ("Pct_Open_Not_Modified_90_Days", 1): "Pct_Open_Not_Modified_90_Days_l1",
        ("Pct_Open_Not_Modified_90_Days", 2): "Pct_Open_Not_Modified_90_Days_l2",
        ("Early_to_Late_Ratio", 1): "Early_to_Late_Ratio_l1",
        ("Early_to_Late_Ratio", 2): "Early_to_Late_Ratio_l2",
    }
    col = col_map.get((reg_name, reg_lag))

    if col and col in df.columns:
        return df[col]

    # Fallback: shift the base column dynamically
    if reg_name not in df.columns:
        return None
    lag = reg_lag or 0
    return df[reg_name].shift(lag)


def select_default_regressor(df: pd.DataFrame) -> Tuple[Optional[str], Optional[int], Optional[pd.Series]]:
    """
    Pick a reasonable SARIMAX regressor when none was selected.
    Chooses the candidate with the most usable history.
    """
    candidates = [
        ("New_Opportunities", 1, "New_Opportunities_l1"),
        ("New_Opportunities", 2, "New_Opportunities_l2"),
        ("New_Opportunities", 3, "New_Opportunities_l3"),
        ("Open_Opportunities", 1, "Open_Opportunities_l1"),
        ("Open_Opportunities", 2, "Open_Opportunities_l2"),
        ("Open_Opportunities", 3, "Open_Opportunities_l3"),
        ("Bookings", 1, "Bookings_l1"),
        ("Bookings", 2, "Bookings_l2"),
        ("Median_Months_Since_Last_Activity", 1, "Median_Months_Since_Last_Activity_l1"),
        ("Median_Months_Since_Last_Activity", 2, "Median_Months_Since_Last_Activity_l2"),
        ("Open_Not_Modified_90_Days", 1, "Open_Not_Modified_90_Days_l1"),
        ("Pct_Open_Not_Modified_90_Days", 1, "Pct_Open_Not_Modified_90_Days_l1"),
        ("Pct_Open_Not_Modified_90_Days", 2, "Pct_Open_Not_Modified_90_Days_l2"),
        ("Early_to_Late_Ratio", 1, "Early_to_Late_Ratio_l1"),
        ("Early_to_Late_Ratio", 2, "Early_to_Late_Ratio_l2"),
    ]

    best = (None, None, None)
    best_non_null = 0
    for reg_name, reg_lag, col in candidates:
        if col not in df.columns:
            continue
        series = pd.to_numeric(df[col], errors="coerce")
        non_null = int(series.notna().sum())
        if non_null == 0:
            continue
        if series.dropna().nunique() <= 1:
            continue
        if non_null > best_non_null:
            best = (reg_name, reg_lag, df[col])
            best_non_null = non_null

    return best


def _build_exog_frames(exog_series: Optional[pd.Series],
                       forecast_index: pd.DatetimeIndex) -> Tuple[Optional[pd.DataFrame], Optional[pd.DataFrame]]:
    """
    Convert a regressor series into train/future frames aligned to the forecast index.
    Returns (X_train, X_future) or (None, None) if future values cannot be built.
    """
    if exog_series is None:
        return None, None

    exog_series = pd.Series(exog_series).copy()
    exog_series.index = pd.to_datetime(exog_series.index)
    exog_series.index = exog_series.index.to_period("M").to_timestamp()

    X_train = exog_series.to_frame()
    X_train.columns = [exog_series.name or "regressor"]

    X_future = exog_series.reindex(forecast_index)
    missing_before = X_future.isna().sum().sum()

    # forward fill where possible to extend latest signal
    X_future = X_future.ffill()
    missing_after_ffill = X_future.isna().sum().sum()

    if missing_after_ffill > 0 and FILL_MISSING_FUTURE_EXOG_WITH_LAST:
        last_vals = X_train.ffill().iloc[-1:]
        X_future = X_future.fillna(last_vals.squeeze())

    missing_after = X_future.isna().sum().sum()
    if missing_before > 0 and missing_after > 0:
        # still missing future exog; skip this variant
        return None, None

    return X_train, X_future


def _series_is_nonnegative(y: pd.Series) -> bool:
    """Treat zeros as positive for multiplicative eligibility checks."""
    y_clean = pd.Series(y).dropna()
    if y_clean.empty:
        return False
    return (y_clean >= 0).all()


def _ets_reference_scale(y: pd.Series) -> float:
    """Compute a robust scale for ETS stability checks."""
    y_clean = pd.Series(y).dropna().astype(float)
    if y_clean.empty:
        return 1.0

    recent = y_clean.tail(12)
    ref = np.nanmedian(np.abs(recent))
    if not np.isfinite(ref) or ref <= 0:
        ref = np.nanmedian(np.abs(y_clean))
    if not np.isfinite(ref) or ref <= 0:
        ref = np.nanmax(np.abs(y_clean))
    if not np.isfinite(ref) or ref <= 0:
        ref = 1.0
    # Ramp-up adjustment: if the latest observation exceeds the median-based
    # reference, use it so the stability gate reflects current demand level.
    last_val = float(np.abs(y_clean.iloc[-1]))
    if np.isfinite(last_val) and last_val > ref:
        ref = last_val
    return float(ref)


def _ets_is_stable(res, y_train: pd.Series, steps: int) -> Tuple[bool, str]:
    """Validate ETS forecasts to avoid unstable or implausible outputs."""
    try:
        forecast = res.get_forecast(steps=steps).predicted_mean
    except Exception:
        try:
            forecast = res.forecast(steps=steps)
        except Exception:
            return False, "forecast_failed"

    forecast = pd.Series(forecast).astype(float)
    if not np.isfinite(forecast).all():
        return False, "forecast_nonfinite"

    ref = _ets_reference_scale(y_train)
    max_abs = max(ref * ETS_MAX_SCALE_MULTIPLIER, 1.0)
    lower = -max_abs
    upper = max_abs

    if _series_is_nonnegative(y_train):
        if (forecast < -ETS_STABILITY_EPS).any():
            return False, "forecast_negative"
        lower = -ETS_STABILITY_EPS

    if (forecast < lower).any() or (forecast > upper).any():
        return False, "forecast_out_of_range"

    fitted = getattr(res, "fittedvalues", None)
    if fitted is not None:
        fitted = pd.Series(fitted).astype(float)
        if not np.isfinite(fitted).all():
            return False, "fitted_nonfinite"
        if _series_is_nonnegative(y_train) and (fitted < -ETS_STABILITY_EPS).any():
            return False, "fitted_negative"
        if (fitted < -max_abs).any() or (fitted > max_abs).any():
            return False, "fitted_out_of_range"

    return True, ""


def _ets_candidate_specs(y: pd.Series, allow_seasonal: bool) -> List[dict]:
    """Build a small, industry-standard ETS candidate grid."""
    allow_mul = _series_is_nonnegative(y)
    error_opts = ["add"] + (["mul"] if allow_mul else [])
    trend_opts = [None, "add"]
    if allow_seasonal:
        seasonal_opts = [None, "add"] + (["mul"] if allow_mul else [])
    else:
        seasonal_opts = [None]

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
                        "seasonal_periods": 12 if seasonal is not None else None,
                    })
    return candidates


def _build_ml_features(y: pd.Series) -> pd.DataFrame:
    """Build ML features from the target series only (no future exog)."""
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


def _forecast_ml_recursive(
    model: GradientBoostingRegressor,
    y_history: List[float],
    last_date: pd.Timestamp,
    horizon: int,
    feature_columns: List[str],
) -> pd.Series:
    """Recursive ML forecast using lagged target + calendar + trend features."""
    preds = []
    history = list(y_history)
    start_trend = len(history)
    include_lag12 = "y_lag12" in feature_columns

    for step in range(1, horizon + 1):
        future_date = last_date + pd.DateOffset(months=step)
        if len(history) < 3 or (include_lag12 and len(history) < 12):
            raise ValueError("Insufficient history for ML recursive forecast.")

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
    """
    Build a baseline recursive ML forecast from actuals available at a given snapshot.
    Used by the pipeline-ML challenger to create baseline features for train/future rows.
    """
    snapshot_ts = pd.Timestamp(snapshot_month).to_period("M").to_timestamp()
    cutoff = snapshot_ts - pd.DateOffset(months=1)

    history = pd.Series(actuals_series).copy()
    history.index = pd.to_datetime(history.index).to_period("M").to_timestamp()
    history = history.sort_index()
    history = history[history.index <= cutoff].dropna().astype(float)
    if history.empty or horizon <= 0:
        return None

    features = _build_ml_features(history)
    df_ml = pd.concat([features, history.rename("y")], axis=1).dropna()
    if len(df_ml) <= 5:
        return None

    try:
        model = GradientBoostingRegressor(random_state=42)
        model.fit(df_ml.drop(columns=["y"]), df_ml["y"])
        feature_columns = list(df_ml.drop(columns=["y"]).columns)
        return _forecast_ml_recursive(
            model=model,
            y_history=list(history.values),
            last_date=history.index.max(),
            horizon=horizon,
            feature_columns=feature_columns,
        )
    except Exception:
        return None


def _pipeline_adjustment_features(df: pd.DataFrame) -> List[str]:
    features = [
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
    features.extend([col for col in candidate_summary if col in df.columns and df[col].notna().any()])
    return features


def train_models(df: pd.DataFrame) -> ModelBundle:
    """Train the pipeline adjustment model using baseline residuals."""
    adjustment_features = _pipeline_adjustment_features(df)
    df = df.copy()
    df = df.dropna(subset=["actuals", "baseline_pred"])
    df["residual"] = df["actuals"] - df["baseline_pred"]

    adjustment_model = None
    if adjustment_features and df[adjustment_features].notna().any().any():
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


def _prepare_prophet_df(y: pd.Series) -> pd.DataFrame:
    df = pd.DataFrame({
        "ds": pd.to_datetime(y.index).tz_localize(None),
        "y": pd.to_numeric(y.values, errors="coerce"),
    })
    df = df.dropna(subset=["ds", "y"])
    df = df.sort_values("ds")
    df["ds"] = df["ds"].dt.to_period("M").dt.to_timestamp()
    return df


def _coerce_month_start_series(y: pd.Series) -> pd.Series:
    """Normalize index to month starts without dropping valid month-end data."""
    y_clean = pd.Series(y).astype(float).dropna()
    if y_clean.empty:
        return y_clean
    idx = pd.to_datetime(y_clean.index).to_period("M").to_timestamp()
    idx = pd.DatetimeIndex(idx)
    y_clean.index = idx
    y_clean = y_clean.groupby(level=0).sum().sort_index()
    return y_clean


def _info_criterion(res) -> float:
    """Prefer AICc when available; fall back to AIC."""
    aicc = getattr(res, "aicc", None)
    if aicc is not None and np.isfinite(aicc):
        return float(aicc)
    aic = getattr(res, "aic", None)
    if aic is not None and np.isfinite(aic):
        return float(aic)
    return np.inf


def _fit_ets_candidate(y_train: pd.Series, spec: dict, use_state_space: bool):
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


def _select_best_ets_model(y_train: pd.Series, allow_seasonal: bool, context: str = ""):
    """Choose the best ETS candidate by AICc (or AIC) within a SKU."""
    best_res = None
    best_spec = None
    best_score = np.inf

    for spec in _ets_candidate_specs(y_train, allow_seasonal=allow_seasonal):
        try:
            res = _fit_ets_candidate(y_train, spec, use_state_space=True)
            score = _info_criterion(res)
        except Exception as exc:
            warn_log(f"[WARN] ETSModel failed ({spec}){context}: {exc}")
            continue

        is_stable, reason = _ets_is_stable(res, y_train, steps=FORECAST_HORIZON)
        if not is_stable:
            warn_log(f"[WARN] ETSModel unstable ({spec}){context}: {reason}")
            continue

        if score < best_score:
            best_res = res
            best_spec = spec
            best_score = score

    if best_res is not None:
        return best_res, best_spec, "ETSModel"

    # Fallback: only if ETSModel cannot fit anything
    for spec in _ets_candidate_specs(y_train, allow_seasonal=allow_seasonal):
        if spec["error"] != "add":
            continue
        try:
            res = _fit_ets_candidate(y_train, spec, use_state_space=False)
            score = _info_criterion(res)
        except Exception as exc:
            warn_log(f"[WARN] ExponentialSmoothing failed ({spec}){context}: {exc}")
            continue

        is_stable, reason = _ets_is_stable(res, y_train, steps=FORECAST_HORIZON)
        if not is_stable:
            warn_log(f"[WARN] ExponentialSmoothing unstable ({spec}){context}: {reason}")
            continue

        if score < best_score:
            best_res = res
            best_spec = spec
            best_score = score

    if best_res is None:
        return None, None, None
    return best_res, best_spec, "ExponentialSmoothing"


def _forecast_ets(res, forecast_index: pd.DatetimeIndex) -> Tuple[pd.Series, pd.DataFrame]:
    """Generate ETS forecast mean and confidence intervals when available."""
    steps = len(forecast_index)
    mean = None
    ci = None

    try:
        forecast_res = res.get_forecast(steps=steps)
        mean = forecast_res.predicted_mean
        try:
            ci = forecast_res.conf_int(alpha=0.05)
        except Exception:
            ci = None
    except Exception:
        if hasattr(res, "forecast"):
            mean = res.forecast(steps=steps)

    if mean is None:
        raise ValueError("ETS forecast failed")

    mean = pd.Series(mean, index=forecast_index)
    if ci is None:
        ci = pd.DataFrame(
            {"lower_ci": [np.nan] * steps, "upper_ci": [np.nan] * steps},
            index=forecast_index,
        )
    else:
        ci = pd.DataFrame(ci)
        ci.index = forecast_index
    return mean, ci


def _evaluate_ml_metrics(
    y: pd.Series,
    test_window: int,
    rocv_horizon: int = ROCV_HORIZON,
    rocv_max_origins: int = ROCV_MAX_ORIGINS,
) -> dict:
    """Fit ML challenger, compute test MAE/RMSE and ROCV MAE."""
    y_clean = y.dropna().astype(float)
    if len(y_clean) <= test_window:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    features = _build_ml_features(y_clean)
    df_ml = pd.concat([features, y_clean.rename("y")], axis=1).dropna()
    if len(df_ml) <= test_window + 5:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    train_end = len(df_ml) - test_window
    train = df_ml.iloc[:train_end]
    test = df_ml.iloc[train_end:]

    try:
        model = GradientBoostingRegressor(random_state=42)
        model.fit(train.drop(columns=["y"]), train["y"])
        preds = model.predict(test.drop(columns=["y"]))
    except Exception:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    test_mae = _safe_mae(test["y"].values, preds)
    test_rmse = _safe_rmse(test["y"].values, preds)

    rocv_maes = []
    min_train = max(12, rocv_horizon)
    origins = _rocv_origins(len(df_ml), rocv_horizon, rocv_max_origins, min_train)
    for origin in origins:
        train_rocv = df_ml.iloc[:origin]
        try:
            model_rocv = GradientBoostingRegressor(random_state=42)
            model_rocv.fit(train_rocv.drop(columns=["y"]), train_rocv["y"])
            y_history = list(train_rocv["y"].values)
            last_dt = train_rocv.index.max()
            feature_columns = list(train_rocv.drop(columns=["y"]).columns)
            fc = _forecast_ml_recursive(
                model=model_rocv,
                y_history=y_history,
                last_date=last_dt,
                horizon=rocv_horizon,
                feature_columns=feature_columns,
            )
            y_test_rocv = df_ml.iloc[origin:origin + rocv_horizon]["y"]
            mae = _safe_mae(y_test_rocv.values, fc.values)
            if np.isfinite(mae):
                rocv_maes.append(mae)
        except Exception:
            continue

    rocv_mae = float(np.mean(rocv_maes)) if rocv_maes else np.nan
    return {"Test_MAE": test_mae, "Test_RMSE": test_rmse, "ROCV_MAE": rocv_mae}


def _evaluate_prophet_metrics(
    y: pd.Series,
    test_window: int,
    rocv_horizon: int = ROCV_HORIZON,
    rocv_max_origins: int = ROCV_MAX_ORIGINS,
) -> dict:
    """Fit Prophet challenger, compute test MAE/RMSE and ROCV MAE."""
    if not PROPHET_AVAILABLE:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    y_clean = _coerce_month_start_series(y)
    if len(y_clean) < 24:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}
    if len(y_clean) <= test_window:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    y_train = y_clean.iloc[:-test_window]
    y_test = y_clean.iloc[-test_window:]

    try:
        train_df = _prepare_prophet_df(y_train)
        model = Prophet(
            yearly_seasonality=True,
            weekly_seasonality=False,
            daily_seasonality=False,
            seasonality_mode="additive",
            changepoint_prior_scale=0.05,
        )
        model.fit(train_df)
        future_df = pd.DataFrame({"ds": y_test.index})
        future_df["ds"] = pd.to_datetime(future_df["ds"]).dt.tz_localize(None)
        future_df["ds"] = future_df["ds"].dt.to_period("M").dt.to_timestamp()
        forecast = model.predict(future_df)
        y_pred = pd.Series(forecast["yhat"].values, index=y_test.index)
    except Exception:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    test_mae = _safe_mae(y_test.values, y_pred.values)
    test_rmse = _safe_rmse(y_test.values, y_pred.values)

    rocv_maes = []
    min_train = max(24, rocv_horizon)
    origins = _rocv_origins(len(y_clean), rocv_horizon, rocv_max_origins, min_train)
    for origin in origins:
        y_train_rocv = y_clean.iloc[:origin]
        y_test_rocv = y_clean.iloc[origin:origin + rocv_horizon]
        try:
            train_df = _prepare_prophet_df(y_train_rocv)
            model = Prophet(
                yearly_seasonality=True,
                weekly_seasonality=False,
                daily_seasonality=False,
                seasonality_mode="additive",
                changepoint_prior_scale=0.05,
            )
            model.fit(train_df)
            future_df = pd.DataFrame({"ds": y_test_rocv.index})
            future_df["ds"] = pd.to_datetime(future_df["ds"]).dt.tz_localize(None)
            future_df["ds"] = future_df["ds"].dt.to_period("M").dt.to_timestamp()
            forecast = model.predict(future_df)
            preds = pd.Series(forecast["yhat"].values, index=y_test_rocv.index)
            mae = _safe_mae(y_test_rocv.values, preds.values)
            if np.isfinite(mae):
                rocv_maes.append(mae)
        except Exception:
            continue

    rocv_mae = float(np.mean(rocv_maes)) if rocv_maes else np.nan
    return {"Test_MAE": test_mae, "Test_RMSE": test_rmse, "ROCV_MAE": rocv_mae}


def _fit_variant(y_train: pd.Series,
                 order: Tuple[int, int, int],
                 seasonal_order: Tuple[int, int, int, int],
                 forecast_index: pd.DatetimeIndex,
                 exog_train: Optional[pd.DataFrame] = None,
                 exog_future: Optional[pd.DataFrame] = None,
                 return_result: bool = False):
    """Fit one SARIMA/X variant and return mean + CI DataFrames aligned to forecast_index."""
    model = SARIMAX(
        y_train,
        exog=exog_train,
        order=order,
        seasonal_order=seasonal_order,
        enforce_stationarity=False,
        enforce_invertibility=False,
    )
    with quiet_output(QUIET_MODEL_OUTPUT):
        res = model.fit(disp=False)
    forecast = res.get_forecast(steps=len(forecast_index), exog=exog_future)
    mean = forecast.predicted_mean
    ci = forecast.conf_int(alpha=0.05)
    mean.index = forecast_index
    ci.index = forecast_index
    if return_result:
        return mean, ci, res
    return mean, ci


def _safe_mae(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Compute MAE while ignoring NaNs/Infs."""
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    if not mask.any():
        return np.nan
    return float(np.mean(np.abs(y_true[mask] - y_pred[mask])))


def _safe_rmse(y_true: np.ndarray, y_pred: np.ndarray) -> float:
    """Compute RMSE while ignoring NaNs/Infs."""
    mask = np.isfinite(y_true) & np.isfinite(y_pred)
    if not mask.any():
        return np.nan
    return float(np.sqrt(np.mean((y_true[mask] - y_pred[mask]) ** 2)))


def _sba_forecast_value(y_train: pd.Series, alpha: float = SBA_ALPHA) -> float:
    """Compute SBA forecast level for intermittent demand."""
    y = pd.Series(y_train).astype(float).dropna()
    if y.empty:
        return np.nan

    z = None
    p = None
    q = 0.0
    for demand in y.values:
        q += 1.0
        if demand > 0:
            if z is None:
                z = float(demand)
                p = float(q)
            else:
                z = z + alpha * (float(demand) - z)
                p = p + alpha * (q - p)
            q = 0.0

    if z is None or p is None or p == 0:
        return 0.0

    return float((1.0 - alpha / 2.0) * (z / p))


def _compute_test_window(history_months: int) -> int:
    """Adaptive test window: reserve at most half of non-zero history for holdout."""
    if history_months <= 0:
        return TEST_HORIZON_DEFAULT
    adaptive = min(TEST_HORIZON_DEFAULT, history_months // 2)
    return max(MIN_TEST_WINDOW, adaptive)


def _rocv_origins(n_obs: int, horizon: int, max_origins: int, min_train: int) -> List[int]:
    """Return rolling-origin indices (train length) for ROCV."""
    last_origin = n_obs - horizon
    if last_origin <= min_train:
        return []
    origins = list(range(min_train, last_origin + 1))
    if len(origins) > max_origins:
        origins = origins[-max_origins:]
    return origins


def _sarimax_forecast_series(res, steps: int, exog_future: Optional[pd.DataFrame] = None) -> pd.Series:
    """Forecast using a fitted SARIMAX model."""
    forecast = res.get_forecast(steps=steps, exog=exog_future)
    return forecast.predicted_mean


def _evaluate_sarima_metrics(
    y: pd.Series,
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    test_window: int,
    exog_series: Optional[pd.Series] = None,
    rocv_horizon: int = ROCV_HORIZON,
    rocv_max_origins: int = ROCV_MAX_ORIGINS,
) -> dict:
    """Fit SARIMA/X, compute test MAE/RMSE and ROCV MAE."""
    y_clean = y.dropna().astype(float)
    if len(y_clean) <= test_window:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    y_train = y_clean.iloc[:-test_window]
    y_test = y_clean.iloc[-test_window:]

    exog_train = None
    exog_test = None
    if exog_series is not None:
        exog_series = exog_series.reindex(y_clean.index)
        exog_train = exog_series.iloc[:-test_window].to_frame()
        exog_test = exog_series.iloc[-test_window:].to_frame()
        if exog_train.isna().any().any() or exog_test.isna().any().any():
            return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    try:
        with quiet_output(QUIET_MODEL_OUTPUT):
            res = SARIMAX(
                y_train,
                exog=exog_train,
                order=order,
                seasonal_order=seasonal_order,
                enforce_stationarity=False,
                enforce_invertibility=False,
            ).fit(disp=False)
        y_pred = _sarimax_forecast_series(res, steps=test_window, exog_future=exog_test)
    except Exception:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    test_mae = _safe_mae(y_test.values, y_pred.values)
    test_rmse = _safe_rmse(y_test.values, y_pred.values)

    rocv_maes = []
    min_train = max(12, rocv_horizon)
    origins = _rocv_origins(len(y_clean), rocv_horizon, rocv_max_origins, min_train)
    for origin in origins:
        y_train_rocv = y_clean.iloc[:origin]
        y_test_rocv = y_clean.iloc[origin:origin + rocv_horizon]
        exog_train_rocv = None
        exog_test_rocv = None
        if exog_series is not None:
            exog_train_rocv = exog_series.iloc[:origin].to_frame()
            exog_test_rocv = exog_series.iloc[origin:origin + rocv_horizon].to_frame()
            if exog_train_rocv.isna().any().any() or exog_test_rocv.isna().any().any():
                continue
        try:
            with quiet_output(QUIET_MODEL_OUTPUT):
                res_rocv = SARIMAX(
                    y_train_rocv,
                    exog=exog_train_rocv,
                    order=order,
                    seasonal_order=seasonal_order,
                    enforce_stationarity=False,
                    enforce_invertibility=False,
                ).fit(disp=False)
            y_pred_rocv = _sarimax_forecast_series(res_rocv, steps=rocv_horizon, exog_future=exog_test_rocv)
            mae = _safe_mae(y_test_rocv.values, y_pred_rocv.values)
            if np.isfinite(mae):
                rocv_maes.append(mae)
        except Exception:
            continue

    rocv_mae = float(np.mean(rocv_maes)) if rocv_maes else np.nan
    return {"Test_MAE": test_mae, "Test_RMSE": test_rmse, "ROCV_MAE": rocv_mae}


def _evaluate_ets_metrics(
    y: pd.Series,
    test_window: int,
    allow_seasonal: bool,
    rocv_horizon: int = ROCV_HORIZON,
    rocv_max_origins: int = ROCV_MAX_ORIGINS,
) -> dict:
    """Fit ETS, compute test MAE/RMSE and ROCV MAE."""
    y_clean = y.dropna().astype(float)
    if len(y_clean) <= test_window:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    y_train = y_clean.iloc[:-test_window]
    y_test = y_clean.iloc[-test_window:]

    ets_res, ets_spec, ets_impl = _select_best_ets_model(y_train, allow_seasonal=allow_seasonal, context="")
    if ets_res is None:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    try:
        y_pred = _forecast_ets(ets_res, y_test.index)[0]
    except Exception:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    test_mae = _safe_mae(y_test.values, y_pred.values)
    test_rmse = _safe_rmse(y_test.values, y_pred.values)

    rocv_maes = []
    min_train = max(12, rocv_horizon)
    origins = _rocv_origins(len(y_clean), rocv_horizon, rocv_max_origins, min_train)
    for origin in origins:
        y_train_rocv = y_clean.iloc[:origin]
        y_test_rocv = y_clean.iloc[origin:origin + rocv_horizon]
        try:
            res = _fit_ets_candidate(y_train_rocv, ets_spec, use_state_space=(ets_impl == "ETSModel"))
            y_pred_rocv = _forecast_ets(res, y_test_rocv.index)[0]
            mae = _safe_mae(y_test_rocv.values, y_pred_rocv.values)
            if np.isfinite(mae):
                rocv_maes.append(mae)
        except Exception:
            continue

    rocv_mae = float(np.mean(rocv_maes)) if rocv_maes else np.nan
    return {"Test_MAE": test_mae, "Test_RMSE": test_rmse, "ROCV_MAE": rocv_mae}


def _evaluate_sba_metrics(
    y: pd.Series,
    test_window: int,
    alpha: float = SBA_ALPHA,
    rocv_horizon: int = ROCV_HORIZON,
    rocv_max_origins: int = ROCV_MAX_ORIGINS,
) -> dict:
    """Fit SBA, compute test MAE/RMSE and ROCV MAE."""
    y_clean = y.dropna().astype(float)
    if len(y_clean) <= test_window:
        return {"Test_MAE": np.nan, "Test_RMSE": np.nan, "ROCV_MAE": np.nan}

    y_train = y_clean.iloc[:-test_window]
    y_test = y_clean.iloc[-test_window:]

    forecast_value = _sba_forecast_value(y_train, alpha=alpha)
    y_pred = pd.Series(np.repeat(forecast_value, len(y_test)), index=y_test.index)

    test_mae = _safe_mae(y_test.values, y_pred.values)
    test_rmse = _safe_rmse(y_test.values, y_pred.values)

    rocv_maes = []
    min_train = max(12, rocv_horizon)
    origins = _rocv_origins(len(y_clean), rocv_horizon, rocv_max_origins, min_train)
    for origin in origins:
        y_train_rocv = y_clean.iloc[:origin]
        y_test_rocv = y_clean.iloc[origin:origin + rocv_horizon]
        forecast_value = _sba_forecast_value(y_train_rocv, alpha=alpha)
        y_pred_rocv = np.repeat(forecast_value, len(y_test_rocv))
        mae = _safe_mae(y_test_rocv.values, y_pred_rocv)
        if np.isfinite(mae):
            rocv_maes.append(mae)

    rocv_mae = float(np.mean(rocv_maes)) if rocv_maes else np.nan
    return {"Test_MAE": test_mae, "Test_RMSE": test_rmse, "ROCV_MAE": rocv_mae}


def _accept_candidate(
    candidate: dict,
    baseline: dict,
    epsilon_abs: float = EPSILON_IMPROVEMENT_ABS,
    improvement_pct: float = IMPROVEMENT_PCT,
    rocv_tol_pct: float = ROCV_TOLERANCE_PCT,
) -> bool:
    """Apply acceptance rules for non-baseline model candidates."""
    cand_mae = candidate.get("Test_MAE", np.nan)
    cand_rocv = candidate.get("ROCV_MAE", np.nan)
    base_mae = baseline.get("Test_MAE", np.nan)
    base_rocv = baseline.get("ROCV_MAE", np.nan)

    if not np.isfinite(cand_mae) or not np.isfinite(base_mae):
        return False

    required_improvement = max(epsilon_abs, base_mae * improvement_pct)
    if (base_mae - cand_mae) < required_improvement:
        return False

    if np.isfinite(base_rocv) and np.isfinite(cand_rocv):
        if cand_rocv > base_rocv * (1.0 + rocv_tol_pct):
            return False
    elif np.isfinite(base_rocv) and not np.isfinite(cand_rocv):
        return False

    if np.isfinite(cand_rocv):
        if abs(cand_rocv - cand_mae) > (rocv_tol_pct * max(cand_mae, 1e-9)):
            return False

    return True


def _recommend_model_group(
    y: pd.Series,
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    exog_series: Optional[pd.Series],
    allow_sarima: bool,
    allow_sarimax: bool,
    allow_ets_for_reco: bool,
    allow_ets_seasonal: bool,
    allow_sba: bool,
    allow_ml: bool,
    allow_prophet: bool,
) -> Optional[str]:
    """Recommend a model group per SKU based on Test and ROCV metrics."""
    y_clean = y.dropna().astype(float)
    history_months = len(y_clean)
    if history_months == 0:
        return None

    test_window = _compute_test_window(history_months)
    metrics = []

    baseline_group = "baseline_sarima" if allow_sarima else "baseline_ets"

    if baseline_group == "baseline_sarima" and allow_sarima:
        baseline_metrics = _evaluate_sarima_metrics(
            y_clean, order, seasonal_order, test_window, exog_series=None
        )
    else:
        baseline_metrics = _evaluate_ets_metrics(
            y_clean, test_window, allow_seasonal=allow_ets_seasonal
        )
    baseline_metrics["model_group"] = baseline_group
    metrics.append(baseline_metrics)

    if allow_sarimax and exog_series is not None:
        sarimax_metrics = _evaluate_sarima_metrics(
            y_clean, order, seasonal_order, test_window, exog_series=exog_series
        )
        sarimax_metrics["model_group"] = "with_regressor"
        metrics.append(sarimax_metrics)

    if allow_ets_for_reco and baseline_group != "baseline_ets":
        ets_metrics = _evaluate_ets_metrics(
            y_clean, test_window, allow_seasonal=allow_ets_seasonal
        )
        ets_metrics["model_group"] = "baseline_ets"
        metrics.append(ets_metrics)

    if allow_sba:
        sba_metrics = _evaluate_sba_metrics(
            y_clean, test_window, alpha=SBA_ALPHA
        )
        sba_metrics["model_group"] = "sba"
        metrics.append(sba_metrics)

    if allow_ml:
        ml_metrics = _evaluate_ml_metrics(
            y_clean, test_window
        )
        ml_metrics["model_group"] = "ml_gbr"
        metrics.append(ml_metrics)

    if allow_prophet:
        prophet_metrics = _evaluate_prophet_metrics(
            y_clean, test_window
        )
        prophet_metrics["model_group"] = "prophet"
        metrics.append(prophet_metrics)

    baseline = next((m for m in metrics if m["model_group"] == baseline_group), None)
    if baseline is None:
        return None

    candidates = [m for m in metrics if m["model_group"] != baseline_group]
    accepted = [m for m in candidates if _accept_candidate(m, baseline)]
    if not accepted:
        return baseline_group

    best = min(
        accepted,
        key=lambda m: m.get("Test_MAE", np.inf)
    )
    return best.get("model_group", baseline_group)


def generate_forecast_variants(
    y: pd.Series,
    product_id: str,
    bu_id: str,
    sarima_order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    forecast_index: pd.DatetimeIndex,
    exog_series: Optional[pd.Series] = None,
    regressor_name: Optional[str] = None,
    regressor_lag: Optional[int] = None,
    pipeline_history: Optional[pd.DataFrame] = None,
    feature_mode: Optional[str] = None,
    summary_df: Optional[pd.DataFrame] = None,
    use_pipeline_ml: bool = False,
    allow_sarima: bool = True,
    allow_sarimax: bool = True,
    allow_ets: bool = True,
    allow_ets_seasonal: bool = True,
    allow_sba: bool = True,
    allow_ml: bool = True,
    allow_prophet: bool = True,
    status_reasons: Optional[Dict[str, str]] = None,
    run_id: Optional[str] = None,
) -> pd.DataFrame:
    """
    Build a long-form table of forecasts for:
    - SARIMA baseline (seasonal)
    - ETS baseline (selected by AICc/AIC over a small candidate grid)
    - SARIMAX with regressor (if provided and future exog is available)
    """
    run_id = run_id or generate_run_id()
    y = pd.Series(y).astype(float)
    y.index = pd.to_datetime(y.index)
    y.index = y.index.to_period("M").to_timestamp()
    y = y.sort_index()

    forecast_index = pd.to_datetime(forecast_index)
    forecast_index = forecast_index.to_period("M").to_timestamp()
    forecast_index = pd.DatetimeIndex(forecast_index).sort_values()
    dfs = []
    status_reasons = status_reasons or {}

    def _build_na_rows(
        model_group: str,
        model_type: str,
        model_label: str,
        reason: str,
        status: str = "N/A",
    ) -> pd.DataFrame:
        include_orders = model_group in {"baseline_sarima", "with_regressor"}
        df_na = pd.DataFrame({
            "forecast_month": forecast_index,
            "forecast_value": [np.nan] * len(forecast_index),
            "lower_ci": [np.nan] * len(forecast_index),
            "upper_ci": [np.nan] * len(forecast_index),
            "model_group": model_group,
            "model_type": model_type,
            "model_label": model_label,
            "p": sarima_order[0] if include_orders else np.nan,
            "d": sarima_order[1] if include_orders else np.nan,
            "q": sarima_order[2] if include_orders else np.nan,
            "P": seasonal_order[0] if include_orders else np.nan,
            "D": seasonal_order[1] if include_orders else np.nan,
            "Q": seasonal_order[2] if include_orders else np.nan,
            "s": seasonal_order[3] if include_orders else np.nan,
            "regressor_names": None,
            "regressor_details": None,
            "model_status": status,
            "model_status_reason": reason,
        })
        return df_na

    # Seasonal baseline
    if not allow_sarima:
        reason = status_reasons.get("baseline_sarima", "N/A: SARIMA disabled by history threshold.")
        dfs.append(_build_na_rows("baseline_sarima", "SARIMA", _natural_model_label("baseline_sarima"), reason))
    else:
        try:
            mean, ci = _fit_variant(
                y_train=y.dropna(),
                order=sarima_order,
                seasonal_order=seasonal_order,
                forecast_index=forecast_index,
            )
            sarima_df = pd.DataFrame({
                "forecast_month": forecast_index,
                "forecast_value": mean.values,
                "lower_ci": ci.iloc[:, 0].values,
                "upper_ci": ci.iloc[:, 1].values,
                "model_group": "baseline_sarima",
                "model_type": "SARIMA",
                "model_label": _natural_model_label("baseline_sarima"),
                "p": sarima_order[0],
                "d": sarima_order[1],
                "q": sarima_order[2],
                "P": seasonal_order[0],
                "D": seasonal_order[1],
                "Q": seasonal_order[2],
                "s": seasonal_order[3],
                "regressor_names": None,
                "regressor_details": None,
            })
            dfs.append(_attach_status(_apply_forecast_floor(sarima_df), "ok"))
        except Exception as exc:
            print(f"  Failed SARIMA baseline: {exc}")
            dfs.append(_build_na_rows(
                "baseline_sarima",
                "SARIMA",
                _natural_model_label("baseline_sarima"),
                f"Failed: {exc}",
                status="Failed",
            ))

    # ETS baseline (AICc/AIC selection)
    if not allow_ets:
        reason = status_reasons.get("baseline_ets", "N/A: ETS disabled by history threshold.")
        dfs.append(_build_na_rows("baseline_ets", "ETS", _natural_model_label("baseline_ets"), reason))
    else:
        try:
            y_train = y.dropna()
            ets_res, ets_spec, ets_impl = _select_best_ets_model(
                y_train,
                allow_seasonal=allow_ets_seasonal,
                context=f" for {product_id}/{bu_id}"
            )
            if ets_res is None:
                raise ValueError("No ETS candidate fit succeeded")

            mean, ci = _forecast_ets(ets_res, forecast_index)
            ets_df = pd.DataFrame({
                "forecast_month": forecast_index,
                "forecast_value": mean.values,
                "lower_ci": ci.iloc[:, 0].values,
                "upper_ci": ci.iloc[:, 1].values,
                "model_group": "baseline_ets",
                "model_type": "ETS",
                "model_label": _natural_model_label("baseline_ets"),
                "p": np.nan,
                "d": np.nan,
                "q": np.nan,
                "P": np.nan,
                "D": np.nan,
                "Q": np.nan,
                "s": np.nan,
                "regressor_names": None,
                "regressor_details": None,
            })
            dfs.append(_attach_status(_apply_forecast_floor(ets_df), "ok"))
        except Exception as exc:
            print(f"  Failed ETS baseline: {exc}")
            dfs.append(_build_na_rows(
                "baseline_ets",
                "ETS",
                _natural_model_label("baseline_ets"),
                f"Failed: {exc}",
                status="Failed",
            ))

    # SBA (Syntetos-Boylan Approximation)
    if not allow_sba:
        reason = status_reasons.get("sba", "N/A: SBA disabled.")
        dfs.append(_build_na_rows("sba", "SBA", _natural_model_label("sba"), reason))
    else:
        try:
            y_train = y.dropna()
            if y_train.empty:
                raise ValueError("No non-null history for SBA.")
            forecast_value = _sba_forecast_value(y_train, alpha=SBA_ALPHA)
            sba_df = pd.DataFrame({
                "forecast_month": forecast_index,
                "forecast_value": [forecast_value] * len(forecast_index),
                "lower_ci": [np.nan] * len(forecast_index),
                "upper_ci": [np.nan] * len(forecast_index),
                "model_group": "sba",
                "model_type": "SBA",
                "model_label": _natural_model_label("sba"),
                "p": np.nan,
                "d": np.nan,
                "q": np.nan,
                "P": np.nan,
                "D": np.nan,
                "Q": np.nan,
                "s": np.nan,
                "regressor_names": None,
                "regressor_details": None,
            })
            dfs.append(_attach_status(_apply_forecast_floor(sba_df), "ok"))
        except Exception as exc:
            print(f"  Failed SBA: {exc}")
            dfs.append(_build_na_rows(
                "sba",
                "SBA",
                _natural_model_label("sba"),
                f"Failed: {exc}",
                status="Failed",
            ))

    # With regressor (SARIMAX)
    if not allow_sarimax:
        reason = status_reasons.get("with_regressor", "N/A: SARIMAX disabled by history threshold.")
        reg_label = _natural_model_label("with_regressor", regressor_name, regressor_lag)
        dfs.append(_build_na_rows("with_regressor", "SARIMAX", reg_label, reason))
    else:
        X_train, X_future = _build_exog_frames(exog_series, forecast_index)
        if X_train is not None and X_future is not None:
            aligned = pd.concat([y, X_train], axis=1).dropna()
            if len(aligned) >= 5:
                y_train = aligned.iloc[:, 0]
                exog_train = aligned.iloc[:, 1:]
                try:
                    mean, ci, res = _fit_variant(
                        y_train=y_train,
                        order=sarima_order,
                        seasonal_order=seasonal_order,
                        forecast_index=forecast_index,
                        exog_train=exog_train,
                        exog_future=X_future,
                        return_result=True,
                    )
                    max_abs_param = _max_abs_param(res.params)
                    regressor_cols = list(exog_train.columns)
                    regressor_name_str = ", ".join(regressor_cols)
                    reg_label = _natural_model_label("with_regressor", regressor_name, regressor_lag)
                    sarimax_df = pd.DataFrame({
                        "forecast_month": forecast_index,
                        "forecast_value": mean.values,
                        "lower_ci": ci.iloc[:, 0].values,
                        "upper_ci": ci.iloc[:, 1].values,
                        "model_group": "with_regressor",
                        "model_type": "SARIMAX",
                        "model_label": reg_label,
                        "p": sarima_order[0],
                        "d": sarima_order[1],
                        "q": sarima_order[2],
                        "P": seasonal_order[0],
                        "D": seasonal_order[1],
                        "Q": seasonal_order[2],
                        "s": seasonal_order[3],
                        "regressor_names": [regressor_name_str] * len(mean),
                        "regressor_details": None,
                        "sarimax_max_abs_param": [max_abs_param] * len(mean),
                    })
                    dfs.append(_attach_status(_apply_forecast_floor(sarimax_df), "ok"))
                except Exception as exc:
                    print(f"  Failed regressor variant: {exc}")
                    reg_label = _natural_model_label("with_regressor", regressor_name, regressor_lag)
                    dfs.append(_build_na_rows(
                        "with_regressor",
                        "SARIMAX",
                        reg_label,
                        f"Failed: {exc}",
                        status="Failed",
                    ))
        else:
            reg_label = _natural_model_label("with_regressor", regressor_name, regressor_lag)
            reason = status_reasons.get("with_regressor", "N/A: missing future exog values.")
            dfs.append(_build_na_rows("with_regressor", "SARIMAX", reg_label, reason))

    # ML challenger (GradientBoostingRegressor)
    if allow_ml:
        if use_pipeline_ml:
            try:
                actuals_df = y.reset_index()
                actuals_df = actuals_df.rename(columns={COL_DATE: "Month", COL_ACTUALS: "Actuals"})
                actuals_df["Month"] = month_start(actuals_df["Month"])
                actuals_series = actuals_df.set_index("Month")["Actuals"].sort_index()

                training = build_feature_frame(
                    actuals_df,
                    pipeline_history if pipeline_history is not None else pd.DataFrame(),
                    FORECAST_HORIZON,
                    feature_mode or "quantity",
                    summary_df=summary_df,
                )
                if training.empty:
                    raise ValueError("No training rows after assembling pipeline features.")

                training["baseline_pred"] = np.nan
                for snapshot in sorted(training["snapshot_month"].dropna().unique()):
                    snapshot_rows = training["snapshot_month"] == snapshot
                    horizon = int(training.loc[snapshot_rows, "months_ahead"].max())
                    forecast = baseline_forecast_for_snapshot(actuals_series, snapshot, horizon)
                    if forecast is None:
                        continue
                    training.loc[snapshot_rows, "baseline_pred"] = training.loc[
                        snapshot_rows, "target_month"
                    ].map(forecast)
                training = training.dropna(subset=["baseline_pred"])
                if training.empty:
                    raise ValueError("No baseline predictions available for pipeline training.")

                future_frame = build_future_frame(
                    actuals_df,
                    pipeline_history if pipeline_history is not None else pd.DataFrame(),
                    feature_mode or "quantity",
                    summary_df=summary_df,
                )
                if future_frame.empty:
                    raise ValueError("No future rows after assembling pipeline features.")

                snapshot_month = pd.Timestamp(
                    pipeline_history["snapshot_month"].max()
                ) if pipeline_history is not None and not pipeline_history.empty else None
                if snapshot_month is None:
                    raise ValueError("No snapshot month available for pipeline forecast.")

                baseline_future = baseline_forecast_for_snapshot(
                    actuals_series=actuals_series,
                    snapshot_month=snapshot_month,
                    horizon=FORECAST_HORIZON,
                )
                if baseline_future is None:
                    raise ValueError("Baseline forecast unavailable for pipeline ML.")

                future_frame["baseline_pred"] = future_frame["target_month"].map(baseline_future)
                future_frame = future_frame.dropna(subset=["baseline_pred"])
                if future_frame.empty:
                    raise ValueError("No baseline predictions for future pipeline frame.")

                bundle = train_models(training)
                future_pred = predict_with_models(future_frame, bundle)
                future_pred = future_pred.set_index("target_month").sort_index()
                mean = future_pred.reindex(forecast_index)["final_pred"]

                ml_df = pd.DataFrame({
                    "forecast_month": forecast_index,
                    "forecast_value": mean.values,
                    "lower_ci": [np.nan] * len(forecast_index),
                    "upper_ci": [np.nan] * len(forecast_index),
                    "model_group": "ml_gbr_pipeline",
                    "model_type": "ML",
                    "model_label": _natural_model_label("ml_gbr_pipeline"),
                    "p": np.nan,
                    "d": np.nan,
                    "q": np.nan,
                    "P": np.nan,
                    "D": np.nan,
                    "Q": np.nan,
                    "s": np.nan,
                    "regressor_names": None,
                    "regressor_details": None,
                })
                dfs.append(_attach_status(_apply_forecast_floor(ml_df), "ok"))
            except Exception as exc:
                reason = status_reasons.get("ml_gbr_pipeline", f"Failed: {exc}")
                dfs.append(_build_na_rows(
                    "ml_gbr_pipeline",
                    "ML",
                    _natural_model_label("ml_gbr_pipeline"),
                    reason,
                    status="Failed",
                ))
        else:
            try:
                y_train = y.dropna()
                features = _build_ml_features(y_train)
                df_ml = pd.concat([features, y_train.rename("y")], axis=1).dropna()
                if len(df_ml) <= 5:
                    raise ValueError("Insufficient ML rows after dropping NaNs.")

                model = GradientBoostingRegressor(random_state=42)
                model.fit(df_ml.drop(columns=["y"]), df_ml["y"])
                feature_columns = list(df_ml.drop(columns=["y"]).columns)
                y_history = list(y_train.values)
                mean = _forecast_ml_recursive(
                    model=model,
                    y_history=y_history,
                    last_date=y_train.index.max(),
                    horizon=len(forecast_index),
                    feature_columns=feature_columns,
                )
                ml_df = pd.DataFrame({
                    "forecast_month": forecast_index,
                    "forecast_value": mean.values,
                    "lower_ci": [np.nan] * len(forecast_index),
                    "upper_ci": [np.nan] * len(forecast_index),
                    "model_group": "ml_gbr",
                    "model_type": "ML",
                    "model_label": _natural_model_label("ml_gbr"),
                    "p": np.nan,
                    "d": np.nan,
                    "q": np.nan,
                    "P": np.nan,
                    "D": np.nan,
                    "Q": np.nan,
                    "s": np.nan,
                    "regressor_names": None,
                    "regressor_details": None,
                })
                dfs.append(_attach_status(_apply_forecast_floor(ml_df), "ok"))
            except Exception as exc:
                reason = status_reasons.get("ml_gbr", f"Failed: {exc}")
                dfs.append(_build_na_rows(
                    "ml_gbr",
                    "ML",
                    _natural_model_label("ml_gbr"),
                    reason,
                    status="Failed",
                ))

    # Prophet challenger
    if allow_prophet:
        if not PROPHET_AVAILABLE:
            reason = status_reasons.get("prophet", "N/A: Prophet not installed.")
            dfs.append(_build_na_rows(
                "prophet",
                "PROPHET",
                _natural_model_label("prophet"),
                reason,
            ))
        else:
            try:
                y_train = _coerce_month_start_series(y)
                if len(y_train) < 24:
                    raise ValueError("Insufficient history (<24 months).")

                train_df = _prepare_prophet_df(y_train)
                model = Prophet(
                    yearly_seasonality=True,
                    weekly_seasonality=False,
                    daily_seasonality=False,
                    seasonality_mode="additive",
                    changepoint_prior_scale=0.05,
                )
                model.fit(train_df)
                future_df = pd.DataFrame({"ds": forecast_index})
                future_df["ds"] = pd.to_datetime(future_df["ds"]).dt.tz_localize(None)
                future_df["ds"] = future_df["ds"].dt.to_period("M").dt.to_timestamp()
                forecast = model.predict(future_df)
                mean = pd.Series(forecast["yhat"].values, index=forecast_index)

                prophet_df = pd.DataFrame({
                    "forecast_month": forecast_index,
                    "forecast_value": mean.values,
                    "lower_ci": [np.nan] * len(forecast_index),
                    "upper_ci": [np.nan] * len(forecast_index),
                    "model_group": "prophet",
                    "model_type": "PROPHET",
                    "model_label": _natural_model_label("prophet"),
                    "p": np.nan,
                    "d": np.nan,
                    "q": np.nan,
                    "P": np.nan,
                    "D": np.nan,
                    "Q": np.nan,
                    "s": np.nan,
                    "regressor_names": None,
                    "regressor_details": None,
                })
                dfs.append(_attach_status(_apply_forecast_floor(prophet_df), "ok"))
            except Exception as exc:
                reason = status_reasons.get("prophet", f"Failed: {exc}")
                dfs.append(_build_na_rows(
                    "prophet",
                    "PROPHET",
                    _natural_model_label("prophet"),
                    reason,
                    status="Failed",
                ))

    if not dfs:
        return pd.DataFrame()

    all_df = pd.concat(dfs, axis=0)
    all_df["product_id"] = product_id
    all_df["bu_id"] = bu_id
    all_df["run_id"] = str(run_id)
    all_df["training_start"] = y.index.min()
    all_df["training_end"] = y.index.max()
    all_df["horizon_months_ahead"] = all_df.groupby(["product_id", "model_group"]).cumcount() + 1

    # Ensure forecast_month is month-start timestamp
    all_df["forecast_month"] = pd.to_datetime(all_df["forecast_month"]).dt.to_period("M").dt.to_timestamp()
    return all_df


# ===========================
# POST-PROCESSING
# ===========================

def _apply_forecast_floor(df: pd.DataFrame, floor: float = FORECAST_FLOOR) -> pd.DataFrame:
    """Clip forecast point estimates and lower bounds at the given floor."""
    if df.empty:
        return df
    for col in ["forecast_value", "lower_ci"]:
        if col in df.columns:
            df[col] = df[col].clip(lower=floor)
    return df


def _selectable_ok_mask(df: pd.DataFrame) -> pd.Series:
    """
    Return rows that are safe for recommendation/output:
    model_status == ok and forecast_value is finite.
    """
    if df.empty:
        return pd.Series(False, index=df.index)
    if "model_status" not in df.columns or "forecast_value" not in df.columns:
        return pd.Series(False, index=df.index)
    values = pd.to_numeric(df["forecast_value"], errors="coerce")
    return (df["model_status"] == "ok") & values.notna() & np.isfinite(values)


def _max_abs_param(params: pd.Series) -> Optional[float]:
    if params is None or params.empty:
        return None
    params = params.drop(labels=[p for p in params.index if str(p).lower() == "sigma2"], errors="ignore")
    if params.empty:
        return None
    max_abs = float(np.max(np.abs(params.values)))
    if not np.isfinite(max_abs):
        return None
    return max_abs


def _attach_status(df: pd.DataFrame, status: str, reason: str = "") -> pd.DataFrame:
    if status == "ok":
        if "forecast_value" not in df.columns:
            raise ValueError("Missing forecast_value column for model marked ok.")
        values = pd.to_numeric(df["forecast_value"], errors="coerce")
        finite_mask = values.notna() & np.isfinite(values)
        if not bool(finite_mask.all()):
            bad_rows = int((~finite_mask).sum())
            raise ValueError(
                f"Non-finite forecast output detected for model marked ok ({bad_rows} row(s))."
            )
    df["model_status"] = status
    df["model_status_reason"] = reason
    return df


def _blend_description(top_families_raw: Optional[str]) -> str:
    if not top_families_raw:
        return "Weighted blend of the best-performing models based on recent accuracy."
    families = [fam.strip() for fam in str(top_families_raw).split(",") if fam.strip()]
    if not families:
        return "Weighted blend of the best-performing models based on recent accuracy."
    if len(families) == 1:
        snippet = FAMILY_STORY_SNIPPETS.get(families[0], "their strengths")
        return f"Weighted blend leaning toward {families[0]}; balances {snippet} based on recent accuracy."
    first, second = families[0], families[1]
    snippet_first = FAMILY_STORY_SNIPPETS.get(first, "their strengths")
    snippet_second = FAMILY_STORY_SNIPPETS.get(second, "their strengths")
    return (
        f"Weighted blend leaning toward {first} and {second}; "
        f"balances {snippet_first} and {snippet_second} based on recent accuracy."
    )


def _build_forecast_description(row: pd.Series) -> str:
    model_group = row.get("model_group")
    if model_group == BLEND_MODEL_NAME:
        return _blend_description(row.get("blend_top_families"))
    return MODEL_DESCRIPTIONS.get(model_group, "")


def _apply_sarimax_penalty(weights: Dict[str, float], penalty: float) -> Dict[str, float]:
    if not weights:
        return weights
    if penalty >= 1.0 or penalty <= 0.0:
        return weights
    adj = dict(weights)
    if "SARIMAX" in adj:
        adj["SARIMAX"] = adj["SARIMAX"] * penalty
    total = sum(adj.values())
    if total <= BLEND_EPS:
        return weights
    return {k: v / total for k, v in adj.items()}


def _blend_forecast_bounds(y_history: pd.Series) -> Tuple[float, float]:
    """Derive plausible blend bounds from recent history for outlier filtering."""
    y_clean = pd.Series(y_history).dropna().astype(float)
    if y_clean.empty:
        return 0.0, np.inf

    ref = _ets_reference_scale(y_clean)
    upper = max(ref * BLEND_MAX_SCALE_MULTIPLIER, 1.0)
    lower = 0.0
    if _series_is_nonnegative(y_clean):
        recent = y_clean.tail(24)
        if not recent.empty:
            zero_share = float((recent <= ETS_STABILITY_EPS).mean())
            if ref >= 10.0 and zero_share <= BLEND_STABLE_ZERO_SHARE_MAX:
                lower = max(0.0, ref * BLEND_MIN_SCALE_MULTIPLIER)
    return lower, upper


SEASONAL_BOUND_UPPER_MULTIPLIER = 4.0
SEASONAL_BOUND_LOWER_MULTIPLIER = 0.25
SEASONAL_BOUND_MIN_OBS = 2


def _seasonal_blend_bounds(
    y_history: pd.Series,
    forecast_month: pd.Timestamp,
    legacy_bounds: Tuple[float, float],
) -> Tuple[float, float]:
    """Tighten legacy bounds per horizon using same-calendar-month actuals.

    Only narrows (never widens) the legacy band, and only when at least
    SEASONAL_BOUND_MIN_OBS same-month observations exist. Lower bound is only
    raised when the legacy screen already deemed the series stable (lower>0).
    """
    legacy_lower, legacy_upper = legacy_bounds
    y_clean = pd.Series(y_history).dropna().astype(float)
    if y_clean.empty or not _series_is_nonnegative(y_clean):
        return legacy_bounds
    try:
        month_num = pd.Timestamp(forecast_month).month
    except Exception:
        return legacy_bounds
    idx = pd.to_datetime(y_clean.index, errors="coerce")
    same_month = y_clean[idx.month == month_num].tail(3)
    if len(same_month) < SEASONAL_BOUND_MIN_OBS:
        return legacy_bounds
    upper = min(legacy_upper, max(float(same_month.max()) * SEASONAL_BOUND_UPPER_MULTIPLIER, 1.0))
    lower = legacy_lower
    if legacy_lower > 0:
        lower = max(legacy_lower, float(same_month.min()) * SEASONAL_BOUND_LOWER_MULTIPLIER)
    if lower > upper:
        return legacy_bounds
    return lower, upper


def _seasonal_anchor(y_history: pd.Series, forecast_month, fallback_window: int = 12) -> Optional[float]:
    """Anchor level for long-horizon damping: mean of same-calendar-month actuals
    (up to last 3 occurrences), else the trailing-12 mean."""
    y_clean = pd.Series(y_history).dropna().astype(float)
    if y_clean.empty:
        return None
    try:
        month_num = pd.Timestamp(forecast_month).month
        idx = pd.to_datetime(y_clean.index, errors="coerce")
        same_month = y_clean[idx.month == month_num].tail(3)
        if not same_month.empty:
            return float(same_month.mean())
    except Exception:
        pass
    tail = y_clean.tail(fallback_window)
    if tail.empty:
        return None
    return float(tail.mean())


def _forward_vetoed_families(
    fc_ok: pd.DataFrame,
    y_history: pd.Series,
) -> Dict[str, str]:
    """Screen each family's full forward PATH (not per-point) against history.

    Returns {family: reason} for vetoed families. If EVERY family would be
    vetoed, returns {} (fail open) so the SKU never loses its blend entirely.
    """
    vetoed: Dict[str, str] = {}
    families = sorted(fc_ok["family"].unique())
    for family in families:
        fam_df = fc_ok[fc_ok["family"] == family].sort_values("horizon")
        path = pd.to_numeric(fam_df["forecast_value"], errors="coerce").tolist()
        is_vetoed, reason = evaluate_forward_path(path, y_history)
        if is_vetoed:
            vetoed[family] = reason
    if vetoed and len(vetoed) >= len(families):
        return {}
    return vetoed


def _build_blended_softmax_forecast(
    fc_df: pd.DataFrame,
    product_id: str,
    bu_id: str,
    y_history: pd.Series,
    weights_by_horizon: Dict[int, Dict[str, float]],
    overall_weights: Dict[str, float],
    weight_rows_holdout: List[dict],
    sarimax_penalty: float = 1.0,
    bounds_mode: str = "legacy",
    tau_label: float = BLEND_SOFTMAX_TAU,
    forward_veto: bool = False,
    longh_damping: float = BLEND_LONGH_DAMPING_DEFAULT,
) -> Tuple[pd.DataFrame, List[dict], Dict[str, str]]:
    if fc_df.empty:
        return pd.DataFrame(), [], {}

    family_by_group = {
        "baseline_sarima": "SARIMA",
        "with_regressor": "SARIMAX",
        "baseline_ets": "ETS",
        "sba": "SBA",
        "prophet": "PROPHET",
        "ml_gbr": "ML",
        "ml_gbr_pipeline": "ML",
    }
    fc_ok = fc_df[fc_df["model_status"] == "ok"].copy()
    fc_ok = fc_ok[fc_ok["model_group"].isin(family_by_group)]
    if fc_ok.empty:
        return pd.DataFrame(), [], {}

    fc_ok["family"] = fc_ok["model_group"].map(family_by_group)
    fc_ok["horizon"] = fc_ok["horizon_months_ahead"].astype(int)

    forecast_map = {}
    for (family, horizon), group in fc_ok.groupby(["family", "horizon"]):
        forecast_map[(family, horizon)] = float(group["forecast_value"].iloc[0])

    weight_rows = list(weight_rows_holdout)
    wape_lookup = {
        (int(row["Horizon"]), row["Model_Family"]): row.get("WAPE", np.nan)
        for row in weight_rows_holdout
        if "Horizon" in row and "Model_Family" in row
    }
    existing_keys = set(wape_lookup.keys())

    vetoed_families: Dict[str, str] = {}
    if forward_veto:
        vetoed_families = _forward_vetoed_families(fc_ok, y_history)
        for family, reason in vetoed_families.items():
            weight_rows.append({
                COL_PRODUCT: product_id,
                COL_DIVISION: bu_id,
                "Horizon": 0,
                "Model_Family": family,
                "WAPE": np.nan,
                "Weight": 0.0,
                "Tau": tau_label,
                "Weight_Source": f"forward_veto:{reason}",
            })

    blended_rows = []
    horizons = sorted(fc_ok["horizon"].unique())
    families = sorted(f for f in fc_ok["family"].unique() if f not in vetoed_families)
    if not families:
        families = sorted(fc_ok["family"].unique())
        vetoed_families = {}
    legacy_bounds = _blend_forecast_bounds(y_history)
    last_holdout_horizon = max(weights_by_horizon) if weights_by_horizon else None
    for horizon in horizons:
        weights = weights_by_horizon.get(horizon)
        source = "holdout_horizon"
        if (not weights and last_holdout_horizon is not None
                and horizon > max(last_holdout_horizon, FORECAST_HORIZON_DEFAULT)):
            # Only past the production horizon (--forecast-horizon > 12): keep the longest-horizon weights
            # so the blend does not jump to the all-horizon mix at h13 and step the forecast level. Inside
            # h1-12 a short holdout window keeps the legacy overall-weight fallback (production unchanged).
            weights = weights_by_horizon[last_holdout_horizon]
            source = "holdout_last_horizon"
        if not weights:
            weights = overall_weights
            source = "holdout_overall"
        if not weights:
            equal = 1.0 / len(families) if families else 0.0
            weights = {family: equal for family in families}
            source = "equal_fallback"

        weights = _apply_sarimax_penalty(weights, sarimax_penalty)
        if not weights:
            continue

        lower_bound, upper_bound = legacy_bounds
        if bounds_mode == "seasonal":
            horizon_month = fc_ok.loc[fc_ok["horizon"] == horizon, "forecast_month"].iloc[0]
            lower_bound, upper_bound = _seasonal_blend_bounds(y_history, horizon_month, legacy_bounds)

        available: List[Tuple[str, float, float]] = []
        for family, weight in weights.items():
            if family in vetoed_families:
                continue
            fc_val = forecast_map.get((family, horizon))
            if fc_val is None or not np.isfinite(fc_val):
                continue
            if not np.isfinite(weight) or weight < 0:
                continue
            if fc_val < lower_bound or fc_val > upper_bound:
                continue
            available.append((family, float(weight), float(fc_val)))

        if not available and vetoed_families:
            # Veto + bounds emptied this horizon. Relax the veto here rather
            # than dropping the month (a skipped month silently renumbers the
            # remaining horizons via cumcount downstream).
            for family, weight in weights.items():
                if family not in vetoed_families:
                    continue
                fc_val = forecast_map.get((family, horizon))
                if fc_val is None or not np.isfinite(fc_val):
                    continue
                if not np.isfinite(weight) or weight < 0:
                    continue
                if fc_val < lower_bound or fc_val > upper_bound:
                    continue
                available.append((family, float(weight), float(fc_val)))
            if available:
                weight_rows.append({
                    COL_PRODUCT: product_id,
                    COL_DIVISION: bu_id,
                    "Horizon": horizon,
                    "Model_Family": "ALL",
                    "WAPE": np.nan,
                    "Weight": 1.0,
                    "Tau": tau_label,
                    "Weight_Source": "forward_veto_horizon_fallback",
                })

        if not available:
            continue

        avail_weight_sum = float(sum(weight for _, weight, _ in available))
        if avail_weight_sum > 0:
            normalized = [(family, weight / avail_weight_sum, fc_val) for family, weight, fc_val in available]
        else:
            equal = 1.0 / len(available)
            normalized = [(family, equal, fc_val) for family, _, fc_val in available]

        weight_items = sorted(((family, weight) for family, weight, _ in normalized), key=lambda item: (-item[1], item[0]))
        top_families = [family for family, _ in weight_items[:2]]
        total = 0.0
        for family, weight, fc_val in normalized:
            total += weight * fc_val
            key = (horizon, family)
            if source != "holdout_horizon" or key not in existing_keys:
                weight_rows.append({
                    COL_PRODUCT: product_id,
                    COL_DIVISION: bu_id,
                    "Horizon": horizon,
                    "Model_Family": family,
                    "WAPE": wape_lookup.get(key, np.nan),
                    "Weight": weight,
                    "Tau": tau_label,
                    "Weight_Source": source,
                })
        if longh_damping > 0.0 and horizon >= BLEND_LONGH_START:
            horizon_month = fc_ok.loc[fc_ok["horizon"] == horizon, "forecast_month"].iloc[0]
            anchor = _seasonal_anchor(y_history, horizon_month)
            if anchor is not None and np.isfinite(anchor):
                total = (1.0 - longh_damping) * total + longh_damping * anchor
        blended_rows.append({
            "forecast_month": fc_ok.loc[fc_ok["horizon"] == horizon, "forecast_month"].iloc[0],
            "forecast_value": total,
            "lower_ci": np.nan,
            "upper_ci": np.nan,
            "model_group": BLEND_MODEL_NAME,
            "model_type": "BLEND",
            "model_label": _natural_model_label(BLEND_MODEL_NAME),
            "blend_top_families": ", ".join(top_families),
            "p": np.nan,
            "d": np.nan,
            "q": np.nan,
            "P": np.nan,
            "D": np.nan,
            "Q": np.nan,
            "s": np.nan,
            "regressor_names": None,
            "regressor_details": None,
        })

    # Fallback: if holdout weights did not match any available family,
    # build equal-weight blend from whatever families ARE present in fc_ok.
    if not blended_rows and families:
        for horizon in horizons:
            avail = []
            for family in families:
                fc_val = forecast_map.get((family, horizon))
                if fc_val is not None and np.isfinite(fc_val):
                    avail.append((family, fc_val))
            if not avail:
                continue
            equal_w = 1.0 / len(avail)
            total = sum(equal_w * v for _, v in avail)
            top_families_fb = [f for f, _ in avail[:2]]
            blended_rows.append({
                "forecast_month": fc_ok.loc[fc_ok["horizon"] == horizon, "forecast_month"].iloc[0],
                "forecast_value": total,
                "lower_ci": np.nan,
                "upper_ci": np.nan,
                "model_group": BLEND_MODEL_NAME,
                "model_type": "BLEND",
                "model_label": _natural_model_label(BLEND_MODEL_NAME),
                "blend_top_families": ", ".join(top_families_fb),
                "p": np.nan, "d": np.nan, "q": np.nan,
                "P": np.nan, "D": np.nan, "Q": np.nan, "s": np.nan,
                "regressor_names": None,
                "regressor_details": None,
            })
            weight_rows.append({
                COL_PRODUCT: product_id,
                COL_DIVISION: bu_id,
                "Horizon": horizon,
                "Model_Family": "EQUAL_FALLBACK",
                "WAPE": np.nan,
                "Weight": 1.0,
                "Tau": BLEND_SOFTMAX_TAU,
                "Weight_Source": "equal_fallback_no_holdout_match",
            })

    blended_df = pd.DataFrame(blended_rows)
    if blended_df.empty:
        return pd.DataFrame(), weight_rows, vetoed_families

    blended_df["product_id"] = product_id
    blended_df["bu_id"] = bu_id
    blended_df["run_id"] = fc_df["run_id"].iloc[0]
    blended_df["training_start"] = fc_df["training_start"].iloc[0]
    blended_df["training_end"] = fc_df["training_end"].iloc[0]
    blended_df["horizon_months_ahead"] = (
        blended_df.groupby(["product_id", "model_group"]).cumcount() + 1
    )
    blended_df = _attach_status(_apply_forecast_floor(blended_df), "ok")
    return blended_df, weight_rows, vetoed_families


# ===========================
# MAIN
# ===========================

def _print_total_runtime(start_time: float) -> None:
    """Print elapsed runtime in seconds and minutes."""
    elapsed = time.perf_counter() - start_time
    minutes = elapsed / 60.0
    print(f"Total runtime: {elapsed:,.2f} seconds ({minutes:,.2f} minutes)")


def _resolve_max_workers(max_workers: Optional[int], sku_count: int, total_rows: int) -> int:
    if sku_count <= 1:
        return 1
    cpu = os.cpu_count() or 2
    auto_cap = max(1, min(cpu // 2, 6))
    if total_rows > 300_000:
        auto_cap = min(auto_cap, 3)
    requested = auto_cap if max_workers is None else max_workers
    if requested < 1:
        raise ValueError("--max-workers must be >= 1")
    return max(1, min(requested, sku_count))


def _count_training_history_months(actuals: pd.Series) -> int:
    values = pd.to_numeric(pd.Series(actuals), errors="coerce").dropna()
    return int((values != 0).sum())


def _transition_blended_pairs(transition_report: dict) -> set[tuple[str, str]]:
    pairs: set[tuple[str, str]] = set()
    for row in transition_report.get("blend_log", []) if transition_report else []:
        if int(row.get("months_blended") or 0) <= 0:
            continue
        product = row.get("new_group_key") or row.get("new_product")
        bu = row.get("new_bu")
        if product and bu:
            pairs.add((normalize_code(product), normalize_code(bu)))
    return pairs


def _training_history_source(
    product: str,
    division: str,
    transition_blended_pairs: set[tuple[str, str]],
) -> str:
    if (normalize_code(product), normalize_code(division)) in transition_blended_pairs:
        return "transition_blended_history"
    return "own_history"


def _run_sku_forecast_task(task: dict) -> dict:
    _apply_forecast_horizon(task.get("forecast_horizon", FORECAST_HORIZON_DEFAULT))
    prod = task["prod"]
    div = task["div"]
    idx = task["idx"]
    total_skus = task["total_skus"]
    choice = task["choice"]
    order = task["order"]
    seasonal_order = task["seasonal_order"]
    df_sku = task["df_sku"]
    summary_product = task["summary_product"]
    pipeline_history = task["pipeline_history"]
    feature_mode = task["feature_mode"]
    pipeline_reason = task["pipeline_reason"]
    holdout_ts_all = task["holdout_ts_all"]
    output_run_id = task["output_run_id"]
    enable_ml = bool(task.get("enable_ml", ENABLE_ML_CHALLENGER))
    enable_prophet = bool(task.get("enable_prophet", ENABLE_PROPHET_CHALLENGER))
    training_history_months = task.get("training_history_months")
    training_history_source = task.get("training_history_source") or "own_history"
    blend_config = task.get("blend_config") or {}
    blend_tau = float(blend_config.get("tau", BLEND_SOFTMAX_TAU))
    blend_weight_mode = str(blend_config.get("weight_mode", "horizon"))
    blend_bounds_mode = str(blend_config.get("bounds_mode", "legacy"))
    blend_forward_veto = str(blend_config.get("forward_veto", "off")) == "on"
    blend_weight_shrinkage = float(blend_config.get("weight_shrinkage", BLEND_WEIGHT_SHRINKAGE_DEFAULT))
    blend_weight_floor = float(blend_config.get("weight_floor", BLEND_WEIGHT_FLOOR_DEFAULT))
    blend_weight_cap = float(blend_config.get("weight_cap", BLEND_WEIGHT_CAP_DEFAULT))
    bias_corrector_on = str(blend_config.get("bias_corrector", "off")) == "on"
    blend_longh_damping = float(blend_config.get("longh_damping", BLEND_LONGH_DAMPING_DEFAULT))

    df_features = engineer_regressors(df_sku)
    y = df_features[COL_ACTUALS].astype(float)
    last_actual_dt = y.dropna().index.max()
    if pd.isna(last_actual_dt):
        return {"idx": idx, "prod": prod, "div": div, "status": "skip", "message": "Skipping: no actuals available."}

    y_nonnull = y.dropna()
    history_months = len(y_nonnull)
    nonzero_mask = y_nonnull != 0
    first_nonzero_dt = y_nonnull[nonzero_mask].index.min() if nonzero_mask.any() else None
    if first_nonzero_dt is not None:
        months_since_first_nonzero = (
            last_actual_dt.to_period("M") - first_nonzero_dt.to_period("M")
        ).n
    else:
        months_since_first_nonzero = -1
    allow_sarima = history_months >= 12 and months_since_first_nonzero >= 11
    allow_sarimax = history_months >= 36 and allow_sarima
    allow_ets = True
    allow_ets_seasonal = history_months >= 24

    freq = y.index.freq or pd.infer_freq(y.index)
    if freq is None:
        freq = "MS"
    freq = to_offset(freq)
    forecast_index = pd.date_range(start=last_actual_dt + freq, periods=FORECAST_HORIZON, freq=freq)

    reg_name = choice.get("reg_name")
    reg_lag = choice.get("reg_lag")
    exog_series = get_exog_series(df_features, reg_name, reg_lag)
    if allow_sarimax and exog_series is None:
        reg_name, reg_lag, exog_series = select_default_regressor(df_features)
    if not allow_sarimax:
        exog_series = None

    status_reasons = {}
    if not allow_sarima:
        status_reasons["baseline_sarima"] = (
            "N/A: history <12 months or first non-zero actual is <12 months ago."
        )
    if not allow_sarimax:
        if history_months < 36:
            status_reasons["with_regressor"] = "N/A: history <36 months; SARIMAX disabled."
        else:
            status_reasons["with_regressor"] = "N/A: SARIMA prerequisites not met."
    elif exog_series is None:
        status_reasons["with_regressor"] = "N/A: no regressor selected or exog unavailable."

    allow_ml = enable_ml
    use_pipeline_ml = False
    if not allow_ml:
        status_reasons["ml_gbr"] = "N/A: ML challenger disabled."
        status_reasons["ml_gbr_pipeline"] = "N/A: ML challenger disabled."
    else:
        local_pipeline_reason = pipeline_reason
        if summary_product.empty and not local_pipeline_reason:
            local_pipeline_reason = "No summary data for product/BU."
        if pipeline_history.empty and not local_pipeline_reason:
            local_pipeline_reason = "No pipeline history rows."
        if local_pipeline_reason:
            status_reasons["ml_gbr_pipeline"] = local_pipeline_reason
        if feature_mode is not None and not local_pipeline_reason:
            use_pipeline_ml = True
        else:
            status_reasons.setdefault("ml_gbr", "Using legacy ML (no pipeline data).")

    allow_prophet = enable_prophet and PROPHET_AVAILABLE
    if not enable_prophet:
        status_reasons["prophet"] = "N/A: Prophet challenger disabled."
    elif not PROPHET_AVAILABLE:
        status_reasons["prophet"] = "N/A: Prophet not installed."

    fc_df = generate_forecast_variants(
        y=y,
        product_id=prod,
        bu_id=div,
        sarima_order=order,
        seasonal_order=seasonal_order,
        forecast_index=forecast_index,
        exog_series=exog_series,
        regressor_name=reg_name,
        regressor_lag=reg_lag,
        pipeline_history=pipeline_history,
        feature_mode=feature_mode,
        summary_df=summary_product,
        use_pipeline_ml=use_pipeline_ml,
        allow_sarima=allow_sarima,
        allow_sarimax=allow_sarimax,
        allow_ets=allow_ets,
        allow_ets_seasonal=allow_ets_seasonal,
        allow_ml=allow_ml,
        allow_prophet=allow_prophet,
        status_reasons=status_reasons,
        run_id=output_run_id,
    )
    if fc_df.empty:
        return {"idx": idx, "prod": prod, "div": div, "status": "skip", "message": "No forecasts generated for this SKU (all variants failed)."}

    weights_by_horizon, overall_weights, weight_rows = _compute_holdout_weights(
        holdout_ts_all,
        prod,
        div,
        tau=blend_tau,
        weight_mode=blend_weight_mode,
        weight_shrinkage=blend_weight_shrinkage,
        weight_floor=blend_weight_floor,
        weight_cap=blend_weight_cap,
    )
    weight_rows_used = []
    if weights_by_horizon or overall_weights:
        sarimax_max_abs = None
        if "sarimax_max_abs_param" in fc_df.columns:
            sarimax_vals = fc_df.loc[
                fc_df["model_type"] == "SARIMAX", "sarimax_max_abs_param"
            ].dropna()
            if not sarimax_vals.empty:
                sarimax_max_abs = float(sarimax_vals.max())
        if sarimax_max_abs and np.isfinite(sarimax_max_abs) and sarimax_max_abs > 0:
            sarimax_penalty = min(1.0, BLEND_PARAM_CAP / sarimax_max_abs)
        else:
            sarimax_penalty = 1.0
        blended_df, weight_rows_used, blend_vetoed_families = _build_blended_softmax_forecast(
            fc_df,
            prod,
            div,
            y,
            weights_by_horizon,
            overall_weights,
            weight_rows,
            sarimax_penalty=sarimax_penalty,
            bounds_mode=blend_bounds_mode,
            tau_label=blend_tau,
            forward_veto=blend_forward_veto,
            longh_damping=blend_longh_damping,
        )
        if not blended_df.empty and bias_corrector_on:
            # Reconstruct the holdout blend WITHOUT vetoed families so the
            # corrector measures the same blend that gets published.
            blend_holdout = _blend_holdout_history(
                holdout_ts_all, prod, div, weights_by_horizon, overall_weights,
                excluded_families=blend_vetoed_families,
            )
            corrector_factor, corrector_reason = _bias_corrector_factor(blend_holdout)
            if corrector_factor != 1.0:
                blended_df["forecast_value"] = (
                    pd.to_numeric(blended_df["forecast_value"], errors="coerce") * corrector_factor
                )
                blended_df["bias_corrector_factor"] = corrector_factor
                weight_rows_used.append({
                    COL_PRODUCT: prod,
                    COL_DIVISION: div,
                    "Horizon": 0,
                    "Model_Family": "BIAS_CORRECTOR",
                    "WAPE": np.nan,
                    "Weight": corrector_factor,
                    "Tau": blend_tau,
                    "Weight_Source": f"bias_corrector:{corrector_reason}",
                })
        if not blended_df.empty:
            fc_df = pd.concat([fc_df, blended_df], ignore_index=True)

    recommended_group = _model_group_from_choice(choice)
    recommended_vetoed = _forward_vetoed_model_groups(fc_df, y) if blend_forward_veto else {}
    if recommended_group and recommended_group in recommended_vetoed:
        print(
            f"[forward-veto] {prod}/{div}: recommended group '{recommended_group}' "
            f"path vetoed ({recommended_vetoed[recommended_group]}); falling back."
        )
    fc_df = _apply_recommended_model_flags(fc_df, recommended_group, vetoed_groups=recommended_vetoed)
    fallback_used = None
    if recommended_group:
        preferred_selected = (
            (fc_df["model_group"] == recommended_group) & (fc_df["recommended_model"])
        ).any()
        if not preferred_selected:
            fallback_groups = fc_df.loc[fc_df["recommended_model"], "model_group"].unique()
            fallback_used = fallback_groups[0] if len(fallback_groups) > 0 else None
            selectable_groups = sorted(
                fc_df.loc[_selectable_ok_mask(fc_df), "model_group"].dropna().astype(str).unique()
            )
            if fallback_used is None:
                return {
                    "idx": idx,
                    "prod": prod,
                    "div": div,
                    "status": "error",
                    "message": (
                        f"Preferred model group '{recommended_group}' failed validation and no fallback available. "
                        f"Selectable groups: {selectable_groups}"
                    ),
                }
    status_msg = f"Generated {fc_df['model_group'].nunique()} model variants."
    if fallback_used:
        status_msg = (
            f"Preferred group '{recommended_group}' unavailable; fell back to '{fallback_used}'. "
            f"Generated {fc_df['model_group'].nunique()} model variants."
        )
    fc_df["training_history_months"] = training_history_months
    fc_df["training_history_source"] = training_history_source
    return {
        "idx": idx,
        "prod": prod,
        "div": div,
        "status": "ok",
        "message": status_msg,
        "fc_df": fc_df,
        "weight_rows": weight_rows_used,
        "vetoed_groups": recommended_vetoed,
        "total_skus": total_skus,
    }


def main():
    start_time = time.perf_counter()
    args = _parse_args()
    # Tolerate hand-built Namespaces (tests, callers) that predate these flags.
    args.input_model_run_id = getattr(args, "input_model_run_id", None)
    args.as_of_month = getattr(args, "as_of_month", None)
    forecast_horizon = _apply_forecast_horizon(getattr(args, "forecast_horizon", FORECAST_HORIZON_DEFAULT))
    if forecast_horizon != FORECAST_HORIZON_DEFAULT:
        print(f"Forecast horizon override: {forecast_horizon} months (default {FORECAST_HORIZON_DEFAULT}).")
    blend_config = {
        "tau": float(getattr(args, "blend_tau", BLEND_SOFTMAX_TAU) or BLEND_SOFTMAX_TAU),
        "weight_mode": str(getattr(args, "blend_weight_mode", "horizon") or "horizon"),
        "bounds_mode": str(getattr(args, "blend_bounds", "legacy") or "legacy"),
        "forward_veto": str(getattr(args, "forward_veto", "off") or "off"),
        "weight_shrinkage": float(getattr(args, "blend_weight_shrinkage", BLEND_WEIGHT_SHRINKAGE_DEFAULT) or 0.0),
        "weight_floor": float(getattr(args, "blend_weight_floor", BLEND_WEIGHT_FLOOR_DEFAULT) or 0.0),
        "weight_cap": float(getattr(args, "blend_weight_cap", BLEND_WEIGHT_CAP_DEFAULT) or 1.0),
        "bias_corrector": str(getattr(args, "bias_corrector", "off") or "off"),
        "longh_damping": float(getattr(args, "blend_longh_damping", BLEND_LONGH_DAMPING_DEFAULT) or 0.0),
    }
    if (
        blend_config["tau"] != BLEND_SOFTMAX_TAU
        or blend_config["weight_mode"] != "horizon"
        or blend_config["bounds_mode"] != "legacy"
        or blend_config["forward_veto"] != "off"
        or blend_config["weight_shrinkage"] != 0.0
        or blend_config["weight_floor"] != 0.0
        or blend_config["weight_cap"] != 1.0
        or blend_config["bias_corrector"] != "off"
        or blend_config["longh_damping"] != 0.0
    ):
        print(
            "Blend config override: "
            f"tau={blend_config['tau']}, weight_mode={blend_config['weight_mode']}, "
            f"bounds={blend_config['bounds_mode']}, forward_veto={blend_config['forward_veto']}, "
            f"shrinkage={blend_config['weight_shrinkage']}, floor={blend_config['weight_floor']}, "
            f"cap={blend_config['weight_cap']}, bias_corrector={blend_config['bias_corrector']}, "
            f"longh_damping={blend_config['longh_damping']}"
        )
    if args.model_summary_file and not Path(args.model_summary_file).exists():
        raise FileNotFoundError(f"--model-summary-file not found: {args.model_summary_file}")
    fallback_policy = validate_fallback_policy(args.data_source, args.fallback_policy)
    allow_auto_fallback = allows_implicit_excel_fallback(args.data_source, fallback_policy)
    enable_ml = ENABLE_ML_CHALLENGER and (not args.disable_ml)
    enable_prophet = ENABLE_PROPHET_CHALLENGER and (not args.disable_prophet)
    run_dir = create_run_dir("run_forecasts")
    output_run_id = args.model_run_id or generate_run_id()
    input_file = None
    summary_file = None
    order_file = None
    product_catalog_file = None
    notes_file = None
    catalog = pd.DataFrame()
    pipeline_all = pd.DataFrame()
    sf_reference = pd.DataFrame()
    if args.data_source in {"excel", "auto"}:
        input_file = resolve_input_file("all_products_actuals_and_bookings.xlsx")
        summary_file = resolve_input_file("multi_sku_engine.xlsx")
        order_file = resolve_input_file("order_search_summary.xlsx")
        product_catalog_file = resolve_input_file("product_catalog_master.xlsx")
        notes_file = resolve_optional_input_file("sarima_order_overrides.xlsx")
    sku_filter = _parse_sku_pairs(args.sku_pairs)
    sql_conn = None
    sql_run_id = None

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
    preflight_checks = []
    if args.data_source in {"excel", "auto"}:
        actuals_candidate = resolve_optional_input_file("all_products_actuals_and_bookings.xlsx") or INPUT_FILE
        summary_candidate = Path(args.model_summary_file) if args.model_summary_file else (
            resolve_optional_input_file("multi_sku_engine.xlsx") or SUMMARY_FILE
        )
        order_candidate = resolve_optional_input_file("order_search_summary.xlsx") or ORDER_FILE
        catalog_candidate = resolve_optional_input_file("product_catalog_master.xlsx") or PRODUCT_CATALOG_PATH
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
                        name="model_summary_workbook",
                        path=summary_candidate,
                        required=(args.data_source == "excel" and str(summary_candidate).lower().endswith(".xlsx")),
                        sheet="Model_Summary" if str(summary_candidate).lower().endswith(".xlsx") else None,
                        required_columns=[COL_PRODUCT, COL_DIVISION, "Chosen_Model"] if str(summary_candidate).lower().endswith(".xlsx") else [],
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
                        name="order_override_optional",
                        path=notes_candidate,
                        required=False,
                    ),
                ]
            )
        )

    if args.data_source in {"sql", "auto"}:
        sql_required = not allow_auto_fallback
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
                            table="dbo.fact_holdout_forecast_actuals",
                            required_columns=["run_id", "product_code", "bu_code", "model", "forecast_date", "actual", "forecast"],
                            required=sql_required,
                        ),
                        SqlDependency(
                            table="dbo.fact_model_summary",
                            required_columns=["run_id", "product_code", "bu_code", "chosen_model"],
                            required=sql_required and (not args.model_summary_file),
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
                            table="dbo.fact_recommended_model_summary",
                            required_columns=["run_id", "product_code", "bu_code", "recommended_model"],
                            required=False,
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
                sql_conn = None

    write_preflight_artifact(
        run_dir=run_dir,
        stage_name="run_forecasts",
        data_source=args.data_source,
        fallback_policy=fallback_policy,
        checks=preflight_checks,
        contract_schema_version=CONTRACT_SCHEMA_VERSION,
    )
    print(f"Wrote preflight artifact: {run_dir / 'preflight.json'}")
    if not required_preflight_passed(preflight_checks):
        raise RuntimeError(f"Preflight failed for run_forecasts. See {run_dir / 'preflight.json'}")

    summary_full = pd.DataFrame()
    source_used = None
    if args.data_source in {"auto", "sql"}:
        try:
            sql_conn = _connect_sql(args.server, args.database, args.driver)
            sql_run_id = _resolve_sql_run_id(sql_conn, args.input_model_run_id or args.model_run_id)
            print(f"Using SQL run_id={sql_run_id}")
            df_all, summary_full = _load_sql_actuals_and_summary(
                sql_conn,
                include_salesforce=(not args.disable_salesforce),
                as_of_month=args.as_of_month,
            )
            holdout_ts_all = _load_holdout_ts_sql(sql_conn, sql_run_id)
            if args.model_summary_file:
                model_choices = load_model_choices(args.model_summary_file)
            else:
                model_choices = load_model_choices_sql(sql_conn, sql_run_id)
            orders_map = load_orders_map_sql(
                sql_conn,
                sql_run_id,
                overrides_path=notes_file,
                apply_overrides=not getattr(args, "ignore_manual_overrides", False),
            )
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
                sql_conn = None

    if source_used is None:
        if args.data_source == "auto" and not allow_auto_fallback:
            raise RuntimeError(
                "SQL input load did not succeed and fallback policy does not allow implicit Excel fallback."
            )
        df_all = pd.read_excel(input_file)
        if not args.disable_salesforce:
            if SUMMARY_PATH.exists():
                summary_full = load_summary_report(SUMMARY_PATH)
                df_all = merge_summary_regressors(df_all, summary_full)
            else:
                warn_log(f"[WARN] Summary file not found: {SUMMARY_PATH}")
        holdout_ts_all = _load_holdout_ts()
        if args.model_summary_file:
            model_choices = load_model_choices(args.model_summary_file)
        else:
            model_choices = load_model_choices(summary_file)
        orders_map = load_orders_map(
            order_file,
            overrides_path=notes_file,
            apply_overrides=not getattr(args, "ignore_manual_overrides", False),
        )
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

    df_all = aggregate_monthly_duplicates(df_all)
    df_all = validate_dataframe_contract(
        df_all,
        FORECAST_INPUT_CONTRACT,
        source_name=f"{source_used}_actuals",
    )
    if getattr(args, "mask_stale_bookings", False):
        df_all = mask_stale_bookings(df_all)
    transition_metrics = {}
    transition_blended_pairs: set[tuple[str, str]] = set()
    if source_used == "sql":
        trans_conn = None
        try:
            trans_conn = _connect_sql(args.server, args.database, args.driver)
            df_all, transition_report = apply_product_transitions(df_all, trans_conn, sql_run_id)
            transition_blended_pairs = _transition_blended_pairs(transition_report)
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
    blend_weight_rows_all = []
    vetoed_groups_by_sku: Dict[Tuple[str, str], Dict[str, str]] = {}
    df_all[COL_DATE] = pd.to_datetime(df_all[COL_DATE])
    df_all = df_all.sort_values([COL_PRODUCT, COL_DIVISION, COL_DATE])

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

    print("Loading chosen models...")
    print("Loading per-SKU orders...")

    results_rows = []
    if sku_filter:
        df_all["_prod_norm"] = df_all[COL_PRODUCT].apply(normalize_code)
        df_all["_div_norm"] = df_all[COL_DIVISION].astype(str).apply(normalize_code)
        df_all = df_all[df_all.apply(lambda r: (r["_prod_norm"], r["_div_norm"]) in sku_filter, axis=1)].drop(
            columns=["_prod_norm", "_div_norm"]
        )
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
    sku_groups = df_all.groupby([COL_PRODUCT, COL_DIVISION], dropna=False)
    total_skus = len(sku_groups)
    print(f"Found {total_skus} product+division combinations.")
    tasks = []
    for idx, ((prod, div), df_sku) in enumerate(sku_groups, start=1):
        key = normalize_key(prod, div)
        choice = model_choices.get(key)
        order_pair = orders_map.get(key)
        if choice is None:
            print(f"\n=== [{idx}/{total_skus}] {prod} / {div} ===")
            print("  Skipping: no chosen model found in summary file.")
            continue
        if order_pair is None:
            print(f"\n=== [{idx}/{total_skus}] {prod} / {div} ===")
            print("  Skipping: no SARIMA order found in order file.")
            continue
        order, seasonal_order = order_pair
        summary_product = filter_summary_product(summary_full, prod, div)
        feature_mode = None
        pipeline_history = pd.DataFrame()
        pipeline_reason = ""
        if enable_ml and (not args.disable_salesforce):
            try:
                feature_mode = load_feature_mode(prod, str(div), catalog=catalog)
            except RuntimeError as exc:
                pipeline_reason = str(exc)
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
                pipeline_reason = pipeline_reason or "No pipeline files available."
        elif enable_ml and args.disable_salesforce:
            pipeline_reason = "Salesforce influence disabled."
        tasks.append(
            {
                "idx": idx,
                "total_skus": total_skus,
                "prod": prod,
                "div": div,
                "choice": choice,
                "order": order,
                "seasonal_order": seasonal_order,
                "df_sku": df_sku.set_index(COL_DATE),
                "training_history_months": _count_training_history_months(df_sku[COL_ACTUALS]),
                "training_history_source": _training_history_source(prod, div, transition_blended_pairs),
                "summary_product": summary_product,
                "pipeline_history": pipeline_history,
                "feature_mode": feature_mode,
                "pipeline_reason": pipeline_reason,
                "holdout_ts_all": holdout_ts_all,
                "output_run_id": output_run_id,
                "enable_ml": enable_ml,
                "enable_prophet": enable_prophet,
                "blend_config": blend_config,
                "forecast_horizon": forecast_horizon,
            }
        )

    if not tasks:
        print("No forecasts generated. Check inputs.")
        elapsed = time.perf_counter() - start_time
        write_stage_metrics(
            run_dir=run_dir,
            stage_name="run_forecasts",
            runtime_seconds=elapsed,
            metrics={
                "input_rows": int(len(df_all)),
                "output_rows": 0,
                "sku_pairs_total": 0,
                "skipped_sku_count": 0,
                "skip_reasons": {"No tasks constructed": 1},
                "model_family_utilization": {},
                "row_counts": {"forecast_library": 0},
            },
            artifacts={},
        )
        return 0

    workers = _resolve_max_workers(args.max_workers, len(tasks), len(df_all))
    print(f"Forecast worker pool: {workers} process(es) for {len(tasks)} SKU task(s).")
    task_results = []
    if workers <= 1:
        for task in tasks:
            try:
                task_results.append(_run_sku_forecast_task(task))
            except Exception as exc:
                task_results.append(
                    {
                        "idx": task["idx"],
                        "prod": task["prod"],
                        "div": task["div"],
                        "status": "error",
                        "message": f"Worker error: {exc}",
                    }
                )
    else:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_run_sku_forecast_task, task): task for task in tasks}
            for future in as_completed(futures):
                task = futures[future]
                try:
                    task_results.append(future.result())
                except Exception as exc:
                    task_results.append(
                        {
                            "idx": task["idx"],
                            "prod": task["prod"],
                            "div": task["div"],
                            "status": "error",
                            "message": f"Worker crash: {exc}",
                        }
                    )

    for result in sorted(task_results, key=lambda r: r["idx"]):
        idx = result["idx"]
        prod = result["prod"]
        div = result["div"]
        print(f"\n=== [{idx}/{total_skus}] {prod} / {div} ===")
        if result["status"] != "ok":
            print(f"  {result['message']}")
            continue
        fc_df = result["fc_df"]
        if result.get("weight_rows"):
            blend_weight_rows_all.extend(result["weight_rows"])
        if result.get("vetoed_groups"):
            vetoed_groups_by_sku[normalize_key(result["prod"], result["div"])] = result["vetoed_groups"]
        results_rows.append(fc_df)
        print(f"  {result['message']}")

    if not results_rows:
        print("No forecasts generated. Check inputs.")
        elapsed = time.perf_counter() - start_time
        skip_reasons: Dict[str, int] = {}
        for result in task_results:
            if result.get("status") == "ok":
                continue
            reason = str(result.get("message", "Unknown") or "Unknown")
            skip_reasons[reason] = skip_reasons.get(reason, 0) + 1
        write_stage_metrics(
            run_dir=run_dir,
            stage_name="run_forecasts",
            runtime_seconds=elapsed,
            metrics={
                "input_rows": int(len(df_all)),
                "output_rows": 0,
                "sku_pairs_total": int(len(tasks)),
                "skipped_sku_count": int(len(tasks)),
                "skip_reasons": skip_reasons,
                "model_family_utilization": {},
                "row_counts": {"forecast_library": 0},
            },
            artifacts={},
        )
        return 0

    all_forecasts = pd.concat(results_rows, axis=0, ignore_index=True)
    all_forecasts = _apply_recommended_flags_all(all_forecasts, model_choices, vetoed_groups_by_sku)
    selectable_mask = _selectable_ok_mask(all_forecasts)
    if OUTPUT_ONLY_WINNING_AND_BLEND and "recommended_model" in all_forecasts.columns:
        all_forecasts = all_forecasts[
            ((all_forecasts["recommended_model"]) & selectable_mask)
            | ((all_forecasts["model_group"] == BLEND_MODEL_NAME) & selectable_mask)
        ].copy()
    # Format forecast_month for Excel as MM/DD/YYYY to avoid time components
    all_forecasts["forecast_month"] = pd.to_datetime(all_forecasts["forecast_month"]).dt.strftime("%m/%d/%Y")

    # Add concatenated key column (product|BU|forecast_month|model_type) with month in "MMM YY" format; move to first position
    fc_month_short = pd.to_datetime(all_forecasts["forecast_month"]).dt.strftime("%b %y")
    key_col = (
        all_forecasts["product_id"].astype(str)
        + "|"
        + all_forecasts["bu_id"].astype(str)
        + "|"
        + fc_month_short.astype(str)
        + "|"
        + all_forecasts["model_type"].astype(str)
    )
    all_forecasts.insert(0, "product_bu_forecast_month_model_type", key_col)

    drop_cols = {
        "lower_ci",
        "upper_ci",
        "model_group",
        "model_label",
        "blend_top_families",
        "sarimax_max_abs_param",
        "p",
        "d",
        "q",
        "P",
        "D",
        "Q",
        "s",
        "forecast_description",
    }
    present_drop_cols = [col for col in drop_cols if col in all_forecasts.columns]
    if present_drop_cols:
        all_forecasts = all_forecasts.drop(columns=present_drop_cols)

    print("\nWriting combined forecasts...")
    parquet_output = run_dir / "forecast_library.parquet"
    all_forecasts.to_parquet(parquet_output, index=False)
    print(f"Saved forecast parquet artifact: {parquet_output}")

    first_fc_dt = pd.to_datetime(all_forecasts["forecast_month"]).min()
    output_name = _build_output_filename(Path("stats_model_forecasts.xlsx"), first_fc_dt).name
    output_file = run_dir / output_name
    write_forecast_library_excel(all_forecasts, output_file, sheet_name="Forecast_Library")
    output_processed = (
        publish_to_processed(output_file, target_name=output_name)
        if args.write_mode in {"excel", "both"}
        else None
    )
    print(f"Done. Run artifact saved to {output_file}")
    if output_processed is not None:
        print(f"Done. Canonical output saved to {output_processed}")
    else:
        print("DB write mode: skipped publish to data/processed for forecast outputs.")
    if sql_conn is not None:
        sql_conn.close()
    if revised_actuals_processed is not None:
        print(f"Revised actuals canonical: {revised_actuals_processed}")
    elapsed = time.perf_counter() - start_time
    skip_reason_counts: Dict[str, int] = {}
    for result in task_results:
        if result.get("status") == "ok":
            continue
        reason = str(result.get("message", "Unknown") or "Unknown")
        skip_reason_counts[reason] = skip_reason_counts.get(reason, 0) + 1
    model_family_utilization = (
        all_forecasts["model_type"].fillna("UNKNOWN").astype(str).value_counts().to_dict()
        if "model_type" in all_forecasts.columns
        else {}
    )
    write_stage_metrics(
        run_dir=run_dir,
        stage_name="run_forecasts",
        runtime_seconds=elapsed,
        metrics={
            "input_rows": int(len(df_all)),
            "output_rows": int(len(all_forecasts)),
            "sku_pairs_total": int(len(tasks)),
            "skipped_sku_count": int(len([r for r in task_results if r.get("status") != "ok"])),
            "skip_reasons": skip_reason_counts,
            "model_family_utilization": model_family_utilization,
            "transition_mappings": transition_metrics,
            "row_counts": {
                "forecast_library": int(len(all_forecasts)),
            },
        },
        artifacts={
            "parquet": str(parquet_output),
            "excel_run": str(output_file),
        },
    )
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
    start_time = time.perf_counter()
    exit_code = _run_with_probability_scale_gate(main)
    _print_total_runtime(start_time)
    raise SystemExit(exit_code)
