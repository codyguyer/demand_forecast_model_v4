"""Reduce per-horizon close probabilities to a single predicted close month.

The hazard scorer emits probabilities `p_close_won_m1..m12` per (opportunity, snapshot).
For point-accuracy validation against actual close dates we collapse the 12-horizon
distribution into one `predicted_close_month` per row.
"""

from __future__ import annotations

from typing import Iterable

import numpy as np
import pandas as pd

HORIZONS: list[int] = list(range(1, 13))
PROB_COLS: list[str] = [f"p_close_won_m{h}" for h in HORIZONS]


def _prob_matrix(df: pd.DataFrame, horizons: Iterable[int]) -> np.ndarray:
    cols = [f"p_close_won_m{h}" for h in horizons]
    return df[cols].apply(pd.to_numeric, errors="coerce").fillna(0.0).clip(lower=0.0).to_numpy()


def predict_close_month_argmax(
    df: pd.DataFrame, horizons: Iterable[int] = HORIZONS
) -> pd.Series:
    horizons = list(horizons)
    probs = _prob_matrix(df, horizons)
    argmax_idx = probs.argmax(axis=1)
    chosen_h = np.array([horizons[i] for i in argmax_idx], dtype=int)
    snapshot = pd.to_datetime(df["snapshot_month"], errors="coerce").dt.to_period("M")
    out = snapshot + chosen_h
    out = out.where(probs.sum(axis=1) > 0, pd.NaT)
    return out


def predict_close_month_expected(
    df: pd.DataFrame, horizons: Iterable[int] = HORIZONS
) -> pd.Series:
    horizons = list(horizons)
    probs = _prob_matrix(df, horizons)
    weights = probs.sum(axis=1)
    horizon_arr = np.array(horizons, dtype=float)
    safe_weights = np.where(weights > 0, weights, 1.0)
    weighted = (probs * horizon_arr).sum(axis=1) / safe_weights
    chosen_h = np.rint(weighted).astype(int)
    snapshot = pd.to_datetime(df["snapshot_month"], errors="coerce").dt.to_period("M")
    out = snapshot + chosen_h
    out = out.where(weights > 0, pd.NaT)
    return out
