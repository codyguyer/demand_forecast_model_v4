from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from .data_prep import normalize_code


DEFAULT_RELATIVE_PATH = Path("config") / "discontinued_sku_pairs.csv"


def load_discontinued_sku_map(base_dir: Path) -> Dict[Tuple[str, str], str]:
    path = base_dir / DEFAULT_RELATIVE_PATH
    if not path.exists():
        return {}
    df = pd.read_csv(path)
    required = {"product_code", "bu_code"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(
            f"Discontinued SKU file missing required columns: {sorted(missing)} ({path})"
        )
    out: Dict[Tuple[str, str], str] = {}
    for _, row in df.iterrows():
        product = normalize_code(row.get("product_code"))
        division = normalize_code(row.get("bu_code"))
        reason = str(row.get("reason") or "discontinued").strip()
        if product and division:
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
    keys = list(zip(out["_prod_norm"], out["_div_norm"]))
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
