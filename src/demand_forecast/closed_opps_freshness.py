"""Closed-opportunity export freshness + completeness gate.

The three ``data/raw/salesforce/Closed Opportunities/`` files (one per BU) feed
the closed-window pipeline features for EVERY training month (24-month rolling
close window), so they must be the full history and current through the last
closed month. Nothing checked either until 2026-10-02:

* a stale file (last month's export left in place) loads without complaint;
* a Lightning "Formatted Report" export or a report SUBSCRIPTION attachment is
  silently capped at 15,000 rows (2026-08-03 incident, and every subscription
  delivery seen so far);
* a file saved under the wrong BU name double-loads one BU and drops another
  (the v4_dev Vet file was a byte-identical copy of Medical for months);
* two files for one BU (e.g. an old ``.xls`` beside a new ``.xlsx``) are both
  combined, doubling that BU.

"Fresh" is judged from the DATA, not the file timestamp (OneDrive rewrites
mtimes): the newest ``Last Stage Change Date`` on or before today must reach the
end of the previous month, less a small grace for a month ending on a weekend.
A mid-month run is therefore fine on the 1st-of-month export; a run in a new
month is blocked until that month's export is in place.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import pandas as pd

EXPECTED_BUS = ("dental", "medical", "vet")

#: Opportunity Record Type each BU's report is filtered to.
EXPECTED_RECORD_TYPE = {"dental": "Dental", "medical": "Medical", "vet": "Animal Health"}

#: Full-history row floors. Oct 2026 counts: Dental 28,160 / Medical 41,443 /
#: Vet 30,273. History only grows, so a file under these is a partial export.
DEFAULT_MIN_ROWS = 20_000

#: Rows Salesforce caps a formatted export / subscription attachment at.
TRUNCATION_ROW_COUNTS = (2_000, 15_000)

DEFAULT_GRACE_DAYS = 4

#: Written by place_closed_opps_export while it swaps files; present afterwards only
#: when a filing failed AND its rollback failed, so the folder cannot be trusted.
INCOMPLETE_MARKER = ".closed_opps_filing.incomplete"
RECORD_TYPE_MIN_SHARE = 0.95


@dataclass
class BuCheck:
    bu: str
    files: list[Path] = field(default_factory=list)
    rows: int | None = None
    as_of: dt.date | None = None
    record_type: str | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


def required_as_of(today: dt.date, grace_days: int = DEFAULT_GRACE_DAYS) -> dt.date:
    """Oldest acceptable data as-of date: end of last month, minus the grace."""
    month_end = today.replace(day=1) - dt.timedelta(days=1)
    return month_end - dt.timedelta(days=grace_days)


AS_OF_COLUMN = "Last Stage Change Date"


def data_as_of(df: pd.DataFrame, today: dt.date) -> dt.date | None:
    """Newest stage change on or before today; None when the column is absent or empty.

    Stage change, not Close Date: a deal is closed on the day its stage changes,
    whatever close date the rep keyed, and closed deals carry future close dates
    (Closed Lost keyed for 2065). No fallback to Close Date: an export without this
    column is not the report v4 is built on, and recent close dates would pass a
    stale file. The cap at today keeps a future-dated typo from doing the same.
    """
    if AS_OF_COLUMN not in df.columns:
        return None
    dates = pd.to_datetime(df[AS_OF_COLUMN], errors="coerce")
    dates = dates[dates <= pd.Timestamp(today) + pd.Timedelta(days=1)]
    return dates.max().date() if dates.notna().any() else None


def dominant_record_type(df: pd.DataFrame) -> tuple[str | None, float]:
    col = "Opportunity Record Type"
    if col not in df.columns or df.empty:
        return None, 0.0
    counts = df[col].astype(str).str.strip().value_counts()
    if counts.empty:
        return None, 0.0
    return str(counts.index[0]), float(counts.iloc[0]) / float(len(df))


def check_frame(
    check: BuCheck,
    df: pd.DataFrame,
    today: dt.date,
    min_rows: int = DEFAULT_MIN_ROWS,
    grace_days: int = DEFAULT_GRACE_DAYS,
    freshness: bool = True,
) -> BuCheck:
    """Apply the row-floor, BU-identity and (unless `freshness` is False) freshness checks."""
    check.rows = len(df)
    if check.rows in TRUNCATION_ROW_COUNTS:
        check.problems.append(
            f"exactly {check.rows:,} rows = Salesforce's export cap; the file is truncated"
        )
    elif check.rows < min_rows:
        check.problems.append(f"only {check.rows:,} rows (floor {min_rows:,}); not the full history")

    rtype, share = dominant_record_type(df)
    check.record_type = rtype
    expected = EXPECTED_RECORD_TYPE[check.bu]
    if rtype is None:
        check.problems.append("no 'Opportunity Record Type' column, so the BU cannot be confirmed")
    elif rtype != expected or share < RECORD_TYPE_MIN_SHARE:
        check.problems.append(
            f"record type is {rtype!r} ({share:.0%} of rows), expected {expected!r}: "
            f"this is another BU's export saved under the {check.bu} name"
        )

    check.as_of = data_as_of(df, today)
    if not freshness:
        return check
    need = required_as_of(today, grace_days)
    if check.as_of is None:
        check.problems.append(f"no usable '{AS_OF_COLUMN}' values, so freshness cannot be confirmed")
    elif check.as_of < need:
        check.problems.append(
            f"data runs only to {check.as_of} but this run needs it through {need} or later: "
            f"this is an old export; save this month's"
        )
    return check


def check_folder(
    input_dir: Path,
    today: dt.date,
    reader: Callable[[Path], pd.DataFrame],
    validator: Callable[[pd.DataFrame, Path], None],
    discover: Callable[[Path], Iterable[Path]],
    infer_bu: Callable[[Path], str | None],
    min_rows: int = DEFAULT_MIN_ROWS,
    grace_days: int = DEFAULT_GRACE_DAYS,
    freshness: bool = True,
) -> list[BuCheck]:
    """One BuCheck per expected BU. Reader/validator are the combiner's own, injected."""
    checks = {bu: BuCheck(bu) for bu in EXPECTED_BUS}
    opp_ids: dict[str, set[str]] = {}
    unknown: list[str] = []
    for path in discover(input_dir):
        bu = infer_bu(path)
        if bu in checks:
            checks[bu].files.append(path)
        else:
            unknown.append(path.name)

    for check in checks.values():
        if not check.files:
            check.problems.append(f"no file for this BU in {input_dir}")
            continue
        if len(check.files) > 1:
            names = ", ".join(p.name for p in check.files)
            check.problems.append(
                f"{len(check.files)} files for this BU ({names}); the combiner would load ALL of "
                f"them and double the BU. Keep only the newest"
            )
            continue
        path = check.files[0]
        try:
            df = reader(path)
            df = df.rename(columns=lambda c: c.strip() if isinstance(c, str) else c)
            validator(df, path)
        except Exception as exc:  # the combiner's own validation message is the remediation
            check.problems.append(str(exc))
            continue
        check_frame(check, df, today, min_rows, grace_days, freshness)
        if "Opportunity ID" in df.columns:
            ids = df["Opportunity ID"].astype(str).str.strip().str[:15]
            opp_ids[check.bu] = set(ids[ids != ""])

    # An opportunity in two BUs' files is counted twice. A full hand export never does
    # this; a monthly merge could, when a deal's record type changed between BUs.
    for bu in EXPECTED_BUS:
        for other in EXPECTED_BUS:
            if other == bu or bu not in opp_ids or other not in opp_ids:
                continue
            shared = sorted(opp_ids[bu] & opp_ids[other])
            if shared:
                checks[bu].problems.append(
                    f"{len(shared)} opportunit{'y is' if len(shared) == 1 else 'ies are'} also in the "
                    f"{other} file (e.g. {', '.join(shared[:3])}), so they would be counted twice; "
                    f"the deal's BU changed in Salesforce. Re-run place_closed_opps_export, or save "
                    f"full exports for both BUs"
                )
    if (input_dir / INCOMPLETE_MARKER).exists():
        # place_closed_opps_export stopped part-way through a filing and could not roll back.
        for check in checks.values():
            check.problems.append(
                f"a closed-opps filing was interrupted ({INCOMPLETE_MARKER} is present); run "
                f"python -m scripts.salesforce.place_closed_opps_export and read its reason"
            )
    if unknown:
        # The combiner loads every file in the folder, owned or not.
        for check in checks.values():
            check.problems.append(
                f"the combiner would also load {', '.join(unknown)}, which no BU owns; move it out of the folder"
            )
    return [checks[bu] for bu in EXPECTED_BUS]
