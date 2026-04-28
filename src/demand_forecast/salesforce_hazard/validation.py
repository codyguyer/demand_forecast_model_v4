"""Per-opportunity point-accuracy metrics for predicted close month.

The headline trust metric is hit-rate at tolerance bands:
    on what fraction of opps did the predicted close month fall within
    +/- N months of the actual close month?

These metrics are computed per (snapshot_T, method) and rolled up across
walk-forward periods by the orchestration harness.
"""

from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable

import numpy as np
import pandas as pd

from .baselines import (
    baseline_stage_median,
    baseline_stage_pushed,
    baseline_stated,
    fit_stage_median_lookup,
)
from .labels import build_hazard_rows
from .reduction import predict_close_month_argmax, predict_close_month_expected


def _to_month_index(series: pd.Series) -> np.ndarray:
    if isinstance(series.dtype, pd.PeriodDtype):
        return series.array.asi8
    periods = pd.PeriodIndex(pd.to_datetime(series, errors="coerce"), freq="M")
    return periods.asi8


def compute_hit_rates(
    predicted: pd.Series,
    actual: pd.Series,
    tolerances: Iterable[int] = (0, 1, 2, 3),
) -> dict[str, float]:
    if len(predicted) != len(actual):
        raise ValueError("predicted and actual must be the same length.")
    pred_idx = _to_month_index(predicted)
    actl_idx = _to_month_index(actual)
    NAT_SENTINEL = np.iinfo(np.int64).min
    valid = (pred_idx != NAT_SENTINEL) & (actl_idx != NAT_SENTINEL)
    n_valid = int(valid.sum())
    metrics: dict[str, float] = {"n": n_valid}
    if n_valid == 0:
        for t in tolerances:
            metrics[f"hit_rate_pm_{t}"] = float("nan")
        metrics["mae_months"] = float("nan")
        return metrics
    err = np.abs(pred_idx[valid] - actl_idx[valid])
    for t in tolerances:
        metrics[f"hit_rate_pm_{t}"] = float((err <= t).mean())
    metrics["mae_months"] = float(err.mean())
    return metrics


METHODS = ["argmax", "expected", "stated", "stage_median", "stage_pushed"]


def evaluate_snapshot(
    scored_at_T: pd.DataFrame,
    actuals: pd.DataFrame,
    stage_median_lookup: dict[str, int],
    snapshot_T: pd.Timestamp,
    tolerances: Iterable[int] = (0, 1, 2, 3),
) -> tuple[pd.DataFrame, pd.DataFrame]:
    tolerances = list(tolerances)
    df = scored_at_T.copy()
    df["snapshot_T"] = pd.Timestamp(snapshot_T)
    df["predicted_argmax"] = predict_close_month_argmax(df)
    df["predicted_expected"] = predict_close_month_expected(df)
    df["b_stated"] = baseline_stated(df)
    df["b_stage_median"] = baseline_stage_median(df, stage_median_lookup)
    df["b_stage_pushed"] = baseline_stage_pushed(df, stage_median_lookup)

    df = _attach_actual_close_month(df, actuals)
    df = df.dropna(subset=["actual_close_month"])

    keep_cols = [
        "opp_key",
        "snapshot_T",
        "stage",
        "actual_close_month",
        "predicted_argmax",
        "predicted_expected",
        "b_stated",
        "b_stage_median",
        "b_stage_pushed",
    ]
    keep_cols = [c for c in keep_cols if c in df.columns]
    per_opp = df[keep_cols].copy()

    method_columns = {
        "argmax": "predicted_argmax",
        "expected": "predicted_expected",
        "stated": "b_stated",
        "stage_median": "b_stage_median",
        "stage_pushed": "b_stage_pushed",
    }
    summary_rows = []
    for method, col in method_columns.items():
        metrics = compute_hit_rates(per_opp[col], per_opp["actual_close_month"], tolerances=tolerances)
        metrics["method"] = method
        metrics["snapshot_T"] = pd.Timestamp(snapshot_T)
        summary_rows.append(metrics)
    summary = pd.DataFrame(summary_rows)

    return per_opp, summary


