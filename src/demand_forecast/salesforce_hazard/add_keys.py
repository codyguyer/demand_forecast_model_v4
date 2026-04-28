from __future__ import annotations

import hashlib
import logging
from typing import Literal

import pandas as pd

from .keys import normalize_series

LOGGER = logging.getLogger(__name__)


def add_keys(df: pd.DataFrame, kind: Literal["snapshot", "closed"]) -> pd.DataFrame:
    if df.empty:
        return df.copy()
    required = {"account_name", "opportunity_name", "created_date"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Missing required columns for key generation: {', '.join(sorted(missing))}")
    df = df.copy()
    opportunity_id = (
        df["opportunity_id"].astype(str).str.strip()
        if "opportunity_id" in df.columns
        else pd.Series("", index=df.index, dtype="object")
    )
    opportunity_id = opportunity_id.where(
        opportunity_id.ne("") & opportunity_id.ne("nan") & opportunity_id.ne("None"),
        None,
    )
    # Salesforce IDs come in 15-char (case-sensitive) and 18-char (case-insensitive
    # with checksum suffix) forms. The first 15 chars are canonical. Snapshot exports
    # tend to use 18-char while closed-opps tables use 15-char; truncating both sides
    # to 15 makes the join deterministic.
    opportunity_id = opportunity_id.where(opportunity_id.isna(), opportunity_id.str[:15])
    acct = normalize_series(df["account_name"])
    opp = normalize_series(df["opportunity_name"])
    created_dt = pd.to_datetime(df["created_date"], errors="coerce")
    created_day = created_dt.dt.strftime("%Y-%m-%d")
    created_month = created_dt.dt.to_period("M").astype(str)
    raw_day = acct + "|" + opp + "|" + created_day
    raw_day = raw_day.where(created_dt.notna(), None)
    fallback_day = raw_day.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    df["opp_key_fallback_day"] = fallback_day
    raw_month = acct + "|" + opp + "|" + created_month
    raw_month = raw_month.where(created_dt.notna(), None)
    fallback_month = raw_month.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    df["opp_key_fallback_month"] = fallback_month
    opp_short = opp.str.slice(0, 40)
    raw_loose = acct + "|" + opp_short + "|" + created_month
    raw_loose = raw_loose.where(created_dt.notna(), None)
    fallback_loose = raw_loose.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    df["opp_key_fallback_loose"] = fallback_loose
    df["opp_key_day"] = fallback_day
    df["opp_key_month"] = fallback_month
    df["opp_key_loose"] = fallback_loose
    if opportunity_id.notna().any():
        df.loc[opportunity_id.notna(), "opp_key_day"] = opportunity_id[opportunity_id.notna()]
        df.loc[opportunity_id.notna(), "opp_key_month"] = opportunity_id[opportunity_id.notna()]
        df.loc[opportunity_id.notna(), "opp_key_loose"] = opportunity_id[opportunity_id.notna()]
    if kind == "snapshot" and "product_code" not in df.columns:
        df["product_code"] = pd.NA
    df["opp_key"] = df["opp_key_day"]
    missing_keys = df["opp_key"].isna().sum()
    if missing_keys:
        LOGGER.warning("%s rows missing opp_key: %d", kind, missing_keys)
    return df
