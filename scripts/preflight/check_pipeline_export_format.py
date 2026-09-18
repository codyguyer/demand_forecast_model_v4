"""Salesforce pipeline export identity pre-screen (read-only).

Confirms that the monthly exports under
``data/raw/salesforce/<BU> Open Pipeline History/`` really are the
**"Forecasting <BU> Pipeline"** report and not the similar-looking
"Sales Ops_Open Pipe_<BU>" report, which is missing every demand-planning field.

`/dpc-phase3` has guarded the X: drive copies of this same report since the
2026-08-06 wrong-report incident. The v4 side had no such guard, and until
2026-09-17 the cheat sheet actively named the wrong report here.

Prints ``[GATE] pipeline_export_format ...`` lines. Exit 0 = clean, 1 = at least
one export is not the Forecasting report, 2 = IO / config error.

Run from the repo root::

    python -m scripts.preflight.check_pipeline_export_format              # newest per BU
    python -m scripts.preflight.check_pipeline_export_format --all        # every file
    python -m scripts.preflight.check_pipeline_export_format --month 2609
    python -m scripts.preflight.check_pipeline_export_format --bu Medical

Read-only. It never edits an export; the remediation names the file to re-pull.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
SRC = BASE / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from demand_forecast import pipeline_export_format as pef  # noqa: E402

#: folder name -> filename token, mirroring refresh_salesforce_pipeline_to_sql.
BU_FOLDERS = {
    "Medical": ("Medical Open Pipeline History", "*Medical Pipeline.xlsx"),
    "Dental": ("Dental Open Pipeline History", "*Dental Pipeline.xlsx"),
    "Vet": ("Vet Open Pipeline History", "*A-H Pipeline.xlsx"),
}


def _root(args) -> Path:
    return Path(args.root) if args.root else BASE / "data" / "raw" / "salesforce"


def collect(root: Path, bus: list[str], month: str | None, every: bool) -> list[Path]:
    out: list[Path] = []
    for bu in bus:
        folder_name, pattern = BU_FOLDERS[bu]
        folder = root / folder_name
        if not folder.is_dir():
            print(f"[GATE] pipeline_export_format MISSING_FOLDER {folder}")
            continue
        files = sorted(folder.glob(pattern))
        if month:
            files = [f for f in files if f.name.startswith(month)]
        if not files:
            where = f"month {month}" if month else "any month"
            print(f"[GATE] pipeline_export_format NO_FILES {bu} ({where}) in {folder}")
            continue
        out.extend(files if every else [files[-1]])
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help="override data/raw/salesforce")
    ap.add_argument("--bu", action="append", choices=sorted(BU_FOLDERS),
                    help="limit to one or more BUs (default: all three)")
    ap.add_argument("--month", help="YYMM prefix, e.g. 2609")
    ap.add_argument("--all", action="store_true",
                    help="check every file in the history, not just the newest")
    ap.add_argument("--policy", choices=["warn", "fail"], default="fail",
                    help="fail (default) exits 1 on a bad file; warn reports and exits 0")
    args = ap.parse_args(argv)

    bus = args.bu or sorted(BU_FOLDERS)
    root = _root(args)
    if not root.is_dir():
        print(f"[GATE] pipeline_export_format ERROR root not found: {root}")
        return 2

    try:
        paths = collect(root, bus, args.month, args.all)
    except Exception as exc:
        print(f"[GATE] pipeline_export_format ERROR {exc!r}")
        return 2

    if not paths:
        print("[GATE] pipeline_export_format ERROR no export files matched")
        return 2

    print(f"root    : {root}")
    print(f"checking: {len(paths)} file(s)")

    failures = []
    for p in paths:
        check = pef.inspect_export(p)
        if check.ok:
            print(f"  PASS  {p.name:32s} sheet={check.sheet_name!r}")
        else:
            failures.append(check)
            print(f"  FAIL  {p.name:32s} sheet={check.sheet_name!r}")

    print()
    print(f"==== TOTAL ==== {len(paths) - len(failures)} pass / {len(failures)} fail")

    if failures:
        verdict = "FAIL" if args.policy == "fail" else "WARN"
        print()
        print(f"[GATE] pipeline_export_format {verdict} "
              f"({len(failures)} not the Forecasting report)")
        for check in failures:
            for line in pef.remediation(check):
                print(line)
        if args.policy == "warn":
            print("    Policy is 'warn', so the run continues. Pass --policy fail to stop it.")
            return 0
        return 1

    print()
    print("[GATE] pipeline_export_format OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
