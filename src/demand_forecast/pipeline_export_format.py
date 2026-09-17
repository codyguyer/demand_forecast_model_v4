"""Identity check for the monthly Salesforce pipeline exports.

WHY THIS EXISTS
---------------
`/v4-full`, `/v4-inputs` and the planning-sheet commands read
``data/raw/salesforce/<BU> Open Pipeline History/YYMM <BU> Pipeline.xlsx``. Those
files must be the **"Forecasting <BU> Pipeline"** Salesforce report. A different
report, "Sales Ops_Open Pipe_<BU>", looks superficially similar and shares twelve
column names, but is missing every demand-planning field and is NOT
interchangeable.

`/dpc-phase3` has enforced this for the X: drive copies since the 2026-08-06
wrong-report incident. The v4 side never did, and until 2026-09-17
`docs/PIPELINE_SAVE_CHEATSHEET.md` actively told operators to save the WRONG
report here. Nobody ever did, but nothing would have caught it, and that matters
more now that an assistant may start placing these files automatically.

The folder name is the trap: "Open Pipeline History" holds the *Forecasting*
report, while a different folder of the same name under
``Reporting/Ad Hoc Reports/Salesforce Reports/`` holds the daily *Open Pipe* CSVs.

HOW IT CHECKS, AND WHY NOT BY POSITION
--------------------------------------
An earlier draft asserted a fixed header row 14 and fixed column letters. That was
wrong and rejected three perfectly good exports on the first live run: the
Salesforce preamble varies, so real files carry headers on row 1 or row 14
depending on when they were pulled.

So this matches what the loader itself does. ``merge_pipeline.find_sheet_and_header_row``
scores the first 100 rows of every sheet to locate the headers, and this guard
uses that same function when it can import it, so the two can never disagree.
Validation is then by column NAME at the detected row, never by position.

The discriminator is the demand-planning block. The Forecasting report has it and
the Open Pipe report does not, and it is exactly what the planning sheets need.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

#: Columns every valid export must carry, as concept -> accepted spellings.
#: Two of them were RENAMED by Salesforce mid-history, and the loader tolerates
#: both (``merge_pipeline`` still scores on the legacy names and actively merges
#: "Quantity"/"Quantity W/ Decimal"), so this guard must tolerate both too. An
#: earlier draft demanded only the modern spellings and failed every file before
#: mid-2024.
#:   Current OSC Product Name -> Product Code        (from 2406)
#:   Quantity                 -> Quantity W/ Decimal (from 2408)
REQUIRED_CONCEPTS: dict[str, tuple[str, ...]] = {
    "Account Name": ("Account Name",),
    "Opportunity Name": ("Opportunity Name",),
    "product code": ("Product Code", "Current OSC Product Name"),
    "quantity": ("Quantity W/ Decimal", "Quantity"),
    "Opportunity Owner": ("Opportunity Owner",),
    "Probability": ("Probability",),
    "Total Price": ("Total Price",),
    "Factored Revenue": ("Factored Revenue",),
    "Factored Quantity": ("Factored Quantity",),
    "Stage": ("Stage",),
    "Close Date": ("Close Date",),
}

#: Flat view, for callers that just want "what might appear in both reports".
SHARED_COLUMNS = tuple(alias for aliases in REQUIRED_CONCEPTS.values() for alias in aliases)

#: Present ONLY in the Forecasting report. This is the real discriminator.
FORECASTING_ONLY_COLUMNS = (
    "Demand Planning Need By Date",
    "Accessory",
    "Upholstery Color",
    "Demand Planning Last Modified",
    "Demand Planning Created Date",
    "Account Type",
    "Opportunity Owner: Department",
)

#: Present ONLY in the daily "Sales Ops_Open Pipe" report. Used to name it in the error.
OPEN_PIPE_ONLY_COLUMNS = (
    "Opportunity ID",
    "Created By",
    "Opportunity Record Type",
    "Dealer",
    "Product Category",
    "Product Sub Family",
    "Product Family",
    "Last Stage Change Date",
)

#: The sheet is named after the report: "Forecasting Medical Pipeline Re" (Excel
#: truncates at 31 chars), "Forecasting A-H Pipeline Report".
SHEET_NAME_RE = re.compile(r"^forecasting\b.*\bpipeline\b", re.IGNORECASE)

#: Filename the loader globs, e.g. "2609 Medical Pipeline.xlsx", "2609 A-H Pipeline.xlsx".
FILENAME_RE = re.compile(r"^(?P<yymm>\d{4})\s+(?P<bu>Medical|Dental|A-H)\s+Pipeline\.xlsx$", re.I)

PREVIEW_ROWS = 100


@dataclass
class ExportCheck:
    path: Path
    ok: bool = False
    sheet_name: str = ""
    header_row: int | None = None          # 1-based, for humans
    problems: list[str] = field(default_factory=list)
    looks_like_open_pipe: bool = False

    @property
    def name(self) -> str:
        return self.path.name


def _norm(values: Iterable[object]) -> set[str]:
    return {str(v).strip().casefold() for v in values if v is not None and str(v).strip()}


def missing_columns(header_values: Iterable[object], required: Sequence[str]) -> list[str]:
    """Which of `required` are absent from the header row, compared case-insensitively."""
    have = _norm(header_values)
    return [c for c in required if c.casefold() not in have]


def missing_concepts(header_values: Iterable[object]) -> list[str]:
    """Required concepts absent from the header row, accepting any known spelling."""
    have = _norm(header_values)
    missing: list[str] = []
    for _concept, aliases in REQUIRED_CONCEPTS.items():
        if not any(a.casefold() in have for a in aliases):
            missing.append(aliases[0] if len(aliases) == 1 else " / ".join(aliases))
    return missing


def present_columns(header_values: Iterable[object], candidates: Sequence[str]) -> list[str]:
    have = _norm(header_values)
    return [c for c in candidates if c.casefold() in have]


def check_sheet_name(sheet_name: str) -> str | None:
    """Return a problem string, or None when the sheet names the right report."""
    if not sheet_name or not sheet_name.strip():
        return "worksheet has no name"
    if not SHEET_NAME_RE.match(sheet_name.strip()):
        return (
            f"sheet is named {sheet_name!r}; the Forecasting report's sheet starts "
            f"'Forecasting ... Pipeline ...'"
        )
    return None


#: BU -> the token that appears in the report/sheet name and in the saved filename.
BU_TOKENS: dict[str, str] = {
    "Medical": "Medical",
    "Dental": "Dental",
    "Vet": "A-H",
}


def check_bu(sheet_name: str, bu: str) -> str | None:
    """Confirm a sheet belongs to the BU we think it does.

    Exporting three reports back to back and saving one under another's filename is
    an easy mistake and produces silently wrong numbers, which is the whole failure
    class this module exists to prevent. The sheet carries the report name, so it
    tells us: "Forecasting Medical Pipeline Re" is not Dental's export.
    """
    token = BU_TOKENS.get(bu)
    if token is None:
        return f"unknown BU {bu!r}; expected one of {', '.join(BU_TOKENS)}"
    if token.casefold() not in (sheet_name or "").casefold():
        return (
            f"sheet {sheet_name!r} does not name {bu} (looking for {token!r}); "
            f"this looks like a different BU's export"
        )
    return None


def check_filename(name: str) -> str | None:
    if not FILENAME_RE.match(name.strip()):
        return (
            f"filename {name!r} does not match 'YYMM <Medical|Dental|A-H> Pipeline.xlsx' "
            f"(Vet is saved as A-H)"
        )
    return None


def evaluate_header(header_values: Iterable[object]) -> tuple[list[str], bool]:
    """Judge one header row. Returns (problems, looks_like_open_pipe)."""
    values = list(header_values)
    open_pipe_hits = present_columns(values, OPEN_PIPE_ONLY_COLUMNS)
    looks_like_open_pipe = len(open_pipe_hits) >= 2

    problems: list[str] = []
    missing_shared = missing_concepts(values)
    if missing_shared:
        problems.append("missing required columns: " + ", ".join(missing_shared))

    missing_fc = missing_columns(values, FORECASTING_ONLY_COLUMNS)
    if missing_fc:
        problems.append(
            "missing the demand-planning columns only the Forecasting report has: "
            + ", ".join(missing_fc)
        )
    return problems, looks_like_open_pipe


def _fallback_find_header(path: Path) -> tuple[str, int, list[object]]:
    """Locate sheet + header row without the loader, scoring on SHARED_COLUMNS."""
    import warnings

    import openpyxl

    wanted = {c.casefold() for c in SHARED_COLUMNS}
    best = ("", -1, [], -1)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(str(path), read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            for idx, row in enumerate(
                ws.iter_rows(min_row=1, max_row=PREVIEW_ROWS, values_only=True)
            ):
                score = len(_norm(row) & wanted)
                if score > best[3]:
                    best = (ws.title or "", idx, list(row), score)
    finally:
        try:
            wb.close()
        except Exception:
            pass
    sheet, idx, values, score = best
    if score <= 0:
        raise ValueError(f"no header row found in the first {PREVIEW_ROWS} rows of {path.name}")
    return sheet, idx, values


#: Salesforce names a subscription attachment / export after the report itself,
#: e.g. "Forecasting Medical Pipeline Report-2026-09-18-06-00-05.csv". Verified
#: across 653 attachments spanning two years of the Open Pipe subscription.
EXPORT_NAME_RE = re.compile(
    r"^(?P<report>.+?)-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}\.(?:csv|xlsx)$",
    re.IGNORECASE,
)


def report_name_from_filename(name: str) -> str:
    """The report name Salesforce embedded in an export/subscription filename."""
    m = EXPORT_NAME_RE.match(name.strip())
    return m.group("report").strip() if m else ""


def _read_csv_header(path: Path) -> tuple[str, int, list[object]]:
    """Header of a subscription-delivered CSV.

    A CSV has no sheet to name the report, so the REPORT NAME COMES FROM THE
    FILENAME, which Salesforce builds from the report itself. That keeps both the
    "is this the Forecasting report" and the "is this the right BU" checks working
    on this format.

    Encoding is cp1252, matching what the Pipeline YoY loader uses for the Open
    Pipe subscription CSVs from the same org.
    """
    import csv as _csv

    wanted = {c.casefold() for c in SHARED_COLUMNS}
    best = (-1, [], -1)
    with open(path, encoding="cp1252", newline="", errors="replace") as fh:
        for idx, row in enumerate(_csv.reader(fh)):
            if idx >= PREVIEW_ROWS:
                break
            score = len(_norm(row) & wanted)
            if score > best[2]:
                best = (idx, list(row), score)
    idx, values, score = best
    if score <= 0:
        raise ValueError(f"no header row found in the first {PREVIEW_ROWS} rows of {path.name}")
    return report_name_from_filename(path.name), idx, values


def _read_header(path: Path) -> tuple[str, int, list[object]]:
    """Report name, 0-based header row index, and that row's values.

    For an .xlsx the report name is the sheet title. For a subscription CSV it is
    taken from the filename, since a CSV carries no sheet name.

    Prefers the loader's own detector so the guard and the loader agree by
    construction. Falls back to an equivalent local scorer.
    """
    if path.suffix.lower() == ".csv":
        return _read_csv_header(path)

    try:
        import sys
        import warnings

        import pandas as pd

        base = Path(__file__).resolve().parents[2]
        if str(base) not in sys.path:
            sys.path.insert(0, str(base))
        from scripts.salesforce.merge_pipeline import (  # type: ignore
            find_sheet_and_header_row,
        )

        sheet_name, header_row = find_sheet_and_header_row(path)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            preview = pd.read_excel(path, sheet_name=sheet_name, header=None,
                                    nrows=header_row + 1)
        values = list(preview.iloc[header_row].values)
        return sheet_name, header_row, values
    except Exception:
        return _fallback_find_header(path)


def inspect_export(path: Path) -> ExportCheck:
    """Open one export and decide whether it is the Forecasting report."""
    result = ExportCheck(path=path)

    fn_problem = check_filename(path.name)
    if fn_problem:
        result.problems.append(fn_problem)

    try:
        sheet_name, header_idx, values = _read_header(path)
    except Exception as exc:
        result.problems.append(f"cannot read a header row: {exc}")
        return result

    result.sheet_name = sheet_name
    result.header_row = header_idx + 1

    sheet_problem = check_sheet_name(sheet_name)
    if sheet_problem:
        result.problems.append(sheet_problem)

    header_problems, looks_like_open_pipe = evaluate_header(values)
    result.problems.extend(header_problems)
    result.looks_like_open_pipe = looks_like_open_pipe

    result.ok = not result.problems
    return result


def remediation(check: ExportCheck) -> list[str]:
    """Operator-facing next steps for one failed export."""
    lines = [f"  {check.name}: " + "; ".join(check.problems)]
    if check.looks_like_open_pipe:
        lines.append(
            "    This is the 'Sales Ops_Open Pipe_<BU>' report, a DIFFERENT Salesforce "
            "report that is missing every demand-planning field."
        )
    lines.append(
        "    Re-export 'Forecasting <BU> Pipeline' from Salesforce and overwrite this "
        "file. See docs/PIPELINE_SAVE_CHEATSHEET.md."
    )
    return lines
