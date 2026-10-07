import warnings
import argparse
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from statsmodels.tsa.seasonal import STL
from statsmodels.tsa.statespace.sarimax import SARIMAX
from statsmodels.tsa.stattools import kpss

from src.demand_forecast.data_prep import (
    aggregate_monthly_duplicates,
    load_summary_report,
    mask_stale_bookings,
    merge_summary_regressors,
    normalize_code,
)
from src.demand_forecast.metrics import (
    month_diff as _month_diff,
    safe_mae_finite as _safe_mae,
    assign_recency_weights as _assign_recency_weights,
    weighted_mae as _weighted_mae,
)
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.forward_plausibility import (
    constant_future_exog,
    evaluate_forward_path,
    forward_path_from_fit,
)
from src.demand_forecast.sql import connect as _connect_sql
from src.demand_forecast.discontinued import exclude_discontinued_rows, load_discontinued_sku_map
from src.demand_forecast.transition import apply_product_transitions
from src.demand_forecast.contracts import (
    CONTRACT_SCHEMA_VERSION,
    ORDER_SELECTOR_INPUT_CONTRACT,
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
from src.demand_forecast.stage_outputs import write_order_summary_excel
from src.demand_forecast.observability import write_stage_metrics

# Suppress noisy convergence messages while grid searching
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=FutureWarning)

# --------------------------------------------------
# CONFIG
# --------------------------------------------------
BASE_DIR = Path(__file__).resolve().parents[2]
SALESFORCE_PROCESSED_DIR = BASE_DIR / "data" / "processed" / "salesforce"
SALESFORCE_INTERIM_DIR = BASE_DIR / "data" / "interim" / "salesforce"
LEGACY_SALESFORCE_DIR = BASE_DIR / "salesforce_data"
SUMMARY_REPORT_NAME = "Salesforce Pipeline Monthly Summary.xlsx"
SUMMARY_PATH = SALESFORCE_PROCESSED_DIR / SUMMARY_REPORT_NAME
SQL_DEFAULTS = load_sql_defaults()

SEASONAL_PERIOD = 12  # monthly data with annual seasonality
DEFAULT_D = 1
DEFAULT_D_SEASONAL = 1
MAX_P = 2
MAX_Q = 2
MAX_P_SEASONAL = 1
MAX_Q_SEASONAL = 1

# Rolling-origin CV settings
ROCV_HORIZON = 6   # forecast horizon per split (months)
ROCV_SPLITS = 3    # number of rolling splits

# Holdout evaluation
TOP_N_CANDIDATES = 5
HOLDOUT_HORIZON = 12
MIN_TRAIN_FOR_HOLDOUT = 24
MIN_SERIES_LENGTH = 30  # guardrail to skip very short series

# Selection-policy defaults (see docs/projects/active/sarima_order_selection_implementation_plan.md)
DEFAULT_FIT_MAXITER = 200
DEFAULT_SELECTION_POLICY = "holdout_first"
DEFAULT_DIFF_POLICY = "fixed"

# SKUs (normalize_code(product), normalize_code(division)) that regressed under
# adaptive differencing at all three 2026-06 campaign cutoffs. They are pinned to
# the legacy fixed d=1,D=1 grid even when the global policy is adaptive, so the
# campaign's portfolio gain is kept without their per-SKU regression. Unlike a
# static order pin, the fixed grid still re-selects p,q at current data.
FIXED_DIFF_POLICY_SKUS = frozenset({
    ("250", "D100"),
    ("253", "D100"),
    ("626", "D100"),
    ("A-832-24-420-166", "D100"),
})

IC_FILTER_QUANTILE = 0.35
HOLDOUT_VETO_THRESHOLD_PCT = 0.08
HOLDOUT_VETO_MIN_ABS_MAE = 0.50
KPSS_ALPHA = 0.05
SEASONAL_STRENGTH_THRESHOLD = 0.64  # Hyndman seasonal-strength heuristic for D
DEFAULT_FORWARD_VETO = "off"
FORWARD_VETO_FALLBACK_CANDIDATES = 3  # fixed-grid rows retried when every ranked candidate fails

DEFAULT_SELECTOR_CONFIG = {
    "selection_policy": DEFAULT_SELECTION_POLICY,
    "diff_policy": DEFAULT_DIFF_POLICY,
    "fit_maxiter": DEFAULT_FIT_MAXITER,
    "candidate_top_n": TOP_N_CANDIDATES,
    "ic_filter_quantile": IC_FILTER_QUANTILE,
    "holdout_veto_threshold_pct": HOLDOUT_VETO_THRESHOLD_PCT,
    "holdout_veto_min_abs_mae": HOLDOUT_VETO_MIN_ABS_MAE,
    "forward_veto": DEFAULT_FORWARD_VETO,
}


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run SARIMA/SARIMAX order search per SKU.")
    parser.add_argument("--data-source", choices=["auto", "sql", "excel"], default="sql")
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
    parser.add_argument(
        "--sku-pairs",
        default="",
        help='Optional comma-separated Product:Division filter, e.g. "204:D100,224:D100".',
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Max worker processes for per-SKU order search. Default uses a conservative auto cap.",
    )
    parser.add_argument(
        "--as-of-month",
        default=None,
        help="Point-in-time cutoff YYYY-MM: only input rows with Month strictly before this month are used.",
    )
    parser.add_argument(
        "--simulate-scheduled-change",
        default=None,
        metavar="CHANGE_ID",
        help="REPLAY ONLY: add the transitions of this config/scheduled_changes.yaml entry in memory and write "
             "nothing transition-related. Refused unless --data-source sql --write-mode excel --as-of-month.",
    )
    parser.add_argument(
        "--fit-maxiter",
        type=int,
        default=DEFAULT_FIT_MAXITER,
        help="statsmodels SARIMAX fit maxiter for every grid/ROCV/holdout fit (default 200).",
    )
    parser.add_argument(
        "--selection-policy",
        choices=["holdout_first", "hybrid_cv_primary"],
        default=DEFAULT_SELECTION_POLICY,
        help="holdout_first = legacy behavior; hybrid_cv_primary = IC pre-filter, ROCV-primary rank, holdout veto.",
    )
    parser.add_argument(
        "--diff-policy",
        choices=["fixed", "adaptive"],
        default=DEFAULT_DIFF_POLICY,
        help="fixed = d=1,D=1 grid only; adaptive = per-SKU KPSS/seasonal-strength d,D plus the legacy (1,1) grid.",
    )
    parser.add_argument(
        "--no-fixed-diff-pins",
        action="store_true",
        help=(
            "Ignore FIXED_DIFF_POLICY_SKUS (the 4 persistent-regressor pins) so the global "
            "diff policy applies everywhere. For Run-B style backtests proving the forward "
            "veto can replace the pins; not for production runs."
        ),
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
        "--forward-veto",
        choices=["off", "on"],
        default=DEFAULT_FORWARD_VETO,
        help=(
            "on = refit the winning order on full history, simulate 12 months forward, and "
            "reject explosive paths (falls through ranked candidates, then the fixed d=1,D=1 "
            "grid; fails open if everything is vetoed). off = legacy behavior."
        ),
    )
    parser.add_argument("--candidate-top-n", type=int, default=TOP_N_CANDIDATES)
    parser.add_argument("--ic-filter-quantile", type=float, default=IC_FILTER_QUANTILE)
    parser.add_argument("--holdout-veto-threshold-pct", type=float, default=HOLDOUT_VETO_THRESHOLD_PCT)
    parser.add_argument("--holdout-veto-min-abs-mae", type=float, default=HOLDOUT_VETO_MIN_ABS_MAE)
    args = parser.parse_args()
    if args.simulate_scheduled_change and not (
        args.data_source == "sql" and args.write_mode == "excel" and args.as_of_month
    ):
        parser.error("--simulate-scheduled-change is a replay option: it needs --data-source sql "
                     "--write-mode excel --as-of-month YYYY-MM (it must never touch a production run)")
    return args


