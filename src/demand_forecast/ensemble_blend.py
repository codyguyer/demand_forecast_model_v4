"""Ensemble blend: published forecast + pooled cross-series model + simple methods.

Pure functions (no I/O, no SQL). The stage wrapper is scripts/forecast/run_ensemble_blend.py.

Why this exists (accuracy review 2026-11): on 12 as-of cutoffs the published v4 forecast
was no more accurate than a trailing 12-month mean. An equal-weight blend of
  (a) the published forecast,
  (b) one gradient-boosted model trained across every series at once, and
  (c) the mean of five simple methods (trailing 6 / 12 month mean, SES, damped-trend ETS, Theta)
cut dollar-weighted WAPE about 5% at months 1-3 and 1-6.

The pooled model's target is demand / trailing-12-month mean, forecast directly per lead
(lead is a feature), so it learns shared seasonality, mean reversion and order-intake
momentum that a per-series model cannot estimate from ~45 points.

Leakage contract (tests/test_pooled_challenger.py, tests/test_ensemble_blend.py):
  * a training row at origin t, lead h is used only when t + h is inside the history panel
  * every feature at origin t is a function of months <= t only

The history handed in must be the SAME stitched history the stage-3 models used (product
transitions applied), otherwise a successor product such as 228/229 looks brand new.
"""

from __future__ import annotations

import warnings
from typing import Optional

import numpy as np
import pandas as pd

HMAX = 12
MIN_ORIGIN_INDEX = 11          # first training origin = 12th month of the panel
MIN_HISTORY_MONTHS = 6         # months since first non-zero before a series contributes rows
TARGET_CAP = 5.0               # cap on demand / trailing-12 mean
BASE_FEATURES = ["h", "moy", "r3", "r6", "rl", "rsn", "rsn2", "cv", "z12", "n_hist", "yoy", "logs"]
BOOKINGS_FEATURES = ["bk3", "bk1"]
BU_FEATURES = ["bu_r3", "bu"]
FAMILY_FEATURES = ["fam_r3", "fam"]
STAGE_FEATURES = BASE_FEATURES + BOOKINGS_FEATURES + BU_FEATURES   # what the pipeline stage uses
SIMPLE_MEMBERS = ["m6", "m12", "ses", "damped", "theta"]
LGB_DEFAULTS = dict(
    n_estimators=300, learning_rate=0.03, num_leaves=15, min_child_samples=40,
    subsample=0.8, subsample_freq=1, colsample_bytree=0.8, reg_lambda=5.0, verbose=-1,
    n_jobs=1, deterministic=True, force_row_wise=True,
)
MIN_TRAIN_ROWS = 2000