def _pick_close_date(df_closed: pd.DataFrame) -> pd.Series:
    """Pick the best available "actual close date" per row.

    Priority:
      1. ``last_stage_change_date`` — mechanically stamped by Salesforce when an
         opp moves to a closed stage; not editable by salespeople. Most reliable.
      2. ``close_date_actual`` — explicit actual-close column if present.
      3. ``Close Date`` / ``close_date`` / ``close_date_expected`` — the
         salesperson's stored close date. May be a stale "expected" value, so
         used only as a last resort.
    """
    fallback = pd.Series([pd.NaT] * len(df_closed), index=df_closed.index)
    fallback = pd.to_datetime(fallback, errors="coerce")
    for col in ("close_date_actual", "Close Date", "close_date", "close_date_expected"):
        if col in df_closed.columns:
            fallback = pd.to_datetime(df_closed[col], errors="coerce")
            break

    if "last_stage_change_date" in df_closed.columns:
        primary = pd.to_datetime(df_closed["last_stage_change_date"], errors="coerce")
        result = primary.where(primary.notna(), fallback)
    else:
        result = fallback

    # Sanity filter: drop dates outside [2018-01-01, today + 6 months]. The raw
    # data has known outliers (1992 backfills, 2123 typos) that would otherwise
    # corrupt the validation ground truth.
    lower = pd.Timestamp("2018-01-01")
    upper = pd.Timestamp.today().normalize() + pd.DateOffset(months=6)
    out_of_range = (result < lower) | (result > upper)
    result = result.where(~out_of_range, pd.NaT)
    return result


_KEY_COLUMNS = ["opp_key", "opp_key_day", "opp_key_fallback_day", "opp_key_fallback_month"]


def build_actuals_table(df_closed: pd.DataFrame) -> pd.DataFrame:
    """Build a per-opp actual-close table.

    The labels module joins panel↔closed via a cascade of keys
    (``opp_key_day`` → ``opp_key_fallback_day``), because the synthesized
    ``opp_key_day`` collides poorly between snapshots and closed opps in
    real Salesforce data. Validation needs to use the same cascade.
    """
    df = df_closed.copy()
    df["actual_close_date"] = _pick_close_date(df)
    df["actual_close_month"] = df["actual_close_date"].dt.to_period("M")
    if "is_won" not in df.columns:
        df["is_won"] = False
    df = df.dropna(subset=["actual_close_month"])
    for key in _KEY_COLUMNS:
        if key not in df.columns:
            df[key] = pd.NA
    keep = df[_KEY_COLUMNS + ["actual_close_month", "is_won"]].copy()
    return keep


def _attach_actual_close_month(panel: pd.DataFrame, actuals: pd.DataFrame) -> pd.DataFrame:
    """Cascade-join ``panel`` to ``actuals`` using whichever key matches first.

    Tries ``opp_key`` → ``opp_key_day`` → ``opp_key_fallback_day``. Falls back to
    NaN for unmatched rows. Mirrors the cascade in ``labels.build_hazard_rows``.
    """
    df = panel.copy()
    filled = pd.Series(pd.NaT, index=df.index, dtype="period[M]")
    for key in ("opp_key", "opp_key_day", "opp_key_fallback_day"):
        if key not in df.columns or key not in actuals.columns:
            continue
        unmatched = filled.isna()
        if not unmatched.any():
            break
        keyed_actuals = (
            actuals.dropna(subset=[key])
            .groupby(key, as_index=False)
            .agg(actual_close_month=("actual_close_month", "min"))
        )
        merged = df.loc[unmatched, [key]].merge(
            keyed_actuals.rename(columns={"actual_close_month": "_acm_filled"}),
            on=key,
            how="left",
        )
        filled.loc[unmatched] = merged["_acm_filled"].to_numpy()
    df["actual_close_month"] = filled
    return df


