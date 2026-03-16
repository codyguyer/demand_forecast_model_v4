"""Sandbox-only helpers for pure opportunity timing reviews."""

from __future__ import annotations

from typing import Iterable

import pandas as pd


def build_timing_review(
    line_scores: pd.DataFrame,
    product_code: str,
    business_unit: str = "D100",
    top_n: int = 4,
    horizons: Iterable[int] = range(1, 13),
) -> pd.DataFrame:
    if line_scores.empty:
        return pd.DataFrame()

    review = line_scores.copy()
    review["product_code"] = review["product_code"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    review["business_unit"] = review["business_unit"].astype(str).str.strip().str.upper()
    review = review[
        review["product_code"].eq(str(product_code).strip())
        & review["business_unit"].eq(str(business_unit).strip().upper())
    ].copy()
    if review.empty:
        return review

    review["snapshot_month"] = pd.to_datetime(review["snapshot_month"], errors="coerce").dt.to_period("M").astype(str)
    review["open_expected_close_month"] = pd.to_datetime(
        review.get("expected_close_date_clean"), errors="coerce"
    ).dt.to_period("M").astype(str)
    review["quantity"] = pd.to_numeric(review.get("quantity"), errors="coerce").fillna(0.0)
    review["p_close_won_total"] = pd.to_numeric(review.get("p_close_won_total"), errors="coerce").fillna(0.0)
    review["p_close_lost_or_not_won"] = pd.to_numeric(
        review.get("p_close_lost_or_not_won"), errors="coerce"
    ).fillna(0.0)
    review["expected_units_total"] = 0.0
    for horizon in horizons:
        col = f"expected_units_m{int(horizon)}"
        if col in review.columns:
            review[col] = pd.to_numeric(review[col], errors="coerce").fillna(0.0)
            review["expected_units_total"] += review[col]
    review["top_close_month_1_ranked"] = review.get("top_close_month_1")
    review["top_close_pct_1_ranked"] = pd.to_numeric(review.get("top_close_pct_1"), errors="coerce").fillna(0.0)

    preferred_cols = [
        "snapshot_month",
        "business_unit",
        "product_code",
        "open_expected_close_month",
        "account_name",
        "opportunity_name",
        "opportunity_owner",
        "opportunity_id",
        "opp_key",
        "stage",
        "quantity",
        "months_in_pipeline",
        "months_to_expected_close",
        "stage_duration",
        "pushes_last_3",
        "pushes_last_6",
        "owner_historical_win_rate",
        "product_close_rate",
        "p_close_won_total",
        "p_close_lost_or_not_won",
        "expected_units_total",
    ]
    for horizon in horizons:
        preferred_cols.append(f"p_close_won_m{int(horizon)}")
    for horizon in horizons:
        preferred_cols.append(f"expected_units_m{int(horizon)}")
    for rank in range(1, top_n + 1):
        preferred_cols.extend([f"top_close_month_{rank}", f"top_close_pct_{rank}"])

    existing_cols = [col for col in preferred_cols if col in review.columns]
    review = review[existing_cols].copy()
    review = review.sort_values(
        ["expected_units_total", "p_close_won_total", "quantity"],
        ascending=[False, False, False],
    ).reset_index(drop=True)
    return review
