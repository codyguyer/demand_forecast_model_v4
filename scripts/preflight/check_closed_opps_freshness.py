"""Closed-opportunity export freshness + completeness pre-screen (read-only).

Confirms the three files in ``data/raw/salesforce/Closed Opportunities/`` are
present (exactly one per BU), each is the full untruncated history for the right
BU, and the data reaches the end of the previous month, i.e. this month's
export is in place. See ``demand_forecast.closed_opps_freshness`` for why.

Prints ``[GATE] closed_opps_freshness ...`` lines. Exit 0 = clean, 1 = at least
one BU failed (policy fail), 2 = IO / config error.

Run from the repo root::

    python -m scripts.preflight.check_closed_opps_freshness
    python -m scripts.preflight.check_closed_opps_freshness --as-of 2026-11-02
    python -m scripts.preflight.check_closed_opps_freshness --policy warn

Read-only. It never edits an export; the remediation names what to re-save.
"""

from __future__ import annotations

import argparse
import datetime as dt
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))
SRC = BASE / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from demand_forecast import closed_opps_freshness as cof  # noqa: E402
from scripts.salesforce import combine_closed_opportunities as combine  # noqa: E402

GATE = "closed_opps_freshness"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input-dir", type=Path, default=combine.DEFAULT_INPUT_DIR)
    ap.add_argument("--as-of", help="YYYY-MM-DD to judge freshness against (default today)")
    ap.add_argument("--min-rows", type=int, default=cof.DEFAULT_MIN_ROWS)
    ap.add_argument("--grace-days", type=int, default=cof.DEFAULT_GRACE_DAYS)
    ap.add_argument("--policy", choices=["warn", "fail"], default="fail",
                    help="fail (default) exits 1 on a bad BU; warn reports and exits 0")
    args = ap.parse_args(argv)

    today = dt.date.fromisoformat(args.as_of) if args.as_of else dt.date.today()
    input_dir = args.input_dir.resolve()
    if not input_dir.is_dir():
        print(f"[GATE] {GATE} ERROR folder not found: {input_dir}")
        return 2

    print(f"folder  : {input_dir}")
    print(f"needs   : data through {cof.required_as_of(today, args.grace_days)} or later "
          f"(judged {today})")
    try:
        checks = cof.check_folder(
            input_dir, today,
            reader=combine.read_closed_file,
            validator=combine.validate_closed_frame,
            discover=combine.discover_input_files,
            infer_bu=combine.infer_bu_from_name,
            min_rows=args.min_rows,
            grace_days=args.grace_days,
        )
    except Exception as exc:
        print(f"[GATE] {GATE} ERROR {exc!r}")
        return 2

    for c in checks:
        name = c.files[0].name if len(c.files) == 1 else f"{len(c.files)} files"
        rows = f"{c.rows:,}" if c.rows is not None else "-"
        print(f"  {'PASS' if c.ok else 'FAIL'}  {c.bu:8s} {name:40s} rows={rows:>7s} "
              f"as_of={c.as_of or '-'} type={c.record_type or '-'}")
    failures = [c for c in checks if not c.ok]

    if not failures:
        print(f"[GATE] {GATE} OK")
        return 0

    verdict = "FAIL" if args.policy == "fail" else "WARN"
    print()
    print(f"[GATE] {GATE} {verdict} ({len(failures)} of {len(checks)} BU(s))")
    for c in failures:
        for problem in c.problems:
            print(f"    {c.bu}: {problem}")
    print("  Remedy: the 1st-of-month 'Sales Ops_Closed Deals_<BU>' email (closed deals modified in")
    print("  the last 60 days) is merged in by: python -m scripts.salesforce.place_closed_opps_export")
    print("  Run it and read its reason. If that email is missing or bad, save a full")
    print("  'Closed Opportunities - <BU>' export by hand (Salesforce Export -> Details Only), one")
    print("  file per BU, into the folder above, then re-check with:")
    print("  python -m scripts.preflight.check_closed_opps_freshness")
    if args.policy == "warn":
        print("  Policy is 'warn', so the run continues. Pass --policy fail to stop it.")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
