import warnings
import time
import argparse
import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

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
from src.demand_forecast.runtime_paths import (
    create_run_dir,
    publish_to_processed,
    resolve_input_file,
    resolve_optional_input_file,
)

# Suppress noisy convergence messages while grid searching
warnings.filterwarnings("ignore", category=UserWarning)
warnings.filterwarnings("ignore", category=FutureWarning)

# --------------------------------------------------
# CONFIG
# --------------------------------------------------
BASE_DIR = Path(__file__).resolve().parents[2]
SALESFORCE_INTERIM_DIR = BASE_DIR / "data" / "interim" / "salesforce"
LEGACY_SALESFORCE_DIR = BASE_DIR / "salesforce_data"
SUMMARY_REPORT_NAME = "Salesforce Pipeline Monthly Summary.xlsx"
SUMMARY_PATH = SALESFORCE_INTERIM_DIR / SUMMARY_REPORT_NAME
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
    Returns (df_results, best_row_dict or None).
    """
    order_grid = build_order_grid()
    all_results = []
    for order, seasonal_order in order_grid:
        metrics = evaluate_sarimax_order(y, exog, order, seasonal_order)
        all_results.append(metrics)
    df_results = pd.DataFrame(all_results)

    df_valid = df_results[df_results["converged"] & df_results["rocv_MAE"].notna()].copy()
    if df_valid.empty:
        df_valid = df_results[df_results["converged"]].copy()
    if df_valid.empty:
        return df_results, None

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
) -> pd.DataFrame:
    """Run order search for every (product, division) pair."""
    df = df.copy()
    df[date_col] = pd.to_datetime(df[date_col])
    df = df.sort_values([product_col, division_col, date_col])
    if exog_cols is not None:
        exog_cols = [col for col in exog_cols if col in df.columns]
        if not exog_cols:
            exog_cols = None

    results_summary = []
    for (prod, div), grp in df.groupby([product_col, division_col]):
        grp = grp.set_index(date_col)
        y_raw = grp[target_col]
        exog_raw = grp[exog_cols] if exog_cols is not None else None
        if exog_raw is not None:
            exog_num = exog_raw.apply(pd.to_numeric, errors="coerce")
            # Drop regressor columns that don't have enough usable history.
            exog_num = exog_num.loc[:, exog_num.notna().sum() >= MIN_SERIES_LENGTH]
            if exog_num.shape[1] == 0:
                exog_raw = None
            else:
                # Ensure there are enough rows with all exog present to be useful.
                if exog_num.dropna().shape[0] < MIN_SERIES_LENGTH:
                    exog_raw = None
                else:
                    exog_raw = exog_num
        y, exog = _clean_series_and_exog(y_raw, exog_raw)

        if len(y) < MIN_SERIES_LENGTH:
            results_summary.append(
                {
                    "Product": prod,
                    "Division": div,
                    "Status": f"Too short (<{MIN_SERIES_LENGTH})",
                    "Chosen_Order": None,
                    "Chosen_Seasonal_Order": None,
                    "Chosen_ROCV_MAE": np.nan,
                    "Chosen_InSample_MAE": np.nan,
                    "Chosen_Holdout_MAE": np.nan,
                    "Chosen_AIC": np.nan,
                    "Chosen_BIC": np.nan,
                }
            )
            continue

        print(f"Processing Product {prod}, Division {div} (n={len(y)})")
        all_results, best = select_best_model_for_sku(y, exog)
        if best is None:
            results_summary.append(
                {
                    "Product": prod,
                    "Division": div,
                    "Status": "No converged models",
                    "Chosen_Order": None,
                    "Chosen_Seasonal_Order": None,
                    "Chosen_ROCV_MAE": np.nan,
                    "Chosen_InSample_MAE": np.nan,
                    "Chosen_Holdout_MAE": np.nan,
                    "Chosen_AIC": np.nan,
                    "Chosen_BIC": np.nan,
                }
            )
            continue

        results_summary.append(
            {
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
            }
        )

    return pd.DataFrame(results_summary)


def main() -> int:
    args = _parse_args()
    sku_filter = _parse_sku_pairs(args.sku_pairs)
    t0 = time.perf_counter()
    run_dir = create_run_dir("run_order_selector")
    df_all = pd.DataFrame()
    source_used = None
    if args.data_source in {"auto", "sql"}:
        sql_conn = None
        try:
            sql_conn = _connect_sql(args.server, args.database, args.driver)
            df_all = _load_sql_actuals_and_summary(sql_conn)
            source_used = "sql"
        except Exception as exc:
            if args.data_source == "sql":
                raise
            print(f"[WARN] SQL input load failed ({exc}); falling back to Excel inputs.")
        finally:
            if sql_conn is not None:
                sql_conn.close()

    if source_used is None:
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
            search_dirs=[SALESFORCE_INTERIM_DIR, LEGACY_SALESFORCE_DIR],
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
    if sku_filter:
        pre_filter_rows = len(df_all)
        df_all = _filter_to_sku_pairs(df_all, sku_filter)
        print(f"Applied --sku-pairs filter: kept {len(df_all):,} of {pre_filter_rows:,} input rows.")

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
    )
    run_output = run_dir / "order_search_summary.xlsx"
    summary.to_excel(run_output, index=False)
    print(f"Saved order summary run artifact: {run_output}")
    if args.write_mode in {"excel", "both"}:
        processed_output = publish_to_processed(run_output, target_name="order_search_summary.xlsx")
        print(f"Published canonical order summary: {processed_output}")
    else:
        print("DB write mode: skipped publish to data/processed for order summary.")
    elapsed = time.perf_counter() - t0
    minutes = elapsed / 60.0
    print(f"Total runtime: {elapsed:,.2f} seconds ({minutes:,.2f} minutes)")
    return 0


# --------------------------------------------------
# 6. EXAMPLE USAGE
# --------------------------------------------------
if __name__ == "__main__":
    raise SystemExit(main())
