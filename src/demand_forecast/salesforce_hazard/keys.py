"""Key generation helpers for Salesforce pipeline records."""

from __future__ import annotations

import hashlib
import math
import re
from datetime import date, datetime
from typing import Optional

import pandas as pd


def _is_missing(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    try:
        return pd.isna(value)
    except Exception:
        return False


_SUFFIX_PATTERNS = [
    r"(-|\s)(rev|revision)\s*\d+$",
    r"\(copy\)$",
    r"\bcopy\b\s*$",
    r"v\d{1,2}$",
]
_PUNCT_RE = re.compile(r"[^\w\s/-]")


def _clean_text(text: str) -> str:
    text = _PUNCT_RE.sub(" ", text)
    for pattern in _SUFFIX_PATTERNS:
        text = re.sub(pattern, " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s*-\s*$", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def normalize_text(value: object) -> str:
    if _is_missing(value):
        return ""
    text = str(value).strip().casefold()
    if not text:
        return ""
    return _clean_text(text)


def normalize_series(series: pd.Series) -> pd.Series:
    text = series.fillna("").astype(str).str.strip().str.casefold()
    if text.empty:
        return text
    text = text.str.replace(_PUNCT_RE, " ", regex=True)
    for pattern in _SUFFIX_PATTERNS:
        text = text.str.replace(pattern, " ", regex=True, flags=re.IGNORECASE)
    text = text.str.replace(r"\s*-\s*$", " ", regex=True)
    text = text.str.replace(r"\s+", " ", regex=True).str.strip()
    return text


def normalize_date_day(value: object) -> str:
    """Return YYYY-MM-DD for a created date, or '' if missing/unparseable."""
    if _is_missing(value):
        return ""
    if isinstance(value, (datetime, date)):
        return pd.Timestamp(value).strftime("%Y-%m-%d")
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return ""
    return parsed.strftime("%Y-%m-%d")


def normalize_date_month(value: object) -> str:
    """Return YYYY-MM for a created date, or '' if missing/unparseable."""
    if _is_missing(value):
        return ""
    if isinstance(value, (datetime, date)):
        return pd.Timestamp(value).to_period("M").strftime("%Y-%m")
    parsed = pd.to_datetime(value, errors="coerce")
    if pd.isna(parsed):
        return ""
    return parsed.to_period("M").strftime("%Y-%m")


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def make_opp_key_day(account_name: object, opportunity_name: object, created_date: object) -> Optional[str]:
    account = normalize_text(account_name)
    opp = normalize_text(opportunity_name)
    created_d = normalize_date_day(created_date)
    if not account or not opp or not created_d:
        return None
    return _hash(f"{account}|{opp}|{created_d}")


def make_opp_key_month(account_name: object, opportunity_name: object, created_date: object) -> Optional[str]:
    account = normalize_text(account_name)
    opp = normalize_text(opportunity_name)
    created_m = normalize_date_month(created_date)
    if not account or not opp or not created_m:
        return None
    return _hash(f"{account}|{opp}|{created_m}")


def make_opp_key_loose(
    account_name: object,
    opportunity_name: object,
    created_date: object,
) -> Optional[str]:
    account = normalize_text(account_name)
    opportunity = normalize_text(opportunity_name)[:40]
    created = normalize_date_month(created_date)
    if not account or not opportunity or not created:
        return None
    raw = f"{account}|{opportunity}|{created}"
    return _hash(raw)


def match_unmatched_snapshots(
    df_snap: pd.DataFrame,
    df_closed: pd.DataFrame,
    threshold: float = 0.85,
) -> pd.DataFrame:
    try:
        import Levenshtein  # type: ignore
    except Exception:
        return pd.DataFrame()

    snap = df_snap.copy()
    closed = df_closed.copy()
    for col in ("account_name", "opportunity_name", "created_date"):
        if col not in snap.columns or col not in closed.columns:
            return pd.DataFrame()

    snap["account_norm"] = normalize_series(snap["account_name"])
    snap["opp_norm"] = normalize_series(snap["opportunity_name"])
    snap["created_date"] = pd.to_datetime(snap["created_date"], errors="coerce")
    closed["account_norm"] = normalize_series(closed["account_name"])
    closed["opp_norm"] = normalize_series(closed["opportunity_name"])
    closed["created_date"] = pd.to_datetime(closed["created_date"], errors="coerce")

    results = []
    for account, snap_group in snap.groupby("account_norm"):
        if not account:
            continue
        closed_group = closed[closed["account_norm"] == account]
        if closed_group.empty:
            continue
        for _, srow in snap_group.iterrows():
            sdate = srow["created_date"]
            if pd.isna(sdate):
                continue
            # Filter to +/- 90 days
            cands = closed_group[
                closed_group["created_date"].between(sdate - pd.Timedelta(days=90), sdate + pd.Timedelta(days=90))
            ]
            if cands.empty:
                continue
            for _, crow in cands.iterrows():
                ratio = Levenshtein.ratio(srow["opp_norm"], crow["opp_norm"])
                if ratio >= threshold:
                    results.append(
                        {
                            "account_name_snap": srow["account_name"],
                            "opportunity_name_snap": srow["opportunity_name"],
                            "created_date_snap": srow["created_date"],
                            "account_name_closed": crow["account_name"],
                            "opportunity_name_closed": crow["opportunity_name"],
                            "created_date_closed": crow["created_date"],
                            "ratio": ratio,
                        }
                    )
    return pd.DataFrame(results)


def make_line_key(opp_key: object, product_code: object) -> Optional[str]:
    if _is_missing(opp_key):
        return None
    product = normalize_text(product_code)
    if not product:
        return None
    raw = f"{opp_key}|{product}"
    return _hash(raw)
