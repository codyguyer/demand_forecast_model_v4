import warnings
import argparse
import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd
from statsmodels.tsa.statespace.sarimax import SARIMAX

from src.demand_forecast.data_prep import (
    aggregate_monthly_duplicates,
    load_summary_report,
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
from src.demand_forecast.diagnostics import (
    apply_residual_penalty,
    residual_summary,
    stationarity_tests,
)
from src.demand_forecast.discontinued import exclude_discontinued_rows, load_discontinued_sku_map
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
    out["_prod_norm"] = out["Product"].apply(normalize_code)
    out["_div_norm"] = out["Division"].astype(str).apply(normalize_code)
    mask = pd.MultiIndex.from_arrays([out["_prod_norm"], out["_div_norm"]]).isin(sku_filter)
    out = out[mask].drop(columns=["_prod_norm", "_div_norm"])
    return out


def _connect_sql(server: str, database: str, driver: str):
    import pyodbc

    if not server:
        raise ValueError("SQL server is required for SQL data source.")
    return pyodbc.connect(
        f"Driver={{{driver}}};Server={server};Database={database};Trusted_Connection=yes;TrustServerCertificate=yes;",
        autocommit=False,
    )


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
        SELECT product_code AS Product, bu_code AS Division, month_start AS Month,
               CAST(actuals AS FLOAT) AS Actuals, CAST(bookings AS FLOAT) AS Bookings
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
    d_values: Optional[List[int]] = None,
    D_values: Optional[List[int]] = None,
) -> List[Tuple[Tuple[int, int, int], Tuple[int, int, int, int]]]:
    """Enumerate (p,d,q)(P,D,Q,m) combinations.

    Parameters
    ----------
    d_values : list of int, optional
        If provided, overrides the scalar ``d`` with multiple values to search.
    D_values : list of int, optional
        If provided, overrides the scalar ``D`` with multiple values to search.
    """
    d_list = d_values if d_values is not None else [d]
    D_list = D_values if D_values is not None else [D]

    orders = []
    for d_val in d_list:
        for D_val in D_list:
            for p in range(max_p + 1):
                for q in range(max_q + 1):
                    for P in range(max_P + 1):
                        for Q in range(max_Q + 1):
                            if (p, d_val, q) == (0, 0, 0) and (P, D_val, Q, m) == (0, 0, 0, m):
                                continue
                            orders.append(((p, d_val, q), (P, D_val, Q, m)))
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
def evaluate_sarimax_order(
    y: pd.Series,
    exog: Optional[pd.DataFrame],
    order: Tuple[int, int, int],
    seasonal_order: Tuple[int, int, int, int],
) -> dict:
    results = {
        "order": order,
        "seasonal_order": seasonal_order,
        "converged": False,
        "in_sample_MAE": np.nan,
        "rocv_MAE": np.nan,
        "AIC": np.nan,
        "BIC": np.nan,
        "lb_pvalue": np.nan,
        "lb_pass": True,
        "arch_pvalue": np.nan,
        "arch_pass": True,
        "residual_clean": True,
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
        fit_res = model.fit(disp=False, maxiter=200)
    except Exception:
        return results

    # In-sample fit quality
    fitted = fit_res.fittedvalues
    y_aligned, fitted_aligned = y_clean.align(fitted, join="inner")
    in_sample_mae = _safe_mae(y_aligned, fitted_aligned)

    # Information criteria
    aic = fit_res.aic
    bic = fit_res.bic

    # Residual diagnostics
    resid_diag = residual_summary(fit_res.resid)

    # Rolling-origin CV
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
            fit_cv = model_cv.fit(disp=False, maxiter=200)
            forecast = fit_cv.forecast(steps=len(y_test), exog=exog_test)
            rocv_maes.append(_safe_mae(y_test, forecast))
        except Exception:
            rocv_maes = []
            break

    rocv_mae = np.nanmean(rocv_maes) if rocv_maes else np.nan

    # Apply soft penalty: prefer models with clean residuals when MAE is similar
    penalized_rocv = apply_residual_penalty(rocv_mae, resid_diag) if np.isfinite(rocv_mae) else rocv_mae

    results.update(
        {
            "converged": True,
            "in_sample_MAE": in_sample_mae,
            "rocv_MAE": penalized_rocv,
            "AIC": aic,
            "BIC": bic,
            "lb_pvalue": resid_diag["lb_pvalue"],
            "lb_pass": resid_diag["lb_pass"],
            "arch_pvalue": resid_diag["arch_pvalue"],
            "arch_pass": resid_diag["arch_pass"],
            "residual_clean": resid_diag["residual_clean"],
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
        fit_res = model.fit(disp=False, maxiter=200)
        forecast = fit_res.forecast(steps=horizon, exog=exog_test)
        holdout_mae = _weighted_mae(y_test, forecast, y_test.index)
        if not np.isfinite(holdout_mae):
            holdout_mae = _safe_mae(y_test, forecast)
        return holdout_mae
    except Exception:
        return np.nan


def select_best_model_for_sku(y: pd.Series, exog: Optional[pd.DataFrame] = None):
    """
    Grid-search SARIMA/SARIMAX orders for a single SKU.
    Uses stationarity tests to inform d and D search values.
    Returns (df_results, best_row_dict or None, stationarity_info).
    """
    stat_info = stationarity_tests(y, seasonal_period=SEASONAL_PERIOD)
    rec_d = stat_info["recommended_d"]
    rec_D = stat_info["recommended_D"]

    # Search both the recommended value and the alternative to let data decide
    d_search = sorted(set([rec_d, DEFAULT_D]))
    D_search = sorted(set([rec_D, DEFAULT_D_SEASONAL]))

    order_grid = build_order_grid(d_values=d_search, D_values=D_search)
    all_results = []
    for order, seasonal_order in order_grid:
        metrics = evaluate_sarimax_order(y, exog, order, seasonal_order)
        all_results.append(metrics)
    df_results = pd.DataFrame(all_results)

    df_valid = df_results[df_results["converged"] & df_results["rocv_MAE"].notna()].copy()
    if df_valid.empty:
        df_valid = df_results[df_results["converged"]].copy()
    if df_valid.empty:
        return df_results, None, stat_info

    df_valid = df_valid.sort_values(["rocv_MAE", "in_sample_MAE"], ascending=[True, True])
    top_candidates = df_valid.head(TOP_N_CANDIDATES).copy()

    holdout_maes = []
    for _, row in top_candidates.iterrows():
        order = tuple(row["order"])
        seasonal_order = tuple(row["seasonal_order"])
        holdout_mae = evaluate_holdout_horizon(
            y,
            exog,
            order,
            seasonal_order,
            horizon=HOLDOUT_HORIZON,
            min_train=MIN_TRAIN_FOR_HOLDOUT,
        )
        holdout_maes.append(holdout_mae)
    top_candidates["holdout_MAE"] = holdout_maes

    mask_valid_holdout = np.isfinite(top_candidates["holdout_MAE"])
    if mask_valid_holdout.any():
        df_h = top_candidates[mask_valid_holdout].copy().sort_values("holdout_MAE")
        best_row = df_h.iloc[0].to_dict()
    else:
        best_row = top_candidates.iloc[0].to_dict()

    return df_results, best_row, stat_info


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

    tasks = [
        (prod, div, grp[[date_col, target_col] + (exog_cols or [])].copy(), date_col, target_col, exog_cols)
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

        all_results, best, stat_info = select_best_model_for_sku(y, exog)
        if best is None:
            return _error_result_row(prod, div, "No converged models")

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
            "ADF_pvalue": stat_info.get("adf_pvalue", np.nan),
            "KPSS_pvalue": stat_info.get("kpss_pvalue", np.nan),
            "Recommended_d": stat_info.get("recommended_d", np.nan),
            "Recommended_D": stat_info.get("recommended_D", np.nan),
        }
    except Exception as exc:
        return _error_result_row(prod, div, f"Worker error: {exc}")


def main() -> int:
    args = _parse_args()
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

    summary = run_order_search_for_all_products(
        df_all,
        product_col="Product",
        division_col="Division",
        date_col="Month",
        target_col="Actuals",
        exog_cols=exog_columns,
        max_workers=args.max_workers,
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
