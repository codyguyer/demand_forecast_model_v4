"""
Merge Dental, Medical, and Vet monthly Salesforce pipeline workbooks into yearly
Excel files.

The script looks for BU workbooks under:
``Dental Open Pipeline History/``, ``Medical Open Pipeline History/``,
and ``Vet Open Pipeline History/`` below the provided ``--root``.
Legacy folder names (``Dental/``, ``Medical/``, ``Vet/``) are also
accepted temporarily for backward compatibility.

Each workbook name is expected to contain a YYMM code such as
``2201 Dental Pipeline.xlsx``. Output is one workbook per year named
``Merged Salesforce Pipeline 20YY.xlsx`` written to the root folder.
Each output file has a single sheet that includes every month and
business unit for that year. Two helper columns are added to the far
left: ``Month`` (YYYY-MM) and ``Business Unit`` (Dental=D200,
Medical=D100, Vet=D300).

Columns are unified across all sources: standard pipeline columns are
ordered first when present, extra columns are appended, and any columns
that are empty for the entire year are dropped.
"""

from __future__ import annotations

import argparse
import logging
import re
from collections import defaultdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Iterable, List, Optional, Set, Tuple

import pandas as pd
from src.demand_forecast.paths import REPO_ROOT


PRIORITY_COLUMNS = [
    "Account Name",
    "Opportunity Name",
    "Current OSC Product Name",
    "Quantity",
    "Opportunity Owner",
    "Demand Planning Need By Date",
    "Accessory",
    "Upholstery Color",
    "Probability",
    "Total Price",
    "Factored Revenue",
    "Factored Quantity",
    "Stage",
    "Opportunity Owner: Department",
    "Opportunity Owner: Manager",
    "Demand Planning Last Modified",
    "Account Type",
    "Demand Planning Created Date",
    "Close Date",
]

EXPECTED_HEADER_TOKENS = {col.lower() for col in PRIORITY_COLUMNS}

LOGGER = logging.getLogger(__name__)

BUSINESS_UNIT_CONFIG = {
    "Dental": {
        "pattern": "*Dental Pipeline.xlsx",
        "code": "D200",
        "folders": ["Dental Open Pipeline History", "Dental"],
    },
    "Medical": {
        "pattern": "*Medical Pipeline.xlsx",
        "code": "D100",
        "folders": ["Medical Open Pipeline History", "Medical"],
    },
    "Vet": {
        "pattern": "*Pipeline.xlsx",
        "code": "D300",
        "folders": ["Vet Open Pipeline History", "Vet"],
    },
}


def score_header_rows(preview: pd.DataFrame) -> Tuple[int, int]:
    """Return the (row_index, score) for the best-looking header row within a sheet."""
    best_idx = -1
    best_score = -1

    for idx, row in preview.iterrows():
        tokens = {
            str(cell).strip().lower()
            for cell in row
            if isinstance(cell, str) and cell.strip()
        }
        if not tokens:
            continue
        score = len(tokens & EXPECTED_HEADER_TOKENS)
        if score > best_score and (score >= 1 or len(tokens) >= 3):
            best_idx = idx
            best_score = score
            if score >= 5:
                break
    return best_idx, best_score


def find_sheet_and_header_row(path: Path, preview_rows: int = 100) -> Tuple[str, int]:
    """Identify the sheet and header row that contain the pipeline headers."""
    xl = pd.ExcelFile(path)
    best_sheet = None
    best_idx = -1
    best_score = -1

    for sheet in xl.sheet_names:
        try:
            preview = xl.parse(sheet_name=sheet, header=None, nrows=preview_rows)
        except Exception:
            continue
        idx, score = score_header_rows(preview)
        if idx != -1 and score > best_score:
            best_sheet = sheet
            best_idx = idx
            best_score = score
            if score >= 5:
                break

    if best_sheet is None or best_idx == -1:
        raise ValueError(
            f"Could not locate a header row within the first {preview_rows} rows of any sheet in {path}"
        )
    return best_sheet, best_idx


