from __future__ import annotations

import argparse
import json
from html.parser import HTMLParser
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Dict, List

import pandas as pd
from src.demand_forecast.paths import REPO_ROOT

DEFAULT_INPUT_DIR = REPO_ROOT / "data" / "raw" / "salesforce" / "Closed Opportunities"
DEFAULT_OUTPUT_FILE = REPO_ROOT / "data" / "raw" / "salesforce" / "closed_opportunities_allBUs.xlsx"
EXPECTED_BUSINESS_UNITS = ("dental", "medical", "vet")
#: .csv = the "Sales Ops_Closed Deals_<BU>" report subscription (Details Only), filed
#: by place_closed_opps_export since 2026-10-02; .xls = the classic hand export.
SUPPORTED_SUFFIXES = (".xls", ".xlsx", ".xlsm", ".csv")

REQUIRED_COLUMNS = ("Stage", "Created Date", "Close Date")
PRODUCT_KEY_COLUMNS = ("Product Code", "Product Family", "Product Sub Family", "Product Category")
TRUNCATION_MARKERS = ("exported the first", "you've reached the limit")
EXPORT_FORMAT_HINT = (
    "Re-export the report from Salesforce with Export -> Details Only (format .xlsx), "
    "overwrite this file, and rerun."
)


class _FirstHtmlTableParser(HTMLParser):
    """Extract first HTML table from Salesforce-exported .xls files."""

    def __init__(self) -> None:
        super().__init__()
        self.in_table = False
        self.in_cell = False
        self.current_row: List[str] = []
        self.current_text: List[str] = []
        self.rows: List[List[str]] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        lower = tag.lower()
        if lower == "table" and not self.in_table:
            self.in_table = True
            return
        if not self.in_table:
            return
        if lower == "tr":
            self.current_row = []
        elif lower in {"td", "th"}:
            self.in_cell = True
            self.current_text = []

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower == "table" and self.in_table:
            self.in_table = False
            return
        if not self.in_table:
            return
        if lower in {"td", "th"} and self.in_cell:
            value = "".join(self.current_text).strip()
            self.current_row.append(value)
            self.in_cell = False
            self.current_text = []
        elif lower == "tr":
            if self.current_row:
                self.rows.append(self.current_row)
            self.current_row = []

    def handle_data(self, data: str) -> None:
        if self.in_table and self.in_cell:
            self.current_text.append(data)


def _is_html_export(path: Path) -> bool:
    head = path.read_bytes()[:32].lstrip()
    return head.startswith(b"<")


def _read_html_xls(path: Path) -> pd.DataFrame:
    parser = _FirstHtmlTableParser()
    text = path.read_text(encoding="latin-1", errors="ignore")
    parser.feed(text)
    if not parser.rows:
        raise ValueError(f"No HTML table rows found in file: {path}")
    header = parser.rows[0]
    body = parser.rows[1:]
    return pd.DataFrame(body, columns=header)


def _read_csv(path: Path) -> pd.DataFrame:
    """Read a subscription CSV as text, the way the HTML .xls path yields it.

    Every column stays a string (no "204" -> 204, no NaN for blanks) so the two
    sources load identically. Salesforce writes 18-character Opportunity IDs here
    and 15-character ones in the HTML export; the first 15 ARE the ID (the last 3
    are a case-safe checksum), so trim to keep fact_salesforce_closed_opportunities_raw
    consistent with its history.
    """
    last_exc: Exception | None = None
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            df = pd.read_csv(path, dtype=str, keep_default_na=False, encoding=encoding)
            break
        except UnicodeDecodeError as exc:
            last_exc = exc
    else:
        raise ValueError(f"Could not decode {path.name}: {last_exc}")
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    if "Opportunity ID" in df.columns:
        ids = df["Opportunity ID"].str.strip()
        df["Opportunity ID"] = ids.where(ids.str.len() != 18, ids.str[:15])
    return df


def read_closed_file(path: Path) -> pd.DataFrame:
    if path.suffix.lower() == ".csv":
        return _read_csv(path)
    if path.suffix.lower() in {".xlsx", ".xlsm"}:
        return pd.read_excel(path, sheet_name=0)
    if path.suffix.lower() == ".xls":
        if _is_html_export(path):
            return _read_html_xls(path)
        return pd.read_excel(path, sheet_name=0)
    raise ValueError(f"Unsupported file extension: {path.name}")


