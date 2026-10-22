"""Audit which D200 lights raw codes the forecast pipeline does NOT roll up
correctly into a single group_key.

Reads the same product_catalog_master.xlsx and Essbase raw workbooks the
production pipeline does, reuses the same map_group_key logic, and emits
three CSVs in data/analysis/:

  d200_lights_unmapped_codes.csv
      Raw codes seen in Essbase actuals/bookings for D200 (or 'Division')
      that map_group_key returned None for. These are silently dropped from
      the forecast input today.

  d200_lights_split_history.csv
      For each raw code that DOES map but whose mapped group_key is a
      D200 light, lists every other raw code in Essbase that maps to the
      same group_key. This is the diagnostic surface for 'history not
      combining' problems: if the pipeline is splitting cbml-l from
      LT-1200 by mapping them to two different groups, both will appear
      here pointing at separate group_keys.

  d200_lights_catalog_suggestions.csv
      For each D200 light group_key, the current sku_list and a *suggested*
      sku_list = current ∪ raw codes that should join based on naming/usage
      heuristics (e.g., ITEM_/PROD_ variants of the same model number).
      Read-only suggestion. Edit product_catalog_master.xlsx manually after
      review, then re-run scripts/ingest/build_actuals_bookings_from_raw.py
      and the forecast pipeline.

This script makes no edits.
"""

import argparse
import sys
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from scripts.ingest.build_actuals_bookings_from_raw import (  # noqa: E402
    ACTUALS_RAW_PATH,
    ACTUALS_SHEETS,
    BOOKINGS_RAW_PATH,
    BOOKINGS_SHEETS,
    PRODUCT_CATALOG_PATH,
    build_catalog_maps,
    load_raw_sheets,
    map_group_key,
    normalize_code,
    strip_prefix,
)


DEFAULT_OUTPUT_DIR = BASE / "data" / "analysis"
DEFAULT_BU = "D200"
DEFAULT_FAMILY = "Lights"
# Essbase 'Division' is a synonym for the D200 BU (see the SQL loader's
# Division -> D200 rename). Treat both spellings as in-scope.
D200_DIVISION_ALIASES = {"D200", "DIVISION"}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--catalog-file", default=str(PRODUCT_CATALOG_PATH))
    ap.add_argument("--actuals-file", default=str(ACTUALS_RAW_PATH))
    ap.add_argument("--bookings-file", default=str(BOOKINGS_RAW_PATH))
    ap.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR))
    ap.add_argument(
        "--bu",
        default=DEFAULT_BU,
        help="BU code to audit (default D200). 'Division' is treated as a D200 alias.",
    )
    ap.add_argument(
        "--family",
        default=DEFAULT_FAMILY,
        help=(
            "product_family value to audit (default 'Lights'). Case-insensitive "
            "substring match against the catalog's product_family column."
        ),
    )
    return ap.parse_args()


def _load_catalog_lights(catalog_path: Path, bu: str, family_substr: str) -> pd.DataFrame:
    """Return the catalog rows that are in-scope (BU + family) so we can
    compute current sku_list per group_key and propose updates."""
    df = pd.read_excel(catalog_path)
    df = df.copy()
    df["business_unit_code"] = df["business_unit_code"].astype(str).str.strip()
    df["product_family"] = df["product_family"].astype(str).str.strip()
    bu_norm = normalize_code(bu)
    bu_match = df["business_unit_code"].map(normalize_code).isin(D200_DIVISION_ALIASES if bu_norm == "D200" else {bu_norm})
    family_match = df["product_family"].str.lower().str.contains(family_substr.lower(), na=False)
    return df.loc[bu_match & family_match].copy()


def _split_skus(raw: object) -> list[str]:
    if not isinstance(raw, str):
        return []
    return [normalize_code(token) for token in raw.split("|") if token and token.strip()]


def _related_codes(code: str) -> set[str]:
    """Heuristic for naming-related variants. The audit treats two codes as
    related if their stripped forms are equal — e.g., ITEM_cbml-l and
    PROD_cbml-l, or LT-1200 and PROD_LT-1200. We do NOT auto-link unrelated
    codes; suggestions still need human review."""
    stripped = strip_prefix(normalize_code(code))
    return {f"ITEM_{stripped}", f"PROD_{stripped}", stripped, code}


