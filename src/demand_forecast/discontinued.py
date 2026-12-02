from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from .data_prep import normalize_code

DEFAULT_RELATIVE_PATH = Path("config") / "discontinued_sku_pairs.csv"
DEFAULT_CATALOG_PATH = Path("data") / "raw" / "product_catalog_master.xlsx"


def normalize_forecast_status(value: object) -> str:
    if pd.isna(value):
        return "active"
    status = str(value or "").strip().lower()
    if not status:
        return "active"
    if status not in {"active", "archived"}:
        raise ValueError(f"Unsupported forecast_status value: {value!r}")
    return status


def normalize_catalog_forecast_status(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "forecast_status" not in out.columns:
        out["forecast_status"] = "active"
    out["forecast_status"] = out["forecast_status"].apply(normalize_forecast_status)
    return out


def _catalog_archive_map(df: pd.DataFrame) -> Dict[Tuple[str, str], str]:
    normalized = normalize_catalog_forecast_status(df)
    required = {"group_key", "business_unit_code", "forecast_status"}
    missing = required - set(normalized.columns)
    if missing:
        raise ValueError(
            f"Product catalog missing required archive columns: {sorted(missing)}"
        )
    out: Dict[Tuple[str, str], str] = {}
    archived = normalized[normalized["forecast_status"] == "archived"]
    for _, row in archived.iterrows():
        product = normalize_code(row.get("group_key"))
        division = normalize_code(row.get("business_unit_code"))
        if product and division:
            out[(product, division)] = "archived"
    return out


def _catalog_controlled_keys(df: pd.DataFrame) -> set[Tuple[str, str]]:
    normalized = normalize_catalog_forecast_status(df)
    required = {"group_key", "business_unit_code"}
    missing = required - set(normalized.columns)
    if missing:
        raise ValueError(
            f"Product catalog missing required archive key columns: {sorted(missing)}"
        )
    keys: set[Tuple[str, str]] = set()
    for _, row in normalized.iterrows():
        product = normalize_code(row.get("group_key"))
        division = normalize_code(row.get("business_unit_code"))
        if product and division:
            keys.add((product, division))
    return keys


def load_discontinued_sku_map(
    base_dir: Path,
    catalog_df: pd.DataFrame | None = None,
) -> Dict[Tuple[str, str], str]:
    out: Dict[Tuple[str, str], str] = {}
    catalog_controlled_keys: set[Tuple[str, str]] = set()
    # A frame with no columns means "no catalog was loaded" (the callers' placeholder when
    # Salesforce inputs are off), so read the catalog workbook like catalog_df=None does.
    if catalog_df is not None and len(catalog_df.columns) == 0:
        catalog_df = None
    if catalog_df is not None:
        catalog_controlled_keys = _catalog_controlled_keys(catalog_df)
        out.update(_catalog_archive_map(catalog_df))
    else:
        catalog_path = base_dir / DEFAULT_CATALOG_PATH
        if catalog_path.exists():
            catalog_df = pd.read_excel(catalog_path)
            catalog_controlled_keys = _catalog_controlled_keys(catalog_df)
            out.update(_catalog_archive_map(catalog_df))

    path = base_dir / DEFAULT_RELATIVE_PATH
    if not path.exists():
        return out
    df = pd.read_csv(path)
    required = {"product_code", "bu_code"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            f"Discontinued SKU file missing required columns: {sorted(missing)} ({path})"
        )
    for _, row in df.iterrows():
        product = normalize_code(row.get("product_code"))
        division = normalize_code(row.get("bu_code"))
        reason = str(row.get("reason") or "discontinued").strip()
        if product and division and (product, division) not in out and (product, division) not in catalog_controlled_keys:
            out[(product, division)] = reason
    return out


def exclude_discontinued_rows(
    df: pd.DataFrame,
    *,
    product_col: str,
    division_col: str,
    discontinued_map: Dict[Tuple[str, str], str],
) -> tuple[pd.DataFrame, List[dict]]:
    if df.empty or not discontinued_map:
        return df, []
    out = df.copy()
    out["_prod_norm"] = out[product_col].apply(normalize_code)
    out["_div_norm"] = out[division_col].astype(str).apply(normalize_code)
    keys = list(zip(out["_prod_norm"], out["_div_norm"], strict=False))
    excluded_mask = pd.Series([key in discontinued_map for key in keys], index=out.index)
    excluded_df = out.loc[excluded_mask, [product_col, division_col, "_prod_norm", "_div_norm"]].copy()
    kept = out.loc[~excluded_mask].drop(columns=["_prod_norm", "_div_norm"])
    if excluded_df.empty:
        return kept, []
    summary = (
        excluded_df.groupby([product_col, division_col, "_prod_norm", "_div_norm"], dropna=False)
        .size()
        .reset_index(name="row_count")
    )
    excluded_pairs: List[dict] = []
    for _, row in summary.iterrows():
        key = (row["_prod_norm"], row["_div_norm"])
        excluded_pairs.append(
            {
                "product": row[product_col],
                "division": row[division_col],
                "reason": discontinued_map.get(key, "discontinued"),
                "row_count": int(row["row_count"]),
            }
        )
    excluded_pairs.sort(key=lambda x: (str(x["product"]), str(x["division"])))
    return kept, excluded_pairs
