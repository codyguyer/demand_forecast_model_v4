"""Product lifecycle transition: legacy->new product history blending and auto-cutover.

This module provides the core logic for:
1. Loading the product transition map from SQL
2. Reading legacy product history from raw Essbase files (the source of truth
   for legacy SKU-level data that gets consolidated during ingest)
3. Blending legacy product history into new products that lack sufficient data
4. Evaluating whether a new product is ready to "graduate" to its own data only
5. Writing audit records for each evaluation
"""
from __future__ import annotations

import logging
import re
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import yaml

from .data_prep import normalize_code

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Default thresholds (overridden by pipeline_defaults.yaml -> transition)
# ---------------------------------------------------------------------------
DEFAULT_THRESHOLDS = {
    "min_own_months": 30,
    "min_nonzero_months": 12,
    "cv_threshold": 1.5,
    "mae_tolerance": 0.20,
    "regression_guard": 0.50,
}

# ---------------------------------------------------------------------------
# Raw Essbase file constants
# ---------------------------------------------------------------------------
MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4,
    "MAY": 5, "JUN": 6, "JUL": 7, "AUG": 8,
    "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}

ACTUALS_SHEETS = (
    ("Essbase_raw_data_qty", 5),
    ("Essbase_raw_data_qty (Division)", 5),
)
BOOKINGS_SHEETS = (
    ("Essbase_raw_data", 3),
    ("Essbase_raw_data (division)", 3),
)

# The Manipulated_raw_data sheet has a different layout:
# col 0=Product, col 1=Division, col 4=Month (datetime), col 5=Actuals
# Header row at row 0, data starts at row 1.
MANIPULATED_SHEET = "Manipulated_raw_data"
MANIPULATED_SKIPROWS = 1


def _load_transition_thresholds(config_dir: Optional[Path] = None) -> dict:
    """Load transition thresholds from pipeline_defaults.yaml, with defaults."""
    thresholds = dict(DEFAULT_THRESHOLDS)
    if config_dir is None:
        config_dir = Path(__file__).resolve().parents[2] / "config"
    path = config_dir / "pipeline_defaults.yaml"
    if path.exists():
        with open(path, encoding="utf-8") as f:
            cfg = yaml.safe_load(f) or {}
        transition_cfg = cfg.get("transition", {})
        if isinstance(transition_cfg, dict):
            for key in DEFAULT_THRESHOLDS:
                if key in transition_cfg:
                    thresholds[key] = transition_cfg[key]
    return thresholds


# ---------------------------------------------------------------------------
# Raw Essbase reading
# ---------------------------------------------------------------------------

def _parse_fiscal_year(value: object) -> Optional[int]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    digits = re.sub(r"\D", "", str(value))
    if not digits:
        return None
    year_num = int(digits)
    return 2000 + year_num if year_num < 100 else year_num


def _parse_month_year(month_value: object, fy_value: object) -> pd.Timestamp:
    month_raw = str(month_value).strip().upper()[:3]
    year = _parse_fiscal_year(fy_value)
    month_num = MONTH_MAP.get(month_raw)
    if year is None or month_num is None:
        return pd.NaT
    return pd.Timestamp(year=year, month=month_num, day=1)


def _load_raw_essbase_series(
    workbook_path: Path,
    sheets: tuple,
    value_name: str,
) -> pd.DataFrame:
    """Load raw Essbase data from Excel, returning raw_product/Division/Month/value."""
    frames: list[pd.DataFrame] = []
    for sheet_name, skiprows in sheets:
        df = pd.read_excel(
            workbook_path,
            sheet_name=sheet_name,
            header=None,
            skiprows=skiprows,
            usecols=[0, 1, 2, 3, 4],
        )
        df.columns = ["raw_product", "Division", "raw_month", "raw_fy", value_name]
        df["Month"] = [
            _parse_month_year(m, fy)
            for m, fy in zip(df["raw_month"], df["raw_fy"], strict=False)
        ]
        df[value_name] = pd.to_numeric(df[value_name], errors="coerce")
        df["raw_product"] = df["raw_product"].astype(str).str.strip().str.upper()
        df["Division"] = df["Division"].astype(str).str.strip().str.upper()
        df = df.dropna(subset=["Month"])
        frames.append(df[["raw_product", "Division", "Month", value_name]])
    combined = pd.concat(frames, ignore_index=True)
    return (
        combined.groupby(["raw_product", "Division", "Month"], as_index=False)[value_name]
        .sum(min_count=1)
        .sort_values(["raw_product", "Division", "Month"])
        .reset_index(drop=True)
    )


def _normalize_division(raw_division: str) -> str:
    """Normalize raw Essbase division values (e.g., 'DIVISION' -> 'D200')."""
    upper = raw_division.strip().upper()
    if upper == "DIVISION":
        return "D200"
    return upper


