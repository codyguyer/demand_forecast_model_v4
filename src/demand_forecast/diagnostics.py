"""Statistical diagnostics for demand forecast pipeline.

Priority 1: Stationarity testing (ADF + KPSS)
Priority 2: Residual diagnostics (Ljung-Box + ARCH)
Priority 5: Multicollinearity (VIF + correlation matrix)
Priority 6: Intermittency detection (ADI + CV^2)
"""
from __future__ import annotations

import logging
from typing import Dict, List, Optional, Sequence

import numpy as np
import pandas as pd
from scipy import stats as sp_stats
from statsmodels.tsa.stattools import adfuller, kpss

logger = logging.getLogger(__name__)

# Minimum observations required for meaningful stationarity testing
_MIN_OBS_STATIONARITY = 24
# Minimum observations for seasonal differencing test
_MIN_OBS_SEASONAL = 36


# -------------------------------------------------------
# Priority 1: Stationarity tests
# -------------------------------------------------------

def stationarity_tests(
    y_series: pd.Series,
    seasonal_period: int = 12,
    adf_alpha: float = 0.05,
    kpss_alpha: float = 0.05,
) -> dict:
    """Run ADF + KPSS tests and return recommended d and D values.

    Joint interpretation (Pfaff, 2008):
    - ADF rejects + KPSS fails to reject -> stationary, d=0
    - ADF fails to reject + KPSS rejects -> non-stationary, d=1
    - Both reject -> trend-stationary (use d=1 to be safe)
    - Neither rejects -> inconclusive (default d=1 conservative)

    For seasonal differencing: applies ADF to seasonally-differenced series.
    """
    y = pd.Series(y_series, dtype=float).dropna()

    defaults = {
        "adf_pvalue": np.nan,
        "adf_statistic": np.nan,
        "kpss_pvalue": np.nan,
        "kpss_statistic": np.nan,
        "recommended_d": 1,
        "recommended_D": 1,
    }

    if len(y) < _MIN_OBS_STATIONARITY:
        return defaults

    # --- ADF test (null: unit root / non-stationary) ---
    try:
        adf_stat, adf_pval, *_ = adfuller(y, autolag="AIC")
    except Exception:
        adf_stat, adf_pval = np.nan, np.nan

    # --- KPSS test (null: stationary) ---
    try:
        kpss_stat, kpss_pval, *_ = kpss(y, regression="c", nlags="auto")
    except Exception:
        kpss_stat, kpss_pval = np.nan, np.nan

    # Joint interpretation for d
    adf_rejects = np.isfinite(adf_pval) and adf_pval < adf_alpha
    kpss_rejects = np.isfinite(kpss_pval) and kpss_pval < kpss_alpha

    if adf_rejects and not kpss_rejects:
        recommended_d = 0  # stationary
    else:
        recommended_d = 1  # non-stationary or inconclusive

    # --- Seasonal differencing test ---
    recommended_D = _test_seasonal_differencing(y, seasonal_period, adf_alpha)

    return {
        "adf_pvalue": float(adf_pval) if np.isfinite(adf_pval) else np.nan,
        "adf_statistic": float(adf_stat) if np.isfinite(adf_stat) else np.nan,
        "kpss_pvalue": float(kpss_pval) if np.isfinite(kpss_pval) else np.nan,
        "kpss_statistic": float(kpss_stat) if np.isfinite(kpss_stat) else np.nan,
        "recommended_d": recommended_d,
        "recommended_D": recommended_D,
    }