def origin_features(Y: np.ndarray, BK: np.ndarray, t_idx: int, month_of_origin: int,
                    fam_codes: Optional[np.ndarray], bu_codes: np.ndarray, with_target: bool = True,
                    hmax: int = HMAX) -> pd.DataFrame:
    """Feature rows for one origin. Uses Y[:, :t_idx+1] and BK[:, :t_idx+1] only; targets (if
    requested) are Y[:, t_idx+h]."""
    n, T = Y.shape
    if fam_codes is None:
        fam_codes = np.zeros(n, dtype=int)
    hist = Y[:, : t_idx + 1]
    started = np.cumsum(hist != 0, axis=1) > 0
    n_hist = started.sum(axis=1)

    def tmean(k: int) -> np.ndarray:
        k_eff = np.minimum(k, np.maximum(n_hist, 1))
        return np.array([hist[i, -k_eff[i]:].mean() for i in range(n)])

    m12, m6, m3, last = tmean(12), tmean(6), tmean(3), hist[:, -1]
    # Missing bookings stay missing (NaN): a month with no bookings row must not read as a
    # collapse in order intake. An all-missing window gives NaN and the ratios drop out.
    bh = BK[:, : t_idx + 1]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        b12, b3, b1 = np.nanmean(bh[:, -12:], axis=1), np.nanmean(bh[:, -3:], axis=1), bh[:, -1]
    s = np.where(m12 > 0, m12, np.nan)
    sd12 = hist[:, -12:].std(axis=1)
    z12 = (hist[:, -12:] == 0).mean(axis=1)
    prev12 = hist[:, -24:-12].mean(axis=1) if t_idx + 1 >= 24 else np.full(n, np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        r3 = pd.Series(m3 / s)
        fam_r3 = r3.groupby(fam_codes).transform("median").values
        bu_r3 = r3.groupby(bu_codes).transform("median").values
        rows = []
        for h in range(1, hmax + 1):
            tgt = t_idx + h
            if with_target and tgt >= T:
                break
            ly = tgt - 12
            while ly > t_idx:
                ly -= 12
            sn = hist[:, ly] if ly >= 0 else np.full(n, np.nan)
            sn2 = hist[:, ly - 12] if ly - 12 >= 0 else np.full(n, np.nan)
            d = dict(
                i=np.arange(n), h=h, moy=(month_of_origin - 1 + h) % 12 + 1,
                r3=m3 / s, r6=m6 / s, rl=last / s, rsn=sn / s, rsn2=sn2 / s, cv=sd12 / s, z12=z12,
                n_hist=np.minimum(n_hist, 48), yoy=m12 / np.where(prev12 > 0, prev12, np.nan),
                bk3=np.where(b12 > 0, b3 / b12, np.nan), bk1=np.where(b12 > 0, b1 / b12, np.nan),
                fam_r3=fam_r3, bu_r3=bu_r3, fam=fam_codes, bu=bu_codes, s=s, m12=m12, m6=m6,
                logs=np.log1p(np.nan_to_num(s)), hist_months=n_hist,
            )
            if with_target:
                d["y"] = Y[:, tgt]
            rows.append(pd.DataFrame(d))
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def build_training_frame(W: pd.DataFrame, B: pd.DataFrame, fam_codes, bu_codes,
                         max_origins: Optional[int] = None) -> pd.DataFrame:
    """All (origin, lead) rows whose target month is inside the panel."""
    Y, BK = W.values, B.values
    T = Y.shape[1]
    origins = list(range(MIN_ORIGIN_INDEX, T - 1))
    if max_origins:
        origins = origins[-max_origins:]
    parts = [origin_features(Y, BK, t, W.columns[t].month, fam_codes, bu_codes) for t in origins]
    parts = [p for p in parts if len(p)]
    if not parts:
        return pd.DataFrame()
    tr = pd.concat(parts, ignore_index=True)
    tr = tr[tr["s"].notna() & (tr["hist_months"] >= MIN_HISTORY_MONTHS)].copy()
    tr["t"] = (tr["y"] / tr["s"]).clip(0, TARGET_CAP)
    return tr


def fit_predict(tr: pd.DataFrame, te: pd.DataFrame, features: list, objective: str = "regression",
                seeds: int = 3, lgb_params: Optional[dict] = None) -> np.ndarray:
    """Pooled model forecast in native units (NaN where the series has no positive scale)."""
    import lightgbm as lgb

    params = dict(LGB_DEFAULTS)
    params.update(lgb_params or {})
    cats = [c for c in ("fam", "bu") if c in features]
    preds = []
    for seed in range(seeds):
        m = lgb.LGBMRegressor(objective=objective, random_state=seed, **params)
        m.fit(tr[features], tr["t"], categorical_feature=cats)
        preds.append(m.predict(te[features]))
    ratio = np.clip(np.mean(preds, axis=0), 0, None)
    return np.where(te["s"].notna().values, ratio * np.nan_to_num(te["s"].values), np.nan)


def simple_members(y_full: np.ndarray) -> dict:
    """SES, damped-trend ETS and Theta from the first non-zero month; 12-step paths, floored at 0."""
    from statsmodels.tsa.forecasting.theta import ThetaModel
    from statsmodels.tsa.holtwinters import ExponentialSmoothing, SimpleExpSmoothing

    nz = np.flatnonzero(y_full != 0)
    if len(nz) == 0:
        return {}
    y = y_full[nz[0]:].astype(float)
    out = {}
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            out["ses"] = (np.repeat(SimpleExpSmoothing(y, initialization_method="estimated").fit().forecast(1)[0], HMAX)
                          if len(y) >= 6 else np.repeat(y.mean(), HMAX))
        except Exception:
            out["ses"] = np.repeat(y[-12:].mean(), HMAX)
        try:
            out["damped"] = (ExponentialSmoothing(y, trend="add", damped_trend=True, initialization_method="estimated").fit().forecast(HMAX)
                             if len(y) >= 12 else out["ses"])
        except Exception:
            out["damped"] = out["ses"]
        try:
            if len(y) >= 24:
                idx = pd.date_range("2000-01-01", periods=len(y), freq="MS")
                out["theta"] = ThetaModel(pd.Series(y, index=idx), period=12, deseasonalize=len(y) >= 36, method="additive").fit().forecast(HMAX).values
            else:
                out["theta"] = out["ses"]
        except Exception:
            out["theta"] = out["ses"]
    return {k: np.clip(np.nan_to_num(np.asarray(v, dtype=float), nan=0.0, posinf=0.0), 0, None) for k, v in out.items()}


def history_panels(actuals: pd.DataFrame, cutoff: pd.Timestamp, product_col: str = "Product",
                   division_col: str = "Division", date_col: str = "Month", actuals_col: str = "Actuals",
                   bookings_col: str = "Bookings"):
    """Wide actuals / bookings frames (rows = normalized (product, bu), cols = every month from
    the first month in the data through ``cutoff``). Missing and pre-launch (NaN) actuals are 0;
    missing bookings stay NaN."""
    a = actuals.copy()
    a["_p"] = a[product_col].astype(str).str.strip().str.upper()
    a["_b"] = a[division_col].astype(str).str.strip().str.upper()
    a["_m"] = pd.to_datetime(a[date_col]).dt.to_period("M").dt.to_timestamp()
    a = a[a["_m"] <= cutoff]
    months = pd.date_range(a["_m"].min(), cutoff, freq="MS")
    w = a.pivot_table(index=["_p", "_b"], columns="_m", values=actuals_col, aggfunc="sum")
    w = w.reindex(columns=months).fillna(0.0)
    if bookings_col in a.columns:
        b = a.groupby(["_p", "_b", "_m"])[bookings_col].sum(min_count=1).unstack("_m")   # all-missing stays NaN
        b = b.reindex(index=w.index, columns=months)   # missing months stay NaN
    else:
        b = pd.DataFrame(np.nan, index=w.index, columns=months)
    return w, b


def member_forecasts(W: pd.DataFrame, B: pd.DataFrame, features: Optional[list] = None,
                     fam_codes: Optional[np.ndarray] = None, seeds: int = 3,
                     lgb_params: Optional[dict] = None, max_origins: Optional[int] = None) -> pd.DataFrame:
    """One row per (series, lead 1..12): pooled forecast and each simple member, from the last
    column of ``W`` as origin."""
    features = list(features or STAGE_FEATURES)
    keys = list(W.index)
    bu_codes = pd.Series([k[1] for k in keys]).astype("category").cat.codes.values
    T = W.shape[1]
    if T < MIN_ORIGIN_INDEX + 3:
        raise ValueError(f"History panel too short for the pooled model ({T} months).")
    tr = build_training_frame(W, B, fam_codes, bu_codes, max_origins=max_origins)
    if len(tr) < MIN_TRAIN_ROWS:
        raise ValueError(f"Too few pooled training rows ({len(tr)}); refusing to fit.")
    te = origin_features(W.values, B.values, T - 1, W.columns[T - 1].month, fam_codes, bu_codes, with_target=False)
    pooled = fit_predict(tr, te, features, seeds=seeds, lgb_params=lgb_params)
    simp = {i: simple_members(W.iloc[i].values) for i in range(len(keys))}
    out = pd.DataFrame({
        "product": [keys[i][0] for i in te["i"]],
        "bu": [keys[i][1] for i in te["i"]],
        "h": te["h"].values,
        "pooled": pooled,
        "m6": np.where(te["hist_months"] > 0, te["m6"].clip(lower=0), np.nan),
        "m12": np.where(te["hist_months"] > 0, te["m12"].clip(lower=0), np.nan),
        "hist_months": te["hist_months"].values,
    })
    for name in ("ses", "damped", "theta"):
        out[name] = [simp[i][name][h - 1] if name in simp[i] else np.nan for i, h in zip(te["i"], te["h"], strict=True)]
    out.attrs["train_rows"] = int(len(tr))
    return out


def blend_values(published: pd.Series, members: pd.DataFrame) -> pd.DataFrame:
    """Equal-weight blend of published, pooled and the simple-member mean. A missing component
    is left out and the rest re-averaged, so a series with no usable history keeps its
    published value."""
    simple = members[SIMPLE_MEMBERS].mean(axis=1, skipna=True)
    parts = pd.concat([published.rename("published"), members["pooled"], simple.rename("simple")], axis=1)
    out = parts.copy()
    out["n_components"] = parts.notna().sum(axis=1)
    out["blended"] = parts.mean(axis=1, skipna=True).clip(lower=0)
    return out
