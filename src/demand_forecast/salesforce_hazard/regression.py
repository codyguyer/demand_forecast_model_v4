"""Regression on months-to-close — the ML challenger to the rule-based predictors.

Reframes the v1 hazard model (12-horizon classification, ~2% positives, collapsed
to constants) as a single-target regression: predict ``months_to_close``
(integer months from snapshot to actual close) and convert to a predicted close
month. Same target shape as the rule baselines, no class-imbalance failure mode.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Iterable

import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

LOGGER = logging.getLogger(__name__)

PREDICTION_LOWER = 0
PREDICTION_UPPER = 24


@dataclass
class FittedRegressor:
    pipeline: Pipeline
    family: str
    feature_cols: list[str]
    val_mae: float


def compute_months_to_close(
    snapshot_month: pd.Series,
    actual_close_month: pd.Series,
) -> pd.Series:
    """Return ``actual_close_month - snapshot_month`` in integer months.

    Returns a float Series so missing values can be ``NaN``. Callers should
    apply sanity bounds (e.g. drop ``y < 0`` or ``y > 24``) before training.
    """
    snap_period = pd.PeriodIndex(pd.to_datetime(snapshot_month, errors="coerce"), freq="M")
    if not isinstance(actual_close_month.dtype, pd.PeriodDtype):
        actual_period = pd.PeriodIndex(
            pd.to_datetime(actual_close_month, errors="coerce"), freq="M"
        )
    else:
        actual_period = pd.PeriodIndex(actual_close_month)
    snap_i = snap_period.asi8.astype(float)
    actl_i = actual_period.asi8.astype(float)
    NAT = float(np.iinfo(np.int64).min)
    snap_i = np.where(snap_i == NAT, np.nan, snap_i)
    actl_i = np.where(actl_i == NAT, np.nan, actl_i)
    return pd.Series(actl_i - snap_i, index=snapshot_month.index)


def _split_feature_types(df: pd.DataFrame, feature_cols: Iterable[str]) -> tuple[list[str], list[str]]:
    numeric_cols: list[str] = []
    categorical_cols: list[str] = []
    for col in feature_cols:
        if pd.api.types.is_numeric_dtype(df[col]) and not pd.api.types.is_bool_dtype(df[col]):
            numeric_cols.append(col)
        else:
            categorical_cols.append(col)
    return numeric_cols, categorical_cols


def _build_pipeline(
    family: str,
    numeric_cols: list[str],
    categorical_cols: list[str],
    random_state: int = 42,
) -> Pipeline:
    if family == "ridge":
        num_pipe = Pipeline(
            [("impute", SimpleImputer(strategy="median")), ("scale", StandardScaler())]
        )
        cat_pipe = Pipeline(
            [
                ("impute", SimpleImputer(strategy="most_frequent")),
                ("encode", OneHotEncoder(handle_unknown="ignore", sparse_output=False)),
            ]
        )
        pre = ColumnTransformer(
            transformers=[
                ("num", num_pipe, numeric_cols),
                ("cat", cat_pipe, categorical_cols),
            ],
            remainder="drop",
        )
        return Pipeline([("prep", pre), ("clf", Ridge(alpha=1.0, random_state=random_state))])

    if family == "hgb":
        # HistGradientBoostingRegressor handles missing numerics natively and
        # accepts categoricals when given indices; we ordinal-encode through the
        # ColumnTransformer for simplicity.
        num_pipe = SimpleImputer(strategy="median")
        cat_pipe = Pipeline(
            [
                ("impute", SimpleImputer(strategy="most_frequent")),
                (
                    "encode",
                    OneHotEncoder(handle_unknown="ignore", sparse_output=False, max_categories=64),
                ),
            ]
        )
        pre = ColumnTransformer(
            transformers=[
                ("num", num_pipe, numeric_cols),
                ("cat", cat_pipe, categorical_cols),
            ],
            remainder="drop",
        )
        return Pipeline(
            [
                ("prep", pre),
                (
                    "clf",
                    HistGradientBoostingRegressor(
                        max_iter=200,
                        learning_rate=0.05,
                        max_depth=6,
                        random_state=random_state,
                    ),
                ),
            ]
        )

    if family == "lightgbm":
        try:
            from lightgbm import LGBMRegressor
        except ImportError as exc:  # pragma: no cover - depends on env
            raise RuntimeError("LightGBM not installed") from exc
        num_pipe = SimpleImputer(strategy="median")
        cat_pipe = Pipeline(
            [
                ("impute", SimpleImputer(strategy="most_frequent")),
                (
                    "encode",
                    OneHotEncoder(handle_unknown="ignore", sparse_output=False, max_categories=64),
                ),
            ]
        )
        pre = ColumnTransformer(
            transformers=[
                ("num", num_pipe, numeric_cols),
                ("cat", cat_pipe, categorical_cols),
            ],
            remainder="drop",
        )
        return Pipeline(
            [
                ("prep", pre),
                (
                    "clf",
                    LGBMRegressor(
                        n_estimators=200,
                        learning_rate=0.05,
                        num_leaves=31,
                        random_state=random_state,
                        verbose=-1,
                    ),
                ),
            ]
        )

    raise ValueError(f"Unknown regressor family: {family}")


def fit_regressor(
    df_train: pd.DataFrame,
    feature_cols: list[str],
    target_col: str = "y",
    val_fraction: float = 0.2,
    families: Iterable[str] = ("hgb", "lightgbm", "ridge"),
    random_state: int = 42,
) -> FittedRegressor:
    """Fit each requested family, pick the lowest-validation-MAE candidate.

    LightGBM is silently skipped if it isn't installed.
    """
    numeric_cols, categorical_cols = _split_feature_types(df_train, feature_cols)

    if val_fraction <= 0 or len(df_train) < 4:
        df_inner_train, df_inner_val = df_train, df_train
    else:
        df_inner_train, df_inner_val = train_test_split(
            df_train,
            test_size=val_fraction,
            random_state=random_state,
            shuffle=True,
        )

    X_tr = df_inner_train[feature_cols]
    y_tr = df_inner_train[target_col].astype(float)
    X_va = df_inner_val[feature_cols]
    y_va = df_inner_val[target_col].astype(float)

    candidates: list[FittedRegressor] = []
    for family in families:
        try:
            pipeline = _build_pipeline(family, numeric_cols, categorical_cols, random_state)
            pipeline.fit(X_tr, y_tr)
        except RuntimeError as exc:
            LOGGER.info("Skipping family %s: %s", family, exc)
            continue
        y_pred = pipeline.predict(X_va)
        mae = float(mean_absolute_error(y_va, y_pred))
        LOGGER.info("Regressor %s val MAE: %.3f", family, mae)
        candidates.append(
            FittedRegressor(
                pipeline=pipeline,
                family=family,
                feature_cols=list(feature_cols),
                val_mae=mae,
            )
        )

    if not candidates:
        raise RuntimeError("No regressor families could be fit (all skipped or errored).")

    best = min(candidates, key=lambda c: c.val_mae)
    LOGGER.info("Picked %s (val MAE %.3f)", best.family, best.val_mae)
    return best


def predict_months_to_close(
    fitted: FittedRegressor,
    df_score: pd.DataFrame,
) -> pd.Series:
    """Return integer months-to-close per row, clipped to [0, 24]."""
    X = df_score[fitted.feature_cols]
    raw = fitted.pipeline.predict(X)
    clipped = np.clip(raw, PREDICTION_LOWER, PREDICTION_UPPER)
    rounded = np.rint(clipped).astype(int)
    return pd.Series(rounded, index=df_score.index)


def build_training_set(
    df_panel: pd.DataFrame,
    actuals: pd.DataFrame,
    y_lower: int = 0,
    y_upper: int = 24,
) -> pd.DataFrame:
    """Attach actuals to ``df_panel``, compute regression target, sanity-filter.

    Returns rows where the opp has actually closed and the resulting
    ``y = months_to_close`` is in ``[y_lower, y_upper]``.
    """
    from .validation import _attach_actual_close_month

    df = _attach_actual_close_month(df_panel, actuals)
    df = df.dropna(subset=["actual_close_month"]).copy()
    if df.empty:
        df["y"] = pd.Series(dtype=float)
        return df
    df["y"] = compute_months_to_close(df["snapshot_month"], df["actual_close_month"])
    df = df[(df["y"] >= y_lower) & (df["y"] <= y_upper)].copy()
    df["y"] = df["y"].astype(int)
    return df
