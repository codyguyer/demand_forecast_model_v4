"""Backlog realization study: go/no-go for a near-horizon forecast floor.

For each SKU (product_code, bu_code) and each historical snapshot_month in
``dbo.fact_shipments_scheduled_monthly``, compute for horizon offsets 0..N:

    realization_ratio(offset) = actuals(target_month) / scheduled_qty_at_snapshot(target_month)
    target_month = snapshot_month + offset months

Scope notes (matching the planning sheets' slice):
* The table has NO geography column -- the shipments loader filters to Americas
  at load time (``--geography`` default since the 2026-05-28 fix). Snapshots
  loaded before that fix (2026-03, 2026-04) may include a small ROW component.
* The table has NO bucket column -- ``fact_shipments_scheduled_monthly`` IS the
  scheduled bucket; unscheduled backlog lives in a separate snapshot table.
  (The pre-May-2026 BOOKED_NOT_SCHEDULED/ENTERED conflation affects only that
  unscheduled table, not this one.)
* Warranty scope mirrors the planning sheets: D100/D200 read
  ``without_warranty``, D300 reads ``with_warranty``.
* ``shipment_measure='quantity'`` is used because actuals are in units.
* One load can straddle two ``load_dtm`` values, so the latest load is picked
  PER SKU per snapshot, not by global MAX(load_dtm).

Offset semantics (verified against the data): a snapshot taken in month M DOES
include scheduled shipments for month M itself, and the offset-0 realization
ratio is ~1.00 with a tight IQR -- i.e. the current month's "scheduled" figure
already reflects shipped-to-date plus remaining backlog (loads land mid-to-late
month M), so it is effectively a landing estimate, not a predictive floor. The
first genuinely predictive horizon is ``target_month = snapshot_month + h``
with h >= 1 (offset 1 = next month).

Read-only: no SQL writes.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.sql import connect  # noqa: E402

# Planning-sheet warranty scope by BU (see Automated Planning Sheets app/repository.py).
WARRANTY_SCOPE_BY_BU = {
    "D100": "without_warranty",
    "D200": "without_warranty",
    "D300": "with_warranty",
}
DEFAULT_WARRANTY_SCOPE = "without_warranty"

# Per-SKU median ratio outside this band (at offset>=1) marks a probable
# denomination mismatch (e.g. dollar-denominated actuals vs unit backlog).
DENOM_SUSPECT_HI = 10.0
DENOM_SUSPECT_LO = 0.02

SHRINK_K = 12.0  # pseudo-observations pulling the per-BU median toward the global median


def _fetch_df(cur, sql: str, params: tuple = ()) -> pd.DataFrame:
    cur.execute(sql, *params)
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    return pd.DataFrame([tuple(r) for r in rows], columns=cols)


def load_inputs(measure: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    conn = connect()
    try:
        cur = conn.cursor()
        ship = _fetch_df(
            cur,
            """
            SELECT product_code, bu_code, warranty_scope, snapshot_month, shipment_month,
                   shipment_value, load_dtm
            FROM dbo.fact_shipments_scheduled_monthly
            WHERE shipment_measure = ?
            """,
            (measure,),
        )
        actuals = _fetch_df(
            cur,
            """
            SELECT product_code, bu_code, month_start, actuals
            FROM dbo.fact_actuals_monthly
            """,
        )
    finally:
        conn.close()
    return ship, actuals


def prepare_shipments(ship: pd.DataFrame, max_offset: int) -> pd.DataFrame:
    ship = ship.copy()
    ship["shipment_value"] = pd.to_numeric(ship["shipment_value"], errors="coerce")
    ship["snapshot_month"] = pd.to_datetime(ship["snapshot_month"])
    ship["shipment_month"] = pd.to_datetime(ship["shipment_month"])

    # Planning-sheet warranty scope per BU.
    scope = ship["bu_code"].map(WARRANTY_SCOPE_BY_BU).fillna(DEFAULT_WARRANTY_SCOPE)
    ship = ship[ship["warranty_scope"] == scope]

    # Latest load PER SKU per snapshot (a load can straddle two load_dtm values).
    key = ["product_code", "bu_code", "snapshot_month"]
    latest = ship.groupby(key)["load_dtm"].transform("max")
    ship = ship[ship["load_dtm"] == latest]

    # Collapse to one row per SKU x snapshot x shipment_month.
    ship = (
        ship.groupby(key + ["shipment_month"], as_index=False)
        .agg(scheduled_qty=("shipment_value", "sum"), load_dtm=("load_dtm", "max"))
    )

    off = (ship["shipment_month"].dt.year - ship["snapshot_month"].dt.year) * 12 + (
        ship["shipment_month"].dt.month - ship["snapshot_month"].dt.month
    )
    ship["offset"] = off
    return ship[(ship["offset"] >= 0) & (ship["offset"] <= max_offset)]


def last_complete_actuals_month(actuals: pd.DataFrame) -> pd.Timestamp:
    """Future months are pre-created with all-zero actuals; find the last month with any volume."""
    totals = actuals.groupby("month_start")["actuals"].sum()
    nonzero = totals[totals > 0]
    return nonzero.index.max()


def build_panel(ship: pd.DataFrame, actuals: pd.DataFrame) -> pd.DataFrame:
    actuals = actuals.copy()
    actuals["actuals"] = pd.to_numeric(actuals["actuals"], errors="coerce")
    actuals["month_start"] = pd.to_datetime(actuals["month_start"])
    cutoff = last_complete_actuals_month(actuals)

    panel = ship.merge(
        actuals.rename(columns={"month_start": "shipment_month"}),
        on=["product_code", "bu_code", "shipment_month"],
        how="left",
    )
    panel = panel[panel["shipment_month"] <= cutoff].copy()
    panel = panel.rename(columns={"shipment_month": "target_month"})
    panel["actuals"] = panel["actuals"].fillna(0.0)
    panel["realization_ratio"] = np.where(
        panel["scheduled_qty"] > 0, panel["actuals"] / panel["scheduled_qty"], np.nan
    )

    # Flag probable denomination mismatches (dollar actuals vs unit backlog):
    # per-SKU median ratio at future offsets far outside a plausible band.
    fut = panel[(panel["offset"] >= 1) & (panel["scheduled_qty"] > 0)]
    sku_med = fut.groupby(["product_code", "bu_code"])["realization_ratio"].median()
    suspect = sku_med[(sku_med > DENOM_SUSPECT_HI) | (sku_med < DENOM_SUSPECT_LO)].index
    idx = pd.MultiIndex.from_frame(panel[["product_code", "bu_code"]])
    panel["denomination_suspect"] = idx.isin(suspect)
    panel.attrs["actuals_cutoff"] = cutoff
    return panel


def _iqr(series: pd.Series) -> float:
    if series.empty:
        return float("nan")
    return float(series.quantile(0.75) - series.quantile(0.25))


def summarize(panel: pd.DataFrame, max_offset: int) -> tuple[pd.DataFrame, list[str]]:
    """Per BU x offset summary plus the markdown body lines."""
    cutoff = panel.attrs["actuals_cutoff"]
    snapshots = sorted(panel["snapshot_month"].unique())
    lines: list[str] = []
    lines.append("# Backlog Realization Study -- summary")
    lines.append("")
    lines.append(f"Generated: {pd.Timestamp.now():%Y-%m-%d %H:%M}. Read-only study; no SQL writes.")
    lines.append("")
    lines.append("## Snapshot history")
    lines.append("")
    lines.append(
        f"- Snapshots present in `fact_shipments_scheduled_monthly`: "
        f"{', '.join(pd.Timestamp(s).strftime('%Y-%m') for s in snapshots)} "
        f"({len(snapshots)} total; table loading began ~2026-03)."
    )
    lines.append(f"- Actuals are complete through **{pd.Timestamp(cutoff):%Y-%m}** (later months all-zero).")
    usable = (
        panel[panel["scheduled_qty"] > 0]
        .groupby("offset")["snapshot_month"]
        .nunique()
        .reindex(range(0, max_offset + 1), fill_value=0)
    )
    lines.append(
        "- Usable (snapshot, target) pairs by offset: "
        + "; ".join(f"offset {o}: {n} snapshot(s)" for o, n in usable.items())
    )
    lines.append("")
    lines.append("## Offset semantics (empirical)")
    lines.append("")
    lines.append(
        "A snapshot taken in month M DOES include scheduled rows for month M itself, and the offset-0 "
        "ratio comes out ~1.00 with a tight IQR: the current month's scheduled figure already reflects "
        "shipped-to-date plus remaining backlog (loads land mid-to-late month M), so it behaves as a "
        "landing estimate, not a predictive floor. The first genuinely predictive alignment is "
        "`target_month = snapshot_month + h` with h >= 1 (offset 1 = next month); the go/no-go below "
        "is judged on offsets 1-3."
    )
    lines.append("")

    n_suspect = (
        panel.loc[panel["denomination_suspect"], ["product_code", "bu_code"]].drop_duplicates().shape[0]
    )
    lines.append(
        f"Denomination note: {n_suspect} SKUs flagged as probable unit/dollar mismatches (per-SKU median "
        f"ratio outside [{DENOM_SUSPECT_LO}, {DENOM_SUSPECT_HI}] at offsets >= 1; actuals denomination "
        "varies by SKU). They stay in the CSV but are EXCLUDED from the pooled BU stats below."
    )
    lines.append("")

    clean = panel[~panel["denomination_suspect"]]
    fut = clean[clean["offset"] >= 1]
    global_median = float(fut.loc[fut["scheduled_qty"] > 0, "realization_ratio"].median())

    rows = []
    for (bu, off), grp in clean.groupby(["bu_code", "offset"]):
        active = grp[grp["actuals"] > 0]
        coverage = float((active["scheduled_qty"] > 0).mean()) if len(active) else float("nan")
        ratios = grp.loc[grp["scheduled_qty"] > 0, "realization_ratio"].dropna()
        med = float(ratios.median()) if len(ratios) else float("nan")
        iqr = _iqr(ratios)
        sku_meds = (
            grp[grp["scheduled_qty"] > 0]
            .groupby("product_code")["realization_ratio"]
            .agg(["median", _iqr, "count"])
        )
        multi = sku_meds[sku_meds["count"] >= 2]
        med_sku_iqr = float(multi["_iqr"].median()) if len(multi) else float("nan")
        n_snaps = int(grp.loc[grp["scheduled_qty"] > 0, "snapshot_month"].nunique())
        alpha = (
            (len(ratios) * med + SHRINK_K * global_median) / (len(ratios) + SHRINK_K)
            if len(ratios)
            else float("nan")
        )
        rows.append(
            {
                "bu_code": bu,
                "offset": off,
                "n_snapshots": n_snaps,
                "n_ratio_obs": int(len(ratios)),
                "coverage_share_scheduled_gt0": coverage,
                "ratio_median": med,
                "ratio_iqr": iqr,
                "median_per_sku_iqr": med_sku_iqr,
                "alpha_shrunk": alpha,
            }
        )
    summary = pd.DataFrame(rows).sort_values(["bu_code", "offset"]).reset_index(drop=True)

    lines.append("## Per BU x offset (pooled, denomination-clean SKUs only)")
    lines.append("")
    lines.append(
        "Coverage = among SKU-target-months with actuals > 0, the share where the snapshot had "
        "scheduled > 0 (i.e. how often a backlog floor would even engage)."
    )
    lines.append("")
    header = (
        "| BU | offset (h) | snapshots | ratio obs | coverage | median ratio | IQR | "
        "median per-SKU IQR | alpha (shrunk) |"
    )
    lines.append(header)
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for _, r in summary.iterrows():
        lines.append(
            f"| {r.bu_code} | {int(r.offset)} | {int(r.n_snapshots)} | {int(r.n_ratio_obs)} "
            f"| {r.coverage_share_scheduled_gt0:.0%} | {r.ratio_median:.2f} | {r.ratio_iqr:.2f} "
            f"| {r.median_per_sku_iqr:.2f} | {r.alpha_shrunk:.2f} |"
        )
    lines.append("")

    lines.append("## GO / NO-GO read per BU (floor = alpha_h x scheduled)")
    lines.append("")
    min_snaps_for_go = 3
    for bu, grp in summary[summary["offset"] >= 1].groupby("bu_code"):
        enough_history = bool((grp["n_snapshots"] >= min_snaps_for_go).all())
        stable = bool(
            ((grp["ratio_iqr"] / grp["ratio_median"]).replace([np.inf, -np.inf], np.nan) < 0.6).all()
        )
        covered = bool((grp["coverage_share_scheduled_gt0"] >= 0.5).all())
        if not enough_history:
            verdict = "NO-GO (insufficient snapshot history)"
        elif stable and covered:
            verdict = "GO"
        else:
            verdict = "NO-GO"
        detail = ", ".join(
            f"h{int(r.offset)}: n_snap={int(r.n_snapshots)}, cov={r.coverage_share_scheduled_gt0:.0%}, "
            f"med={r.ratio_median:.2f}, IQR={r.ratio_iqr:.2f}"
            for _, r in grp.iterrows()
        )
        lines.append(f"- **{bu}: {verdict}** -- {detail}")
    lines.append("")
    if len(snapshots) < 6:
        lines.append(
            f"**Honest caveat:** only {len(snapshots)} snapshots exist and at most "
            f"{int(usable.reindex([1]).fillna(0).iloc[0])} / "
            f"{int(usable.reindex([2]).fillna(0).iloc[0])} / "
            f"{int(usable.reindex([3]).fillna(0).iloc[0]) if max_offset >= 3 else 0} of them have realized "
            "actuals at h=1/2/3. That is NOT enough history to certify a stable floor multiplier; treat "
            "any GO as provisional and rerun this study after 3+ more monthly snapshots accumulate."
        )
    return summary, lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--measure", default="quantity", choices=["quantity", "dollars"])
    parser.add_argument("--max-offset", type=int, default=3, help="Max months ahead of snapshot (h).")
    parser.add_argument(
        "--output-csv",
        type=Path,
        default=REPO_ROOT / "data" / "processed" / "analysis" / "backlog_realization_study.csv",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=REPO_ROOT / "scripts" / "analysis" / "backlog_realization_summary.md",
    )
    args = parser.parse_args()

    ship, actuals = load_inputs(args.measure)
    if ship.empty:
        print("fact_shipments_scheduled_monthly returned 0 rows for measure", args.measure)
        return 1
    panel = build_panel(prepare_shipments(ship, args.max_offset), actuals)
    if panel.empty:
        print("No (snapshot, target) pairs with realized actuals yet -- nothing to study.")
        return 1

    out_cols = [
        "product_code",
        "bu_code",
        "snapshot_month",
        "offset",
        "target_month",
        "scheduled_qty",
        "actuals",
        "realization_ratio",
        "denomination_suspect",
        "load_dtm",
    ]
    args.output_csv.parent.mkdir(parents=True, exist_ok=True)
    panel[out_cols].sort_values(["bu_code", "product_code", "snapshot_month", "offset"]).to_csv(
        args.output_csv, index=False
    )

    summary, lines = summarize(panel, args.max_offset)
    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"Wrote {len(panel)} rows -> {args.output_csv}")
    print(f"Wrote summary -> {args.output_md}")
    print()
    with pd.option_context("display.width", 160, "display.max_columns", 20):
        print(summary.to_string(index=False))
    print()
    print("\n".join(lines[lines.index("## GO / NO-GO read per BU (floor = alpha_h x scheduled)") :]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