def _test_seasonal_differencing(
    y: pd.Series, seasonal_period: int, alpha: float
) -> int:
    """Test whether seasonal differencing is needed.

    Applies ADF to the seasonally-differenced series. If the original series
    has a strong seasonal component that isn't removed without differencing,
    recommend D=1.
    """
    if len(y) < _MIN_OBS_SEASONAL or seasonal_period < 2:
        return 1  # conservative default

    # Seasonal difference
    y_sdiff = y.diff(seasonal_period).dropna()
    if len(y_sdiff) < _MIN_OBS_STATIONARITY:
        return 1

    # If the original series is non-stationary but seasonal diff is stationary,
    # that confirms seasonal differencing helps.
    try:
        _, adf_pval_orig, *_ = adfuller(y, autolag="AIC")
    except Exception:
        adf_pval_orig = 1.0

    try:
        _, adf_pval_sdiff, *_ = adfuller(y_sdiff, autolag="AIC")
    except Exception:
        adf_pval_sdiff = 1.0

    # If seasonal differencing makes the series stationary (or closer to it)
    # and the original wasn't stationary, recommend D=1
    if adf_pval_orig > alpha and adf_pval_sdiff < alpha:
        return 1

    # If the original is already stationary without seasonal differencing
    if adf_pval_orig < alpha:
        return 0

    # Check autocorrelation at seasonal lag as additional signal
    if len(y) > seasonal_period * 2:
        acf_vals = _safe_acf(y, nlags=seasonal_period)
        if acf_vals is not None and abs(acf_vals[seasonal_period]) > 0.3:
            return 1

    return 0


def _safe_acf(y: pd.Series, nlags: int) -> Optional[np.ndarray]:
    """Compute ACF, returning None on failure."""
    try:
        from statsmodels.tsa.stattools import acf
        return acf(y, nlags=nlags, fft=True)
    except Exception:
        return None


# -------------------------------------------------------
# Priority 2: Residual diagnostics
# -------------------------------------------------------

def ljung_box_check(residuals: pd.Series, lags: int = 12) -> dict:
    """Run Ljung-Box test for residual autocorrelation.

    Returns dict with lb_pvalue (min across tested lags) and lb_pass (bool).
    """
    resid = pd.Series(residuals, dtype=float).dropna()

    if len(resid) < lags + 1:
        return {"lb_pvalue": np.nan, "lb_pass": True}

    try:
        from statsmodels.stats.diagnostic import acorr_ljungbox
        result = acorr_ljungbox(resid, lags=[lags], return_df=True)
        pval = float(result["lb_pvalue"].iloc[-1])
    except Exception:
        return {"lb_pvalue": np.nan, "lb_pass": True}

    return {"lb_pvalue": pval, "lb_pass": pval > 0.05}


def heteroscedasticity_check(residuals: pd.Series, nlags: int = 5) -> dict:
    """Run ARCH LM test for heteroscedasticity in residuals.

    Returns dict with arch_pvalue and arch_pass (bool).
    """
    resid = pd.Series(residuals, dtype=float).dropna()

    if len(resid) < nlags + 2:
        return {"arch_pvalue": np.nan, "arch_pass": True}

    try:
        from statsmodels.stats.diagnostic import het_arch
        stat, pval, *_ = het_arch(resid, nlags=nlags)
    except Exception:
        return {"arch_pvalue": np.nan, "arch_pass": True}

    return {"arch_pvalue": float(pval), "arch_pass": pval > 0.05}


def residual_summary(residuals: pd.Series, lags: int = 12) -> dict:
    """Combined residual diagnostics: Ljung-Box + ARCH test.

    Returns dict with all diagnostic fields plus a 'residual_clean' flag
    that is True when both tests pass.
    """
    lb = ljung_box_check(residuals, lags=lags)
    arch = heteroscedasticity_check(residuals)

    both_pass = lb["lb_pass"] and arch["arch_pass"]

    return {
        "lb_pvalue": lb["lb_pvalue"],
        "lb_pass": lb["lb_pass"],
        "arch_pvalue": arch["arch_pvalue"],
        "arch_pass": arch["arch_pass"],
        "residual_clean": both_pass,
    }


# Soft penalty multiplier for models with unclean residuals
RESIDUAL_PENALTY_FACTOR = 1.05


