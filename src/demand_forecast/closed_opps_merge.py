"""Merge the monthly "recently modified" Closed Deals pull onto the full closed-opps history.

The full-history Closed Deals report is too large for a Salesforce subscription email
(the limit is on file size and sits below ~2.8 MB; even a two-year Close Date window
bounced on 2026-10-05). Since then each BU's report sends only closed opportunities
whose Last Modified Date is in the LAST 60 DAYS: every newly closed deal (closing
modifies it) plus every later correction, whatever year it closed. 60 days, not 30,
so one failed monthly send is covered by the next.

How the merge works, and why it is not a row dedupe:

* Rows are opportunity PRODUCT LINES, and byte-identical rows are legitimate (the
  same product on two lines), so duplicate rows must never be dropped. The unit of
  replacement is the whole opportunity (Opportunity ID): every history row for an
  opportunity in the pull is removed, then the pull is appended.
* Deals that moved to another BU (record type changed) are removed by the placer,
  which sees all three BUs' pulls at once.
* Everything else in the history is kept untouched.
* What this cannot see: an opportunity DELETED (or merged away) in Salesforce never
  appears in a pull. A full hand export once a year, after the fiscal year closes,
  refreshes the history and drops those.

Dates are rewritten in one format (M/D/YYYY, the hand-export style): downstream
readers infer the format per column, and a column mixing two formats loses half its
values to NaT without an error.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

ID_COLUMN = "Opportunity ID"
DATE_COLUMNS = ("Created Date", "Close Date", "Last Stage Change Date")


def normalize_ids(series: pd.Series) -> pd.Series:
    """Salesforce writes 18-char IDs in CSVs and 15-char in HTML exports; the first 15 are the ID."""
    ids = series.astype(str).str.strip()
    return ids.where(ids.str.len() != 18, ids.str[:15])


def normalize_dates(df: pd.DataFrame) -> pd.DataFrame:
    """Rewrite the date columns as M/D/YYYY strings; blanks stay blank."""
    out = df.copy()
    for col in DATE_COLUMNS:
        if col not in out.columns:
            continue
        # Blank in any reader's spelling: "" from text readers, NaN/NaT from Excel.
        blank = out[col].isna() | out[col].astype(str).str.strip().str.lower().isin(["", "nan", "nat", "none"])
        raw = out[col].where(~blank, "").astype(str).str.strip()
        parsed = pd.to_datetime(raw.where(~blank), errors="coerce", format="mixed")
        bad = parsed.isna() & ~blank
        if bad.any():
            sample = ", ".join(raw[bad].head(3))
            raise ValueError(f"{col}: {int(bad.sum())} value(s) are not dates (e.g. {sample})")
        out[col] = [f"{d.month}/{d.day}/{d.year}" if not pd.isna(d) else "" for d in parsed]
    return out


@dataclass
class MergeResult:
    merged: pd.DataFrame
    base_rows: int = 0
    pull_rows: int = 0
    pull_opps: int = 0
    updated_opps: int = 0
    new_opps: int = 0
    removed_rows: int = 0
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems

    def summary(self) -> str:
        return (
            f"base {self.base_rows:,} rows; pull {self.pull_rows:,} rows / {self.pull_opps:,} opportunities "
            f"({self.updated_opps:,} updated, {self.new_opps:,} new) replaced {self.removed_rows:,} rows"
            f" -> {len(self.merged):,} rows"
        )


def merge_by_id(base: pd.DataFrame, pull: pd.DataFrame) -> MergeResult:
    """Replace every opportunity in `pull` (one BU's recently changed closed deals) in `base`."""
    result = MergeResult(merged=pd.DataFrame())
    base = base.rename(columns=lambda c: c.strip() if isinstance(c, str) else c)
    pull = pull.rename(columns=lambda c: c.strip() if isinstance(c, str) else c)

    missing = [c for c in base.columns if c not in pull.columns]
    extra = [c for c in pull.columns if c not in base.columns]
    if missing or extra:
        result.problems.append(
            f"the pull's columns differ from the history file (missing {missing}, extra {extra}); "
            f"the report layout changed"
        )
        return result
    if pull.empty:
        result.problems.append("the pull has no rows; the report filter or the send is broken")
        return result
    pull = pull[list(base.columns)]

    base = normalize_dates(base)
    pull = normalize_dates(pull)
    base[ID_COLUMN] = normalize_ids(base[ID_COLUMN])
    pull[ID_COLUMN] = normalize_ids(pull[ID_COLUMN])
    if (pull[ID_COLUMN] == "").any():
        result.problems.append(f"{int((pull[ID_COLUMN] == '').sum())} pulled rows have no Opportunity ID")
        return result

    pull_ids = set(pull[ID_COLUMN])
    base_ids = set(base[ID_COLUMN])
    replaced = base[ID_COLUMN].isin(pull_ids)

    result.base_rows, result.pull_rows = len(base), len(pull)
    result.pull_opps = len(pull_ids)
    result.updated_opps = len(pull_ids & base_ids)
    result.new_opps = len(pull_ids - base_ids)
    result.removed_rows = int(replaced.sum())
    result.merged = pd.concat([base[~replaced], pull], ignore_index=True)
    return result
