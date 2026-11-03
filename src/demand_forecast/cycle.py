"""Cycle identity: the single source of truth for run_id -> forecast-cycle resolution.

A "cycle" is the calendar month a production forecast run belongs to, formatted
'YYYY-MM'. Until now every consumer re-derived this by regex-parsing run_id
strings; this module consolidates the logic that previously lived (duplicated)
in scripts/analysis/build_fva_monthly.py and the 2026-08 whiplash
diagnostics build_investigation.py. Those scripts remain untouched until the
whiplash re-grade branch merges; new trust-layer code imports from here, and
the SQL mirror is dbo.vw_run_cycle_map
(db_architecture/sql_migrations/20260824_trust_cycle_map_view.sql).

Rules encoded here (do not fork them — change them here and in the view
together):

* run_id date parsing covers both eras: the pipeline era 'RUN_YYYYMMDD...'
  and the Jan/Feb-2026 per-SKU era 'YYYYMMDDTHHMMSS...'.
* A PRODUCTION run has a parseable date and none of the excluded tags
  (shadow/test/dev/etc. runs must never be graded or published).
* The CANONICAL run for a cycle is the latest production run whose run date
  falls in that calendar month; per-SKU consumers may still resolve a later
  scoped hotfix reload for individual SKUs via :func:`select_run`.
* PUBLISHED-row preference within one run mirrors vw_forecast_upload_monthly:
  the BLEND row outranks the recommended row when both exist.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from typing import Optional

# run_id date prefixes: pipeline era 'RUN_YYYYMMDD...' and the Jan/Feb-2026
# per-SKU era 'YYYYMMDDTHHMMSSffffffZ'.
_RUN_PREFIX_RE = re.compile(r"^RUN_(\d{8})")
_TSTAMP_RE = re.compile(r"^(\d{8})T\d")

# Non-production run tags that must never be graded or published.
EXCLUDED_RUN_TOKENS = ("SHADOW", "OPT1", "TEST", "DEV", "VALIDATION", "OLDSET", "PGTEST")


# --------------------------------------------------------------------------- #
# Date helpers
# --------------------------------------------------------------------------- #
def month_floor(d: date) -> date:
    return date(d.year, d.month, 1)


def add_months(d: date, delta: int) -> date:
    total = d.year * 12 + (d.month - 1) + delta
    return date(total // 12, total % 12 + 1, 1)


def months_between(later: date, earlier: date) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


# --------------------------------------------------------------------------- #
# run_id parsing
# --------------------------------------------------------------------------- #
def parse_run_date(run_id: object) -> Optional[date]:
    """Extract the run date from a run_id ('RUN_YYYYMMDD...' or 'YYYYMMDDT...')."""
    if run_id is None:
        return None
    text = str(run_id).strip()
    match = _RUN_PREFIX_RE.match(text) or _TSTAMP_RE.match(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def cycle_of(run_id: object) -> Optional[str]:
    """The cycle ('YYYY-MM') a run_id belongs to, or None if unparseable."""
    run_date = parse_run_date(run_id)
    return None if run_date is None else run_date.strftime("%Y-%m")


def cycle_month(cycle_id: str) -> date:
    """First-of-month date for a 'YYYY-MM' cycle id (raises on bad input)."""
    parsed = datetime.strptime(cycle_id.strip(), "%Y-%m")
    return date(parsed.year, parsed.month, 1)


def is_production_run(run_id: object) -> bool:
    """True for runs eligible to be graded or published (parseable date, no
    excluded tag)."""
    if parse_run_date(run_id) is None:
        return False
    upper = str(run_id).upper()
    return not any(token in upper for token in EXCLUDED_RUN_TOKENS)


# --------------------------------------------------------------------------- #
# Run selection
# --------------------------------------------------------------------------- #
def select_run(candidates: list[tuple[str, date]], cutoff_month: date) -> Optional[str]:
    """Pick the published run for a cutoff calendar month from (run_id, run_date)
    pairs.

    Latest run whose run date falls IN cutoff_month wins; otherwise the latest
    run strictly BEFORE the end of cutoff_month. Ties on run_date break on
    run_id descending (timestamps embedded in the id make this the newer run).
    Callers pass per-SKU candidate lists so scoped single-SKU hotfix reloads
    and the Jan/Feb-2026 per-SKU run-id era both resolve correctly.
    Returns None when no candidate qualifies.
    """
    cutoff_end = add_months(cutoff_month, 1)  # first day of the next month (exclusive)
    eligible = [(rid, rd) for rid, rd in candidates if rd is not None and rd < cutoff_end]
    if not eligible:
        return None
    in_month = [(rid, rd) for rid, rd in eligible if month_floor(rd) == cutoff_month]
    pool = in_month if in_month else eligible
    pool.sort(key=lambda pair: (pair[1], pair[0]), reverse=True)
    return pool[0][0]


def canonical_run_for_cycle(
    run_dates: dict[str, date], cycle_id: str, production_only: bool = True
) -> Optional[str]:
    """The table-level canonical run for a cycle: latest production run dated in
    that calendar month (no earlier-month fallback — a cycle with no run in its
    month has no canonical run)."""
    month = cycle_month(cycle_id)
    pool = [
        (rid, rd)
        for rid, rd in run_dates.items()
        if rd is not None
        and month_floor(rd) == month
        and (not production_only or is_production_run(rid))
    ]
    if not pool:
        return None
    pool.sort(key=lambda pair: (pair[1], pair[0]), reverse=True)
    return pool[0][0]


def published_preference_rank(model_type: object, recommended_model: object) -> int:
    """Row-preference rank within one run, mirroring vw_forecast_upload_monthly:
    BLEND (0) outranks the recommended row (1) outranks anything else (2).
    Sort ascending and take the first row per (SKU, month)."""
    if model_type is not None and "BLEND" in str(model_type).upper():
        return 0
    if bool(recommended_model):
        return 1
    return 2


# --------------------------------------------------------------------------- #
# DB helper (cursor in, pure data out)
# --------------------------------------------------------------------------- #
def fetch_run_dates(cur) -> dict[str, date]:
    """run_id -> run date for every run in dim_forecast_run; parsed from the id,
    falling back to run_created_at for unparseable ids."""
    cur.execute("SELECT run_id, run_created_at FROM dbo.dim_forecast_run")
    out: dict[str, date] = {}
    for run_id, created_at in cur.fetchall():
        rid = str(run_id).strip()
        parsed = parse_run_date(rid)
        if parsed is None and created_at is not None:
            parsed = created_at.date() if isinstance(created_at, datetime) else created_at
        if parsed is not None:
            out[rid] = parsed
    return out