def _find_truncation_marker(df: pd.DataFrame) -> str | None:
    probe = pd.concat([df.head(25), df.tail(10)])
    for value in probe.to_numpy().ravel():
        if isinstance(value, str):
            lowered = value.lower()
            for marker in TRUNCATION_MARKERS:
                if marker in lowered:
                    return value.strip()
    return None


def validate_closed_frame(df: pd.DataFrame, path: Path) -> None:
    """Fail loudly on unusable Salesforce exports instead of passing junk downstream.

    A Lightning 'Formatted Report' export buries the header under a title block
    (all columns parse as 'Unnamed: N') and truncates at 15,000 rows.
    """
    marker = _find_truncation_marker(df)
    if marker is not None:
        raise RuntimeError(
            f"{path.name}: row-limit warning found in the export ({marker!r}). This is a "
            f"Lightning 'Formatted Report' export, which truncates at 15,000 rows and buries "
            f"the header under a title block -- the data is incomplete and unusable. "
            f"{EXPORT_FORMAT_HINT}"
        )
    missing = [col for col in REQUIRED_COLUMNS if col not in df.columns]
    if missing:
        raise RuntimeError(
            f"{path.name}: missing required column(s) {missing}. Columns parsed: "
            f"{list(df.columns)[:12]}. An all-'Unnamed' header means the export's header row "
            f"is not row 0 (Lightning 'Formatted Report' layout). {EXPORT_FORMAT_HINT}"
        )
    if not any(col in df.columns for col in PRODUCT_KEY_COLUMNS):
        raise RuntimeError(
            f"{path.name}: none of the product key columns {PRODUCT_KEY_COLUMNS} are present, "
            f"so downstream BU matching would drop every row. {EXPORT_FORMAT_HINT}"
        )


def infer_bu_from_name(path: Path) -> str | None:
    name = path.stem.lower()
    for bu in EXPECTED_BUSINESS_UNITS:
        if bu in name:
            return bu
    return None


def discover_input_files(input_dir: Path) -> List[Path]:
    files = sorted(
        [
            path
            for path in input_dir.glob("*")
            if path.is_file() and path.suffix.lower() in SUPPORTED_SUFFIXES
        ]
    )
    return files


def validate_required_bu(files: List[Path]) -> None:
    found = {infer_bu_from_name(path) for path in files}
    found.discard(None)
    missing = sorted(set(EXPECTED_BUSINESS_UNITS) - found)
    if missing:
        raise RuntimeError(
            "Missing required closed-opportunity BU file(s): " + ", ".join(missing)
        )


def combine_files(files: List[Path]) -> tuple[pd.DataFrame, Dict[str, int]]:
    frames: List[pd.DataFrame] = []
    rowcounts: Dict[str, int] = {}
    for file_path in files:
        df = read_closed_file(file_path)
        df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
        validate_closed_frame(df, file_path)
        rowcounts[file_path.name] = len(df)
        frames.append(df)
    if not frames:
        return pd.DataFrame(), rowcounts
    combined = pd.concat(frames, ignore_index=True)
    return combined, rowcounts


def write_atomic(df: pd.DataFrame, output_file: Path) -> None:
    output_file.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        prefix=f".{output_file.stem}_",
        suffix=output_file.suffix,
        dir=output_file.parent,
        delete=False,
    ) as tmp:
        tmp_path = Path(tmp.name)
    try:
        df.to_excel(tmp_path, index=False)
        tmp_path.replace(output_file)
    finally:
        tmp_path.unlink(missing_ok=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Combine BU closed-opportunity exports into one consolidated workbook."
    )
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT_DIR)
    parser.add_argument("--output-file", type=Path, default=DEFAULT_OUTPUT_FILE)
    parser.add_argument("--strict", action="store_true", default=True)
    parser.add_argument("--no-strict", dest="strict", action="store_false")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    input_dir = args.input_dir.resolve()
    output_file = args.output_file.resolve()
    if not input_dir.exists():
        raise FileNotFoundError(f"Closed opportunities input folder not found: {input_dir}")

    files = discover_input_files(input_dir)
    if not files:
        raise RuntimeError(f"No closed-opportunity files found under: {input_dir}")
    if args.strict:
        validate_required_bu(files)

    combined_df, rowcounts = combine_files(files)
    if combined_df.empty:
        raise RuntimeError("Closed-opportunity combine produced zero rows.")

    summary = {
        "input_dir": str(input_dir),
        "output_file": str(output_file),
        "input_files": [path.name for path in files],
        "rowcounts_by_file": rowcounts,
        "combined_rows": len(combined_df),
    }

    if args.dry_run:
        print(json.dumps(summary, indent=2))
        return

    write_atomic(combined_df, output_file)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