def _simulated_transitions(change_id: str) -> list:
    from src.demand_forecast.scheduled_changes import load_changes, DEFAULT_CONFIG
    for ch in load_changes(BASE_DIR / DEFAULT_CONFIG):
        if ch.change_id == change_id:
            return [t.__dict__ for t in ch.transitions]
    raise SystemExit(f"--simulate-scheduled-change: no change {change_id!r} in {DEFAULT_CONFIG}")


def _selector_config_from_args(args: argparse.Namespace) -> Dict[str, object]:
    cfg = dict(DEFAULT_SELECTOR_CONFIG)
    cfg.update(
        {
            "selection_policy": getattr(args, "selection_policy", DEFAULT_SELECTION_POLICY),
            "diff_policy": getattr(args, "diff_policy", DEFAULT_DIFF_POLICY),
            "fit_maxiter": int(getattr(args, "fit_maxiter", DEFAULT_FIT_MAXITER) or DEFAULT_FIT_MAXITER),
            "candidate_top_n": int(getattr(args, "candidate_top_n", TOP_N_CANDIDATES) or TOP_N_CANDIDATES),
            "ic_filter_quantile": float(getattr(args, "ic_filter_quantile", IC_FILTER_QUANTILE)),
            "holdout_veto_threshold_pct": float(
                getattr(args, "holdout_veto_threshold_pct", HOLDOUT_VETO_THRESHOLD_PCT)
            ),
            "holdout_veto_min_abs_mae": float(
                getattr(args, "holdout_veto_min_abs_mae", HOLDOUT_VETO_MIN_ABS_MAE)
            ),
            "forward_veto": getattr(args, "forward_veto", DEFAULT_FORWARD_VETO),
            "disable_fixed_diff_pins": bool(getattr(args, "no_fixed_diff_pins", False)),
        }
    )
    return cfg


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
    out["_prod_norm"] = out["Product"].apply(normalize_code)
    out["_div_norm"] = out["Division"].astype(str).apply(normalize_code)
    mask = pd.MultiIndex.from_arrays([out["_prod_norm"], out["_div_norm"]]).isin(sku_filter)
    out = out[mask].drop(columns=["_prod_norm", "_div_norm"])
    return out


def _pick_payload_value(payload: Dict[str, object], keys: Sequence[str]) -> object:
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


