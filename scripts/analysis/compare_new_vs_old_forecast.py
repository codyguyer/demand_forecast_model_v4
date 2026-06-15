"""Compare new-model vs old-model forecasts for a matched (baseline, candidate) backtest cell.

Reuses score_asof_backtest._pick_scored_series so the compared series is the exact
production-facing forecast (BLENDED_SOFTMAX, else recommended). Emits a per-SKU x month
panel and a 2026 rollup. This is an AS-OF comparison (both arms share the cell's training
cutoff and inputs) -- it shows the methodological delta, not current production levels.

Usage:
  python -m scripts.analysis.compare_new_vs_old_forecast --cutoff 2025-11 \
      --old baseline --new cand_adapt_bucket --year 2026
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.analysis.score_asof_backtest import BACKTESTS_ROOT, _pick_scored_series  # noqa: E402
from src.demand_forecast.data_prep import normalize_code  # noqa: E402


def _load_series(variant: str, cutoff: str) -> pd.DataFrame:
    parquet = BACKTESTS_ROOT / variant / cutoff / "forecast_library.parquet"
    if not parquet.exists():
        raise FileNotFoundError(f"Missing {parquet}")
    fc = pd.read_parquet(parquet)
    fc["forecast_month"] = pd.to_datetime(fc["forecast_month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    fc["_prod"] = fc["product_id"].apply(normalize_code)
    fc["_div"] = fc["bu_id"].astype(str).apply(normalize_code)
    if "model_status" in fc.columns:
        fc = fc[fc["model_status"] == "ok"]
    scored = _pick_scored_series(fc)
    scored["forecast_value"] = pd.to_numeric(scored["forecast_value"], errors="coerce")
    return scored[["_prod", "_div", "product_id", "bu_id", "forecast_month",
                   "forecast_value", "scored_series"]]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cutoff", required=True)
    ap.add_argument("--old", default="baseline")
    ap.add_argument("--new", default="cand_adapt_bucket")
    ap.add_argument("--year", type=int, default=2026)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args()

    old = _load_series(args.old, args.cutoff).rename(columns={"forecast_value": "old_fcst",
                                                              "scored_series": "old_series"})
    new = _load_series(args.new, args.cutoff).rename(columns={"forecast_value": "new_fcst",
                                                              "scored_series": "new_series"})
    panel = old.merge(new, on=["_prod", "_div", "product_id", "bu_id", "forecast_month"], how="outer")
    panel = panel[panel["forecast_month"].dt.year == args.year].copy()
    panel["delta"] = panel["new_fcst"] - panel["old_fcst"]
    panel["pct_delta"] = panel["delta"] / panel["old_fcst"].abs().where(panel["old_fcst"].abs() > 1e-9)
    panel = panel.sort_values(["bu_id", "product_id", "forecast_month"])

    roll = (panel.groupby(["product_id", "bu_id"], dropna=False)
            .agg(old_2026=("old_fcst", "sum"), new_2026=("new_fcst", "sum"),
                 months=("forecast_month", "nunique"),
                 old_series=("old_series", "first"), new_series=("new_series", "first"))
            .reset_index())
    roll["delta_2026"] = roll["new_2026"] - roll["old_2026"]
    roll["pct_delta_2026"] = roll["delta_2026"] / roll["old_2026"].abs().where(roll["old_2026"].abs() > 1e-9)
    roll = roll.sort_values("delta_2026", key=lambda s: s.abs(), ascending=False)

    out_dir = Path(args.out_dir) if args.out_dir else BACKTESTS_ROOT / "report"
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"new_vs_old_{args.year}_asof_{args.cutoff}"
    panel_out = panel.drop(columns=["_prod", "_div"])
    panel_out.to_csv(out_dir / f"{tag}_monthly.csv", index=False)
    roll.to_csv(out_dir / f"{tag}_rollup.csv", index=False)
    xlsx = out_dir / f"{tag}.xlsx"
    with pd.ExcelWriter(xlsx) as xw:
        roll.to_excel(xw, sheet_name="2026_rollup_by_sku", index=False)
        panel_out.to_excel(xw, sheet_name="2026_monthly", index=False)

    n = len(roll)
    tot_old, tot_new = roll["old_2026"].sum(), roll["new_2026"].sum()
    both = roll.dropna(subset=["old_2026", "new_2026"])
    print(f"AS-OF {args.cutoff} | {args.year} forecast | {n} SKUs ({both.shape[0]} in both models)")
    print(f"Portfolio {args.year} total: OLD {tot_old:,.0f}  NEW {tot_new:,.0f}  "
          f"delta {tot_new - tot_old:+,.0f} ({(tot_new/tot_old - 1)*100:+.1f}%)")
    only_old = roll[roll["new_2026"].isna()][["product_id", "bu_id"]]
    only_new = roll[roll["old_2026"].isna()][["product_id", "bu_id"]]
    if len(only_old):
        print(f"  {len(only_old)} SKU(s) only in OLD model")
    if len(only_new):
        print(f"  {len(only_new)} SKU(s) only in NEW model")
    print(f"Wrote: {xlsx}")
    print(f"       {out_dir / (tag + '_rollup.csv')}")
    print(f"       {out_dir / (tag + '_monthly.csv')}")
    print("\nTop 12 SKUs by |2026 delta|:")
    show = both.head(12)[["product_id", "bu_id", "old_2026", "new_2026", "delta_2026", "pct_delta_2026"]]
    with pd.option_context("display.float_format", lambda v: f"{v:,.1f}"):
        print(show.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
