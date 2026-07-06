"""Forward-path plausibility screen shared by stage 1 and stage 3.

Explosive over-differenced SARIMA/SARIMAX candidates can look fine on the
holdout yet produce absurd 12-month forward paths (the 225/255/QC1/SS-Kennels
spike class). The per-point blend bounds clip individual outliers but pass
paths whose every point sits under the clip while the trajectory compounds.
This module vetoes a whole forward VECTOR against the SKU's own recent
history. All checks fail-open: insufficient or degenerate history means no
veto, so sparse/new SKUs are never silently suppressed.
"""

from typing import Optional, Sequence, Tuple

import numpy as np
import pandas as pd

FORWARD_VETO_MAX_RATIO = 3.0
FORWARD_VETO_SUM_RATIO = 2.5
FORWARD_VETO_GROWTH_RATIO = 4.0
FORWARD_VETO_MIN_HISTORY = 12
FORWARD_VETO_GROWTH_TAIL = 6


def evaluate_forward_path(
    path: Sequence[float],
    history: pd.Series,
    max_ratio: float = FORWARD_VETO_MAX_RATIO,
    sum_ratio: float = FORWARD_VETO_SUM_RATIO,
    growth_ratio: float = FORWARD_VETO_GROWTH_RATIO,
    min_history_months: int = FORWARD_VETO_MIN_HISTORY,
) -> Tuple[bool, str]:
    """Return (vetoed, reason) for a forward forecast path vs actual history.

    Rules (any one vetoes):
    1. max(path) > max_ratio * max(trailing-36 actuals)
    2. sum(path) > sum_ratio * trailing-12 actuals sum (only when that sum > 0)
    3. final point > growth_ratio * median(positive trailing-12 actuals) while
       the last FORWARD_VETO_GROWTH_TAIL points are monotonically nondecreasing
       (compounding-growth signature)
    """
    y = pd.to_numeric(pd.Series(history), errors="coerce").dropna().astype(float)
    if len(y) < min_history_months:
        return False, "insufficient_history"

    fc = np.asarray(pd.to_numeric(pd.Series(list(path)), errors="coerce"), dtype=float)
    fc = fc[np.isfinite(fc)]
    if fc.size == 0:
        return False, "empty_path"
    # Negative points are a collapse symptom, not an explosion; the downstream
    # forecast floor handles them. Evaluate magnitude rules on the positive part.
    fc = np.clip(fc, 0.0, None)

    trailing_36 = y.tail(36)
    trailing_12 = y.tail(12)

    ref_max = float(trailing_36.max())
    if ref_max > 0:
        path_max = float(fc.max())
        if path_max > max_ratio * ref_max:
            return True, f"max_ratio={path_max / ref_max:.2f}>{max_ratio:.2f}"

    trailing_sum = float(trailing_12.sum())
    if trailing_sum > 0 and fc.size >= 12:
        path_sum = float(fc[:12].sum())
        if path_sum > sum_ratio * trailing_sum:
            return True, f"sum_ratio={path_sum / trailing_sum:.2f}>{sum_ratio:.2f}"

    positive_12 = trailing_12[trailing_12 > 0]
    if not positive_12.empty and fc.size >= FORWARD_VETO_GROWTH_TAIL:
        med = float(positive_12.median())
        tail = fc[-FORWARD_VETO_GROWTH_TAIL:]
        monotone = bool(np.all(np.diff(tail) >= -1e-9))
        final_ratio = float(fc[-1]) / med if med > 0 else 0.0
        if monotone and final_ratio > growth_ratio:
            return True, f"growth_ratio={final_ratio:.2f}>{growth_ratio:.2f} monotone_tail"

    return False, ""


def forward_path_from_fit(
    fit_result,
    steps: int,
    exog_future: Optional[pd.DataFrame] = None,
) -> Optional[np.ndarray]:
    """Forecast `steps` ahead from a fitted statsmodels result, or None on failure."""
    try:
        fc = fit_result.forecast(steps=steps, exog=exog_future)
        arr = np.asarray(pd.to_numeric(pd.Series(fc), errors="coerce"), dtype=float)
        if not np.isfinite(arr).any():
            return None
        return arr
    except Exception:
        return None


def constant_future_exog(
    exog: Optional[pd.DataFrame],
    steps: int,
    trailing_months: int = 12,
) -> Optional[pd.DataFrame]:
    """Hold future exog constant at the trailing-N mean (no future exog exists
    at simulation time; a level-hold isolates the order's own dynamics)."""
    if exog is None:
        return None
    exog_df = pd.DataFrame(exog)
    if exog_df.empty:
        return None
    means = exog_df.tail(trailing_months).mean()
    return pd.DataFrame(
        {col: [float(means[col])] * steps for col in exog_df.columns}
    )