def _build_raw_product_lookup(code: str) -> list[str]:
    """Build a list of candidate raw product codes to search for in Essbase.

    The CSV may have codes like 'M9-042' (no prefix), 'ITEM_G10' (with prefix),
    or 'PROD_LT-1200'. The raw Essbase file uses ITEM_ or PROD_ prefixes.
    We try multiple variants to find a match.
    """
    upper = code.strip().upper()
    candidates = [upper]

    # If it doesn't already have ITEM_ or PROD_ prefix, add ITEM_
    if not upper.startswith("ITEM_") and not upper.startswith("PROD_"):
        candidates.append(f"ITEM_{upper}")
        candidates.append(f"PROD_{upper}")

    # If it has a prefix, also try without it
    stripped = re.sub(r"^(PROD|ITEM)[_-]?", "", upper, flags=re.IGNORECASE)
    if stripped != upper:
        candidates.append(stripped)

    return candidates


def _load_manipulated_sheet(workbook_path: Path, value_name: str) -> pd.DataFrame:
    """Load the Manipulated_raw_data sheet which has a different layout.

    Columns: 0=Product, 1=Division, 4=Month (datetime), 5=Actuals
    """
    try:
        df = pd.read_excel(
            workbook_path,
            sheet_name=MANIPULATED_SHEET,
            header=None,
            skiprows=MANIPULATED_SKIPROWS,
            usecols=[0, 1, 4, 5],
        )
    except (ValueError, KeyError):
        return pd.DataFrame(columns=["raw_product", "Division", "Month", value_name])

    df.columns = ["raw_product", "Division", "Month", value_name]
    df["raw_product"] = df["raw_product"].astype(str).str.strip().str.upper()
    df["Division"] = df["Division"].astype(str).str.strip().str.upper()
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce")
    df[value_name] = pd.to_numeric(df[value_name], errors="coerce")
    df = df.dropna(subset=["Month", "raw_product"])
    return (
        df.groupby(["raw_product", "Division", "Month"], as_index=False)[value_name]
        .sum(min_count=1)
        .sort_values(["raw_product", "Division", "Month"])
        .reset_index(drop=True)
    )


def load_legacy_history_from_essbase(
    legacy_product_code: str,
    legacy_bu_code: str,
    essbase_dir: Path,
    blend_start_date: Optional[pd.Timestamp] = None,
) -> pd.DataFrame:
    """Load a legacy product's actuals and bookings from raw Essbase files.

    Searches the standard Essbase sheets first, then falls back to the
    Manipulated_raw_data sheet (which contains some products not in the
    standard sheets, e.g., D300 sterilizers).

    Returns a DataFrame with columns: Month, Actuals, Bookings.
    Empty DataFrame if the product is not found.
    """
    actuals_path = essbase_dir / "Actuals_raw_data.xlsx"
    bookings_path = essbase_dir / "Bookings_raw_data.xlsx"

    if not actuals_path.exists():
        logger.warning("Raw actuals file not found: %s", actuals_path)
        return pd.DataFrame(columns=["Month", "Actuals", "Bookings"])

    # Build candidate codes for matching
    candidates = _build_raw_product_lookup(legacy_product_code)
    bu_norm = normalize_code(legacy_bu_code)

    # Try standard Essbase sheets first
    raw_actuals = _load_raw_essbase_series(actuals_path, ACTUALS_SHEETS, "Actuals")
    raw_actuals["Division_norm"] = raw_actuals["Division"].apply(_normalize_division)

    match_mask = (
        raw_actuals["raw_product"].isin(candidates)
        & (raw_actuals["Division_norm"] == bu_norm)
    )
    legacy_actuals = raw_actuals.loc[match_mask, ["Month", "Actuals"]].copy()

    # Fallback to Manipulated_raw_data sheet if not found
    if legacy_actuals.empty:
        manip_actuals = _load_manipulated_sheet(actuals_path, "Actuals")
        manip_actuals["Division_norm"] = manip_actuals["Division"].apply(_normalize_division)
        manip_mask = (
            manip_actuals["raw_product"].isin(candidates)
            & (manip_actuals["Division_norm"] == bu_norm)
        )
        legacy_actuals = manip_actuals.loc[manip_mask, ["Month", "Actuals"]].copy()

    if legacy_actuals.empty:
        logger.warning(
            "Legacy product %s:%s not found in raw Essbase (tried: %s).",
            legacy_product_code, legacy_bu_code, candidates,
        )
        return pd.DataFrame(columns=["Month", "Actuals", "Bookings"])

    # Load bookings if available
    legacy_bookings = pd.DataFrame(columns=["Month", "Bookings"])
    if bookings_path.exists():
        raw_bookings = _load_raw_essbase_series(bookings_path, BOOKINGS_SHEETS, "Bookings")
        raw_bookings["Division_norm"] = raw_bookings["Division"].apply(_normalize_division)
        bkg_mask = (
            raw_bookings["raw_product"].isin(candidates)
            & (raw_bookings["Division_norm"] == bu_norm)
        )
        legacy_bookings = raw_bookings.loc[bkg_mask, ["Month", "Bookings"]].copy()

    # Merge actuals and bookings
    if not legacy_bookings.empty:
        result = legacy_actuals.merge(legacy_bookings, on="Month", how="outer")
    else:
        result = legacy_actuals.copy()
        result["Bookings"] = 0.0

    result["Actuals"] = result["Actuals"].fillna(0.0)
    result["Bookings"] = result["Bookings"].fillna(0.0)
    result = result.sort_values("Month").reset_index(drop=True)

    # Apply blend_start_date filter if set
    if blend_start_date is not None and not pd.isna(blend_start_date):
        result = result[result["Month"] >= blend_start_date].reset_index(drop=True)

    return result


