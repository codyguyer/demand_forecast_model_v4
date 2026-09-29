"""Guard against Salesforce Probability arriving on the wrong numeric scale.

The monthly "Forecasting <BU> Pipeline" export stores Probability as a **0-1
fraction** (0.35 = 35%). The Factored columns prove it: ``Factored Revenue =
Total Price * Probability`` holds exactly on every line we have.

A minority of monthly exports come out on the 0-100 **percent** scale instead.
The known case is the June 2026 D100 file (5,557 of 6,039 rows). Rows like that
land 100x larger than their neighbours in the ``pipeline_stage_weighted_qty`` /
``pipeline_stage_weighted_revenue`` features, which is a silent fake spike in a
model input -- the kind of thing that quietly distorts a backtest anchored on
that month.

:func:`~demand_forecast.exog.normalize_probability_fraction` makes the features
correct either way, but a scale flip still means the upstream export changed and
a human needs to look at it. This module is the loud half: it audits a pipeline
frame, and by default **stops the run** so the source file gets fixed rather than
silently normalized forever.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import List, Optional, Sequence

import pandas as pd

LOGGER = logging.getLogger(__name__)

# Probability is expected as a 0-1 fraction.
FRACTION_MAX = 1.0

# A whole export flips scale together, so the scale is decided by the SHARE of a
# group's rows above 1.0, not by its maximum. The separation in real data is wide:
# the June 2026 D100 flip sits at 92% of rows, while every other group that has any
# row above 1.0 sits at 0.07% or below -- isolated bad values, not a scale change.
PERCENT_SCALE_ROW_SHARE = 0.20

GATE_NAME = "probability_scale"

POLICY_FAIL = "fail"
POLICY_WARN = "warn"
POLICY_OFF = "off"
POLICIES = (POLICY_FAIL, POLICY_WARN, POLICY_OFF)

_GROUP_CANDIDATES = ("_source_file", "source_file", "Business Unit", "business_unit")
_MONTH_CANDIDATES = ("snapshot_month", "Month", "month_value")


class ProbabilityScaleError(RuntimeError):
    """Raised when the pipeline export's Probability scale is not the expected fraction."""


@dataclass(frozen=True)
class ScaleFinding:
    """One export group with a Probability scale problem.

    ``kind="percent_scale"`` is a whole export on the wrong scale and stops the run.
    ``kind="stray_out_of_range"`` is a handful of individual values that are not valid
    probabilities even after the group's scale is applied; those are advisory, because
    they are isolated, long-standing, and blocking every run on two bad rows out of
    four thousand would only teach people to switch the gate off.
    """

    group: str
    rows: int
    rows_off_scale: int
    min_value: float
    max_value: float
    kind: str

    @property
    def blocking(self) -> bool:
        return self.kind == "percent_scale"

    def describe(self) -> str:
        share = (self.rows_off_scale / self.rows * 100.0) if self.rows else 0.0
        return (
            f"{self.group}: {self.rows_off_scale} of {self.rows} row(s) ({share:.2f}%) "
            f"[{self.min_value:g} .. {self.max_value:g}] -- {self.kind}"
        )


