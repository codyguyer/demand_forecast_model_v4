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
    acct = normalize_series(df["account_name"])
    opp = normalize_series(df["opportunity_name"])
    created_dt = pd.to_datetime(df["created_date"], errors="coerce")
    created_day = created_dt.dt.strftime("%Y-%m-%d")
    created_month = created_dt.dt.to_period("M").astype(str)
    raw_day = acct + "|" + opp + "|" + created_day
    raw_day = raw_day.where(created_dt.notna(), None)
    df["opp_key_day"] = raw_day.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    raw_month = acct + "|" + opp + "|" + created_month
    raw_month = raw_month.where(created_dt.notna(), None)
    df["opp_key_month"] = raw_month.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    df["opp_key"] = df["opp_key_day"]
    opp_short = opp.str.slice(0, 40)
    raw_loose = acct + "|" + opp_short + "|" + created_month
    raw_loose = raw_loose.where(created_dt.notna(), None)
    df["opp_key_loose"] = raw_loose.map(
        lambda x: hashlib.sha256(x.encode("utf-8")).hexdigest() if isinstance(x, str) else None
    )
    if kind == "snapshot" and "product_code" not in df.columns:
        df["product_code"] = pd.NA
    missing_keys = df["opp_key"].isna().sum()
    if missing_keys:
        LOGGER.warning("%s rows missing opp_key: %d", kind, missing_keys)
    return df
