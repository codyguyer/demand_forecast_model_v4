"""Slice the regression_validation_v3 per-opp results by lead time.

Reads validation_per_opp.parquet and recomputes hit-rate / MAE per method
within lead-time buckets. Produces three slice views:

1. Original mixed-width stated-close lead bins (back-compat, drives the
   existing "When is the salesperson's stated close most accurate?" chart).
2. Equal 3-month-wide stated-close lead bins (apples-to-apples view that
   removes the bin-width distortion in view 1).
3. Actual-close companion: bins by (actual_close_month - snapshot_T) so the
   question becomes "how accurate is each method for opps that actually
   closed within X months of the snapshot" -- this matches the natural
   mental model where every closed opp shows up in the near-term bucket.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
PARQUET = HERE.parents[1] / "outputs" / "regression_validation_v3" / "validation_per_opp.parquet"
OUT_CSV = HERE / "leadtime_slice.csv"
OUT_CSV_EQUAL = HERE / "leadtime_slice_equal3mo.csv"
OUT_CSV_ACTUAL = HERE / "actualclose_slice_equal3mo.csv"

METHODS = {
    "stated": "b_stated",
    "stage_pushed": "b_stage_pushed",
    "stage_median": "b_stage_median",
    "ml_rich": "ml_rich",
    "ml_behavior_only": "ml_behavior_only",
}

BUCKETS = [
    ("0-1 mo", 0, 1),
    ("1-3 mo", 1, 3),
    ("3-6 mo", 3, 6),
    ("6-12 mo", 6, 12),
    ("12+ mo", 12, 10_000),
]

BUCKETS_EQUAL_3MO = [
    ("0-3 mo", 0, 3),
    ("3-6 mo", 3, 6),
    ("6-9 mo", 6, 9),
    ("9-12 mo", 9, 12),
    ("12+ mo", 12, 10_000),
]


def month_int(period_or_ts):
    """Convert a pandas period[M] or Timestamp series to int months since 1970-01."""
    if pd.api.types.is_datetime64_any_dtype(period_or_ts):
        per = period_or_ts.dt.to_period("M")
    else:
        per = period_or_ts
    return per.astype("int64")  # period[M] -> months since 1970-01 epoch


def bucket_methods(df_valid: pd.DataFrame, bin_col: str, buckets: list[tuple[str, int, int]]) -> pd.DataFrame:
    """For each bucket in `buckets`, compute per-method pm0/pm1/pm3/MAE."""
    rows = []
    for label, lo, hi in buckets:
        bucket_mask = (df_valid[bin_col] >= lo) & (df_valid[bin_col] < hi)
        sub = df_valid.loc[bucket_mask]
        n = len(sub)
        if n == 0:
            continue
        row = {"bucket": label, "lead_lo": lo, "lead_hi": hi, "n": n}
        for method_name, col in METHODS.items():
            if col not in sub.columns:
                continue
            pred_month = month_int(sub[col])
            err = (pred_month - sub["actual_month_int"]).abs()
            row[f"{method_name}_pm0"] = float((err <= 0).mean())
            row[f"{method_name}_pm1"] = float((err <= 1).mean())
            row[f"{method_name}_pm3"] = float((err <= 3).mean())
            row[f"{method_name}_mae"] = float(err.mean())
        rows.append(row)
    return pd.DataFrame(rows)


def pretty_print(out: pd.DataFrame, title: str) -> None:
    cols_pm1 = ["bucket", "n"] + [f"{m}_pm1" for m in ("stated", "stage_pushed", "ml_rich")]
    cols_mae = ["bucket"] + [f"{m}_mae" for m in ("stated", "stage_pushed", "ml_rich")]

    print(f"\n=== {title} :: Hit rate within +/-1 month ===")
    pm1 = out[cols_pm1].copy()
    for c in cols_pm1[2:]:
        pm1[c] = (pm1[c] * 100).round(1).astype(str) + "%"
    print(pm1.to_string(index=False))

    print(f"\n=== {title} :: MAE in months ===")
    mae = out[cols_mae].copy()
    for c in cols_mae[1:]:
        mae[c] = mae[c].round(2)
    print(mae.to_string(index=False))

    print(f"\n=== {title} :: ml_rich vs stated (pm1 gap) ===")
    for _, r in out.iterrows():
        gap = (r["ml_rich_pm1"] - r["stated_pm1"]) * 100
        print(f"  {r['bucket']:>8s}  n={int(r['n']):>5d}  stated={r['stated_pm1']*100:5.1f}%  "
              f"ml_rich={r['ml_rich_pm1']*100:5.1f}%  gap=+{gap:5.1f} pp")


def main() -> None:
    df = pd.read_parquet(PARQUET)
    n_total = len(df)

    snap_month = month_int(df["snapshot_T"])
    stated_month = month_int(df["b_stated"])
    actual_month = month_int(df["actual_close_month"])

    df = df.assign(
        lead_time_months=stated_month - snap_month,
        actual_lead_months=actual_month - snap_month,
        actual_month_int=actual_month,
    )

    # View 1+2: same filter as the original chart (stated must be valid and >= snapshot)
    mask = df["b_stated"].notna() & (df["lead_time_months"] >= 0)
    df_valid = df.loc[mask].copy()
    print(f"Loaded {n_total:,} rows. Kept {len(df_valid):,} with stated_close >= snapshot_T.")
    print(f"Dropped {n_total - len(df_valid):,} (missing stated or stated in past).")
    print(f"Stated lead-time distribution: min={df_valid['lead_time_months'].min()}, "
          f"median={int(df_valid['lead_time_months'].median())}, "
          f"max={df_valid['lead_time_months'].max()}")

    # View 1: original mixed-width bins on stated lead time (back-compat)
    out = bucket_methods(df_valid, "lead_time_months", BUCKETS)
    out.to_csv(OUT_CSV, index=False)
    print(f"\nWrote {OUT_CSV.name} ({len(out)} bucket rows).")
    pretty_print(out, "VIEW 1 - stated lead, mixed-width bins")

    # View 2: equal 3-month-wide bins on stated lead time
    out_eq = bucket_methods(df_valid, "lead_time_months", BUCKETS_EQUAL_3MO)
    out_eq.to_csv(OUT_CSV_EQUAL, index=False)
    print(f"\nWrote {OUT_CSV_EQUAL.name} ({len(out_eq)} bucket rows).")
    pretty_print(out_eq, "VIEW 2 - stated lead, equal 3mo bins")

    # View 3: actual-close lead bins. Same row filter (so n totals match views 1/2
    # for apples-to-apples). Restrict to actual_lead_months >= 0; rows where the
    # opp closed before the snapshot are out-of-scope for a "how far ahead?" view.
    mask_actual = df["b_stated"].notna() & (df["lead_time_months"] >= 0) & (df["actual_lead_months"] >= 0)
    df_actual = df.loc[mask_actual].copy()
    n_dropped_neg = len(df_valid) - len(df_actual)
    print(f"\nActual-close view: kept {len(df_actual):,} of {len(df_valid):,} "
          f"(dropped {n_dropped_neg} where actual_close < snapshot_T).")
    print(f"Actual lead-time distribution: min={df_actual['actual_lead_months'].min()}, "
          f"median={int(df_actual['actual_lead_months'].median())}, "
          f"max={df_actual['actual_lead_months'].max()}")

    out_actual = bucket_methods(df_actual, "actual_lead_months", BUCKETS_EQUAL_3MO)
    out_actual.to_csv(OUT_CSV_ACTUAL, index=False)
    print(f"\nWrote {OUT_CSV_ACTUAL.name} ({len(out_actual)} bucket rows).")
    pretty_print(out_actual, "VIEW 3 - actual-close lead, equal 3mo bins")


if __name__ == "__main__":
    main()