# ---------------------------------------------------------------------------
# SQL: load transition map
# ---------------------------------------------------------------------------

LOAD_ACTIVE_TRANSITIONS_SQL = """\
SELECT
    transition_id,
    legacy_product_code,
    legacy_bu_code,
    new_product_code,
    new_bu_code,
    relationship_type,
    blend_weight,
    blend_start_date,
    transition_status
FROM dbo.product_transition_map
WHERE transition_status = N'blending'
"""


def _table_exists(cur, table_name: str) -> bool:
    # information_schema is standard on both SQL Server and Postgres.
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
        table_name,
    )
    return cur.fetchone() is not None


def _build_sku_to_group_key_map(conn) -> Dict[Tuple[str, str], str]:
    """Query dim_product to build {(sku_upper, bu_upper): group_key} map.

    Splits the pipe-delimited ``sku_list`` column so each individual SKU
    can be resolved to the display-level ``product_code`` (group_key).
    """
    cur = conn.cursor()
    cur.execute(
        """
        SELECT product_code, business_unit_code, sku_list
        FROM dbo.dim_product
        WHERE sku_list IS NOT NULL AND sku_list <> N''
        """
    )
    rows = cur.fetchall()
    sku_map: Dict[Tuple[str, str], str] = {}
    for product_code, bu_code, sku_list in rows:
        if not sku_list:
            continue
        bu_upper = (bu_code or "").strip().upper()
        for sku in str(sku_list).split("|"):
            sku_clean = sku.strip().upper()
            if sku_clean:
                sku_map[(sku_clean, bu_upper)] = product_code
    return sku_map


def load_transition_map(conn, extra_rows: Optional[List[dict]] = None) -> pd.DataFrame:
    """Load active blending records from dbo.product_transition_map.

    Resolves ``new_product_code`` (a SKU) to a display-level group_key
    via ``dim_product.sku_list`` so that downstream matching against the
    pipeline DataFrame (which uses group_keys) works correctly.

    ``extra_rows`` (replay/test only): transitions added IN MEMORY on top of the table, e.g. a
    scheduled change being rehearsed; rows whose 4-code key is already in the table are ignored.
    """
    cur = conn.cursor()
    if not _table_exists(cur, "product_transition_map"):
        logger.info("product_transition_map table not found — no transitions to apply.")
        return pd.DataFrame()

    cur.execute(LOAD_ACTIVE_TRANSITIONS_SQL)
    columns = [desc[0] for desc in cur.description]
    rows = cur.fetchall()
    df = pd.DataFrame.from_records([tuple(r) for r in rows], columns=columns)
    if extra_rows:
        have = {tuple(normalize_code(v) for v in k)
                for k in zip(df["legacy_product_code"], df["legacy_bu_code"], df["new_product_code"], df["new_bu_code"], strict=False)}
        add = []
        for i, r in enumerate(extra_rows, start=1):
            key = tuple(normalize_code(r[c]) for c in ("legacy_product_code", "legacy_bu_code",
                                                         "new_product_code", "new_bu_code"))
            if key in have:
                continue
            add.append({"transition_id": -i, "legacy_product_code": r["legacy_product_code"],
                        "legacy_bu_code": r["legacy_bu_code"], "new_product_code": r["new_product_code"],
                        "new_bu_code": r["new_bu_code"], "relationship_type": r.get("relationship_type", "replacement"),
                        "blend_weight": float(r.get("blend_weight", 1.0)), "blend_start_date": None,
                        "transition_status": "blending"})
        if add:
            logger.info("Adding %d in-memory (simulated) transition(s).", len(add))
            df = pd.concat([df, pd.DataFrame(add)], ignore_index=True)
    if df.empty:
        return pd.DataFrame(columns=columns)
    # Normalize codes for matching
    df["legacy_product_norm"] = df["legacy_product_code"].apply(normalize_code)
    df["legacy_bu_norm"] = df["legacy_bu_code"].apply(normalize_code)
    df["new_product_norm"] = df["new_product_code"].apply(normalize_code)
    df["new_bu_norm"] = df["new_bu_code"].apply(normalize_code)

    # Resolve SKU → group_key via dim_product.sku_list
    sku_map = _build_sku_to_group_key_map(conn)
    df["new_group_key"] = df.apply(
        lambda r: sku_map.get(
            (r["new_product_norm"], r["new_bu_norm"]),
            r["new_product_norm"],
        ),
        axis=1,
    )
    df["new_group_key_norm"] = df["new_group_key"].apply(normalize_code)
    return df


# ---------------------------------------------------------------------------
# Blending: prepend legacy history for new products
# ---------------------------------------------------------------------------

