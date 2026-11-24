"""Salesforce pipeline rule: a 0% probability AND $0 price line adds 0 units.

Business rule approved 2026-11-23 (marketing sign-off): a pipeline line (one
product line of an opportunity) is EXCLUDED from the UNFACTORED quantity when

* ``Probability`` parses as a number equal to 0 (0 is 0 on the fraction and the
  percent scale alike), AND
* ``Total Price`` parses as a number equal to 0.

Blank / null / non-numeric Probability or Total Price keeps the line (it counts
as before). Probability > 0 with $0, or 0% with a non-zero price, also keeps it.

The line itself is never dropped: it stays in raw tables and snapshots and in
opportunity/line COUNT metrics; it only contributes 0 to unfactored units.
Factored quantity, factored revenue and dollars are untouched (a 0%/$0 line
already contributes 0 to all of them).

The switch exists so validation can diff old vs new:

* CLI ``--pipeline-zero-line-policy exclude|include`` on the stages that sum
  pipeline quantity (see :func:`add_policy_argument`), or
* the environment variable ``DEMAND_FORECAST_PIPELINE_ZERO_LINE_POLICY`` for
  code paths without a flag (e.g. the Salesforce hazard sandbox scripts).

Default = ``exclude``.
"""

from __future__ import annotations

import math
import os
from typing import Optional, Sequence

import numpy as np
import pandas as pd

POLICY_EXCLUDE = "exclude"
POLICY_INCLUDE = "include"
POLICIES: Sequence[str] = (POLICY_EXCLUDE, POLICY_INCLUDE)
DEFAULT_POLICY = POLICY_EXCLUDE
ENV_VAR = "DEMAND_FORECAST_PIPELINE_ZERO_LINE_POLICY"
CLI_FLAG = "--pipeline-zero-line-policy"


def _to_number(value: object) -> float:
    """Parse one value as a float; anything that does not parse is NaN."""
    if value is None:
        return math.nan
    if isinstance(value, bool):
        return math.nan
    if isinstance(value, (int, float, np.integer, np.floating)):
        return float(value)
    text = str(value).strip()
    if not text:
        return math.nan
    try:
        return float(text)
    except ValueError:
        return math.nan


def is_zero_prob_zero_price(probability: object, total_price: object) -> bool:
    """True when the line must contribute 0 to unfactored quantity."""
    prob = _to_number(probability)
    price = _to_number(total_price)
    if math.isnan(prob) or math.isnan(price):
        return False
    return prob == 0.0 and price == 0.0


def zero_line_mask(probability: pd.Series, total_price: pd.Series) -> pd.Series:
    """Vectorized :func:`is_zero_prob_zero_price` (NaN / unparsable -> False)."""
    prob = pd.to_numeric(probability, errors="coerce")
    price = pd.to_numeric(total_price, errors="coerce")
    mask = prob.eq(0.0) & price.eq(0.0)
    return mask.fillna(False).astype(bool)


def frame_zero_line_mask(
    df: pd.DataFrame,
    probability_col: str = "Probability",
    total_price_col: str = "Total Price",
) -> pd.Series:
    """Mask for a frame; all False when either column is missing."""
    if probability_col not in df.columns or total_price_col not in df.columns:
        return pd.Series(False, index=df.index, dtype=bool)
    return zero_line_mask(df[probability_col], df[total_price_col])


def resolve_policy(policy: Optional[str] = None) -> str:
    """Explicit policy, else the environment variable, else the default."""
    value = policy if policy not in (None, "") else os.environ.get(ENV_VAR, "")
    value = str(value or DEFAULT_POLICY).strip().lower()
    if value not in POLICIES:
        raise ValueError(
            f"Invalid pipeline zero-line policy {value!r}; expected one of {list(POLICIES)}."
        )
    return value


def apply_to_quantity(
    quantity: pd.Series,
    probability: pd.Series,
    total_price: pd.Series,
    policy: Optional[str] = None,
) -> pd.Series:
    """Quantity with 0%/$0 lines set to 0 under ``exclude``; unchanged under ``include``.

    Missing quantities stay missing (only matched lines are rewritten).
    """
    if resolve_policy(policy) == POLICY_INCLUDE:
        return quantity
    mask = zero_line_mask(probability, total_price)
    if not mask.any():
        return quantity
    out = pd.to_numeric(quantity, errors="coerce").copy()
    out[mask] = 0.0
    return out


def add_policy_argument(parser, flag: str = CLI_FLAG) -> None:
    """Attach ``--pipeline-zero-line-policy`` (default: env var, else exclude)."""
    parser.add_argument(
        flag,
        choices=list(POLICIES),
        default=None,
        help=(
            "Salesforce 0%%/$0 line rule for UNFACTORED pipeline quantity: 'exclude' "
            "(default; business rule 2026-11-23) counts a line with Probability == 0 AND "
            "Total Price == 0 as 0 units; 'include' restores the old behavior for "
            f"before/after comparisons. Falls back to ${ENV_VAR}, then 'exclude'."
        ),
    )


__all__: Sequence[str] = (
    "CLI_FLAG",
    "DEFAULT_POLICY",
    "ENV_VAR",
    "POLICIES",
    "POLICY_EXCLUDE",
    "POLICY_INCLUDE",
    "add_policy_argument",
    "apply_to_quantity",
    "frame_zero_line_mask",
    "is_zero_prob_zero_price",
    "resolve_policy",
    "zero_line_mask",
)
