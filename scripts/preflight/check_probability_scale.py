"""Salesforce Probability scale pre-screen CLI (read-only).

Checks that every monthly pipeline export carries Probability on the expected 0-1
fraction scale (0.35 = 35%) rather than the 0-100 percent scale. Prints the
DPC-compatible ``==== TOTAL ==== `` line plus ``[GATE] probability_scale ...``
lines. Exit 0 = clean, 1 = at least one export group off scale, 2 = config / IO /
SQL error.

Run from the repo root::

    python -m scripts.preflight.check_probability_scale                    # SQL (default)
    python -m scripts.preflight.check_probability_scale --source excel     # merged workbooks
    python -m scripts.preflight.check_probability_scale --as-of-month 2026-09

This tool is read-only; it never edits an export. The printed remediation tells a
human which month/BU file to re-pull.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Optional

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import probability_scale as ps  # noqa: E402
from src.demand_forecast.sql import connect as connect_sql  # noqa: E402

PIPELINE_GLOB = "data/raw/salesforce/Merged Salesforce Pipeline *.xlsx"
# `dbo.` is rewritten to the live schema by the connection wrapper, as elsewhere in v4.
SQL_QUERY = """
SELECT source_file, month_value, business_unit, row_payload_json
FROM dbo.fact_salesforce_pipeline_snapshot_raw
"""


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Salesforce Probability scale pre-screen (read-only).")
    p.add_argument(
        "--source",
        choices=("sql", "excel"),
        default="sql",
        help="Where to read the pipeline snapshots from (default: sql).",
    )
    p.add_argument(
        "--as-of-month",
        default=None,
        help="Only screen snapshot months strictly before this YYYY-MM (point-in-time replay).",
    )
    p.add_argument(
        "--glob",
        default=PIPELINE_GLOB,
        help=f"Merged pipeline workbook glob for --source excel (default: {PIPELINE_GLOB}).",
    )
    p.add_argument(
        "--remediation-out",
        default=None,
        help="Optional path to write the full remediation text to.",
    )
    return p.parse_args(argv)


def _load_from_excel(pattern: str) -> pd.DataFrame:
    paths = sorted(BASE.glob(pattern))
    if not paths:
        raise FileNotFoundError(f"No pipeline workbooks matched {pattern!r} under {BASE}")
    frames = []
    for path in paths:
        df = pd.read_excel(path)
        df["_source_file"] = path.name
        frames.append(df)
    return pd.concat(frames, ignore_index=True)


def _load_from_sql() -> pd.DataFrame:
    import json

    conn = connect_sql()
    try:
        raw = pd.read_sql_query(SQL_QUERY, conn)
    finally:
        conn.close()
    if raw.empty:
        return raw

    probabilities = []
    for payload in raw["row_payload_json"]:
        try:
            parsed = json.loads(payload or "{}")
        except (TypeError, ValueError):
            parsed = {}
        probabilities.append(parsed.get("Probability") if isinstance(parsed, dict) else None)

    return pd.DataFrame(
        {
            "_source_file": raw["source_file"],
            "Business Unit": raw["business_unit"],
            "snapshot_month": pd.to_datetime(raw["month_value"], errors="coerce"),
            "Probability": probabilities,
        }
    )


def _filter_as_of(df: pd.DataFrame, as_of_month: Optional[str]) -> pd.DataFrame:
    if not as_of_month or df.empty or "snapshot_month" not in df.columns:
        return df
    cutoff = pd.Timestamp(f"{as_of_month}-01")
    months = pd.to_datetime(df["snapshot_month"], errors="coerce")
    return df[months < cutoff]


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    try:
        pipeline = _load_from_sql() if args.source == "sql" else _load_from_excel(args.glob)
        pipeline = _filter_as_of(pipeline, args.as_of_month)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}")
        print("==== TOTAL: 0/1 passed; 1 failed ====")
        return 2

    if pipeline.empty:
        print("ERROR: no pipeline snapshot rows to screen")
        print("==== TOTAL: 0/1 passed; 1 failed ====")
        return 2

    report = ps.audit_probability_scale(pipeline)
    for line in report.gate_lines():
        print(line)
    print(report.total_line())

    if report.ok:
        return 0

    print("")
    print(report.message())
    if args.remediation_out:
        out = Path(args.remediation_out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(report.message(), encoding="utf-8")
        print(f"\nremediation: {out}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