@dataclass
class ScaleReport:
    """Result of auditing one pipeline frame."""

    findings: List[ScaleFinding] = field(default_factory=list)
    groups_checked: int = 0
    rows_checked: int = 0

    @property
    def blocking(self) -> List[ScaleFinding]:
        return [f for f in self.findings if f.blocking]

    @property
    def advisories(self) -> List[ScaleFinding]:
        return [f for f in self.findings if not f.blocking]

    @property
    def ok(self) -> bool:
        return not self.blocking

    @property
    def rows_affected(self) -> int:
        return sum(f.rows_off_scale for f in self.blocking)

    def metrics(self) -> dict:
        return {
            "groups_checked": self.groups_checked,
            "rows_checked": self.rows_checked,
            "groups_failed": len(self.blocking),
            "groups_advisory": len(self.advisories),
            "rows_affected": self.rows_affected,
        }

    def gate_lines(self, verbose: bool = True) -> List[str]:
        """Printed report lines.

        Only a blocking finding prints ``[GATE]`` lines: the v4 ops wrapper
        (scripts/ops_lib.py ``_GATE_RE``) counts every ``[GATE]`` line as a breach, so a
        clean screen printing ``[GATE] ... PASS`` plus its advisories marked every run
        not-OK. A pass and the stray-value advisories use ``[prob-scale]``.
        ``verbose=False`` (inside a forecast run) folds the advisories into the summary
        line; the standalone check prints each one.
        """
        summary = (
            f"groups={self.groups_checked} rows={self.rows_checked} "
            f"failed_groups={len(self.blocking)} advisories={len(self.advisories)} "
            f"rows_affected={self.rows_affected}"
        )
        if self.ok:
            lines = [f"[prob-scale] PASS {summary}"]
            if self.advisories and not verbose:
                lines[0] += (
                    " (stray values are capped to 0-1; list them with "
                    "python -m scripts.preflight.check_probability_scale)"
                )
        else:
            lines = [f"[GATE] {GATE_NAME} FAIL {summary}"]
            lines += [f"[GATE] {GATE_NAME} DETAIL {finding.describe()}" for finding in self.blocking]
        if verbose:
            lines += [f"[prob-scale] ADVISORY {finding.describe()}" for finding in self.advisories]
        return lines

    def total_line(self) -> str:
        passed = self.groups_checked - len(self.blocking)
        return f"==== TOTAL: {passed}/{self.groups_checked} passed; {len(self.blocking)} failed ===="

    def message(self) -> str:
        """The operator-facing explanation: what broke, where, how to fix, how to resume."""
        detail = "\n".join(f"    - {f.describe()}" for f in self.blocking)
        return (
            "Salesforce Probability is not on the expected 0-1 fraction scale.\n\n"
            f"  Affected export group(s) ({len(self.blocking)}, "
            f"{self.rows_affected} row(s)):\n{detail}\n\n"
            "  Why the run stopped: Probability is expected as a fraction (0.35 = 35%), and\n"
            "  Factored Revenue = Total Price x Probability confirms that convention. A group\n"
            "  on the 0-100 percent scale lands 100x larger than its neighbours in the\n"
            "  pipeline_stage_weighted_qty / _revenue features -- a silent fake spike in a\n"
            "  model input. Known precedent: the June 2026 D100 export (5,557 of 6,039 rows).\n\n"
            "  Proposed fix (do this first):\n"
            "    1. Open the monthly 'Forecasting <BU> Pipeline' export named above and check\n"
            "       whether the Probability column was pulled as a percent instead of a\n"
            "       fraction, or whether a different column was exported.\n"
            "    2. Re-export that month/BU from Salesforce on the normal report, drop it back\n"
            "       into the per-BU pipeline history folder, and re-run the Salesforce refresh\n"
            "       (python -m scripts.sql.refresh_salesforce_pipeline_to_sql) so the merged\n"
            "       workbook and fact_salesforce_pipeline_snapshot_raw are rebuilt.\n"
            "    3. Confirm it is clean:\n"
            "       python -m scripts.preflight.check_probability_scale\n"
            "    4. Start the forecast run again.\n\n"
            "  If the new scale is intentional and permanent (e.g. a Revenue Cloud change),\n"
            "  re-run once with --probability-scale-policy warn to proceed on normalized\n"
            "  values, then update this guard's expected convention in the same workstream."
        )


def _group_labels(df: pd.DataFrame) -> pd.Series:
    """Build a human-readable group key per row from whichever columns the frame carries."""
    parts: List[pd.Series] = []
    for col in _GROUP_CANDIDATES:
        if col in df.columns:
            parts.append(df[col].astype(str).fillna("?"))
    for col in _MONTH_CANDIDATES:
        if col in df.columns:
            series = df[col]
            if pd.api.types.is_datetime64_any_dtype(series):
                parts.append(series.dt.strftime("%Y-%m").fillna("?"))
            else:
                parts.append(series.astype(str).fillna("?"))
            break
    if not parts:
        return pd.Series(["pipeline"] * len(df), index=df.index)
    label = parts[0]
    for extra in parts[1:]:
        label = label.str.cat(extra, sep=" | ")
    return label


def is_percent_scale(values: pd.Series) -> bool:
    """True when this export group is on the 0-100 percent scale.

    Decided by the share of rows above 1.0, not the maximum: a real scale flip moves
    the whole export at once, while a stray 1.09 in an otherwise-fraction month is one
    bad cell. Using the maximum here would rescale a whole clean month by 100.
    """
    present = pd.to_numeric(values, errors="coerce").dropna()
    if present.empty:
        return False
    return float((present > FRACTION_MAX).mean()) >= PERCENT_SCALE_ROW_SHARE


