#!/usr/bin/env python3
import argparse, pandas as pd, numpy as np
from pathlib import Path

def mae(actual, forecast):
    a = np.array(actual, dtype=float)
    f = np.array(forecast, dtype=float)
    return float(np.mean(np.abs(a - f)))

def wape(actual, forecast):
    denom = np.sum(np.abs(actual))
    if denom == 0:
        return np.nan
    return np.sum(np.abs(actual - forecast)) / denom

def mape(actual, forecast):
    a = np.array(actual, dtype=float)
    f = np.array(forecast, dtype=float)
    mask = a != 0
    if not mask.any():
        return np.nan
    return np.mean(np.abs((a[mask] - f[mask]) / a[mask]))

def bias(actual, forecast):
    a = np.array(actual, dtype=float)
    f = np.array(forecast, dtype=float)
    denom = np.sum(a)
    if denom == 0:
        return np.nan
    return (np.sum(f - a) / denom)

def main():
    ap = argparse.ArgumentParser(description="Baseline backtest: Forecast vs Actuals")
    ap.add_argument("--clean_forecast", required=True, help="Path to clean_forecast.csv from forecast loader")
    ap.add_argument("--clean_actuals", required=True, help="Path to clean_actuals.csv from actuals loader")
    ap.add_argument("--metric", choices=["qty","dollars_usd"], default="qty", help="Which metric to compare")
    ap.add_argument("--outdir", default="./out_backtest", help="Output directory")
    ap.add_argument("--from_month", type=str, default=None, help="Filter >= YYYYMM")
    ap.add_argument("--to_month", type=str, default=None, help="Filter <= YYYYMM")
    ap.add_argument("--include_bu", type=str, default=None, help="Filter to a single BU code")
    ap.add_argument("--include_market", type=str, default=None, help="Filter to a single market code")
    args = ap.parse_args()

    outdir = Path(args.outdir)
    outdir.mkdir(parents=True, exist_ok=True)

    # Load
    fc = pd.read_csv(args.clean_forecast, dtype={"plan_month_key": str})
    ac = pd.read_csv(args.clean_actuals, dtype={"month_key": str})

    # Normalize keys for join
    fc["key_month"] = fc["plan_month_key"].astype(str)
    ac["key_month"] = ac["month_key"].astype(str)

    keys = ["product_nk","bu_code","market_code","key_month"]
    df = pd.merge(fc, ac, how="outer", left_on=keys, right_on=keys, suffixes=("_fc","_ac"))

    # choose metric columns
    fcol = f"{args.metric}_fc"
    acol = f"{args.metric}_ac"

    # Coerce numerics and fill NaNs with 0 for comparison
    df[fcol] = pd.to_numeric(df.get(fcol), errors="coerce").fillna(0)
    df[acol] = pd.to_numeric(df.get(acol), errors="coerce").fillna(0)

    # Detail
    detail = df[keys + [fcol, acol]].rename(columns={fcol:"forecast", acol:"actual"})
    detail_path = outdir / "detail_forecast_vs_actual.csv"
    detail.to_csv(detail_path, index=False)

    # Apply optional filters
    def _in_range(m):
        s = str(m)
        if args.from_month and s < args.from_month: return False
        if args.to_month and s > args.to_month: return False
        return True
    mask = detail['key_month'].apply(_in_range)
    if args.include_bu:
        mask &= (detail['bu_code'].astype(str) == args.include_bu)
    if args.include_market:
        mask &= (detail['market_code'].astype(str) == args.include_market)
    detail = detail[mask].copy()

    # Rollups
    group_cols = ["product_nk","bu_code","market_code"]
    def agg(g):
        a = g["actual"].values
        f = g["forecast"].values
        return pd.Series({
            "periods": g.shape[0],
            "MAE": mae(a, f),
            "WAPE": wape(a, f),
            "MAPE": mape(a, f),
            "Bias": bias(a, f)
        })
    grouped = detail.groupby(group_cols, dropna=False).apply(agg).reset_index()

    total = pd.DataFrame([{
        "product_nk":"ALL","bu_code":"ALL","market_code":"ALL",
        "periods": detail.shape[0],
        "MAE": mae(detail["actual"].values, detail["forecast"].values),
        "WAPE": wape(detail["actual"].values, detail["forecast"].values),
        "MAPE": mape(detail["actual"].values, detail["forecast"].values),
        "Bias": bias(detail["actual"].values, detail["forecast"].values)
    }])

    rollup = pd.concat([grouped, total], ignore_index=True)
    rollup_path = outdir / "rollup_metrics.csv"
    rollup.to_csv(rollup_path, index=False)

    # Summary
    def pct(x):
        return "n/a" if pd.isna(x) else f"{x*100:.1f}%"
    overall = rollup[(rollup["product_nk"]=="ALL") & (rollup["bu_code"]=="ALL") & (rollup["market_code"]=="ALL")].iloc[0]
    summary = (
        f"Backtest summary (metric={args.metric}):\\n"
        f"- periods: {int(overall['periods'])}\\n"
        f"- MAE: {overall['MAE']:.2f}\\n"
        f"- WAPE: {pct(overall['WAPE'])}\\n"
        f"- MAPE: {pct(overall['MAPE'])}\\n"
        f"- Bias: {pct(overall['Bias'])} (positive = over-forecast)\\n"
    )
    (outdir / "summary.txt").write_text(summary, encoding="utf-8")

    # Extras
    detail['abs_var'] = (detail['actual'] - detail['forecast']).abs()
    top_abs = detail.sort_values('abs_var', ascending=False).head(50)
    top_abs.to_csv(outdir / 'top_abs_variance.csv', index=False)

    detail['bias'] = (detail['forecast'] - detail['actual'])
    top_bias = detail.sort_values('bias', ascending=False).head(50)
    top_bias.to_csv(outdir / 'top_bias_positive.csv', index=False)
    top_bias_neg = detail.sort_values('bias', ascending=True).head(50)
    top_bias_neg.to_csv(outdir / 'top_bias_negative.csv', index=False)

    print(f"Wrote: {detail_path}")
    print(f"Wrote: {rollup_path}")
    print(f"Wrote: {outdir/'summary.txt'}")

if __name__ == "__main__":
    main()
