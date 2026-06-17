"""May 2026 revenue-weighted forecast-miss leaderboard.

Joins the May Forecast Accuracy Report's Raw Data sheet (per-SKU actuals vs
published stats vs marketing) to the Price and Cost Data workbook, converts
unit-denominated SKUs to revenue via Sales Price, and ranks misses by absolute
revenue error so stats and marketing misses compare apples-to-apples across
SKUs of very different price points.

Outputs data/may_revenue_miss_leaderboard.csv, consumed by the three
2026-05 SKU investigation reports (626_S_WD D100, 224 D100, SS Kennels D300)
for their shared "where this SKU sits in May" leaderboard section.

Run from anywhere: paths resolve relative to this file inside the Sales Ops
workspace.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
SALES_OPS_ROOT = HERE.parents[4]
FORECAST_REPORTS = SALES_OPS_ROOT / "Reporting" / "Ad Hoc Reports" / "Forecast Reports"
ACCURACY_XLSX = (
    FORECAST_REPORTS / "outputs" / "reports" / "May Forecast Accuracy Report db-monthly-run.xlsx"
)
PRICE_XLSX = FORECAST_REPORTS / "docs" / "Price and Cost Data.xlsx"
OUT_CSV = HERE / "data" / "may_revenue_miss_leaderboard.csv"

# SKUs with material volume but no list price in the workbook's dim_product
# sheet. Values are documented proxies — keep this list short and justified.
PROXY_PRICES = {
    # M11-050 (Dental) has cost-only rows in Med VS / Dent VS; M11-053 (Vet)
    # carries the only list price for the M11-05x platform.
    ("M11-050", "D200"): 6550.04,
}

# Rows whose May "miss" is a confirmed data artifact, not a forecast miss.
# The accuracy workbook was built 2026-06-01; the D200 casework actuals under
# the new location-split grain loaded 2026-06-08, so the report joined to $0.
# Real May actuals: Artizan $378K, Synthesis $405K — see
# casework_actuals_verification.md in this folder.
DATA_QUALITY_SUSPECTS = {
    ("Synthesis Casework", "D200"),
    ("Artizan Casework", "D200"),
}


def build() -> pd.DataFrame:
    raw = pd.read_excel(ACCURACY_XLSX, sheet_name="Raw Data")
    dim = pd.read_excel(PRICE_XLSX, sheet_name="dim_product")

    price = dim[["product_code", "business_unit_code", "Sales Price"]].rename(
        columns={
            "product_code": "Product",
            "business_unit_code": "Division",
            "Sales Price": "price",
        }
    )
    df = raw.merge(price, on=["Product", "Division"], how="left")

    for (prod, bu), proxy in PROXY_PRICES.items():
        mask = df["Product"].eq(prod) & df["Division"].eq(bu) & df["price"].isna()
        df.loc[mask, "price"] = proxy
        df.loc[mask, "price_is_proxy"] = True
    df["price_is_proxy"] = df.get("price_is_proxy", pd.Series(False, index=df.index)).fillna(False)

    qty = df["Units"].eq("quantity")
    df["rev_actual"] = df["Actuals"].where(~qty, df["Actuals"] * df["price"])
    df["rev_stats"] = df["Stats Model Fcast"].where(~qty, df["Stats Model Fcast"] * df["price"])
    df["rev_marketing"] = df["Marketing Fcast"].where(~qty, df["Marketing Fcast"] * df["price"])
    df["stats_rev_err"] = df["rev_stats"] - df["rev_actual"]  # + = over-forecast
    df["marketing_rev_err"] = df["rev_marketing"] - df["rev_actual"]
    df["stats_abs_rev_err"] = df["stats_rev_err"].abs()
    df["marketing_abs_rev_err"] = df["marketing_rev_err"].abs()
    df["combined_abs_rev_err"] = df["stats_abs_rev_err"] + df["marketing_abs_rev_err"]

    df["data_quality_flag"] = [
        "casework_actuals_stale_at_report_build"
        if (p, d) in DATA_QUALITY_SUSPECTS
        else ""
        for p, d in zip(df["Product"], df["Division"])
    ]

    cols = [
        "Product",
        "Division",
        "BU Name",
        "Prod Fam",
        "Marketing Manager",
        "Units",
        "Actuals",
        "Stats Model Fcast",
        "Marketing Fcast",
        "price",
        "price_is_proxy",
        "rev_actual",
        "rev_stats",
        "rev_marketing",
        "stats_rev_err",
        "marketing_rev_err",
        "stats_abs_rev_err",
        "marketing_abs_rev_err",
        "combined_abs_rev_err",
        "data_quality_flag",
    ]
    out = (
        df[cols]
        .sort_values("combined_abs_rev_err", ascending=False)
        .reset_index(drop=True)
    )
    out.insert(0, "rank_combined", out.index + 1)
    return out


def main() -> None:
    out = build()
    OUT_CSV.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(OUT_CSV, index=False)
    priced_qty = out["Units"].eq("quantity") & out["price"].notna()
    print(f"wrote {OUT_CSV} ({len(out)} rows; {priced_qty.sum()} priced quantity rows)")
    show = out.head(12)[
        ["rank_combined", "Product", "Division", "Prod Fam",
         "stats_rev_err", "marketing_rev_err", "combined_abs_rev_err", "data_quality_flag"]
    ]
    print(show.to_string(index=False))


if __name__ == "__main__":
    main()