def run_walk_forward_validation(
    df_panel: pd.DataFrame,
    df_closed: pd.DataFrame,
    df_uom: pd.DataFrame,
    snapshot_dates: Iterable[pd.Timestamp],
    output_dir: Path | str,
    stage_median_lookup: dict[str, int],
    train_fn: Callable | None = None,
    score_fn: Callable | None = None,
    train_lookback_months: int = 12,
    tolerances: Iterable[int] = (0, 1, 2, 3),
) -> dict:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if train_fn is None:
        from .model import train_hazard_model as train_fn  # type: ignore[assignment]
    if score_fn is None:
        from .score import score_latest_snapshot as score_fn  # type: ignore[assignment]

    actuals = build_actuals_table(df_closed)
    tolerances = list(tolerances)

    per_opp_frames: list[pd.DataFrame] = []
    summary_frames: list[pd.DataFrame] = []

    for snapshot_T in snapshot_dates:
        snapshot_T = pd.Timestamp(snapshot_T)
        cutoff_month = (snapshot_T - pd.DateOffset(months=train_lookback_months + 1)).to_period("M")
        train_window = df_panel[
            pd.to_datetime(df_panel["snapshot_month"], errors="coerce") <= snapshot_T
        ].copy()
        if {"y", "horizon"}.issubset(train_window.columns):
            df_train = train_window
        else:
            df_train = build_hazard_rows(train_window, df_closed)

        model_path = output_dir / f"model_{snapshot_T:%Y_%m}.pkl"
        train_fn(df_train, cutoff_month=cutoff_month, model_path=model_path)

        snapshot_dir = output_dir / f"snapshot_{snapshot_T:%Y_%m}"
        snapshot_dir.mkdir(parents=True, exist_ok=True)
        score_result = score_fn(
            df_panel,
            df_uom,
            model_path=model_path,
            output_dir=snapshot_dir,
            snapshot_month=snapshot_T,
        )
        scored = score_result["line_scores"]

        per_opp, summary = evaluate_snapshot(
            scored,
            actuals,
            stage_median_lookup=stage_median_lookup,
            snapshot_T=snapshot_T,
            tolerances=tolerances,
        )
        per_opp_frames.append(per_opp)
        summary_frames.append(summary)

    per_opp_all = pd.concat(per_opp_frames, ignore_index=True) if per_opp_frames else pd.DataFrame()
    summary_all = pd.concat(summary_frames, ignore_index=True) if summary_frames else pd.DataFrame()

    per_opp_path = output_dir / "validation_per_opp.parquet"
    summary_path = output_dir / "validation_summary.csv"
    per_opp_all.to_parquet(per_opp_path, index=False)
    summary_all.to_csv(summary_path, index=False)

    return {
        "per_opp_path": per_opp_path,
        "summary_path": summary_path,
        "per_opp": per_opp_all,
        "summary": summary_all,
    }


def _evaluate_rules_at_snapshot(
    panel_at_T: pd.DataFrame,
    actuals: pd.DataFrame,
    stage_median_lookup: dict[str, int],
    snapshot_T: pd.Timestamp,
    tolerances: Iterable[int],
) -> tuple[pd.DataFrame, pd.DataFrame]:
    df = panel_at_T.copy()
    df["snapshot_T"] = pd.Timestamp(snapshot_T)
    df["b_stated"] = baseline_stated(df)
    df["b_stage_median"] = baseline_stage_median(df, stage_median_lookup)
    df["b_stage_pushed"] = baseline_stage_pushed(df, stage_median_lookup)

    df = _attach_actual_close_month(df, actuals).dropna(subset=["actual_close_month"])

    keep_cols = [
        "opp_key",
        "snapshot_T",
        "stage",
        "actual_close_month",
        "b_stated",
        "b_stage_median",
        "b_stage_pushed",
    ]
    keep_cols = [c for c in keep_cols if c in df.columns]
    per_opp = df[keep_cols].copy()

    method_columns = {
        "stated": "b_stated",
        "stage_median": "b_stage_median",
        "stage_pushed": "b_stage_pushed",
    }
    summary_rows = []
    for method, col in method_columns.items():
        metrics = compute_hit_rates(
            per_opp[col], per_opp["actual_close_month"], tolerances=tolerances
        )
        metrics["method"] = method
        metrics["snapshot_T"] = pd.Timestamp(snapshot_T)
        summary_rows.append(metrics)

    return per_opp, pd.DataFrame(summary_rows)


