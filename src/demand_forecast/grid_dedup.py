"""Collapse exact-duplicate Smart View grid rows before a loader sums them.

Why this exists
---------------
The v4 Essbase inputs are Smart View *ad hoc grids*: the member list is typed
into the sheet and Refresh only re-pulls values for rows that are already
there.  When the same member block gets typed (or pasted) into a sheet twice,
Refresh happily fills BOTH blocks with the same numbers, and every downstream
loader then ``groupby(...).sum()``-es them into a silent double count.

In the four "row grid" workbooks -- Actuals, Bookings, Budget, Forecasts --
the row axis is ``member | BU | month | FY`` and Location lives in the POV, so
two rows sharing that key are redundant retrievals of the *same* Essbase cell.
Summing them is unambiguously wrong.  This module collapses those rows to one.

It deliberately does NOT collapse rows whose values differ.  A differing pair
is either a real dimensional split the caller must keep summing (the Shipments
sheets do carry a real Location column) or a genuine data anomaly worth a loud
warning.  Either way, silently dropping one side would lose data, so conflicts
are reported and left intact for the caller's existing aggregation.

The dedup MUST run while the raw Essbase member code is still on the frame.
Several catalog products legitimately map several *different* members into one
``group_key`` -- e.g. Cabinet Mounted LED Light = ``PROD_LT-1200|ITEM_cbml-l``
-- and those must still sum.  Keying on the post-mapping product code would
wrongly collapse them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Hashable, List, Sequence, Tuple

import pandas as pd

__all__ = ["DedupReport", "collapse_duplicate_grid_rows"]


@dataclass
class DedupReport:
    """What :func:`collapse_duplicate_grid_rows` did to one sheet."""

    label: str
    rows_in: int = 0
    rows_out: int = 0
    collapsed_keys: int = 0
    collapsed_rows: int = 0
    conflict_keys: int = 0
    conflicts: List[Tuple[Tuple[Hashable, ...], List[object]]] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.collapsed_rows > 0

    def lines(self, max_conflicts: int = 10) -> List[str]:
        """Human-readable summary lines, safe to print from any loader."""
        out: List[str] = []
        if self.collapsed_rows:
            out.append(
                f"[grid_dedup] {self.label}: collapsed {self.collapsed_rows} duplicate "
                f"row(s) across {self.collapsed_keys} member/BU/period key(s); "
                f"{self.rows_in} -> {self.rows_out} rows. These were exact repeats of the "
                f"same Essbase cell and would have double-counted."
            )
        for key, values in self.conflicts[:max_conflicts]:
            out.append(
                f"[grid_dedup] {self.label}: WARNING duplicate key {key} has DIFFERING "
                f"values {values}; left intact for the caller to aggregate."
            )
        if self.conflict_keys > max_conflicts:
            out.append(
                f"[grid_dedup] {self.label}: ... {self.conflict_keys - max_conflicts} "
                f"more differing-value duplicate key(s) not shown."
            )
        return out


def _normalize_key_series(series: pd.Series) -> pd.Series:
    """Case/whitespace-insensitive key for member and BU columns.

    Essbase pads member names with leading spaces in some grids ("    ITEM_x")
    and the same product can appear as ``Prod_228`` or ``prod_228``.  Those are
    the same cell, so they must land in the same group.
    """
    if pd.api.types.is_numeric_dtype(series) or pd.api.types.is_datetime64_any_dtype(series):
        return series
    return series.astype(str).str.strip().str.upper()


def collapse_duplicate_grid_rows(
    df: pd.DataFrame,
    key_cols: Sequence[str],
    value_cols: Sequence[str],
    *,
    label: str,
    decimals: int = 6,
) -> Tuple[pd.DataFrame, DedupReport]:
    """Drop exact-duplicate rows, keeping the first occurrence of each key.

    Parameters
    ----------
    df:
        Long-form frame straight off the grid, with the RAW member code still
        present.
    key_cols:
        Columns identifying one Essbase cell, e.g.
        ``["raw_product", "Division", "Month"]``.
    value_cols:
        The measure column(s).  Rows are only collapsed when every value column
        matches.
    label:
        Used in the report lines, e.g. ``"Budget_raw_data.xlsx:Essbase_raw_data_qty"``.
    decimals:
        Values are compared after rounding to this many decimals so that float
        noise does not mask an exact repeat.  NaN compares equal to NaN.

    Returns
    -------
    (frame, report)
        ``frame`` keeps the original column set, dtypes and row order, minus the
        collapsed duplicates.
    """
    report = DedupReport(label=label, rows_in=len(df), rows_out=len(df))
    if df.empty:
        return df.copy(), report

    if not list(value_cols):
        raise ValueError(
            f"collapse_duplicate_grid_rows: value_cols is empty on '{label}'; "
            "without a measure every row sharing a key would look identical."
        )
    missing = [c for c in list(key_cols) + list(value_cols) if c not in df.columns]
    if missing:
        raise KeyError(f"collapse_duplicate_grid_rows: missing columns {missing} on '{label}'")

    work = df.copy()
    order_col = "__grid_dedup_pos"
    work[order_col] = range(len(work))

    norm_key_cols = []
    for col in key_cols:
        norm = f"__grid_dedup_key__{col}"
        work[norm] = _normalize_key_series(work[col])
        norm_key_cols.append(norm)

    # A single comparable signature per row: rounded numerics, NaN -> sentinel.
    sig_parts = []
    for col in value_cols:
        series = work[col]
        if pd.api.types.is_numeric_dtype(series):
            series = pd.to_numeric(series, errors="coerce").round(decimals)
        sig_parts.append(series.astype(object).where(series.notna(), "__NaN__").astype(str))
    work["__grid_dedup_sig"] = sig_parts[0] if len(sig_parts) == 1 else (
        sig_parts[0].str.cat([p for p in sig_parts[1:]], sep="\x1f")
    )

    grouped = work.groupby(norm_key_cols, dropna=False, sort=False)
    keep_positions = set()
    for key, chunk in grouped:
        if len(chunk) == 1:
            keep_positions.add(chunk[order_col].iloc[0])
            continue
        if chunk["__grid_dedup_sig"].nunique() == 1:
            # Exact repeat of the same cell: keep the first, drop the rest.
            keep_positions.add(chunk[order_col].iloc[0])
            report.collapsed_keys += 1
            report.collapsed_rows += len(chunk) - 1
        else:
            # Genuinely different values: keep every row, warn.
            keep_positions.update(chunk[order_col].tolist())
            report.conflict_keys += 1
            key_tuple = key if isinstance(key, tuple) else (key,)
            report.conflicts.append((key_tuple, chunk[list(value_cols)[0]].tolist()))

    out = df.loc[work[order_col].isin(keep_positions).values].copy()
    report.rows_out = len(out)
    return out, report