def blend_legacy_history(
    df: pd.DataFrame,
    transitions: pd.DataFrame,
    *,
    essbase_dir: Path,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    actuals_col: str = "Actuals",
    bookings_col: str = "Bookings",
) -> Tuple[pd.DataFrame, dict]:
    """Prepend legacy product history for new products that are still blending.

    Legacy history is read from raw Essbase files (Actuals_raw_data.xlsx and
    Bookings_raw_data.xlsx) since legacy SKUs are often not present in
    fact_actuals_monthly — they get consolidated or dropped during ingest.

    Strategy (Phase 1 — simple prepend):
    - For months where the new product has NO data: use legacy_actuals * blend_weight
    - For months where the new product HAS data: keep new product's own actuals
    - Many-to-1: sum weighted contributions from multiple legacy products

    Returns (modified_df, blend_log) where blend_log describes what was blended.
    """
    if transitions.empty:
        return df, []

    df = df.copy()
    df[actuals_col] = pd.to_numeric(df[actuals_col], errors="coerce").fillna(0).astype(float)
    df[bookings_col] = pd.to_numeric(df[bookings_col], errors="coerce").fillna(0).astype(float)
    df["_prod_norm"] = df[product_col].apply(normalize_code)
    df["_div_norm"] = df[division_col].astype(str).apply(normalize_code)
    df[date_col] = pd.to_datetime(df[date_col])

    blend_log: List[dict] = []
    new_rows_all: List[pd.DataFrame] = []

    # Group transitions by resolved group_key (many-to-1 support)
    group_key_col = "new_group_key_norm" if "new_group_key_norm" in transitions.columns else "new_product_norm"
    new_product_groups = transitions.groupby([group_key_col, "new_bu_norm"])

    for (new_prod, new_bu), group in new_product_groups:
        # Get new product's existing data in the pipeline
        new_mask = (df["_prod_norm"] == new_prod) & (df["_div_norm"] == new_bu)
        new_data = df.loc[new_mask]
        # Build a map of new product's existing actuals by month
        new_actuals_by_month: Dict[pd.Timestamp, float] = {}
        for _, nrow in new_data.iterrows():
            m = nrow[date_col]
            if pd.notna(m):
                new_actuals_by_month[m] = float(nrow[actuals_col]) if pd.notna(nrow[actuals_col]) else 0.0

        # Accumulate legacy contributions for ALL months where legacy has data.
        # During overlap periods (both legacy and new have sales), the values
        # are SUMMED to capture total family demand during the transition.
        # For months where only the legacy has data, it acts as a prepend.
        legacy_contributions: Dict[pd.Timestamp, Dict[str, float]] = {}

        for _, trans_row in group.iterrows():
            blend_weight = float(trans_row["blend_weight"])
            blend_start = trans_row.get("blend_start_date")
            blend_start_ts = (
                pd.Timestamp(blend_start)
                if blend_start is not None and not pd.isna(blend_start)
                else None
            )

            # Load legacy data from raw Essbase
            legacy_data = load_legacy_history_from_essbase(
                legacy_product_code=trans_row["legacy_product_code"],
                legacy_bu_code=trans_row["legacy_bu_code"],
                essbase_dir=essbase_dir,
                blend_start_date=blend_start_ts,
            )

            if legacy_data.empty:
                continue

            months_blended = 0
            for _, lrow in legacy_data.iterrows():
                month = lrow["Month"]

                act_val = lrow.get("Actuals", 0)
                bkg_val = lrow.get("Bookings", 0)
                if pd.isna(act_val):
                    act_val = 0
                if pd.isna(bkg_val):
                    bkg_val = 0

                # Skip zero legacy months — nothing to contribute
                if act_val == 0 and bkg_val == 0:
                    continue

                if month not in legacy_contributions:
                    legacy_contributions[month] = {actuals_col: 0.0, bookings_col: 0.0}

                legacy_contributions[month][actuals_col] += float(act_val) * blend_weight
                legacy_contributions[month][bookings_col] += float(bkg_val) * blend_weight
                months_blended += 1

            blend_log.append(
                {
                    "legacy_product": trans_row["legacy_product_code"],
                    "legacy_bu": trans_row["legacy_bu_code"],
                    "new_product": trans_row["new_product_code"],
                    "new_group_key": trans_row.get("new_group_key", trans_row["new_product_code"]),
                    "new_bu": trans_row["new_bu_code"],
                    "blend_weight": blend_weight,
                    "legacy_months_available": len(legacy_data),
                    "months_blended": months_blended,
                }
            )

        # Build the blended result for the new product.
        # For months where the new product has existing data, ADD legacy on top.
        # For months where only legacy has data, create new rows.
        if legacy_contributions:
            # Resolve the display name for synthetic rows: use group_key
            # (display code matching the pipeline) when available, otherwise
            # fall back to the raw new_product_code.
            display_product = (
                group.iloc[0]["new_group_key"]
                if "new_group_key" in group.columns
                else group.iloc[0]["new_product_code"]
            )

            # Get a template row for column structure
            if not new_data.empty:
                template = new_data.iloc[0].to_dict()
            else:
                template = {
                    product_col: display_product,
                    division_col: group.iloc[0]["new_bu_code"],
                    "_prod_norm": new_prod,
                    "_div_norm": new_bu,
                }

            template[product_col] = display_product
            template[division_col] = group.iloc[0]["new_bu_code"]
            template["_prod_norm"] = new_prod
            template["_div_norm"] = new_bu

            # Months where new product has data: update in-place by adding legacy
            for month, values in legacy_contributions.items():
                if month in new_actuals_by_month:
                    # Add legacy values to the existing new product row
                    month_mask = (
                        (df["_prod_norm"] == new_prod)
                        & (df["_div_norm"] == new_bu)
                        & (df[date_col] == month)
                    )
                    df.loc[month_mask, actuals_col] = (
                        df.loc[month_mask, actuals_col].fillna(0) + values[actuals_col]
                    )
                    df.loc[month_mask, bookings_col] = (
                        df.loc[month_mask, bookings_col].fillna(0) + values[bookings_col]
                    )

            # Months where only legacy has data: create synthetic rows
            synthetic_rows = []
            for month, values in sorted(legacy_contributions.items()):
                if month not in new_actuals_by_month or new_actuals_by_month[month] == 0:
                    # Only create a new row if the new product has no row at all,
                    # or its row was zero (and thus already updated above)
                    if month not in new_actuals_by_month:
                        row = dict(template)
                        row[date_col] = month
                        row[actuals_col] = values[actuals_col]
                        row[bookings_col] = values[bookings_col]
                        synthetic_rows.append(row)

            if synthetic_rows:
                new_rows_all.append(pd.DataFrame(synthetic_rows))

    # Append synthetic rows (for months where only legacy had data and
    # the new product had no row at all).
    if new_rows_all:
        combined = pd.concat([df] + new_rows_all, ignore_index=True)
        combined = combined.sort_values(
            [product_col, division_col, date_col]
        ).reset_index(drop=True)
    else:
        combined = df

    combined = combined.drop(columns=["_prod_norm", "_div_norm"], errors="ignore")
    return combined, blend_log