def normalize_to_fraction(
    values: pd.Series,
    group_keys: Optional[pd.Series] = None,
) -> pd.Series:
    """Put Probability on the 0-1 fraction scale, deciding the scale per export group."""
    numeric = pd.to_numeric(values, errors="coerce")
    if numeric.dropna().empty:
        return numeric

    if group_keys is None:
        keys = pd.Series("__all__", index=numeric.index)
    else:
        keys = pd.Series(group_keys, index=numeric.index).astype(str)

    divisor = pd.Series(1.0, index=numeric.index)
    for _, positions in numeric.groupby(keys).groups.items():
        if is_percent_scale(numeric.loc[positions]):
            divisor.loc[positions] = 100.0
    return numeric / divisor


def audit_probability_scale(
    pipeline: Optional[pd.DataFrame],
    probability_col: str = "Probability",
) -> ScaleReport:
    """Audit a pipeline frame: one finding per export group with a scale problem."""
    report = ScaleReport()
    if pipeline is None or pipeline.empty or probability_col not in pipeline.columns:
        return report

    values = pd.to_numeric(pipeline[probability_col], errors="coerce")
    present = values.notna()
    if not present.any():
        return report

    labels = _group_labels(pipeline)
    frame = pd.DataFrame({"value": values, "group": labels})[present]
    report.rows_checked = int(len(frame))

    for group, chunk in frame.groupby("group", sort=True):
        report.groups_checked += 1
        series = chunk["value"]

        if is_percent_scale(series):
            off = series > FRACTION_MAX
            report.findings.append(
                ScaleFinding(
                    group=str(group),
                    rows=int(len(series)),
                    rows_off_scale=int(off.sum()),
                    min_value=float(series.min()),
                    max_value=float(series.max()),
                    kind="percent_scale",
                )
            )
            continue

        # Fraction-scale group: flag individual values that are not valid probabilities.
        stray = (series > FRACTION_MAX) | (series < 0.0)
        if stray.any():
            report.findings.append(
                ScaleFinding(
                    group=str(group),
                    rows=int(len(series)),
                    rows_off_scale=int(stray.sum()),
                    min_value=float(series[stray].min()),
                    max_value=float(series[stray].max()),
                    kind="stray_out_of_range",
                )
            )

    return report


def enforce_probability_scale(
    pipeline: Optional[pd.DataFrame],
    policy: str = POLICY_FAIL,
    probability_col: str = "Probability",
    context: str = "salesforce pipeline snapshots",
) -> ScaleReport:
    """Audit and act on the result.

    ``fail`` (default) raises :class:`ProbabilityScaleError` so the forecast run stops
    before any model sees the bad input. ``warn`` prints the finding and continues on
    normalized values. ``off`` skips the check entirely.
    """
    if policy not in POLICIES:
        raise ValueError(f"Unknown probability scale policy {policy!r}; expected one of {POLICIES}.")
    if policy == POLICY_OFF:
        return ScaleReport()

    report = audit_probability_scale(pipeline, probability_col=probability_col)
    for line in report.gate_lines(verbose=False):
        print(line)
    if report.ok:
        return report

    if policy == POLICY_WARN:
        print(f"[WARN] {GATE_NAME}: continuing on normalized values ({context}).")
        return report

    raise ProbabilityScaleError(report.message())


def format_policy_help() -> str:
    return (
        "How to handle a Salesforce Probability scale anomaly: 'fail' stops the run "
        "(default), 'warn' proceeds on normalized values, 'off' skips the check."
    )


def add_policy_argument(parser, flag: str = "--probability-scale-policy") -> None:
    """Attach the standard policy flag to an argparse parser."""
    parser.add_argument(
        flag,
        choices=POLICIES,
        default=POLICY_FAIL,
        help=format_policy_help(),
    )


__all__: Sequence[str] = (
    "FRACTION_MAX",
    "GATE_NAME",
    "PERCENT_SCALE_ROW_SHARE",
    "POLICIES",
    "POLICY_FAIL",
    "POLICY_OFF",
    "POLICY_WARN",
    "ProbabilityScaleError",
    "ScaleFinding",
    "ScaleReport",
    "add_policy_argument",
    "audit_probability_scale",
    "enforce_probability_scale",
    "format_policy_help",
    "is_percent_scale",
    "normalize_to_fraction",
)
