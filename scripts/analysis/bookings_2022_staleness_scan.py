"""2022 bookings staleness scan for dbo.fact_actuals_monthly.

Hypothesis: 2022 bookings are stale/degenerate relative to 2023+. For the
requested window, per BU x month this computes total bookings, total actuals,
bookings/actuals ratio, count of SKUs with non-null/non-zero bookings, and the
share of SKU-months with copy-through symptoms (bookings == actuals exactly)
or missing bookings (bookings == 0/NULL while actuals > 0).

Per-SKU 2022 flags (each SKU compared against ITSELF across years, because the
bookings denomination varies by SKU -- units for some, dollars for others):
* all-zero 2022 bookings but active bookings in 2023-2024,
* constant repeated non-zero 2022 bookings values,
* bookings identical to actuals in 2022 but not later (copy-through),
* 2022 bookings/actuals ratio wildly off the SKU's own 2023-2024 ratio.

Also runs a quick actuals continuity sanity check (2022 monthly totals vs
neighbor years). Read-only: no SQL writes.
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

RATIO_OFF_LO = 0.2
RATIO_OFF_HI = 5.0


def load_actuals(start: str, end: str) -> pd.DataFrame:
    conn = connect()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT product_code, bu_code, month_start, actuals, bookings
            FROM dbo.fact_actuals_monthly
            WHERE month_start >= ? AND month_start <= ?
            """,
            start,
            end,
        )
        cols = [d[0] for d in cur.description]
        df = pd.DataFrame([tuple(r) for r in cur.fetchall()], columns=cols)
    finally:
        conn.close()
    df["month_start"] = pd.to_datetime(df["month_start"])
    for c in ("actuals", "bookings"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["year"] = df["month_start"].dt.year
    return df


def bu_month_table(df: pd.DataFrame) -> pd.DataFrame:
    g = df.groupby(["bu_code", "month_start"])
    out = g.agg(
        total_bookings=("bookings", "sum"),
        total_actuals=("actuals", "sum"),
        n_skus=("product_code", "nunique"),
    ).reset_index()
    out["bookings_actuals_ratio"] = np.where(
        out["total_actuals"] != 0, out["total_bookings"] / out["total_actuals"], np.nan
    )

    df = df.copy()
    df["has_booking"] = df["bookings"].notna() & (df["bookings"] != 0)
    df["copy_through"] = (
        df["bookings"].notna() & (df["actuals"] != 0) & (df["bookings"] == df["actuals"])
    )
    df["zero_booking_active"] = (~df["has_booking"]) & (df["actuals"] > 0)
    df["active"] = (df["actuals"] > 0) | df["has_booking"]
    extra = (
        df.groupby(["bu_code", "month_start"])
        .agg(
            n_skus_with_bookings=("has_booking", "sum"),
            n_active=("active", "sum"),
            n_copy_through=("copy_through", "sum"),
            n_zero_booking_active=("zero_booking_active", "sum"),
        )
        .reset_index()
    )
    out = out.merge(extra, on=["bu_code", "month_start"])
    out["share_copy_through"] = np.where(
        out["n_active"] > 0, out["n_copy_through"] / out["n_active"], np.nan
    )
    out["share_zero_booking_active"] = np.where(
        out["n_active"] > 0, out["n_zero_booking_active"] / out["n_active"], np.nan
    )
    return out


def _year_stats(grp: pd.DataFrame) -> pd.Series:
    nonzero = grp["bookings"].fillna(0) != 0
    act_sum = float(grp["actuals"].sum())
    book_sum = float(grp["bookings"].fillna(0).sum())
    copy_eq = (grp["bookings"].notna() & (grp["actuals"] != 0) & (grp["bookings"] == grp["actuals"]))
    vals = grp.loc[nonzero, "bookings"].round(6)
    return pd.Series(
        {
            "months": int(len(grp)),
            "months_nonzero_bookings": int(nonzero.sum()),
            "months_active_actuals": int((grp["actuals"] > 0).sum()),
            "bookings_sum": book_sum,
            "actuals_sum": act_sum,
            "ratio": book_sum / act_sum if act_sum else np.nan,
            "share_copy_through": float(copy_eq.mean()) if len(grp) else np.nan,
            "n_distinct_nonzero_bookings": int(vals.nunique()),
        }
    )


def sku_flags(df: pd.DataFrame) -> pd.DataFrame:
    ys = (
        df.groupby(["product_code", "bu_code", "year"])
        .apply(_year_stats, include_groups=False)
        .reset_index()
    )
    wide = ys.pivot_table(index=["product_code", "bu_code"], columns="year", aggfunc="first")

    def col(stat: str, year: int) -> pd.Series:
        if (stat, year) in wide.columns:
            return wide[(stat, year)]
        return pd.Series(np.nan, index=wide.index)

    nz22 = col("months_nonzero_bookings", 2022).fillna(0)
    nz23 = col("months_nonzero_bookings", 2023).fillna(0)
    nz24 = col("months_nonzero_bookings", 2024).fillna(0)
    act22 = col("months_active_actuals", 2022).fillna(0)

    out = pd.DataFrame(index=wide.index)
    out["bookings_2022_sum"] = col("bookings_sum", 2022)
    out["bookings_2023_sum"] = col("bookings_sum", 2023)
    out["bookings_2024_sum"] = col("bookings_sum", 2024)
    out["ratio_2022"] = col("ratio", 2022)
    out["ratio_2023"] = col("ratio", 2023)
    out["ratio_2024"] = col("ratio", 2024)
    ratio_2324 = pd.concat([col("ratio", 2023), col("ratio", 2024)], axis=1).median(axis=1)
    out["ratio_2023_2024_median"] = ratio_2324

    out["flag_zero_2022_active_later"] = (nz22 == 0) & ((nz23 + nz24) >= 6)
    out["flag_constant_2022"] = (nz22 >= 4) & (col("n_distinct_nonzero_bookings", 2022) <= 1)
    out["flag_copy_through_2022"] = (col("share_copy_through", 2022).fillna(0) >= 0.75) & (
        pd.concat([col("share_copy_through", 2023), col("share_copy_through", 2024)], axis=1)
        .max(axis=1)
        .fillna(0)
        < 0.25
    )
    rel = out["ratio_2022"] / ratio_2324
    out["flag_ratio_off_2022"] = (
        (nz22 > 0) & ratio_2324.notna() & ((rel < RATIO_OFF_LO) | (rel > RATIO_OFF_HI))
    )
    flag_cols = [c for c in out.columns if c.startswith("flag_")]
    out["any_2022_flag"] = out[flag_cols].any(axis=1)
    out["active_2022"] = act22 > 0
    return out.reset_index()


def actuals_continuity(df: pd.DataFrame) -> pd.DataFrame:
    yearly = (
        df.groupby(["bu_code", "year"])["actuals"].sum().unstack("year").sort_index()
    )
    return yearly


def build_summary(df: pd.DataFrame, bu_month: pd.DataFrame, sku: pd.DataFrame, start: str) -> list[str]:
    lines: list[str] = []
    lines.append("# 2022 bookings staleness scan -- verdict")
    lines.append("")
    lines.append(f"Generated: {pd.Timestamp.now():%Y-%m-%d %H:%M}. Read-only scan; no SQL writes.")
    lines.append("")
    data_min = df["month_start"].min()
    if pd.Timestamp(start) < data_min:
        lines.append(
            f"NOTE: the requested window starts {start} but `fact_actuals_monthly` only begins "
            f"{data_min:%Y-%m} -- there is no 2021 data to compare against."
        )
        lines.append("")

    yr = bu_month.assign(year=bu_month["month_start"].dt.year)
    yr_tbl = (
        yr.groupby(["bu_code", "year"])
        .agg(
            bookings=("total_bookings", "sum"),
            actuals=("total_actuals", "sum"),
            mean_skus_with_bookings=("n_skus_with_bookings", "mean"),
            share_copy_through=("share_copy_through", "mean"),
            share_zero_booking_active=("share_zero_booking_active", "mean"),
        )
        .reset_index()
    )
    yr_tbl["ratio"] = np.where(yr_tbl["actuals"] != 0, yr_tbl["bookings"] / yr_tbl["actuals"], np.nan)

    lines.append("## Per BU x year (bookings vs actuals)")
    lines.append("")
    lines.append(
        "| BU | year | bookings total | actuals total | book/act ratio | avg SKUs w/ bookings "
        "| share copy-through | share zero-bookings-active |"
    )
    lines.append("|---|---|---|---|---|---|---|---|")
    for _, r in yr_tbl.iterrows():
        lines.append(
            f"| {r.bu_code} | {int(r.year)} | {r.bookings:,.0f} | {r.actuals:,.0f} | {r.ratio:.2f} "
            f"| {r.mean_skus_with_bookings:.0f} | {r.share_copy_through:.1%} "
            f"| {r.share_zero_booking_active:.1%} |"
        )
    lines.append("")

    lines.append("## Per-SKU 2022 degeneracy flags")
    lines.append("")
    flagged = sku[sku["any_2022_flag"]]
    lines.append(
        f"- SKUs scanned: {len(sku)}; flagged with any 2022 degeneracy: {len(flagged)} "
        f"({len(flagged) / len(sku):.0%})."
    )
    for c, label in [
        ("flag_zero_2022_active_later", "all-zero 2022 bookings but active 2023-2024"),
        ("flag_constant_2022", "constant repeated non-zero 2022 bookings"),
        ("flag_copy_through_2022", "bookings == actuals in 2022 but not later"),
        ("flag_ratio_off_2022", "2022 book/act ratio <0.2x or >5x the SKU's own 2023-24 ratio"),
    ]:
        n = int(sku[c].sum())
        by_bu = sku[sku[c]].groupby("bu_code").size().to_dict()
        lines.append(f"- {label}: **{n}** SKUs {by_bu if by_bu else ''}")
    lines.append("")

    lines.append("## Actuals continuity sanity check (totals by BU x year)")
    lines.append("")
    cont = actuals_continuity(df)
    lines.append("| BU | " + " | ".join(str(int(y)) for y in cont.columns) + " |")
    lines.append("|---|" + "---|" * len(cont.columns))
    for bu, row in cont.iterrows():
        lines.append(f"| {bu} | " + " | ".join(f"{v:,.0f}" for v in row.values) + " |")
    lines.append("")
    return lines


def verdict_lines(bu_month: pd.DataFrame, sku: pd.DataFrame) -> list[str]:
    yr = bu_month.assign(year=bu_month["month_start"].dt.year)
    z22 = yr.loc[yr["year"] == 2022, "share_zero_booking_active"].mean()
    z23 = yr.loc[yr["year"] == 2023, "share_zero_booking_active"].mean()
    flagged_share = sku["any_2022_flag"].mean()
    zero_later = int(sku["flag_zero_2022_active_later"].sum())

    # Detect when bookings coverage actually begins: first month with at least
    # half the typical late-window SKU coverage.
    per_month = bu_month.groupby("month_start")["n_skus_with_bookings"].sum().sort_index()
    typical = per_month.tail(12).median()
    covered = per_month[per_month >= 0.5 * typical]
    coverage_start = covered.index.min() if len(covered) else None

    lines = ["## Verdict", ""]
    if coverage_start is not None:
        lines.append(
            f"Bookings coverage effectively BEGINS {coverage_start:%Y-%m}: before that, "
            f"{int(per_month[per_month.index < coverage_start].max() or 0)} SKUs/month at most carry a "
            f"non-zero booking vs a typical {typical:.0f}/month afterward."
        )
        lines.append("")
    degenerate = (z22 - (z23 if not np.isnan(z23) else 0)) > 0.15 or flagged_share > 0.30
    if degenerate:
        lines.append(
            f"**2022 bookings ARE systematically degenerate.** Zero-bookings-while-active share is "
            f"{z22:.0%} in 2022 vs {z23:.0%} in 2023, and {flagged_share:.0%} of SKUs trip at least one "
            f"2022 degeneracy flag ({zero_later} have all-zero 2022 bookings despite active 2023+)."
        )
        lines.append("")
        lines.append(
            "**Recommended remedy:** mask pre-2023 bookings out of the SARIMAX_Bookings exogenous series "
            "and out of ML bookings-lag features (treat as missing, not zero), rather than leaving them "
            "in place -- degenerate zeros/copies teach the models a false bookings-demand relationship."
        )
    else:
        lines.append(
            f"**No systematic 2022 degeneracy found.** Zero-bookings-while-active share is {z22:.0%} in "
            f"2022 vs {z23:.0%} in 2023; {flagged_share:.0%} of SKUs trip a flag. Leave 2022 bookings in "
            "place; handle the individually flagged SKUs (see CSV) case-by-case if they matter."
        )
    lines.append("")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--start", default="2021-01-01")
    parser.add_argument("--end", default="2025-12-01")
    parser.add_argument(
        "--output-csv",
        type=Path,
        default=REPO_ROOT / "data" / "processed" / "analysis" / "bookings_2022_scan.csv",
    )
    parser.add_argument(
        "--output-md",
        type=Path,
        default=REPO_ROOT / "scripts" / "analysis" / "bookings_2022_staleness_summary.md",
    )
    args = parser.parse_args()

    df = load_actuals(args.start, args.end)
    if df.empty:
        print("fact_actuals_monthly returned 0 rows for the requested window.")
        return 1

    bu_month = bu_month_table(df)
    sku = sku_flags(df)

    args.output_csv.parent.mkdir(parents=True, exist_ok=True)
    sku.sort_values(["any_2022_flag", "bu_code", "product_code"], ascending=[False, True, True]).to_csv(
        args.output_csv, index=False
    )
    bu_month_csv = args.output_csv.with_name(args.output_csv.stem + "_bu_month.csv")
    bu_month.to_csv(bu_month_csv, index=False)

    lines = build_summary(df, bu_month, sku, args.start) + verdict_lines(bu_month, sku)
    args.output_md.parent.mkdir(parents=True, exist_ok=True)
    args.output_md.write_text("\n".join(lines) + "\n", encoding="utf-8")

    print(f"Wrote per-SKU scan ({len(sku)} SKUs) -> {args.output_csv}")
    print(f"Wrote BU x month table ({len(bu_month)} rows) -> {bu_month_csv}")
    print(f"Wrote summary -> {args.output_md}")
    print()
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