def run_rule_only_validation(
    df_panel: pd.DataFrame,
    df_closed: pd.DataFrame,
    snapshot_dates: Iterable[pd.Timestamp],
    output_dir: Path | str,
    tolerances: Iterable[int] = (0, 1, 2, 3),
) -> dict:
    """Validate the three rule-based baselines without training the ML model.

    For each snapshot ``T``:
      1. Build a stage-median lookup from history strictly before ``T``
         (no lookahead) using opps that have actually closed before ``T``.
      2. Score every opp open at ``T`` with B-stated, B-stage-median,
         B-stage-pushed.
      3. Join to actual close months from ``df_closed`` via the cascade
         (``opp_key`` → ``opp_key_day`` → ``opp_key_fallback_day``).
      4. Compute hit rate at each tolerance band.
    """
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    actuals = build_actuals_table(df_closed)
    tolerances = list(tolerances)

    per_opp_frames: list[pd.DataFrame] = []
    summary_frames: list[pd.DataFrame] = []

    for snapshot_T in snapshot_dates:
        snapshot_T = pd.Timestamp(snapshot_T)
        snapshot_period = snapshot_T.to_period("M")

        # Build per-T stage lookup from history strictly before T to avoid lookahead.
        history_panel = df_panel[
            pd.to_datetime(df_panel["snapshot_month"], errors="coerce") < snapshot_T
        ].copy()
        if not history_panel.empty:
            hist_with_actuals = _attach_actual_close_month(history_panel, actuals)
            hist_with_actuals = hist_with_actuals.dropna(subset=["actual_close_month"])
            hist_with_actuals = hist_with_actuals[
                hist_with_actuals["actual_close_month"] < snapshot_period
            ]
            stage_lookup = fit_stage_median_lookup(hist_with_actuals)
        else:
            stage_lookup = {}

        snapshot_panel = df_panel[
            pd.to_datetime(df_panel["snapshot_month"], errors="coerce") == snapshot_T
        ].copy()
        if snapshot_panel.empty:
            continue

        per_opp, summary = _evaluate_rules_at_snapshot(
            snapshot_panel,
            actuals,
            stage_median_lookup=stage_lookup,
            snapshot_T=snapshot_T,
            tolerances=tolerances,
        )
        per_opp_frames.append(per_opp)
        summary_frames.append(summary)

    per_opp_all = pd.concat(per_opp_frames, ignore_index=True) if per_opp_frames else pd.DataFrame()
    summary_all = pd.concat(summary_frames, ignore_index=True) if summary_frames else pd.DataFrame()

    per_opp_path = output_dir / "validation_per_opp.parquet"
    summary_path = output_dir / "validation_summary.csv"
    per_opp_all.to_parquet(per_opp_path, index=False)
    summary_all.to_csv(summary_path, index=False)

    return {
        "per_opp_path": per_opp_path,
        "summary_path": summary_path,
        "per_opp": per_opp_all,
        "summary": summary_all,
        "stage_lookup_last": stage_lookup,
    }


# Feature lists for the regression validation. "behavior_only" excludes the
# salesperson's stated horizon; "rich" adds it. Features missing from the panel
# are silently dropped per snapshot.
BEHAVIOR_FEATURES: list[str] = [
    "stage",
    "business_unit",
    "product_family",
    "pushes_last_3",
    "pushes_last_6",
    "push_size_months",
    "months_in_pipeline",
    "stage_duration",
    "owner_historical_win_rate",
    "product_close_rate",
    "probability",
    "factored_quantity",
    "total_price",
]
RICH_FEATURES: list[str] = BEHAVIOR_FEATURES + ["months_to_expected_close"]


def _feature_set(variant: str) -> list[str]:
    if variant == "rich":
        return list(RICH_FEATURES)
    if variant == "behavior_only":
        return list(BEHAVIOR_FEATURES)
    raise ValueError(f"Unknown regression variant: {variant}")


