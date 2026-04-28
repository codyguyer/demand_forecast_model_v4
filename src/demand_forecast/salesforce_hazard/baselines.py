"""Naive baselines for opportunity close-month prediction.

These exist so the hazard model can be measured against what sales leaders
already see in Salesforce. If the model cannot beat them, leadership has no
reason to use it.

- ``baseline_stated``: the salesperson's ``expected_close_date`` field at T.
- ``baseline_stage_median``: T + median(actual close lag) for opps historically
  observed in the same stage.
- ``baseline_stage_pushed``: ``baseline_stage_median`` + 1 month per close-date
  push observed in the trailing 6 months (uses ``pushes_last_6`` from panel).
"""

from __future__ import annotations

import numpy as np
import pandas as pd


def baseline_stated(panel_at_T: pd.DataFrame) -> pd.Series:
    return pd.to_datetime(
        panel_at_T["expected_close_date_clean"], errors="coerce"
    ).dt.to_period("M")


def fit_stage_median_lookup(history: pd.DataFrame) -> dict[str, int]:
    """Return ``{stage -> median(actual_close_month - snapshot_month) in months}``.

    Rows where ``actual_close_month`` is NaT are dropped. Median is rounded to
    the nearest integer month.
    """
    df = history.dropna(subset=["actual_close_month"]).copy()
    if df.empty:
        return {}
    snapshot_period = pd.to_datetime(df["snapshot_month"], errors="coerce").dt.to_period("M")
    actual_period = df["actual_close_month"]
    if not isinstance(actual_period.dtype, pd.PeriodDtype):
        actual_period = pd.PeriodIndex(actual_period, freq="M")
    lag = (actual_period.array.asi8 - snapshot_period.array.asi8)
    df["_lag"] = lag
    medians = df.groupby("stage")["_lag"].median()
    return {stage: int(np.rint(value)) for stage, value in medians.items()}


def baseline_stage_median(panel_at_T: pd.DataFrame, lookup: dict[str, int]) -> pd.Series:
    snapshot = pd.to_datetime(panel_at_T["snapshot_month"], errors="coerce").dt.to_period("M")
    lag = panel_at_T["stage"].map(lookup)
    valid = lag.notna()
    lag_int = lag.where(valid, 0).astype(int).to_numpy()
    out = snapshot + lag_int
    return out.where(valid, pd.NaT)


def baseline_stage_pushed(panel_at_T: pd.DataFrame, lookup: dict[str, int]) -> pd.Series:
    snapshot = pd.to_datetime(panel_at_T["snapshot_month"], errors="coerce").dt.to_period("M")
    lag = panel_at_T["stage"].map(lookup)
    pushes = pd.to_numeric(panel_at_T.get("pushes_last_6", 0), errors="coerce").fillna(0).astype(int)
    valid = lag.notna()
    total = (lag.where(valid, 0).astype(int) + pushes).to_numpy()
    out = snapshot + total
    return out.where(valid, pd.NaT)
