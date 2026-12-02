"""Train a baseline hazard model with logistic regression."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Iterable, Tuple

import joblib
import numpy as np
import pandas as pd
from sklearn.calibration import CalibratedClassifierCV
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import log_loss, roc_auc_score
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, OrdinalEncoder, StandardScaler

LOGGER = logging.getLogger(__name__)

DEFAULT_MODEL_PATH = Path("models/hazard_model.pkl")


def _to_period_month(value: object) -> pd.Period | None:
    if value is None or (isinstance(value, float) and np.isnan(value)):
        return None
    if isinstance(value, pd.Period):
        return value.asfreq("M")
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return None
    return parsed.to_period("M")


def _get_feature_columns(df: pd.DataFrame) -> Tuple[list[str], list[str]]:
    exclude = {
        "y",
        "actual_close_month",
        "actual_close_date",
        "snapshot_month",
        "line_key",
        "opp_key",
        "opp_key_day",
        "opp_key_month",
        "opp_key_fallback_day",
        "opp_key_fallback_month",
        "opportunity_id",
        "account_name",
        "opportunity_name",
        "created_date",
        "expected_close_date_clean",
        "expected_close_month",
    }
    columns = [col for col in df.columns if col not in exclude]
    numeric_cols = []
    categorical_cols = []
    for col in columns:
        if pd.api.types.is_numeric_dtype(df[col]):
            numeric_cols.append(col)
        elif pd.api.types.is_bool_dtype(df[col]):
            categorical_cols.append(col)
        else:
            categorical_cols.append(col)
    return numeric_cols, categorical_cols


def _total_categorical_levels(df: pd.DataFrame, categorical_cols: Iterable[str]) -> int:
    return int(sum(df[c].nunique(dropna=False) for c in categorical_cols))


def _build_preprocessor(df: pd.DataFrame, numeric_cols: Iterable[str], categorical_cols: Iterable[str]) -> ColumnTransformer:
    level_total = _total_categorical_levels(df, categorical_cols)
    if level_total > 5000:
        LOGGER.warning("High cardinality categorical features (total=%d). Using sparse OHE.", level_total)
        encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=True)
    else:
        encoder = OneHotEncoder(handle_unknown="ignore", sparse_output=False)
    num_pipe = Pipeline(
        steps=[
            ("impute", SimpleImputer(strategy="median")),
            ("scale", StandardScaler()),
        ]
    )
    cat_pipe = Pipeline(
        steps=[
            ("impute", SimpleImputer(strategy="most_frequent")),
            ("encode", encoder),
        ]
    )
    return ColumnTransformer(
        transformers=[
            ("num", num_pipe, list(numeric_cols)),
            ("cat", cat_pipe, list(categorical_cols)),
        ],
        remainder="drop",
    )


def _build_pipeline(
    df: pd.DataFrame,
    numeric_cols: Iterable[str],
    categorical_cols: Iterable[str],
) -> Pipeline:
    for c in categorical_cols:
        LOGGER.info("categorical %s unique=%d", c, df[c].nunique(dropna=False))
    preprocessor = _build_preprocessor(df, numeric_cols, categorical_cols)
    clf = LogisticRegression(
        penalty="l2",
        solver="lbfgs",
        max_iter=200,
        n_jobs=None,
    )
    return Pipeline([("prep", preprocessor), ("clf", clf)])


def _build_histgb_preprocessor(
    numeric_cols: Iterable[str],
    categorical_cols: Iterable[str],
) -> ColumnTransformer:
    num_pipe = Pipeline(
        steps=[
            ("impute", SimpleImputer(strategy="median")),
        ]
    )
    cat_pipe = Pipeline(
        steps=[
            ("impute", SimpleImputer(strategy="most_frequent")),
            (
                "encode",
                OrdinalEncoder(
                    handle_unknown="use_encoded_value",
                    unknown_value=-1,
                    encoded_missing_value=-1,
                ),
            ),
        ]
    )
    return ColumnTransformer(
        transformers=[
            ("num", num_pipe, list(numeric_cols)),
            ("cat", cat_pipe, list(categorical_cols)),
        ],
        remainder="drop",
    )


def _calibration_by_decile(y_true: np.ndarray, y_prob: np.ndarray) -> pd.DataFrame:
    data = pd.DataFrame({"y": y_true, "p": y_prob})
    data = data.dropna()
    if data.empty:
        return pd.DataFrame(columns=["decile", "count", "mean_pred", "actual_rate"])
    data["decile"] = pd.qcut(data["p"], 10, labels=False, duplicates="drop")
    grouped = (
        data.groupby("decile")
        .agg(
            count=("y", "size"),
            mean_pred=("p", "mean"),
            actual_rate=("y", "mean"),
        )
        .reset_index()
        .sort_values("decile")
    )
    return grouped


def _fit_calibrator(
    estimator,
    X_val: np.ndarray,
    y_val: np.ndarray,
    method: str = "sigmoid",
) -> CalibratedClassifierCV:
    # sklearn 1.8 removed cv="prefit"; use FrozenEstimator + cv >= 2 instead.
    try:
        from sklearn.frozen import FrozenEstimator

        calibrator = CalibratedClassifierCV(
            FrozenEstimator(estimator), method=method, cv=2
        )
    except ImportError:
        calibrator = CalibratedClassifierCV(estimator, method=method, cv="prefit")
    calibrator.fit(X_val, y_val)
    return calibrator


def train_hazard_model(
    df_train: pd.DataFrame,
    cutoff_month: object,
    model_path: Path | str = DEFAULT_MODEL_PATH,
) -> Dict[str, object]:
    if df_train.empty:
        raise ValueError("Training data is empty.")

    df = df_train.copy()
    df["snapshot_month"] = df["snapshot_month"].apply(_to_period_month)
    cutoff = _to_period_month(cutoff_month)
    if cutoff is None:
        raise ValueError("cutoff_month could not be parsed.")

    train_mask = df["snapshot_month"].apply(lambda x: x is not None and x <= cutoff)
    val_mask = df["snapshot_month"].apply(lambda x: x is not None and x > cutoff)

    df_train_split = df.loc[train_mask].copy()
    df_val_split = df.loc[val_mask].copy()

    if df_train_split.empty or df_val_split.empty:
        raise ValueError("Time split resulted in empty train or validation set.")

    numeric_cols, categorical_cols = _get_feature_columns(df_train_split)
    if "horizon" not in numeric_cols and "horizon" not in categorical_cols:
        raise ValueError("Expected 'horizon' column in training data.")

    pipeline = _build_pipeline(df_train_split, numeric_cols, categorical_cols)
    X_train = df_train_split[numeric_cols + categorical_cols]
    y_train = df_train_split["y"].astype(int)

    pipeline.fit(X_train, y_train)

    X_val = df_val_split[numeric_cols + categorical_cols]
    y_val = df_val_split["y"].astype(int)
    LOGGER.info("X_train shape: %s", X_train.shape)
    LOGGER.info("X_val shape: %s", X_val.shape)
    y_prob = pipeline.predict_proba(X_val)[:, 1]  # noqa: F841
    calibrator = _fit_calibrator(pipeline, X_val, y_val)
    y_prob_cal = calibrator.predict_proba(X_val)[:, 1]

    auc = roc_auc_score(y_val, y_prob_cal)
    loss = log_loss(y_val, y_prob_cal, labels=[0, 1])
    calibration = _calibration_by_decile(y_val.to_numpy(), y_prob_cal)

    model_path = Path(model_path)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "pipeline": pipeline,
            "calibrator": calibrator,
            "calibration_input": "raw",
            "numeric_cols": numeric_cols,
            "categorical_cols": categorical_cols,
            "cutoff_month": str(cutoff),
        },
        model_path,
    )

    LOGGER.info("Validation AUC: %.4f", auc)
    LOGGER.info("Validation log loss: %.4f", loss)
    LOGGER.info("Saved model to %s", model_path)

    return {
        "auc": auc,
        "log_loss": loss,
        "calibration": calibration,
        "model_path": model_path,
        "train_rows": len(df_train_split),
        "val_rows": len(df_val_split),
    }


def train_lightgbm(
    df_train: pd.DataFrame,
    cutoff_month: object,
    model_path: Path | str = Path("models/lgbm_hazard_model.pkl"),
) -> Dict[str, object]:
    try:
        import lightgbm as lgb
    except Exception as exc:  # pragma: no cover - optional dependency
        raise RuntimeError("lightgbm is required for train_lightgbm") from exc

    if df_train.empty:
        raise ValueError("Training data is empty.")

    df = df_train.copy()
    df["snapshot_month"] = df["snapshot_month"].apply(_to_period_month)
    cutoff = _to_period_month(cutoff_month)
    if cutoff is None:
        raise ValueError("cutoff_month could not be parsed.")

    train_mask = df["snapshot_month"].apply(lambda x: x is not None and x <= cutoff)
    val_mask = df["snapshot_month"].apply(lambda x: x is not None and x > cutoff)

    df_train_split = df.loc[train_mask].copy()
    df_val_split = df.loc[val_mask].copy()

    if df_train_split.empty or df_val_split.empty:
        raise ValueError("Time split resulted in empty train or validation set.")

    numeric_cols, categorical_cols = _get_feature_columns(df_train_split)
    if "horizon" not in numeric_cols and "horizon" not in categorical_cols:
        raise ValueError("Expected 'horizon' column in training data.")

    for c in categorical_cols:
        LOGGER.info("categorical %s unique=%d", c, df_train_split[c].nunique(dropna=False))
    preprocessor = _build_preprocessor(df_train_split, numeric_cols, categorical_cols)

    X_train = preprocessor.fit_transform(df_train_split[numeric_cols + categorical_cols])
    y_train = df_train_split["y"].astype(int).to_numpy()
    X_val = preprocessor.transform(df_val_split[numeric_cols + categorical_cols])
    y_val = df_val_split["y"].astype(int).to_numpy()
    LOGGER.info("X_train shape: %s", X_train.shape)
    LOGGER.info("X_val shape: %s", X_val.shape)

    feature_names = []
    try:
        cat_names = preprocessor.named_transformers_["cat"].get_feature_names_out(categorical_cols)
        feature_names = list(numeric_cols) + list(cat_names)
    except Exception:
        feature_names = list(numeric_cols) + list(categorical_cols)

    model = lgb.LGBMClassifier(
        objective="binary",
        learning_rate=0.05,
        num_leaves=31,
        n_estimators=500,
        subsample=0.9,
        colsample_bytree=0.9,
    )

    model.fit(
        X_train,
        y_train,
        eval_set=[(X_val, y_val)],
        eval_metric="binary_logloss",
        early_stopping_rounds=50,
        verbose=50,
    )

    y_prob = model.predict_proba(X_val)[:, 1]  # noqa: F841
    calibrator = _fit_calibrator(model, X_val, y_val)
    y_prob_cal = calibrator.predict_proba(X_val)[:, 1]
    auc = roc_auc_score(y_val, y_prob_cal)
    loss = log_loss(y_val, y_prob_cal, labels=[0, 1])
    calibration = _calibration_by_decile(y_val, y_prob_cal)

    importance = pd.DataFrame(
        {
            "feature": feature_names,
            "importance_gain": model.feature_importance(importance_type="gain"),
        }
    ).sort_values("importance_gain", ascending=False)

    model_path = Path(model_path)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "model": model,
            "preprocessor": preprocessor,
            "calibrator": calibrator,
            "calibration_input": "transformed",
            "numeric_cols": numeric_cols,
            "categorical_cols": categorical_cols,
            "cutoff_month": str(cutoff),
            "feature_importance": importance,
        },
        model_path,
    )

    LOGGER.info("Validation AUC: %.4f", auc)
    LOGGER.info("Validation log loss: %.4f", loss)
    LOGGER.info("Saved LightGBM model to %s", model_path)

    return {
        "auc": auc,
        "log_loss": loss,
        "calibration": calibration,
        "feature_importance": importance,
        "model_path": model_path,
        "train_rows": len(df_train_split),
        "val_rows": len(df_val_split),
    }


def train_hist_gradient_boosting(
    df_train: pd.DataFrame,
    cutoff_month: object,
    model_path: Path | str = Path("models/hgbt_hazard_model.pkl"),
) -> Dict[str, object]:
    if df_train.empty:
        raise ValueError("Training data is empty.")

    df = df_train.copy()
    df["snapshot_month"] = df["snapshot_month"].apply(_to_period_month)
    cutoff = _to_period_month(cutoff_month)
    if cutoff is None:
        raise ValueError("cutoff_month could not be parsed.")

    train_mask = df["snapshot_month"].apply(lambda x: x is not None and x <= cutoff)
    val_mask = df["snapshot_month"].apply(lambda x: x is not None and x > cutoff)

    df_train_split = df.loc[train_mask].copy()
    df_val_split = df.loc[val_mask].copy()

    if df_train_split.empty or df_val_split.empty:
        raise ValueError("Time split resulted in empty train or validation set.")

    numeric_cols, categorical_cols = _get_feature_columns(df_train_split)
    if "horizon" not in numeric_cols and "horizon" not in categorical_cols:
        raise ValueError("Expected 'horizon' column in training data.")

    preprocessor = _build_histgb_preprocessor(numeric_cols, categorical_cols)
    X_train = preprocessor.fit_transform(df_train_split[numeric_cols + categorical_cols])
    y_train = df_train_split["y"].astype(int).to_numpy()
    X_val = preprocessor.transform(df_val_split[numeric_cols + categorical_cols])
    y_val = df_val_split["y"].astype(int).to_numpy()
    LOGGER.info("X_train shape: %s", X_train.shape)
    LOGGER.info("X_val shape: %s", X_val.shape)

    model = HistGradientBoostingClassifier(
        learning_rate=0.05,
        max_depth=6,
        max_iter=300,
        min_samples_leaf=50,
        random_state=42,
    )
    model.fit(X_train, y_train)

    calibrator = _fit_calibrator(model, X_val, y_val)
    y_prob_cal = calibrator.predict_proba(X_val)[:, 1]
    auc = roc_auc_score(y_val, y_prob_cal)
    loss = log_loss(y_val, y_prob_cal, labels=[0, 1])
    calibration = _calibration_by_decile(y_val, y_prob_cal)

    model_path = Path(model_path)
    model_path.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(
        {
            "model": model,
            "preprocessor": preprocessor,
            "calibrator": calibrator,
            "calibration_input": "transformed",
            "numeric_cols": numeric_cols,
            "categorical_cols": categorical_cols,
            "cutoff_month": str(cutoff),
        },
        model_path,
    )

    LOGGER.info("Validation AUC: %.4f", auc)
    LOGGER.info("Validation log loss: %.4f", loss)
    LOGGER.info("Saved HistGradientBoosting model to %s", model_path)

    return {
        "auc": auc,
        "log_loss": loss,
        "calibration": calibration,
        "model_path": model_path,
        "train_rows": len(df_train_split),
        "val_rows": len(df_val_split),
    }
