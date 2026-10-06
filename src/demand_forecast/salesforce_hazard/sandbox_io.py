"""Excel-only sandbox IO for Salesforce hazard modeling from zipped daily snapshots."""

from __future__ import annotations

import logging
import re
import zipfile
from pathlib import Path
from typing import Tuple

import pandas as pd

from scripts.salesforce.combine_closed_opportunities import SUPPORTED_SUFFIXES, read_closed_file
from src.demand_forecast.paths import REPO_ROOT

LOGGER = logging.getLogger(__name__)

DEFAULT_SNAPSHOT_ZIP = REPO_ROOT / "data" / "raw" / "salesforce" / "Open Pipeline History.zip"
DEFAULT_CLOSED_DIR = REPO_ROOT / "data" / "raw" / "salesforce" / "Closed Opportunities"
DEFAULT_UOM_FILE = REPO_ROOT / "data" / "raw" / "sf_product_reference_key.csv"

_ZIP_PATTERN = re.compile(
    r"Open Pipe_(?P<bu>AH|Dental|Medical)-(?P<date>\d{4}-\d{2}-\d{2})-\d{2}-\d{2}-\d{2}\.csv$",
    re.IGNORECASE,
)
_BU_MAP = {
    "ah": "D300",
    "dental": "D200",
    "medical": "D100",
}


def _parse_snapshot_member(name: str) -> tuple[str, pd.Timestamp] | None:
    match = _ZIP_PATTERN.search(Path(name).name)
    if not match:
        return None
    bu = _BU_MAP[match.group("bu").casefold()]
    snapshot_date = pd.to_datetime(match.group("date"), errors="coerce")
    if pd.isna(snapshot_date):
        return None
    return bu, snapshot_date


def load_daily_snapshot_zip(zip_path: Path | str) -> pd.DataFrame:
    path = Path(zip_path)
    if not path.exists():
        raise FileNotFoundError(f"Open pipeline history zip not found: {path}")

    frames: list[pd.DataFrame] = []
    with zipfile.ZipFile(path) as archive:
        members = [name for name in archive.namelist() if name.lower().endswith(".csv")]
        for member in sorted(members):
            parsed = _parse_snapshot_member(member)
            if parsed is None:
                continue
            business_unit, snapshot_date = parsed
            with archive.open(member) as handle:
                payload = handle.read()
            try:
                df = pd.read_csv(pd.io.common.BytesIO(payload), encoding="utf-8")
            except UnicodeDecodeError:
                df = pd.read_csv(pd.io.common.BytesIO(payload), encoding="latin-1")
            df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
            df.insert(0, "Month", snapshot_date.strftime("%Y-%m-%d"))
            df.insert(1, "Business Unit", business_unit)
            frames.append(df)

    if not frames:
        LOGGER.warning("No snapshot CSV files were loaded from %s", path)
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True)
    LOGGER.info("Loaded sandbox snapshot rows: %d", len(combined))
    return combined


def load_closed_opportunities_dir(input_dir: Path | str) -> pd.DataFrame:
    root = Path(input_dir)
    if not root.exists():
        raise FileNotFoundError(f"Closed opportunities folder not found: {root}")
    files = sorted(
        path for path in root.glob("*") if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
    )
    frames: list[pd.DataFrame] = []
    for path in files:
        df = read_closed_file(path)
        df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
        frames.append(df)
    if not frames:
        LOGGER.warning("No closed-opportunity files were loaded from %s", root)
        return pd.DataFrame()
    combined = pd.concat(frames, ignore_index=True)
    LOGGER.info("Loaded sandbox closed-opportunity rows: %d", len(combined))
    return combined


def load_uom_reference(path: Path | str) -> pd.DataFrame:
    file_path = Path(path)
    if not file_path.exists():
        LOGGER.warning("Sandbox UOM reference file not found: %s", file_path)
        return pd.DataFrame()
    df = pd.read_csv(file_path, dtype=str)
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    LOGGER.info("Loaded sandbox UOM rows: %d", len(df))
    return df


def load_all_sandbox(
    snapshot_zip: Path | str = DEFAULT_SNAPSHOT_ZIP,
    closed_dir: Path | str = DEFAULT_CLOSED_DIR,
    uom_file: Path | str = DEFAULT_UOM_FILE,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    return (
        load_daily_snapshot_zip(snapshot_zip),
        load_closed_opportunities_dir(closed_dir),
        load_uom_reference(uom_file),
    )