def run_regression_validation(
    df_panel: pd.DataFrame,
    df_closed: pd.DataFrame,
    snapshot_dates: Iterable[pd.Timestamp],
    output_dir: Path | str,
    variants: Iterable[str] = ("rich", "behavior_only"),
    families: Iterable[str] = ("hgb", "lightgbm", "ridge"),
    train_buffer_months: int = 1,
    tolerances: Iterable[int] = (0, 1, 2, 3),
) -> dict:
    """Walk-forward ML regression validation.

    For each snapshot ``T``:
      1. Train one regressor per variant on rows with ``snapshot_month <
         T - train_buffer_months`` and a known actual close.
      2. Score every opp open at ``T`` with each fitted regressor.
      3. Compute rule baselines on the same opps (so we can compare in a
         single per-opp dataframe).
      4. Join to actuals and compute hit rates per method.

    Results are concatenated across snapshots and written to
    ``validation_per_opp.parquet`` and ``validation_summary.csv`` in
    ``output_dir``.
    """
    from .baselines import baseline_stage_median as _bsm
    from .baselines import baseline_stage_pushed as _bsp
    from .baselines import baseline_stated as _bs
    from .baselines import fit_stage_median_lookup as _fit_lookup
    from .regression import build_training_set, fit_regressor, predict_months_to_close

    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    actuals = build_actuals_table(df_closed)
    variants = list(variants)
    families = list(families)
    tolerances = list(tolerances)

    per_opp_frames: list[pd.DataFrame] = []
    summary_frames: list[pd.DataFrame] = []
    fit_diagnostics: list[dict] = []

    for snapshot_T in snapshot_dates:
        snapshot_T = pd.Timestamp(snapshot_T)
        cutoff_excl = snapshot_T - pd.DateOffset(months=train_buffer_months)

        train_window = df_panel[
            pd.to_datetime(df_panel["snapshot_month"], errors="coerce") < cutoff_excl
        ].copy()
        if train_window.empty:
            continue

        # Stage-median lookup (lookahead-free: only opps closed before T).
        history_with_actuals = _attach_actual_close_month(train_window, actuals)
        history_with_actuals = history_with_actuals.dropna(subset=["actual_close_month"])
        history_with_actuals = history_with_actuals[
            history_with_actuals["actual_close_month"] < snapshot_T.to_period("M")
        ]
        stage_lookup = _fit_lookup(history_with_actuals) if not history_with_actuals.empty else {}

        # Build the regression training set (uses _attach_actual_close_month internally).
        df_train = build_training_set(train_window, actuals)
        if df_train.empty:
            continue

        snapshot_panel = df_panel[
            pd.to_datetime(df_panel["snapshot_month"], errors="coerce") == snapshot_T
        ].copy()
        if snapshot_panel.empty:
            continue

        snapshot_panel["snapshot_T"] = pd.Timestamp(snapshot_T)
        snapshot_panel["b_stated"] = _bs(snapshot_panel)
        snapshot_panel["b_stage_median"] = _bsm(snapshot_panel, stage_lookup)
        snapshot_panel["b_stage_pushed"] = _bsp(snapshot_panel, stage_lookup)

        T_period = snapshot_T.to_period("M")
        for variant in variants:
            features = _feature_set(variant)
            features = [c for c in features if c in df_train.columns and c in snapshot_panel.columns]
            if not features:
                continue
            try:
                fitted = fit_regressor(df_train, features, target_col="y", families=families)
            except RuntimeError:
                continue
            preds = predict_months_to_close(fitted, snapshot_panel)
            snapshot_panel[f"ml_{variant}"] = pd.PeriodIndex(
                [T_period + int(p) for p in preds], freq="M"
            )
            fit_diagnostics.append(
                {
                    "snapshot_T": snapshot_T,
                    "variant": variant,
                    "family": fitted.family,
                    "val_mae": fitted.val_mae,
                    "n_train": len(df_train),
                }
            )

        scored = _attach_actual_close_month(snapshot_panel, actuals).dropna(
            subset=["actual_close_month"]
        )
        if scored.empty:
            continue

        keep_cols = [
            "opp_key",
            "snapshot_T",
            "stage",
            "actual_close_month",
            "b_stated",
            "b_stage_median",
            "b_stage_pushed",
        ] + [f"ml_{v}" for v in variants if f"ml_{v}" in scored.columns]
        keep_cols = [c for c in keep_cols if c in scored.columns]
        per_opp = scored[keep_cols].copy()

        method_columns = {
            "stated": "b_stated",
            "stage_median": "b_stage_median",
            "stage_pushed": "b_stage_pushed",
        }
        for variant in variants:
            col = f"ml_{variant}"
            if col in per_opp.columns:
                method_columns[col.replace("ml_", "ml_") if False else col[3:].replace("ml_", "")] = col
        # Re-key cleanly: ml_<variant> rather than the dance above.
        method_columns = {
            "stated": "b_stated",
            "stage_median": "b_stage_median",
            "stage_pushed": "b_stage_pushed",
        }
        for variant in variants:
            col = f"ml_{variant}"
            if col in per_opp.columns:
                method_columns[f"ml_{variant}"] = col

        summary_rows = []
        for method_name, col in method_columns.items():
            metrics = compute_hit_rates(
                per_opp[col], per_opp["actual_close_month"], tolerances=tolerances
            )
            metrics["method"] = method_name
            metrics["snapshot_T"] = pd.Timestamp(snapshot_T)
            summary_rows.append(metrics)

        per_opp_frames.append(per_opp)
        summary_frames.append(pd.DataFrame(summary_rows))

    per_opp_all = (
        pd.concat(per_opp_frames, ignore_index=True) if per_opp_frames else pd.DataFrame()
    )
    summary_all = (
        pd.concat(summary_frames, ignore_index=True) if summary_frames else pd.DataFrame()
    )

    per_opp_path = output_dir / "validation_per_opp.parquet"
    summary_path = output_dir / "validation_summary.csv"
    per_opp_all.to_parquet(per_opp_path, index=False)
    summary_all.to_csv(summary_path, index=False)

    if fit_diagnostics:
        pd.DataFrame(fit_diagnostics).to_csv(output_dir / "fit_diagnostics.csv", index=False)

    return {
        "per_opp_path": per_opp_path,
        "summary_path": summary_path,
        "per_opp": per_opp_all,
        "summary": summary_all,
        "fit_diagnostics": fit_diagnostics,
    }