def apply_residual_penalty(mae: float, residual_diag: dict) -> float:
    """Apply a soft MAE penalty when residuals are not clean.

    Returns the original MAE if residuals pass, or MAE * penalty factor
    if either Ljung-Box or ARCH test fails. This prefers models with
    clean residuals when MAE values are similar.
    """
    if not residual_diag.get("residual_clean", True):
        return mae * RESIDUAL_PENALTY_FACTOR
    return mae


# -------------------------------------------------------
# Priority 5: Multicollinearity
# -------------------------------------------------------

def regressor_correlation_matrix(
    df: pd.DataFrame, cols: Sequence[str]
) -> pd.DataFrame:
    """Compute pairwise Pearson correlation matrix for specified columns."""
    sub = df[list(cols)].apply(pd.to_numeric, errors="coerce").dropna()
    return sub.corr(method="pearson")


def compute_vif(df: pd.DataFrame, cols: Sequence[str]) -> Dict[str, float]:
    """Compute Variance Inflation Factor for each column.

    VIF_j = 1 / (1 - R^2_j) where R^2_j is R-squared from regressing
    column j on all other columns.
    """
    from sklearn.linear_model import LinearRegression

    sub = df[list(cols)].apply(pd.to_numeric, errors="coerce").dropna()
    if len(sub) < len(cols) + 1:
        return {c: np.nan for c in cols}

    vif_dict: Dict[str, float] = {}
    X = sub.values
    for i, col in enumerate(cols):
        mask = [j for j in range(len(cols)) if j != i]
        if not mask:
            vif_dict[col] = 1.0
            continue
        X_others = X[:, mask]
        y_col = X[:, i]

        lr = LinearRegression().fit(X_others, y_col)
        r2 = lr.score(X_others, y_col)
        vif_dict[col] = 1.0 / max(1.0 - r2, 1e-12)

    return vif_dict


# -------------------------------------------------------
# Priority 6: Intermittency detection
# -------------------------------------------------------

def classify_demand_pattern(y_series: pd.Series) -> str:
    """Classify demand into smooth/erratic/intermittent/lumpy using ADI + CV^2.

    Based on Syntetos-Boylan classification (2005):
    - ADI >= 1.32 and CV^2 < 0.49 -> intermittent
    - ADI >= 1.32 and CV^2 >= 0.49 -> lumpy
    - ADI < 1.32 and CV^2 >= 0.49 -> erratic
    - ADI < 1.32 and CV^2 < 0.49 -> smooth
    """
    y = pd.Series(y_series, dtype=float).dropna()

    if len(y) == 0:
        return "unknown"

    # Average Demand Interval (ADI): mean inter-demand interval
    nonzero_mask = y > 0
    nonzero_count = nonzero_mask.sum()

    if nonzero_count == 0:
        return "unknown"

    if nonzero_count == len(y):
        # No zeros at all -> compute CV^2 only, ADI=1
        adi = 1.0
    else:
        # Count periods between demands
        nonzero_idx = np.where(nonzero_mask.values)[0]
        if len(nonzero_idx) < 2:
            return "intermittent"
        intervals = np.diff(nonzero_idx)
        adi = float(np.mean(intervals))

    # CV^2 of non-zero demand sizes
    nonzero_vals = y[nonzero_mask].values
    if len(nonzero_vals) < 2:
        return "unknown"

    mean_demand = np.mean(nonzero_vals)
    if mean_demand == 0:
        return "unknown"

    cv_squared = (np.std(nonzero_vals, ddof=1) / mean_demand) ** 2

    # Syntetos-Boylan thresholds
    adi_threshold = 1.32
    cv2_threshold = 0.49

    if adi >= adi_threshold:
        return "lumpy" if cv_squared >= cv2_threshold else "intermittent"
    else:
        return "erratic" if cv_squared >= cv2_threshold else "smooth"
