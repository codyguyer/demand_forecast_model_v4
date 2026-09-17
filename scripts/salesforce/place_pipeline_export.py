"""Verify a freshly downloaded Salesforce pipeline export, then file it.

The manual step this replaces is the one `docs/PIPELINE_SAVE_CHEATSHEET.md` calls
out as the most dangerous in the workspace: export the right report, rename it to
an exact pattern, and drop it in an exact folder. Get any of that wrong and the
forecast run produces silently wrong numbers.

So nothing is filed until it has been checked:

1. It is the **"Forecasting <BU> Pipeline"** report, not "Sales Ops_Open Pipe".
2. It is **this BU's** export. Exporting three reports back to back and saving one
   under another's filename is an easy slip and the sheet name catches it.
3. It is not silently clobbering an existing month.

Usage from the repo root::

    python -m scripts.salesforce.place_pipeline_export --bu Medical --dry-run
    python -m scripts.salesforce.place_pipeline_export --bu Medical
    python -m scripts.salesforce.place_pipeline_export --bu Vet --period 2609
    python -m scripts.salesforce.place_pipeline_export --bu Dental --src "C:/path/file.xlsx"

With no ``--src`` it picks this BU's most recent Salesforce export from Downloads,
preferring a file whose report name carries the BU token so that exporting all three
and then filing them does not hand every run the last file exported. Exit 0 filed,
1 refused, 2 IO/arg error.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
for _p in (BASE, BASE / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from demand_forecast import pipeline_export_format as pef  # noqa: E402

#: BU -> (history folder, filename token)
BU_TARGETS = {
    "Medical": ("Medical Open Pipeline History", "Medical"),
    "Dental": ("Dental Open Pipeline History", "Dental"),
    "Vet": ("Vet Open Pipeline History", "A-H"),
}


def downloads_dir() -> Path:
    return Path(os.path.expandvars(r"%USERPROFILE%")) / "Downloads"


#: What Salesforce names a report export, e.g.
#: "Forecasting Medical Pipeline Report-2026-09-17-14-15-36.xlsx".
SF_EXPORT_RE = re.compile(
    r"^(?P<report>.+?)-\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}\.xlsx$", re.IGNORECASE
)


def newest_candidate(folder: Path, bu: str | None = None) -> Path | None:
    """Best download in `folder` for this BU.

    Preference order, narrowest first:

    1. A Salesforce export whose report name carries this BU's token. Exporting all
       three BUs and then filing them is the normal shape of a cycle, and "newest
       .xlsx" alone would hand every run the last file exported.
    2. Any Salesforce export.
    3. Any .xlsx, as a last resort for a hand-renamed file.

    Learned the hard way on 2026-09-17: the first live run picked the right file
    only because it happened to be the newest thing in Downloads.
    """
    if not folder.is_dir():
        return None
    files = [
        p for p in folder.glob("*.xlsx")
        if p.is_file() and not p.name.startswith("~$")
    ]
    if not files:
        return None

    sf_exports = [p for p in files if SF_EXPORT_RE.match(p.name)]
    token = pef.BU_TOKENS.get(bu or "", None)

    if token:
        mine = [p for p in sf_exports if token.casefold() in p.name.casefold()]
        if mine:
            return max(mine, key=lambda p: p.stat().st_mtime)
    if sf_exports:
        return max(sf_exports, key=lambda p: p.stat().st_mtime)
    return max(files, key=lambda p: p.stat().st_mtime)


def current_period() -> str:
    """YYMM for today. The cycle month is the month you are exporting in."""
    today = dt.date.today()
    return f"{today.year % 100:02d}{today.month:02d}"


def target_path(root: Path, bu: str, period: str) -> Path:
    folder, token = BU_TARGETS[bu]
    return root / folder / f"{period} {token} Pipeline.xlsx"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bu", required=True, choices=sorted(BU_TARGETS))
    ap.add_argument("--src", help="downloaded file; default = newest .xlsx in Downloads")
    ap.add_argument("--period", help="YYMM; default = current month")
    ap.add_argument("--root", help="override data/raw/salesforce")
    ap.add_argument("--dry-run", action="store_true", help="check and report, file nothing")
    ap.add_argument("--force", action="store_true", help="allow overwriting an existing month")
    args = ap.parse_args(argv)

    root = Path(args.root) if args.root else BASE / "data" / "raw" / "salesforce"
    if not root.is_dir():
        print(f"FAIL: salesforce data root not found: {root}")
        return 2

    if args.src:
        src = Path(args.src)
    else:
        src = newest_candidate(downloads_dir(), args.bu)
        if src is None:
            print(f"FAIL: no .xlsx found in {downloads_dir()}. Export the report first, "
                  f"or pass --src.")
            return 2

    if not src.is_file():
        print(f"FAIL: source file not found: {src}")
        return 2

    period = args.period or current_period()
    if len(period) != 4 or not period.isdigit():
        print(f"FAIL: --period must be YYMM, got {period!r}")
        return 2

    dest = target_path(root, args.bu, period)
    age_min = (dt.datetime.now().timestamp() - src.stat().st_mtime) / 60

    print(f"source  : {src}")
    print(f"          {src.stat().st_size:,} bytes, modified {age_min:.0f} min ago")
    print(f"BU      : {args.bu}")
    print(f"period  : {period}")
    print(f"target  : {dest}")
    print()

    # --- gate 1 + 2: is this the right report, for this BU? -------------------
    check = pef.inspect_export(src)
    print(f"sheet   : {check.sheet_name!r} (header row {check.header_row})")

    problems = [p for p in check.problems if not p.startswith("filename ")]
    bu_problem = pef.check_bu(check.sheet_name, args.bu)
    if bu_problem:
        problems.append(bu_problem)

    if problems:
        print()
        print("[GATE] place_pipeline_export REFUSED")
        for line in pef.remediation(pef.ExportCheck(
            path=src, problems=problems, looks_like_open_pipe=check.looks_like_open_pipe
        )):
            print(line)
        print("    Nothing was filed.")
        return 1

    print("checks  : PASS - Forecasting report, correct BU")

    # --- gate 3: do not clobber a month silently -----------------------------
    if dest.exists() and not args.force:
        print()
        print(f"[GATE] place_pipeline_export REFUSED - {dest.name} already exists")
        print(f"    existing: {dest.stat().st_size:,} bytes, modified "
              f"{dt.datetime.fromtimestamp(dest.stat().st_mtime):%Y-%m-%d %H:%M}")
        print("    These folders are a running history and the merged-year workbook is")
        print("    rebuilt from all of them. Re-run with --force to replace this month,")
        print("    or pass a different --period.")
        return 1

    if args.dry_run:
        print()
        print("[GATE] place_pipeline_export OK (dry run, nothing written)")
        return 0

    dest.parent.mkdir(parents=True, exist_ok=True)
    replaced = dest.exists()
    shutil.copy2(src, dest)

    print()
    print(f"{'REPLACED' if replaced else 'FILED'}: {dest}")
    print("[GATE] place_pipeline_export OK")
    print()
    print("Next: python -m scripts.sql.refresh_salesforce_pipeline_to_sql")
    return 0


if __name__ == "__main__":
    sys.exit(main())