# ---------------------------------------------------------------------------
# Cutover evaluation
# ---------------------------------------------------------------------------

def _strip_prelaunch_zeros(series: pd.Series) -> pd.Series:
    """Strip leading zeros from a time series, matching production pipeline behavior.

    Returns the series starting from the first positive value onward.
    """
    first_positive_idx = None
    for i, val in enumerate(series.values):
        if not pd.isna(val) and val > 0:
            first_positive_idx = i
            break
    if first_positive_idx is None:
        return pd.Series(dtype=float)
    return series.iloc[first_positive_idx:].reset_index(drop=True)


def _naive_seasonal_mae(train: np.ndarray, test: np.ndarray) -> Optional[float]:
    """Compute MAE of a naive seasonal (last-12-month average) forecast."""
    if len(train) < 12 or len(test) == 0:
        return None
    seasonal_pattern = np.array([train[i::12].mean() for i in range(12)])
    forecast = np.tile(seasonal_pattern, (len(test) // 12) + 1)[:len(test)]
    return float(np.mean(np.abs(test - forecast)))


def evaluate_cutover(
    df: pd.DataFrame,
    transitions: pd.DataFrame,
    thresholds: dict,
    run_id: str,
    *,
    essbase_dir: Optional[Path] = None,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    actuals_col: str = "Actuals",
    bookings_col: str = "Bookings",
) -> List[dict]:
    """Evaluate graduation gates for each blending product.

    Gates:
      1. own_nonzero_months >= min_nonzero_months (after stripping pre-launch zeros)
      2. CV of own non-zero actuals < cv_threshold
      3. own_only_MAE vs blended_MAE comparison:
         - Build the actual blended series (legacy+new summed, per blend_legacy_history)
         - Build the own-only series (pre-launch zeros stripped, like production pipeline)
         - Compare naive seasonal MAE over the same holdout window
         - If own_only is within mae_tolerance of blended, product can graduate
      Safety: own_only_MAE must NOT be >regression_guard worse than blended

    Returns audit records for each product evaluated.
    """
    if transitions.empty:
        return []

    if essbase_dir is None:
        essbase_dir = Path(__file__).resolve().parents[2] / "data" / "raw" / "essbase"

    min_nonzero_months = thresholds.get("min_nonzero_months", 12)
    cv_threshold = thresholds.get("cv_threshold", 1.5)
    mae_tolerance = thresholds.get("mae_tolerance", 0.20)
    regression_guard = thresholds.get("regression_guard", 0.50)
    holdout_months = thresholds.get("holdout_months", 6)

    df = df.copy()
    df[actuals_col] = pd.to_numeric(df[actuals_col], errors="coerce").fillna(0).astype(float)
    df[bookings_col] = pd.to_numeric(df[bookings_col], errors="coerce").fillna(0).astype(float)
    df["_prod_norm"] = df[product_col].apply(normalize_code)
    df["_div_norm"] = df[division_col].astype(str).apply(normalize_code)
    df[date_col] = pd.to_datetime(df[date_col])

    audit_records: List[dict] = []
    today = date.today()

    # Use group_key for matching against the pipeline DataFrame
    gk_col = "new_group_key_norm" if "new_group_key_norm" in transitions.columns else "new_product_norm"
    new_products = transitions.drop_duplicates(subset=[gk_col, "new_bu_norm"])

    for _, prod_row in new_products.iterrows():
        new_prod_gk = prod_row[gk_col]
        new_bu = prod_row["new_bu_norm"]
        product_transitions = transitions.loc[
            (transitions[gk_col] == new_prod_gk)
            & (transitions["new_bu_norm"] == new_bu),
        ]
        transition_ids = product_transitions["transition_id"].tolist()

        # ---------------------------------------------------------------
        # Build OWN-ONLY series: new product with pre-launch zeros stripped
        # (matches production pipeline's mark_prelaunch_actuals_as_missing)
        # ---------------------------------------------------------------
        own_mask = (df["_prod_norm"] == new_prod_gk) & (df["_div_norm"] == new_bu)
        own_data = df.loc[own_mask].sort_values(date_col)
        own_stripped = _strip_prelaunch_zeros(own_data[actuals_col].reset_index(drop=True))
        own_nonzero_count = int((own_stripped > 0).sum()) if len(own_stripped) > 0 else 0

        # Gate 1: minimum non-zero months after stripping
        if own_nonzero_count < min_nonzero_months:
            for tid in transition_ids:
                audit_records.append(
                    {
                        "transition_id": tid,
                        "run_id": run_id,
                        "evaluation_date": today,
                        "own_history_months": len(own_stripped),
                        "own_nonzero_months": own_nonzero_count,
                        "own_cv": None,
                        "blended_mae": None,
                        "own_only_mae": None,
                        "decision": "insufficient_data",
                        "decision_reason": (
                            f"Gate 1 fail: own_nonzero_months={own_nonzero_count} "
                            f"< min_nonzero_months={min_nonzero_months}"
                        ),
                    }
                )
            continue

        # Gate 2: CV stability
        own_nonzero_vals = own_stripped[own_stripped > 0]
        if len(own_nonzero_vals) >= 6:
            own_cv = float(own_nonzero_vals.std() / own_nonzero_vals.mean()) if own_nonzero_vals.mean() != 0 else float("inf")
        else:
            own_cv = float("inf")

        if own_cv > cv_threshold:
            for tid in transition_ids:
                audit_records.append(
                    {
                        "transition_id": tid,
                        "run_id": run_id,
                        "evaluation_date": today,
                        "own_history_months": len(own_stripped),
                        "own_nonzero_months": own_nonzero_count,
                        "own_cv": round(own_cv, 4) if own_cv != float("inf") else None,
                        "blended_mae": None,
                        "own_only_mae": None,
                        "decision": "keep_blending",
                        "decision_reason": (
                            f"Gate 2 fail: own_cv={own_cv:.4f} "
                            f"> cv_threshold={cv_threshold}"
                        ),
                    }
                )
            continue

        # ---------------------------------------------------------------
        # Gate 3: MAE comparison — blended vs own-only
        # Build the actual blended series using blend_legacy_history,
        # then compare naive seasonal forecast accuracy.
        # ---------------------------------------------------------------

        # Build blended series for this product
        blended_df, _ = blend_legacy_history(
            df, product_transitions,
            essbase_dir=essbase_dir,
            product_col=product_col,
            division_col=division_col,
            date_col=date_col,
            actuals_col=actuals_col,
            bookings_col=bookings_col,
        )
        blended_mask = (
            (blended_df[product_col].apply(normalize_code) == new_prod_gk)
            & (blended_df[division_col].astype(str).apply(normalize_code) == new_bu)
        )
        blended_data = blended_df.loc[blended_mask].sort_values(date_col)
        blended_stripped = _strip_prelaunch_zeros(blended_data[actuals_col].reset_index(drop=True))

        # Determine holdout: last N months of the own-only series
        own_arr = own_stripped.values
        blended_arr = blended_stripped.values

        if len(own_arr) <= holdout_months or len(blended_arr) <= holdout_months:
            decision = "keep_blending"
            decision_reason = (
                f"Gate 3: insufficient data for holdout "
                f"(own={len(own_arr)}, blended={len(blended_arr)}, need>{holdout_months})"
            )
            blended_mae_val = None
            own_only_mae_val = None
        else:
            # Use the same holdout window: the last holdout_months of each series
            own_train, own_test = own_arr[:-holdout_months], own_arr[-holdout_months:]
            blended_train, blended_test = blended_arr[:-holdout_months], blended_arr[-holdout_months:]  # noqa: F841

            # Both test windows should cover the same real-world period,
            # so we use own_test as the ground truth for both comparisons
            own_only_mae_val = _naive_seasonal_mae(own_train, own_test)
            blended_mae_val = _naive_seasonal_mae(blended_train, own_test)

            if blended_mae_val is not None and own_only_mae_val is not None:
                if own_only_mae_val <= blended_mae_val * (1 + mae_tolerance):
                    if own_only_mae_val > blended_mae_val * (1 + regression_guard):
                        decision = "keep_blending"
                        decision_reason = (
                            f"Gate 3 safety net: own_only_mae={own_only_mae_val:.2f} "
                            f"> blended_mae * {1 + regression_guard:.2f} = "
                            f"{blended_mae_val * (1 + regression_guard):.2f}"
                        )
                    else:
                        decision = "graduate"
                        decision_reason = (
                            f"All gates passed: nonzero={own_nonzero_count}, "
                            f"cv={own_cv:.4f}, own_mae={own_only_mae_val:.2f} vs "
                            f"blended_mae={blended_mae_val:.2f} "
                            f"(within {mae_tolerance:.0%} tolerance)"
                        )
                else:
                    decision = "keep_blending"
                    decision_reason = (
                        f"Gate 3 fail: own_only_mae={own_only_mae_val:.2f} "
                        f"> blended_mae * {1 + mae_tolerance:.2f} = "
                        f"{blended_mae_val * (1 + mae_tolerance):.2f}"
                    )
            else:
                decision = "keep_blending"
                decision_reason = (
                    f"Gate 3: MAE could not be computed "
                    f"(own_train={len(own_train)}, blended_train={len(blended_train)})"
                )

        for tid in transition_ids:
            audit_records.append(
                {
                    "transition_id": tid,
                    "run_id": run_id,
                    "evaluation_date": today,
                    "own_history_months": len(own_stripped),
                    "own_nonzero_months": own_nonzero_count,
                    "own_cv": round(own_cv, 4) if own_cv != float("inf") else None,
                    "blended_mae": round(blended_mae_val, 4) if blended_mae_val is not None else None,
                    "own_only_mae": round(own_only_mae_val, 4) if own_only_mae_val is not None else None,
                    "decision": decision,
                    "decision_reason": decision_reason,
                }
            )

    df.drop(columns=["_prod_norm", "_div_norm"], errors="ignore", inplace=True)
    return audit_records


# ---------------------------------------------------------------------------
# SQL: write audit records and graduate products
# ---------------------------------------------------------------------------

INSERT_AUDIT_SQL = """\
INSERT INTO dbo.product_transition_audit (
    transition_id, run_id, evaluation_date,
    own_history_months, own_nonzero_months, own_cv,
    blended_mae, own_only_mae,
    decision, decision_reason
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

GRADUATE_SQL = """\
UPDATE dbo.product_transition_map
SET transition_status = N'graduated',
    graduated_at_utc  = SYSUTCDATETIME(),
    graduated_reason  = ?,
    updated_at_utc    = SYSUTCDATETIME()
WHERE transition_id = ?
  AND transition_status = N'blending'
"""


def _write_audit_and_graduate(conn, audit_records: List[dict]) -> int:
    """Write audit records and graduate products that passed all gates.

    Returns count of products graduated.
    """
    if not audit_records:
        return 0

    cur = conn.cursor()
    graduated_count = 0

    for rec in audit_records:
        cur.execute(
            INSERT_AUDIT_SQL,
            rec["transition_id"],
            rec["run_id"],
            rec["evaluation_date"],
            rec["own_history_months"],
            rec["own_nonzero_months"],
            rec["own_cv"],
            rec["blended_mae"],
            rec["own_only_mae"],
            rec["decision"],
            rec["decision_reason"],
        )

        if rec["decision"] == "graduate":
            cur.execute(
                GRADUATE_SQL,
                rec["decision_reason"],
                rec["transition_id"],
            )
            graduated_count += 1

    conn.commit()
    return graduated_count


# ---------------------------------------------------------------------------
# Top-level orchestrator
# ---------------------------------------------------------------------------

def _empty_transition_report() -> dict:
    return {
        "active_mapping_count": 0,
        "active_product_count": 0,
        "matched_mapping_count": 0,
        "matched_product_count": 0,
        "blended_mapping_count": 0,
        "total_blended_months": 0,
        "audit_record_count": 0,
        "blend_log": [],
    }


def _transition_match_counts(
    df: pd.DataFrame,
    transitions: pd.DataFrame,
    *,
    product_col: str,
    division_col: str,
) -> Tuple[int, int]:
    if transitions.empty or product_col not in df.columns or division_col not in df.columns:
        return 0, 0

    input_pairs = set(
        zip(
            df[product_col].apply(normalize_code),
            df[division_col].astype(str).apply(normalize_code), strict=False,
        )
    )
    gk_col = "new_group_key_norm" if "new_group_key_norm" in transitions.columns else "new_product_norm"
    matched = transitions[
        transitions.apply(lambda r: (r[gk_col], r["new_bu_norm"]) in input_pairs, axis=1)
    ]
    matched_products = matched[[gk_col, "new_bu_norm"]].drop_duplicates().shape[0]
    return int(len(matched)), int(matched_products)


def _summarize_transition_application(
    transitions: pd.DataFrame,
    blend_log: List[dict],
    *,
    matched_mapping_count: int,
    matched_product_count: int,
    audit_record_count: int,
) -> dict:
    if transitions.empty:
        report = _empty_transition_report()
        report["audit_record_count"] = int(audit_record_count)
        return report

    gk_col = "new_group_key_norm" if "new_group_key_norm" in transitions.columns else "new_product_norm"
    total_blended_months = int(sum(int(row.get("months_blended") or 0) for row in blend_log))
    blended_mapping_count = int(sum(1 for row in blend_log if int(row.get("months_blended") or 0) > 0))
    return {
        "active_mapping_count": int(len(transitions)),
        "active_product_count": int(transitions[[gk_col, "new_bu_norm"]].drop_duplicates().shape[0]),
        "matched_mapping_count": int(matched_mapping_count),
        "matched_product_count": int(matched_product_count),
        "blended_mapping_count": blended_mapping_count,
        "total_blended_months": total_blended_months,
        "audit_record_count": int(audit_record_count),
        "blend_log": blend_log,
    }


def apply_product_transitions(
    df: pd.DataFrame,
    conn,
    run_id: str,
    *,
    product_col: str = "Product",
    division_col: str = "Division",
    date_col: str = "Month",
    actuals_col: str = "Actuals",
    bookings_col: str = "Bookings",
    evaluate_cutover_flag: bool = True,
    config_dir: Optional[Path] = None,
    essbase_dir: Optional[Path] = None,
    extra_transitions: Optional[List[dict]] = None,
    read_only: bool = False,
) -> Tuple[pd.DataFrame, List[dict]]:
    """Top-level orchestrator: load map -> evaluate cutover -> blend -> audit.

    ``extra_transitions`` / ``read_only`` are for replays: simulated transitions are added in
    memory and NOTHING is written (no cutover evaluation, so no audit rows and no graduation).

    Cutover evaluation happens BEFORE blending so that the evaluation uses
    the new product's actual own history, not the blended version.

    Legacy product history is sourced from raw Essbase files, NOT from
    fact_actuals_monthly, because legacy SKUs are often consolidated or
    dropped during the ingest step.

    Returns (modified_df, transition_report).
    """
    if read_only:
        evaluate_cutover_flag = False  # the evaluation is what writes audit/graduation rows
    transitions = load_transition_map(conn, extra_transitions)
    if transitions.empty:
        logger.info("No active product transitions found.")
        return df, _empty_transition_report()

    # Resolve essbase directory
    if essbase_dir is None:
        essbase_dir = Path(__file__).resolve().parents[2] / "data" / "raw" / "essbase"

    active_count = len(transitions)
    gk_col = "new_group_key_norm" if "new_group_key_norm" in transitions.columns else "new_product_norm"
    new_product_count = transitions[[gk_col, "new_bu_norm"]].drop_duplicates().shape[0]
    matched_mapping_count, matched_product_count = _transition_match_counts(
        df,
        transitions,
        product_col=product_col,
        division_col=division_col,
    )
    print(
        f"[Transition] Loaded {active_count} active transition mapping(s) "
        f"for {new_product_count} new product(s); "
        f"{matched_mapping_count} mapping(s) match current input."
    )

    # Evaluate cutover BEFORE blending (uses original data)
    audit_records: List[dict] = []
    if evaluate_cutover_flag:
        thresholds = _load_transition_thresholds(config_dir)
        audit_records = evaluate_cutover(
            df,
            transitions,
            thresholds,
            run_id,
            essbase_dir=essbase_dir,
            product_col=product_col,
            division_col=division_col,
            date_col=date_col,
            actuals_col=actuals_col,
            bookings_col=bookings_col,
        )

        # Write audit and graduate qualifying products
        graduated = _write_audit_and_graduate(conn, audit_records)
        if graduated:
            print(f"[Transition] Graduated {graduated} product transition(s) this run.")
            # Reload transitions after graduation to exclude newly graduated
            transitions = load_transition_map(conn)
            matched_mapping_count, matched_product_count = _transition_match_counts(
                df,
                transitions,
                product_col=product_col,
                division_col=division_col,
            )

    # Blend legacy history for remaining blending products
    if transitions.empty:
        print("[Transition] All transitions graduated — no blending needed.")
        return df, _summarize_transition_application(
            transitions,
            [],
            matched_mapping_count=0,
            matched_product_count=0,
            audit_record_count=len(audit_records),
        )

    df_blended, blend_log = blend_legacy_history(
        df,
        transitions,
        essbase_dir=essbase_dir,
        product_col=product_col,
        division_col=division_col,
        date_col=date_col,
        actuals_col=actuals_col,
        bookings_col=bookings_col,
    )

    for entry in blend_log:
        print(
            f"[Transition] Blended {entry['months_blended']} months from "
            f"{entry['legacy_product']}:{entry['legacy_bu']} -> "
            f"{entry['new_product']}:{entry['new_bu']} "
            f"(weight={entry['blend_weight']}, legacy_months={entry['legacy_months_available']})"
        )

    transition_report = _summarize_transition_application(
        transitions,
        blend_log,
        matched_mapping_count=matched_mapping_count,
        matched_product_count=matched_product_count,
        audit_record_count=len(audit_records),
    )
    if matched_mapping_count > 0 and transition_report["total_blended_months"] <= 0:
        raise RuntimeError(
            "Active product transition mapping(s) matched the run input but produced no blended months. "
            f"matched_mapping_count={matched_mapping_count}, matched_product_count={matched_product_count}"
        )

    return df_blended, transition_report
