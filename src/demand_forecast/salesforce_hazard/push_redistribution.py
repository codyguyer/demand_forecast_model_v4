"""Push redistribution utilities."""

from __future__ import annotations

from typing import Iterable

import numpy as np
import pandas as pd


def compute_push_pmf(
    df_panel: pd.DataFrame,
    segment_cols: Iterable[str],
    max_shift: int = 12,
) -> pd.DataFrame:
    segment_cols = [col for col in segment_cols if col in df_panel.columns]
    if not segment_cols or "push_size_months" not in df_panel.columns:
        return pd.DataFrame()

    sizes = pd.to_numeric(df_panel["push_size_months"], errors="coerce").fillna(0)
    sizes = sizes.clip(lower=0, upper=max_shift).astype(int)

    data = df_panel[segment_cols].copy()
    data["push_size_months"] = sizes

    counts = (
        data.groupby(segment_cols + ["push_size_months"], dropna=False)
        .size()
        .rename("count")
        .reset_index()
    )
    totals = counts.groupby(segment_cols, dropna=False)["count"].sum().reset_index()
    pmf = counts.merge(totals, on=segment_cols, how="left")
    pmf["prob"] = pmf["count"] / pmf["count_y"]
    pmf = pmf.drop(columns=["count_y"]).rename(columns={"count": "count"})
    return pmf


def apply_push_redistribution(
    df_probs: pd.DataFrame,
    pmf: pd.DataFrame,
    segment_cols: Iterable[str],
    max_horizon: int = 12,
    overwrite: bool = True,
) -> pd.DataFrame:
    df = df_probs.copy()
    segment_cols = [col for col in segment_cols if col in df.columns]
    if pmf.empty or not segment_cols:
        return df

    p_cols = [f"p_m{i}" for i in range(1, max_horizon + 1) if f"p_m{i}" in df.columns]
    if not p_cols:
        return df

    # Build pmf lookup
    pmf_cols = [col for col in segment_cols if col in pmf.columns]
    pmf = pmf.copy()
    pmf["push_size_months"] = pd.to_numeric(pmf["push_size_months"], errors="coerce").fillna(0).astype(int)
    pmf["push_size_months"] = pmf["push_size_months"].clip(lower=0, upper=max_horizon)

    grouped = pmf.groupby(pmf_cols, dropna=False)

    def redistribute(sub: pd.DataFrame) -> pd.DataFrame:
        key = tuple(sub.iloc[0][pmf_cols].tolist())
        pmf_sub = grouped.get_group(key) if key in grouped.groups else None
        if pmf_sub is None:
            return sub
        pmf_vec = np.zeros(max_horizon + 1)
        for _, row in pmf_sub.iterrows():
            pmf_vec[int(row["push_size_months"])] = row["prob"]
        probs = sub[p_cols].to_numpy(dtype=float)
        out = np.zeros_like(probs)
        # Convolve each row with pmf
        for i in range(probs.shape[0]):
            for h in range(1, max_horizon + 1):
                base = 0.0
                for shift in range(0, min(h, max_horizon) + 1):
                    base += probs[i, h - 1 - shift] * pmf_vec[shift]
                out[i, h - 1] = base
        out_df = pd.DataFrame(out, columns=p_cols, index=sub.index)
        if overwrite:
            for col in p_cols:
                sub[col] = out_df[col]
        else:
            for col in p_cols:
                sub[f"{col}_redist"] = out_df[col]
        return sub

    df = df.groupby(pmf_cols, dropna=False, group_keys=False).apply(redistribute)
    return df
