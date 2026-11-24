from __future__ import annotations

import re
from typing import Callable

import pandas as pd

from .pipeline_zero_line import apply_to_quantity as _zero_line_quantity

CANONICAL_RENAMES = [
    (re.compile(r"folding kennels", flags=re.IGNORECASE), "Space Savers"),
    (re.compile(r"artisan casework", flags=re.IGNORECASE), "Artizan Casework"),
]


def canonicalize_text(value) -> str | None:
    if pd.isna(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    for pattern, replacement in CANONICAL_RENAMES:
        if pattern.search(text):
            return replacement
    return text


def _normalize_lookup_key(value) -> str | None:
    text = canonicalize_text(value)
    return text.upper() if text else None


def _parse_stage_number(value) -> int | None:
    text = canonicalize_text(value)
    if not text:
        return None
    match = re.match(r"^\s*(\d+)", text)
    if not match:
        return None
    return int(match.group(1))


def _coerce_month_start(series: pd.Series) -> pd.Series:
    parsed = series.apply(lambda value: pd.to_datetime(value, errors="coerce"))
    return parsed.dt.to_period("M").dt.to_timestamp()


def _numeric(series: pd.Series) -> pd.Series:
    return pd.to_numeric(series, errors="coerce").fillna(0.0)


def build_stage_4_7_monthly_totals(
    pipeline_df: pd.DataFrame,
    reference_df: pd.DataFrame,
    normalize_value: Callable[[object], str | None] | None = None,
    zero_line_policy: str | None = None,
) -> pd.DataFrame:
    if pipeline_df.empty:
        return pd.DataFrame(
            columns=[
                "month_value",
                "group_key",
                "bu_code",
                "sum_quantity",
                "sum_total_price",
                "sum_factored_revenue",
                "sum_factored_quantity",
            ]
        )

    normalizer = normalize_value or canonicalize_text

    ref = reference_df.copy()
    if ref.empty:
        ref = pd.DataFrame(columns=["business_unit_code", "salesforce_product_name", "group_key"])
    for col in ("business_unit_code", "salesforce_product_name", "group_key"):
        if col not in ref.columns:
            ref[col] = pd.NA
    ref["business_unit_code"] = ref["business_unit_code"].map(normalizer)
    ref["salesforce_product_name_norm"] = ref["salesforce_product_name"].map(_normalize_lookup_key)
    ref["group_key"] = ref["group_key"].map(normalizer)
    ref = ref.dropna(subset=["business_unit_code", "salesforce_product_name_norm", "group_key"])
    ref = ref.drop_duplicates(subset=["business_unit_code", "salesforce_product_name_norm"], keep="last")

    frame = pipeline_df.copy()
    for col in (
        "Month",
        "Business Unit",
        "Product Code",
        "Current OSC Product Name",
        "Stage",
        "Probability",
        "Quantity",
        "Total Price",
        "Factored Revenue",
        "Factored Quantity",
    ):
        if col not in frame.columns:
            frame[col] = pd.NA

    frame["month_value"] = _coerce_month_start(frame["Month"])
    frame["bu_code"] = frame["Business Unit"].map(normalizer)
    frame["stage_num"] = frame["Stage"].map(_parse_stage_number)
    frame["current_osc_product_name_norm"] = frame["Current OSC Product Name"].map(_normalize_lookup_key)
    frame["product_code_norm"] = frame["Product Code"].map(_normalize_lookup_key)
    # 0%/$0 rule (2026-11-23): such a line adds 0 to the unfactored quantity.
    frame["quantity_value"] = _zero_line_quantity(
        _numeric(frame["Quantity"]), frame["Probability"], frame["Total Price"], zero_line_policy
    )
    frame["total_price_value"] = _numeric(frame["Total Price"])
    frame["factored_revenue_value"] = _numeric(frame["Factored Revenue"])
    frame["factored_quantity_value"] = _numeric(frame["Factored Quantity"])
    frame = frame[frame["month_value"].notna() & frame["bu_code"].notna()]
    frame = frame[frame["stage_num"].between(4, 7, inclusive="both")]
    frame = frame.reset_index(drop=True)
    if frame.empty:
        return pd.DataFrame(
            columns=[
                "month_value",
                "group_key",
                "bu_code",
                "sum_quantity",
                "sum_total_price",
                "sum_factored_revenue",
                "sum_factored_quantity",
            ]
        )

    by_name = frame.merge(
        ref[["business_unit_code", "salesforce_product_name_norm", "group_key"]],
        how="left",
        left_on=["bu_code", "current_osc_product_name_norm"],
        right_on=["business_unit_code", "salesforce_product_name_norm"],
    )
    by_code = frame.merge(
        ref[["business_unit_code", "salesforce_product_name_norm", "group_key"]],
        how="left",
        left_on=["bu_code", "product_code_norm"],
        right_on=["business_unit_code", "salesforce_product_name_norm"],
    )
    frame["group_key"] = by_name["group_key"].where(by_name["group_key"].notna(), by_code["group_key"])
    frame = frame.dropna(subset=["group_key"])

    grouped = (
        frame.groupby(["month_value", "group_key", "bu_code"], as_index=False, dropna=False)
        .agg(
            sum_quantity=("quantity_value", "sum"),
            sum_total_price=("total_price_value", "sum"),
            sum_factored_revenue=("factored_revenue_value", "sum"),
            sum_factored_quantity=("factored_quantity_value", "sum"),
        )
        .sort_values(["month_value", "group_key", "bu_code"])
        .reset_index(drop=True)
    )
    return grouped