def main() -> int:
    args = parse_args()
    catalog_path = Path(args.catalog_file).resolve()
    actuals_path = Path(args.actuals_file).resolve()
    bookings_path = Path(args.bookings_file).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    bu_norm = normalize_code(args.bu)
    in_scope_bus = D200_DIVISION_ALIASES if bu_norm == "D200" else {bu_norm}

    catalog_maps = build_catalog_maps(catalog_path)
    catalog_lights = _load_catalog_lights(catalog_path, args.bu, args.family)
    if catalog_lights.empty:
        print(
            f"No catalog rows match bu={args.bu!r} and product_family containing {args.family!r}. "
            "Use --family to override (run with --family '' to disable family filter)."
        )
        return 1

    light_group_keys = set(catalog_lights["group_key"].astype(str).map(normalize_code))

    # Load both actuals and bookings raw sheets via the same loaders the
    # pipeline uses, so we see exactly what map_group_key sees.
    actuals_df, actuals_invalid = load_raw_sheets(
        actuals_path, ACTUALS_SHEETS, "Actuals", catalog_maps
    )
    bookings_df, bookings_invalid = load_raw_sheets(
        bookings_path, BOOKINGS_SHEETS, "Bookings", catalog_maps
    )

    # --- d200_lights_unmapped_codes.csv -----------------------------------
    invalid_frames = []
    for source_label, frame in (("actuals", actuals_invalid), ("bookings", bookings_invalid)):
        if frame.empty:
            continue
        f = frame.copy()
        f["source"] = source_label
        invalid_frames.append(f)
    invalid_all = pd.concat(invalid_frames, ignore_index=True) if invalid_frames else pd.DataFrame()

    if not invalid_all.empty:
        invalid_all["division_norm"] = invalid_all["Division"].map(normalize_code)
        invalid_all = invalid_all.loc[invalid_all["division_norm"].isin(in_scope_bus)]

    unmapped_codes = (
        invalid_all.groupby(["raw_product", "Division", "source"], dropna=False)
        .size()
        .reset_index(name="raw_row_count")
        .sort_values(["raw_product", "Division", "source"])
        if not invalid_all.empty
        else pd.DataFrame(columns=["raw_product", "Division", "source", "raw_row_count"])
    )
    unmapped_path = output_dir / "d200_lights_unmapped_codes.csv"
    unmapped_codes.to_csv(unmapped_path, index=False)

    # --- d200_lights_split_history.csv ------------------------------------
    # For each in-scope raw row, record (raw_product, Division, mapped_group_key).
    # Then keep only rows that map to a light group_key, AND their "naming-
    # related" sibling codes (ITEM_/PROD_/stripped) so we can spot splits.
    raw_rows = []
    for source_label, raw_path, sheets in (
        ("actuals", actuals_path, ACTUALS_SHEETS),
        ("bookings", bookings_path, BOOKINGS_SHEETS),
    ):
        for sheet_name, skip in sheets:
            df_sheet = pd.read_excel(
                raw_path, sheet_name=sheet_name, header=None, skiprows=skip, usecols=[0, 1]
            )
            df_sheet.columns = ["raw_product", "Division"]
            df_sheet = df_sheet.dropna(subset=["raw_product", "Division"], how="any").copy()
            df_sheet["division_norm"] = df_sheet["Division"].map(normalize_code)
            df_sheet = df_sheet.loc[df_sheet["division_norm"].isin(in_scope_bus)]
            df_sheet["mapped_group_key"] = [
                map_group_key(p, b, catalog_maps) for p, b in zip(df_sheet["raw_product"], df_sheet["Division"])
            ]
            df_sheet["source"] = source_label
            df_sheet["sheet"] = sheet_name
            raw_rows.append(df_sheet)

    raw_all = pd.concat(raw_rows, ignore_index=True) if raw_rows else pd.DataFrame()
    if raw_all.empty:
        print("No D200/Division rows present in Essbase raw workbooks. Audit cannot proceed.")
        return 1

    raw_all["mapped_group_key_norm"] = raw_all["mapped_group_key"].map(
        lambda v: normalize_code(v) if isinstance(v, str) else None
    )

    # Codes that explicitly map to a light group_key.
    mapped_to_light = raw_all.loc[raw_all["mapped_group_key_norm"].isin(light_group_keys)].copy()

    # Codes whose stripped form matches any code that mapped to a light.
    light_stripped = {
        strip_prefix(normalize_code(code))
        for code in mapped_to_light["raw_product"].dropna().astype(str)
    }
    raw_all["raw_stripped"] = raw_all["raw_product"].astype(str).map(
        lambda v: strip_prefix(normalize_code(v))
    )
    sibling_rows = raw_all.loc[
        raw_all["raw_stripped"].isin(light_stripped) & ~raw_all["mapped_group_key_norm"].isin(light_group_keys)
    ].copy()
    sibling_rows["sibling_of"] = sibling_rows["raw_stripped"]

    split_history = pd.concat(
        [
            mapped_to_light.assign(category="maps_to_light"),
            sibling_rows.assign(category="sibling_not_in_light_group"),
        ],
        ignore_index=True,
    )
    split_history = (
        split_history.groupby(
            ["raw_product", "Division", "mapped_group_key", "category"], dropna=False
        )
        .size()
        .reset_index(name="raw_row_count")
        .sort_values(["mapped_group_key", "category", "raw_product"])
    )
    split_path = output_dir / "d200_lights_split_history.csv"
    split_history.to_csv(split_path, index=False)

    # --- d200_lights_catalog_suggestions.csv ------------------------------
    # For each light group_key, propose sku_list = current ∪ raw codes seen
    # in Essbase whose stripped form matches any token in the current sku_list.
    suggestions = []
    raw_codes_by_stripped: dict[str, set[str]] = {}
    for code in raw_all["raw_product"].dropna().astype(str).unique():
        stripped = strip_prefix(normalize_code(code))
        raw_codes_by_stripped.setdefault(stripped, set()).add(normalize_code(code))

    for _, row in catalog_lights.iterrows():
        group_key = str(row["group_key"]).strip()
        bu_code = str(row["business_unit_code"]).strip()
        current_sku_list = row.get("sku_list")
        current_tokens = _split_skus(current_sku_list)
        # Stripped forms in the current sku_list, plus the group_key itself.
        stripped_anchors = {strip_prefix(t) for t in current_tokens}
        stripped_anchors.add(strip_prefix(normalize_code(group_key)))

        proposed = set(current_tokens)
        added: list[str] = []
        for anchor in stripped_anchors:
            for raw_code in raw_codes_by_stripped.get(anchor, set()):
                if raw_code not in proposed:
                    proposed.add(raw_code)
                    added.append(raw_code)

        if not added:
            continue

        suggestions.append(
            {
                "group_key": group_key,
                "business_unit_code": bu_code,
                "current_sku_list": current_sku_list if isinstance(current_sku_list, str) else "",
                "suggested_sku_list": "|".join(sorted(proposed)),
                "added_codes": "|".join(sorted(added)),
            }
        )

    suggestions_df = pd.DataFrame(suggestions)
    suggestions_path = output_dir / "d200_lights_catalog_suggestions.csv"
    suggestions_df.to_csv(suggestions_path, index=False)

    print(
        f"Wrote:\n"
        f"  {unmapped_path}     ({len(unmapped_codes)} rows)\n"
        f"  {split_path}        ({len(split_history)} rows)\n"
        f"  {suggestions_path}  ({len(suggestions_df)} rows)\n"
    )
    print(f"Light group_keys in scope ({len(light_group_keys)}): {sorted(light_group_keys)}")
    if not suggestions_df.empty:
        print(
            "\nReview d200_lights_catalog_suggestions.csv. Each row proposes appending raw "
            "codes (added_codes) to the matching catalog row's sku_list. Edit "
            f"{catalog_path.name} accordingly, then rerun:\n"
            "  python -m scripts.ingest.build_actuals_bookings_from_raw --skip-refresh\n"
            "  python -m scripts.sql.sync_product_catalog_to_sql --apply\n"
            "and a fresh forecast pipeline pass."
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