def extract_year_month(path: Path) -> Tuple[int, int]:
    """Extract a (year, month) pair from the YYMM code embedded in the filename."""
    match = re.search(r"(\d{4})", path.stem)
    if not match:
        raise ValueError(f"Expected a YYMM code in the filename: {path.name}")
    code = match.group(1)
    year = 2000 + int(code[:2])
    month = int(code[2:])
    if not 1 <= month <= 12:
        raise ValueError(
            f"Expected MM to be between 01-12 in filename {path.name}, found {code}"
        )
    return year, month


def load_pipeline_file(path: Path, business_unit_code: str) -> Tuple[int, pd.DataFrame]:
    """Load and clean a single workbook, returning the year and DataFrame."""
    year, month = extract_year_month(path)
    sheet_name, header_row = find_sheet_and_header_row(path)
    df = pd.read_excel(path, sheet_name=sheet_name, header=header_row)
    df = df.dropna(axis=0, how="all")
    df = df.dropna(axis=1, how="all")
    df = df.loc[:, ~df.columns.duplicated()]
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    df = unify_quantity_column(df)

    month_label = f"{year}-{month:02d}"
    if "Month" in df.columns:
        df = df.drop(columns=["Month"])
    if "Business Unit" in df.columns:
        df = df.drop(columns=["Business Unit"])
    df.insert(0, "Month", month_label)
    df.insert(1, "Business Unit", business_unit_code)
    df = drop_unwanted_rows(df)

    return year, df


def resolve_bu_folder(root: Path, folder_candidates: List[str]) -> Path | None:
    """Return the first existing BU folder path from the configured candidates."""
    for folder_name in folder_candidates:
        folder = root / folder_name
        if folder.is_dir():
            return folder
    return None


def discover_files(root: Path, include_years: Optional[Set[int]] = None) -> List[Tuple[Path, str]]:
    """Find all pipeline workbooks and label them with business unit codes."""
    discovered: List[Tuple[Path, str]] = []
    for bu_name, config in BUSINESS_UNIT_CONFIG.items():
        folder_candidates = config["folders"]
        folder = resolve_bu_folder(root, folder_candidates)
        if folder is None:
            continue
        if folder.name != folder_candidates[0]:
            LOGGER.warning(
                "Using legacy BU folder '%s' for %s. Rename to '%s' to align with the new layout.",
                folder.name,
                bu_name,
                folder_candidates[0],
            )
        for file_path in sorted(folder.glob(config["pattern"])):
            if not (file_path.is_file() and re.search(r"\d{4}", file_path.stem)):
                continue
            if include_years:
                try:
                    year, _ = extract_year_month(file_path)
                except ValueError:
                    continue
                if year not in include_years:
                    continue
            discovered.append((file_path, config["code"]))
    return discovered


def build_yearly_frames(files: Iterable[Tuple[Path, str]]) -> dict[int, pd.DataFrame]:
    """Merge monthly DataFrames into one DataFrame per year."""
    frames_by_year: dict[int, List[pd.DataFrame]] = defaultdict(list)
    columns_by_year: dict[int, List[str]] = defaultdict(list)

    for file_path, business_code in files:
        year, df = load_pipeline_file(file_path, business_code)
        frames_by_year[year].append(df)
        for column in df.columns:
            if column not in columns_by_year[year]:
                columns_by_year[year].append(column)

    if not frames_by_year:
        raise RuntimeError("No pipeline workbooks were found to merge.")

    yearly_frames: dict[int, pd.DataFrame] = {}
    for year, frames in frames_by_year.items():
        column_order = order_columns(columns_by_year[year])
        master = pd.concat(frames, ignore_index=True)
        master = master.reindex(columns=column_order)
        master = master.dropna(axis=1, how="all")
        final_order = [col for col in column_order if col in master.columns]
        yearly_frames[year] = master.reindex(columns=final_order)

    return yearly_frames