def _load_sql_actuals_and_summary(conn) -> pd.DataFrame:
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
        product_col="Product",
        division_col="Division",
        date_col="Month",
    )
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()

    sm = pd.read_sql_query(
        "SELECT month_value, group_key, bu_code, row_payload_json FROM dbo.fact_salesforce_monthly_summary_raw",
        conn,
    )
    if sm.empty:
        return df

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
        return df
    summary_df["Month"] = pd.to_datetime(summary_df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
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
    return merge_summary_regressors(
        df,
        summary_df,
        product_col="Product",
        division_col="Division",
        date_col="Month",
    )


# --------------------------------------------------
# 1. ORDER GRID
# --------------------------------------------------
def build_order_grid(
    max_p: int = MAX_P,
    max_q: int = MAX_Q,
    max_P: int = MAX_P_SEASONAL,
    max_Q: int = MAX_Q_SEASONAL,
    d: int = DEFAULT_D,
    D: int = DEFAULT_D_SEASONAL,
    m: int = SEASONAL_PERIOD,
) -> List[Tuple[Tuple[int, int, int], Tuple[int, int, int, int]]]:
    """Enumerate (p,d,q)(P,D,Q,m) combinations."""
    orders = []
    for p in range(max_p + 1):
        for q in range(max_q + 1):
            for P in range(max_P + 1):
                for Q in range(max_Q + 1):
                    if (p, d, q) == (0, 0, 0) and (P, D, Q, m) == (0, 0, 0, m):
                        continue
                    orders.append(((p, d, q), (P, D, Q, m)))
    return orders


# --------------------------------------------------
# 2. UTILS: ROCV SPLITS
# --------------------------------------------------
def generate_rocv_splits(n_obs: int, horizon: int = ROCV_HORIZON, n_splits: int = ROCV_SPLITS):
    """Rolling-origin splits; returns a list of (train_end, test_end) indices."""
    splits = []
    total_needed = horizon * n_splits + horizon
    if n_obs < total_needed:
        n_splits = max(1, (n_obs // horizon) - 1)

    for i in range(n_splits):
        test_end = n_obs - (n_splits - (i + 1)) * horizon
        train_end = test_end - horizon
        if train_end <= horizon:
            continue
        splits.append((train_end, test_end))
    return splits


def _clean_series_and_exog(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
) -> Tuple[pd.Series, Optional[pd.DataFrame]]:
    """Align and drop rows with missing values in y or exog."""
    y = pd.to_numeric(pd.Series(y), errors="coerce")
    if exog is None:
        return y.dropna(), None

    exog = pd.DataFrame(exog).apply(pd.to_numeric, errors="coerce")
    df = pd.concat([y.rename("y"), exog], axis=1)
    df = df.dropna()
    if df.empty:
        return pd.Series([], dtype=float), exog.iloc[0:0]
    y_clean = df["y"]
    exog_clean = df.drop(columns=["y"])
    return y_clean, exog_clean


# --------------------------------------------------
# 3. FIT + EVALUATE A SINGLE ORDER
# --------------------------------------------------
def select_diffs(
    y: pd.Series,
    period: int = SEASONAL_PERIOD,
    kpss_alpha: float = KPSS_ALPHA,
    seasonal_strength_threshold: float = SEASONAL_STRENGTH_THRESHOLD,
) -> Tuple[int, int, Dict[str, float]]:
    """Pick per-SKU differencing (d, D) from stationarity/seasonality pre-tests.

    d: KPSS level-stationarity test - keep d=1 unless the level series already
    looks stationary (fail to reject at kpss_alpha). D: STL seasonal strength
    (Hyndman) - keep D=1 only when seasonality is strong. Falls back to the
    legacy (1, 1) on short series or test failure.
    """
    y_clean = pd.to_numeric(pd.Series(y), errors="coerce").dropna().astype(float)
    diagnostics: Dict[str, float] = {"kpss_pvalue": np.nan, "seasonal_strength": np.nan}

    d = 1
    if len(y_clean) >= 12:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                _, kpss_pvalue, _, _ = kpss(y_clean.values, regression="c", nlags="auto")
            diagnostics["kpss_pvalue"] = float(kpss_pvalue)
            d = 1 if kpss_pvalue < kpss_alpha else 0
        except Exception:
            d = 1

    D = 1
    if len(y_clean) >= 2 * period:
        try:
            stl = STL(y_clean.values, period=period, robust=True).fit()
            resid_var = float(np.nanvar(stl.resid))
            seas_var = float(np.nanvar(stl.resid + stl.seasonal))
            strength = max(0.0, 1.0 - resid_var / seas_var) if seas_var > 0 else 0.0
            diagnostics["seasonal_strength"] = strength
            D = 1 if strength >= seasonal_strength_threshold else 0
        except Exception:
            D = 1

    return d, D, diagnostics


def evaluate_sarimax_order(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    maxiter: int = DEFAULT_FIT_MAXITER,
    run_rocv: bool = True,
) -> dict:
    results = {
        "order": order,
        "seasonal_order": seasonal_order,
        "converged": False,
        "in_sample_MAE": np.nan,
        "rocv_MAE": np.nan,
        "AIC": np.nan,
        "BIC": np.nan,
    }

    y_clean, exog_clean = _clean_series_and_exog(y, exog)
    if len(y_clean) < 3:
        return results

    try:
        model = SARIMAX(
            y_clean,
            exog=exog_clean,
            order=order,
            seasonal_order=seasonal_order,
            enforce_stationarity=False,
            enforce_invertibility=False,
        )
        fit_res = model.fit(disp=False, maxiter=maxiter)
    except Exception:
        return results

    # In-sample fit quality
    fitted = fit_res.fittedvalues
    y_aligned, fitted_aligned = y_clean.align(fitted, join="inner")
    in_sample_mae = _safe_mae(y_aligned, fitted_aligned)

    # Information criteria
    aic = fit_res.aic
    bic = fit_res.bic

    # Rolling-origin CV
    rocv_mae = np.nan
    if run_rocv:
        n_obs = len(y_clean)
        splits = generate_rocv_splits(n_obs)
        rocv_maes = []
        for train_end, test_end in splits:
            y_train = y_clean.iloc[:train_end]
            y_test = y_clean.iloc[train_end:test_end]
            exog_train = exog_clean.iloc[:train_end, :] if exog_clean is not None else None
            exog_test = exog_clean.iloc[train_end:test_end, :] if exog_clean is not None else None

            try:
                model_cv = SARIMAX(
                    y_train,
                    exog=exog_train,
                    order=order,
                    seasonal_order=seasonal_order,
                    enforce_stationarity=False,
                    enforce_invertibility=False,
                )
                fit_cv = model_cv.fit(disp=False, maxiter=maxiter)
                forecast = fit_cv.forecast(steps=len(y_test), exog=exog_test)
                rocv_maes.append(_safe_mae(y_test, forecast))
            except Exception:
                rocv_maes = []
                break

        rocv_mae = np.nanmean(rocv_maes) if rocv_maes else np.nan

    results.update(
        {
            "converged": True,
            "in_sample_MAE": in_sample_mae,
            "rocv_MAE": rocv_mae,
            "AIC": aic,
            "BIC": bic,
        }
    )
    return results


# --------------------------------------------------
# 4. CHOOSE BEST MODEL FOR ONE SKU
# --------------------------------------------------
def evaluate_holdout_horizon(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    horizon: int = HOLDOUT_HORIZON,
    min_train: int = MIN_TRAIN_FOR_HOLDOUT,
    maxiter: int = DEFAULT_FIT_MAXITER,
) -> float:
    """Evaluate a single order on a final holdout block (weighted MAE)."""
    y_clean, exog_clean = _clean_series_and_exog(y, exog)
    n_obs = len(y_clean)
    if n_obs <= horizon + min_train:
        return np.nan

    train_end = n_obs - horizon
    y_train = y_clean.iloc[:train_end]
    y_test = y_clean.iloc[train_end:]
    exog_train = exog_clean.iloc[:train_end, :] if exog_clean is not None else None
    exog_test = exog_clean.iloc[train_end:, :] if exog_clean is not None else None

    try:
        model = SARIMAX(
            y_train,
            exog=exog_train,
            order=order,
            seasonal_order=seasonal_order,
            enforce_stationarity=False,
            enforce_invertibility=False,
        )
        fit_res = model.fit(disp=False, maxiter=maxiter)
        forecast = fit_res.forecast(steps=horizon, exog=exog_test)
        holdout_mae = _weighted_mae(y_test, forecast, y_test.index)
        if not np.isfinite(holdout_mae):
            holdout_mae = _safe_mae(y_test, forecast)
        return holdout_mae
    except Exception:
        return np.nan


def _selection_series_for_tuning(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
) -> Tuple[pd.Series, Optional[pd.DataFrame], bool]:
    y_clean, exog_clean = _clean_series_and_exog(y, exog)
    separate_eval_supported = len(y_clean) > (MIN_TRAIN_FOR_HOLDOUT + (2 * HOLDOUT_HORIZON))
    if not separate_eval_supported:
        return y_clean, exog_clean, False
    tune_end = len(y_clean) - HOLDOUT_HORIZON
    tune_y = y_clean.iloc[:tune_end]
    tune_exog = exog_clean.iloc[:tune_end, :] if exog_clean is not None else None
    return tune_y, tune_exog, True


def apply_holdout_veto(
    provisional: dict,
    finalists: pd.DataFrame,
    threshold_pct: float,
    min_abs_mae: float,
) -> Tuple[dict, bool, str]:
    """Holdout as veto: replace the ROCV winner only when its holdout degrades
    materially (relative AND absolute) versus the best finalist holdout."""
    prov_holdout = provisional.get("holdout_MAE", np.nan)
    valid = finalists[np.isfinite(finalists["holdout_MAE"])].copy()
    if valid.empty:
        return provisional, False, "no_finite_holdout"
    if not np.isfinite(prov_holdout):
        replacement = valid.sort_values(["rocv_MAE", "in_sample_MAE", "AIC"]).iloc[0].to_dict()
        return replacement, True, "provisional_holdout_invalid"

    best_holdout = float(valid["holdout_MAE"].min())
    rel_degradation = (prov_holdout - best_holdout) / max(best_holdout, 1e-9)
    abs_degradation = prov_holdout - best_holdout
    if rel_degradation > threshold_pct and abs_degradation > min_abs_mae:
        valid["_rel_deg"] = (valid["holdout_MAE"] - best_holdout) / max(best_holdout, 1e-9)
        valid["_abs_deg"] = valid["holdout_MAE"] - best_holdout
        survivors = valid[~((valid["_rel_deg"] > threshold_pct) & (valid["_abs_deg"] > min_abs_mae))]
        if survivors.empty:
            survivors = valid
        replacement = (
            survivors.sort_values(["rocv_MAE", "in_sample_MAE", "AIC"])
            .iloc[0]
            .drop(labels=["_rel_deg", "_abs_deg"], errors="ignore")
            .to_dict()
        )
        return replacement, True, (
            f"holdout_degradation rel={rel_degradation:.3f} abs={abs_degradation:.3f}"
        )
    return provisional, False, ""


def _effective_diff_policy(product: object, division: object, configured_policy: str) -> str:
    """Per-SKU diff-policy override.

    Returns 'fixed' for the campaign's persistent-regressor SKUs regardless of the
    global policy, otherwise the configured policy unchanged. Keys are matched via
    normalize_code so case/whitespace/numeric product codes all resolve.
    """
    if (normalize_code(product), normalize_code(division)) in FIXED_DIFF_POLICY_SKUS:
        return "fixed"
    return configured_policy


def _diff_configs_for_series(
    selection_y: pd.Series,
    config: Dict[str, object],
) -> Tuple[List[Tuple[int, int]], Dict[str, float]]:
    """Differencing configs to grid over: legacy (1,1) always competes."""
    diagnostics: Dict[str, float] = {"kpss_pvalue": np.nan, "seasonal_strength": np.nan}
    configs = [(DEFAULT_D, DEFAULT_D_SEASONAL)]
    if config.get("diff_policy") == "adaptive":
        d_star, D_star, diagnostics = select_diffs(selection_y)
        configs = list(dict.fromkeys([(d_star, D_star), (DEFAULT_D, DEFAULT_D_SEASONAL)]))
    return configs, diagnostics


def _forward_path_for_candidate(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
    maxiter: int,
) -> Optional[np.ndarray]:
    """Refit a candidate on FULL history and simulate the 12-month forward path."""
    y_clean, exog_clean = _clean_series_and_exog(y, exog)
    if len(y_clean) < 3:
        return None
    try:
        model = SARIMAX(
            y_clean,
            exog=exog_clean,
            order=order,
            seasonal_order=seasonal_order,
            enforce_stationarity=False,
            enforce_invertibility=False,
        )
        fit_res = model.fit(disp=False, maxiter=maxiter)
    except Exception:
        return None
    exog_future = constant_future_exog(exog_clean, HOLDOUT_HORIZON)
    return forward_path_from_fit(fit_res, HOLDOUT_HORIZON, exog_future)


def _apply_forward_veto(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
    best_row: dict,
    candidates: pd.DataFrame,
    all_results: pd.DataFrame,
    cfg: Dict[str, object],
    audit: Dict[str, object],
) -> dict:
    """Reject winners whose full-history forward path is explosive.

    Falls through the remaining ranked candidates, then up to
    FORWARD_VETO_FALLBACK_CANDIDATES fixed d=1,D=1 grid rows (the same remedy the
    manual override workbook applies by hand). Fails open to the original winner
    when every candidate is vetoed, so a SKU never loses its forecast entirely.
    A refit that itself errors is treated as pass (cannot demonstrate implausibility).
    """
    if str(cfg.get("forward_veto", DEFAULT_FORWARD_VETO)) != "on":
        return best_row
    maxiter = int(cfg["fit_maxiter"])
    y_hist, _ = _clean_series_and_exog(y, None)

    def _veto(row: dict) -> Tuple[bool, str]:
        path = _forward_path_for_candidate(
            y, exog, tuple(row["order"]), tuple(row["seasonal_order"]), maxiter
        )
        if path is None:
            return False, "refit_failed_fail_open"
        return evaluate_forward_path(path, y_hist)

    audit["forward_veto_checked"] = True
    vetoed, reason = _veto(best_row)
    if not vetoed:
        return best_row

    audit["forward_veto_reason"] = reason
    rejected = 1
    tried = {(tuple(best_row["order"]), tuple(best_row["seasonal_order"]))}

    ranked = candidates.copy()
    if "holdout_MAE" in ranked.columns:
        ranked["_h"] = ranked["holdout_MAE"].where(np.isfinite(ranked["holdout_MAE"]), np.inf)
        ranked = ranked.sort_values(["_h", "rocv_MAE", "in_sample_MAE"], na_position="last")
    for _, row in ranked.iterrows():
        key = (tuple(row["order"]), tuple(row["seasonal_order"]))
        if key in tried:
            continue
        tried.add(key)
        row_dict = row.drop(labels=["_h"], errors="ignore").to_dict()
        cand_vetoed, _ = _veto(row_dict)
        if not cand_vetoed:
            audit["forward_veto_applied"] = True
            audit["forward_veto_rejected"] = rejected
            return row_dict
        rejected += 1

    # Every ranked candidate is explosive: retry the legacy fixed d=1,D=1 grid,
    # exactly what the manual order overrides and FIXED_DIFF_POLICY_SKUS pin to.
    fixed = all_results[all_results["converged"]].copy() if not all_results.empty else pd.DataFrame()
    if not fixed.empty:
        fixed = fixed[
            fixed.apply(
                lambda r: tuple(r["order"])[1] == DEFAULT_D
                and tuple(r["seasonal_order"])[1] == DEFAULT_D_SEASONAL,
                axis=1,
            )
        ]
        fixed = fixed.sort_values(
            ["rocv_MAE", "in_sample_MAE", "AIC"], na_position="last"
        ).head(FORWARD_VETO_FALLBACK_CANDIDATES)
        for _, row in fixed.iterrows():
            key = (tuple(row["order"]), tuple(row["seasonal_order"]))
            if key in tried:
                continue
            tried.add(key)
            row_dict = row.to_dict()
            cand_vetoed, _ = _veto(row_dict)
            if not cand_vetoed:
                audit["forward_veto_applied"] = True
                audit["forward_veto_rejected"] = rejected
                audit["forward_veto_fallback_fixed_grid"] = True
                return row_dict
            rejected += 1

    audit["forward_veto_rejected"] = rejected
    audit["forward_veto_exhausted"] = True
    return best_row


def select_best_model_for_sku(
    y: pd.Series,
    exog: Optional[pd.DataFrame] = None,
    config: Optional[Dict[str, object]] = None,
):
    """
    Grid-search SARIMA/SARIMAX orders for a single SKU.
    Returns (df_results, best_row_dict or None).

    Policies:
    - holdout_first (legacy): full ROCV on every order, rank by ROCV then
      in-sample, best holdout among top-N wins.
    - hybrid_cv_primary: cheap single fit per order for AIC, IC-quantile
      pre-filter, ROCV on survivors (primary rank), holdout as veto only.
    """
    cfg = dict(DEFAULT_SELECTOR_CONFIG)
    if config:
        cfg.update(config)
    maxiter = int(cfg["fit_maxiter"])
    top_n = int(cfg["candidate_top_n"])

    selection_y, selection_exog, supports_separate_holdout = _selection_series_for_tuning(y, exog)
    diff_configs, diff_diagnostics = _diff_configs_for_series(selection_y, cfg)
    order_grid = []
    for d_val, D_val in diff_configs:
        order_grid.extend(build_order_grid(d=d_val, D=D_val))

    audit = {
        "selection_policy": cfg["selection_policy"],
        "diff_policy": cfg["diff_policy"],
        "diff_configs": diff_configs,
        "kpss_pvalue": diff_diagnostics.get("kpss_pvalue", np.nan),
        "seasonal_strength": diff_diagnostics.get("seasonal_strength", np.nan),
        "holdout_veto_applied": False,
        "holdout_veto_reason": "",
        "provisional_order": None,
        "provisional_seasonal_order": None,
        "forward_veto_checked": False,
        "forward_veto_applied": False,
        "forward_veto_reason": "",
        "forward_veto_rejected": 0,
        "forward_veto_exhausted": False,
        "forward_veto_fallback_fixed_grid": False,
    }

    if cfg["selection_policy"] == "hybrid_cv_primary":
        # Phase A: one cheap fit per order for IC + in-sample quality.
        screen_results = []
        for order, seasonal_order in order_grid:
            screen_results.append(
                evaluate_sarimax_order(
                    selection_y, selection_exog, order, seasonal_order,
                    maxiter=maxiter, run_rocv=False,
                )
            )
        df_results = pd.DataFrame(screen_results)
        df_valid = df_results[df_results["converged"] & np.isfinite(df_results["AIC"])].copy()
        if df_valid.empty:
            df_valid = df_results[df_results["converged"]].copy()
        if df_valid.empty:
            return df_results, None

        # Phase B: IC-quantile pre-filter (back off to ROCV-by-in-sample if too few).
        ic_cutoff = df_valid["AIC"].quantile(float(cfg["ic_filter_quantile"]))
        ic_filtered = df_valid[df_valid["AIC"] <= ic_cutoff].copy()
        if len(ic_filtered) < 3:
            ic_filtered = df_valid.sort_values(["in_sample_MAE", "AIC"]).head(max(3, top_n)).copy()

        # Phase C: ROCV on survivors only (primary signal).
        rocv_rows = []
        for _, row in ic_filtered.iterrows():
            rocv_rows.append(
                evaluate_sarimax_order(
                    selection_y, selection_exog, tuple(row["order"]), tuple(row["seasonal_order"]),
                    maxiter=maxiter, run_rocv=True,
                )
            )
        df_rocv = pd.DataFrame(rocv_rows)
        df_rocv = df_rocv[df_rocv["converged"]].copy()
        if df_rocv.empty:
            return df_results, None
        df_rocv = df_rocv.sort_values(["rocv_MAE", "in_sample_MAE", "AIC"], ascending=True)
        finalists = df_rocv.head(top_n).copy()

        # Phase D: holdout on finalists, applied as a veto on the ROCV winner.
        holdout_maes = []
        if supports_separate_holdout:
            for _, row in finalists.iterrows():
                holdout_maes.append(
                    evaluate_holdout_horizon(
                        selection_y, selection_exog,
                        tuple(row["order"]), tuple(row["seasonal_order"]),
                        horizon=HOLDOUT_HORIZON, min_train=MIN_TRAIN_FOR_HOLDOUT,
                        maxiter=maxiter,
                    )
                )
        else:
            holdout_maes = [np.nan] * len(finalists)
        finalists["holdout_MAE"] = holdout_maes

        provisional = finalists.iloc[0].to_dict()
        audit["provisional_order"] = provisional.get("order")
        audit["provisional_seasonal_order"] = provisional.get("seasonal_order")
        if supports_separate_holdout:
            best_row, vetoed, veto_reason = apply_holdout_veto(
                provisional,
                finalists,
                threshold_pct=float(cfg["holdout_veto_threshold_pct"]),
                min_abs_mae=float(cfg["holdout_veto_min_abs_mae"]),
            )
            audit["holdout_veto_applied"] = bool(vetoed)
            audit["holdout_veto_reason"] = veto_reason
        else:
            best_row = provisional
        best_row = _apply_forward_veto(y, exog, best_row, finalists, df_results, cfg, audit)
        best_row["_audit"] = audit
        return df_results, best_row

    # Legacy holdout_first policy (full ROCV on every order).
    all_results = []
    for order, seasonal_order in order_grid:
        metrics = evaluate_sarimax_order(
            selection_y, selection_exog, order, seasonal_order, maxiter=maxiter
        )
        all_results.append(metrics)
    df_results = pd.DataFrame(all_results)

    df_valid = df_results[df_results["converged"] & df_results["rocv_MAE"].notna()].copy()
    if df_valid.empty:
        df_valid = df_results[df_results["converged"]].copy()
    if df_valid.empty:
        return df_results, None

    df_valid = df_valid.sort_values(["rocv_MAE", "in_sample_MAE"], ascending=[True, True])
    top_candidates = df_valid.head(top_n).copy()

    holdout_maes = []
    if supports_separate_holdout:
        for _, row in top_candidates.iterrows():
            order = tuple(row["order"])
            seasonal_order = tuple(row["seasonal_order"])
            holdout_mae = evaluate_holdout_horizon(
                selection_y,
                selection_exog,
                order,
                seasonal_order,
                horizon=HOLDOUT_HORIZON,
                min_train=MIN_TRAIN_FOR_HOLDOUT,
                maxiter=maxiter,
            )
            holdout_maes.append(holdout_mae)
    else:
        holdout_maes = [np.nan] * len(top_candidates)
    top_candidates["holdout_MAE"] = holdout_maes

    mask_valid_holdout = np.isfinite(top_candidates["holdout_MAE"])
    if mask_valid_holdout.any():
        df_h = top_candidates[mask_valid_holdout].copy().sort_values("holdout_MAE")
        best_row = df_h.iloc[0].to_dict()
    else:
        best_row = top_candidates.iloc[0].to_dict()

    best_row = _apply_forward_veto(y, exog, best_row, top_candidates, df_results, cfg, audit)
    best_row["_audit"] = audit
    return df_results, best_row


# --------------------------------------------------
# 5. MASTER LOOP OVER PRODUCTS
# --------------------------------------------------
def run_order_search_for_all_products(
    df: pd.DataFrame,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    target_col: str = "Actuals",
    exog_cols: Optional[List[str]] = None,
    max_workers: Optional[int] = None,
    selector_config: Optional[Dict[str, object]] = None,
) -> pd.DataFrame:
    """Run order search for every (product, division) pair."""
    df = df.copy()
    df[date_col] = pd.to_datetime(df[date_col])
    df = df.sort_values([product_col, division_col, date_col])
    if exog_cols is not None:
        exog_cols = [col for col in exog_cols if col in df.columns]
        if not exog_cols:
            exog_cols = None

    sku_groups = list(df.groupby([product_col, division_col], sort=True, dropna=False))
    if not sku_groups:
        return pd.DataFrame()
    workers = _resolve_max_workers(max_workers=max_workers, sku_count=len(sku_groups), total_rows=len(df))
    print(f"Order search worker pool: {workers} process(es) for {len(sku_groups)} SKU pair(s).")

    config = dict(DEFAULT_SELECTOR_CONFIG)
    if selector_config:
        config.update(selector_config)
    tasks = [
        (prod, div, grp[[date_col, target_col] + (exog_cols or [])].copy(), date_col, target_col, exog_cols, config)
        for (prod, div), grp in sku_groups
    ]

    if workers <= 1:
        results_summary = [_evaluate_sku_group(*task) for task in tasks]
    else:
        results_summary = []
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_evaluate_sku_group, *task): (task[0], task[1])
                for task in tasks
            }
            completed = 0
            total = len(futures)
            for future in as_completed(futures):
                prod, div = futures[future]
                completed += 1
                try:
                    results_summary.append(future.result())
                except Exception as exc:
                    results_summary.append(_error_result_row(prod, div, f"Worker crash: {exc}"))
                print(f"Completed SKU {completed}/{total}: Product={prod}, Division={div}")

    summary_df = pd.DataFrame(results_summary)
    if summary_df.empty:
        return summary_df
    return summary_df.sort_values(["Product", "Division"], kind="mergesort").reset_index(drop=True)


def _resolve_max_workers(max_workers: Optional[int], sku_count: int, total_rows: int) -> int:
    if sku_count <= 1:
        return 1
    cpu = os.cpu_count() or 2
    auto_cap = max(1, min(cpu // 2, 6))
    if total_rows > 300_000:
        auto_cap = min(auto_cap, 2)
    requested = auto_cap if max_workers is None else max_workers
    if requested < 1:
        raise ValueError("--max-workers must be >= 1")
    return max(1, min(requested, sku_count))


def _error_result_row(prod: object, div: object, status: str) -> Dict[str, object]:
    return {
        "Product": prod,
        "Division": div,
        "Status": status,
        "Chosen_Order": None,
        "Chosen_Seasonal_Order": None,
        "Chosen_ROCV_MAE": np.nan,
        "Chosen_InSample_MAE": np.nan,
        "Chosen_Holdout_MAE": np.nan,
        "Chosen_AIC": np.nan,
        "Chosen_BIC": np.nan,
    }


def _evaluate_sku_group(
    prod: object,
    div: object,
    grp: pd.DataFrame,
    date_col: str,
    target_col: str,
    exog_cols: Optional[List[str]],
    config: Optional[Dict[str, object]] = None,
) -> Dict[str, object]:
    try:
        grp = grp.set_index(date_col)
        y_raw = grp[target_col]
        exog_raw = grp[exog_cols] if exog_cols is not None else None
        if exog_raw is not None:
            exog_num = exog_raw.apply(pd.to_numeric, errors="coerce")
            exog_num = exog_num.loc[:, exog_num.notna().sum() >= MIN_SERIES_LENGTH]
            if exog_num.shape[1] == 0 or exog_num.dropna().shape[0] < MIN_SERIES_LENGTH:
                exog_raw = None
            else:
                exog_raw = exog_num
        y, exog = _clean_series_and_exog(y_raw, exog_raw)

        if len(y) < MIN_SERIES_LENGTH:
            return _error_result_row(prod, div, f"Too short (<{MIN_SERIES_LENGTH})")

        effective_config = dict(config) if config else {}
        configured_policy = effective_config.get("diff_policy", DEFAULT_DIFF_POLICY)
        if effective_config.get("disable_fixed_diff_pins"):
            effective_config["diff_policy"] = configured_policy
        else:
            effective_config["diff_policy"] = _effective_diff_policy(prod, div, configured_policy)
        all_results, best = select_best_model_for_sku(y, exog, config=effective_config)
        if best is None:
            return _error_result_row(prod, div, "No converged models")

        audit = best.get("_audit", {}) or {}
        return {
            "Product": prod,
            "Division": div,
            "Status": "OK",
            "Chosen_Order": best["order"],
            "Chosen_Seasonal_Order": best["seasonal_order"],
            "Chosen_ROCV_MAE": best.get("rocv_MAE", np.nan),
            "Chosen_InSample_MAE": best.get("in_sample_MAE", np.nan),
            "Chosen_Holdout_MAE": best.get("holdout_MAE", np.nan),
            "Chosen_AIC": best.get("AIC", np.nan),
            "Chosen_BIC": best.get("BIC", np.nan),
            "Selection_Policy": audit.get("selection_policy", DEFAULT_SELECTION_POLICY),
            "Diff_Policy": audit.get("diff_policy", DEFAULT_DIFF_POLICY),
            "Diff_Configs": str(audit.get("diff_configs", "")),
            "KPSS_Pvalue": audit.get("kpss_pvalue", np.nan),
            "Seasonal_Strength": audit.get("seasonal_strength", np.nan),
            "Provisional_Order": str(audit.get("provisional_order", "")),
            "Provisional_Seasonal_Order": str(audit.get("provisional_seasonal_order", "")),
            "Holdout_Veto_Applied": bool(audit.get("holdout_veto_applied", False)),
            "Holdout_Veto_Reason": audit.get("holdout_veto_reason", ""),
            "Forward_Veto_Checked": bool(audit.get("forward_veto_checked", False)),
            "Forward_Veto_Applied": bool(audit.get("forward_veto_applied", False)),
            "Forward_Veto_Reason": audit.get("forward_veto_reason", ""),
            "Forward_Veto_Rejected": int(audit.get("forward_veto_rejected", 0)),
            "Forward_Veto_Exhausted": bool(audit.get("forward_veto_exhausted", False)),
        }
    except Exception as exc:
        return _error_result_row(prod, div, f"Worker error: {exc}")


def main() -> int:
    args = _parse_args()
    # Tolerate hand-built Namespaces (tests, callers) that predate this flag.
    args.as_of_month = getattr(args, "as_of_month", None)
    fallback_policy = validate_fallback_policy(args.data_source, args.fallback_policy)
    allow_auto_fallback = allows_implicit_excel_fallback(args.data_source, fallback_policy)
    sku_filter = _parse_sku_pairs(args.sku_pairs)
    t0 = time.perf_counter()
    run_dir = create_run_dir("run_order_selector")
    preflight_checks = []

    if args.data_source in {"excel", "auto"}:
        combined_candidate = resolve_optional_input_file("all_products_actuals_and_bookings.xlsx") or (BASE_DIR / "all_products_actuals_and_bookings.xlsx")
        summary_candidate = resolve_optional_input_file(
            SUMMARY_REPORT_NAME,
            search_dirs=[SALESFORCE_PROCESSED_DIR, SALESFORCE_INTERIM_DIR, LEGACY_SALESFORCE_DIR],
        ) or SUMMARY_PATH
        preflight_checks.extend(
            check_excel_dependencies(
                [
                    ExcelDependency(
                        name="actuals_workbook",
                        path=combined_candidate,
                        required=(args.data_source == "excel"),
                        required_columns=["Product", "Division", "Month", "Actuals"],
                    ),
                    ExcelDependency(
                        name="summary_workbook_optional",
                        path=summary_candidate,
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
                            table="dbo.fact_salesforce_monthly_summary_raw",
                            required_columns=["month_value", "group_key", "bu_code", "row_payload_json"],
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
        stage_name="run_order_selector",
        data_source=args.data_source,
        fallback_policy=fallback_policy,
        checks=preflight_checks,
        contract_schema_version=CONTRACT_SCHEMA_VERSION,
    )
    print(f"Wrote preflight artifact: {run_dir / 'preflight.json'}")
    if not required_preflight_passed(preflight_checks):
        raise RuntimeError(f"Preflight failed for run_order_selector. See {run_dir / 'preflight.json'}")

    df_all = pd.DataFrame()
    source_used = None
    if args.data_source in {"auto", "sql"}:
        sql_conn = None
        try:
            sql_conn = _connect_sql(args.server, args.database, args.driver)
            df_all = _load_sql_actuals_and_summary(sql_conn)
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
        combined_file = resolve_input_file("all_products_actuals_and_bookings.xlsx")
        df_all = pd.read_excel(combined_file)
        df_all = aggregate_monthly_duplicates(
            df_all,
            product_col="Product",
            division_col="Division",
            date_col="Month",
        )
        summary_path = resolve_optional_input_file(
            SUMMARY_REPORT_NAME,
            search_dirs=[SALESFORCE_PROCESSED_DIR, SALESFORCE_INTERIM_DIR, LEGACY_SALESFORCE_DIR],
        )
        if summary_path is not None and summary_path.exists():
            summary_full = load_summary_report(summary_path)
            df_all = merge_summary_regressors(
                df_all,
                summary_full,
                product_col="Product",
                division_col="Division",
                date_col="Month",
        )
        source_used = "excel"
    print(f"Loading data (source={source_used})...")
    df_all = validate_dataframe_contract(
        df_all,
        ORDER_SELECTOR_INPUT_CONTRACT,
        source_name=f"{source_used}_actuals",
    )
    if getattr(args, "mask_stale_bookings", False):
        df_all = mask_stale_bookings(df_all)
    transition_metrics = {}
    if source_used == "sql":
        order_run_id = f"RUN_{run_dir.name.split('_run_')[0].replace('T', '_')}"
        trans_conn = None
        try:
            trans_conn = _connect_sql(args.server, args.database, args.driver)
            if args.simulate_scheduled_change:
                df_all, transition_report = apply_product_transitions(
                    df_all, trans_conn, order_run_id,
                    extra_transitions=_simulated_transitions(args.simulate_scheduled_change), read_only=True)
            else:
                df_all, transition_report = apply_product_transitions(df_all, trans_conn, order_run_id)
            transition_metrics = {k: v for k, v in transition_report.items() if k != "blend_log"}
        finally:
            if trans_conn is not None:
                trans_conn.close()
    if args.as_of_month:
        pre_pit_rows = len(df_all)
        df_all = _filter_month_col_before(df_all, args.as_of_month)
        print(
            f"PIT replay: kept {len(df_all):,} of {pre_pit_rows:,} rows strictly before {args.as_of_month}."
        )
    if sku_filter:
        pre_filter_rows = len(df_all)
        df_all = _filter_to_sku_pairs(df_all, sku_filter)
        print(f"Applied --sku-pairs filter: kept {len(df_all):,} of {pre_filter_rows:,} input rows.")
    discontinued_map = load_discontinued_sku_map(BASE_DIR)
    df_all, excluded_pairs = exclude_discontinued_rows(
        df_all,
        product_col="Product",
        division_col="Division",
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

    exog_columns = [
        "Open_Opportunities",
        "New_Opportunities",
        "Bookings",
        "Median_Months_Since_Last_Activity",
        "Open_Not_Modified_90_Days",
        "Pct_Open_Not_Modified_90_Days",
        "Early_to_Late_Ratio",
    ]

    selector_config = _selector_config_from_args(args)
    print(
        "Selector config: "
        f"policy={selector_config['selection_policy']}, diff={selector_config['diff_policy']}, "
        f"maxiter={selector_config['fit_maxiter']}, top_n={selector_config['candidate_top_n']}"
    )
    summary = run_order_search_for_all_products(
        df_all,
        product_col="Product",
        division_col="Division",
        date_col="Month",
        target_col="Actuals",
        exog_cols=exog_columns,
        max_workers=args.max_workers,
        selector_config=selector_config,
    )
    parquet_output = run_dir / "order_search_summary.parquet"
    summary.to_parquet(parquet_output, index=False)
    print(f"Saved order summary parquet artifact: {parquet_output}")

    run_output = run_dir / "order_search_summary.xlsx"
    write_order_summary_excel(summary, run_output)
    print(f"Saved order summary run artifact: {run_output}")
    if args.write_mode in {"excel", "both"}:
        processed_output = publish_to_processed(run_output, target_name="order_search_summary.xlsx")
        print(f"Published canonical order summary: {processed_output}")
    else:
        print("DB write mode: skipped publish to data/processed for order summary.")
    elapsed = time.perf_counter() - t0
    status_counts = (
        summary["Status"].fillna("Unknown").astype(str).value_counts().to_dict()
        if "Status" in summary.columns
        else {}
    )
    skipped = int(sum(v for k, v in status_counts.items() if str(k).strip().lower() != "ok"))
    write_stage_metrics(
        run_dir=run_dir,
        stage_name="run_order_selector",
        runtime_seconds=elapsed,
        metrics={
            "input_rows": int(len(df_all)),
            "output_rows": int(len(summary)),
            "sku_pairs_total": int(len(summary)),
            "skipped_sku_count": skipped,
            "skip_reasons": status_counts,
            "model_family_utilization": {},
            "transition_mappings": transition_metrics,
            "row_counts": {
                "order_search_summary": int(len(summary)),
            },
        },
        artifacts={
            "parquet": str(parquet_output),
            "excel_run": str(run_output),
        },
    )
    minutes = elapsed / 60.0
    print(f"Total runtime: {elapsed:,.2f} seconds ({minutes:,.2f} minutes)")
    return 0


# --------------------------------------------------
# 6. EXAMPLE USAGE
# --------------------------------------------------
if __name__ == "__main__":
    raise SystemExit(main())