def order_columns(seen_columns: List[str]) -> List[str]:
    """Order columns with Month/Business Unit first, then priority columns."""
    ordered: List[str] = []
    for col in ("Month", "Business Unit"):
        if col in seen_columns and col not in ordered:
            ordered.append(col)
    for col in PRIORITY_COLUMNS:
        if col in seen_columns and col not in ordered:
            ordered.append(col)
    for col in seen_columns:
        if col not in ordered:
            ordered.append(col)
    return ordered


def unify_quantity_column(df: pd.DataFrame) -> pd.DataFrame:
    """Merge 'Quantity' and 'Quantity W/ Decimal' into a single 'Quantity' column."""
    decimal_col = next(
        (c for c in df.columns if isinstance(c, str) and c.strip().lower() == "quantity w/ decimal"),
        None,
    )
    quantity_col = next(
        (c for c in df.columns if isinstance(c, str) and c.strip().lower() == "quantity"),
        None,
    )

    if decimal_col and quantity_col:
        df["Quantity"] = df[decimal_col].combine_first(df[quantity_col])
        df = df.drop(columns=[decimal_col, quantity_col])
    elif decimal_col:
        df = df.rename(columns={decimal_col: "Quantity"})
    elif quantity_col:
        df = df.rename(columns={quantity_col: "Quantity"})
    return df


def drop_unwanted_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Remove subtotal/count rows from the dataset."""
    def _col_eq(df_obj: pd.DataFrame, col_name_lower: str, target: str) -> pd.Series:
        col = next(
            (c for c in df_obj.columns if isinstance(c, str) and c.strip().lower() == col_name_lower),
            None,
        )
        if col is None:
            return pd.Series(False, index=df_obj.index)
        return (
            df_obj[col]
            .astype(str)
            .str.strip()
            .str.casefold()
            .eq(target.casefold())
        )

    total_mask = _col_eq(df, "opportunity name", "total")
    unnamed_mask = _col_eq(df, "unnamed: 2", "count") | _col_eq(df, "unname: 2", "count")
    drop_mask = total_mask | unnamed_mask
    return df.loc[~drop_mask]


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Merge monthly pipeline workbooks.")
    parser.add_argument(
        "--root",
        type=Path,
        default=REPO_ROOT / "data" / "raw" / "salesforce",
        help="Root folder containing BU history folders under data/raw/salesforce.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Directory to write the merged workbooks to (defaults to --root).",
    )
    parser.add_argument(
        "--years",
        nargs="+",
        type=int,
        default=None,
        help="Optional list of 4-digit years to merge (example: --years 2026).",
    )
    return parser.parse_args()


def resolve_root(script_dir: Path, requested: Path | None) -> Path:
    """Pick the root directory that holds the pipeline subfolders."""
    return requested.resolve() if requested else script_dir


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()
    script_dir = Path(__file__).resolve().parent
    root_dir = resolve_root(script_dir, args.root)
    if not root_dir.exists():
        raise FileNotFoundError(f"Folder not found: {root_dir}")

    years_filter = set(args.years) if args.years else None
    files = discover_files(root_dir, include_years=years_filter)
    yearly_frames = build_yearly_frames(files)

    output_dir = args.output_dir.resolve() if args.output_dir else root_dir
    output_dir.mkdir(parents=True, exist_ok=True)

    for year, df in sorted(yearly_frames.items()):
        output_path = output_dir / f"Merged Salesforce Pipeline {year}.xlsx"
        with NamedTemporaryFile(prefix=f".{output_path.stem}_", suffix=".xlsx", dir=output_dir, delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            df.to_excel(tmp_path, index=False)
            tmp_path.replace(output_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        print(f"Wrote {len(df):,} rows to {output_path}")


if __name__ == "__main__":
    main()
