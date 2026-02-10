#!/usr/bin/env python3
import argparse, pandas as pd, numpy as np
from pathlib import Path

def profile(df, name):
    out = {}
    out['rows'] = len(df)
    out['cols'] = len(df.columns)
    for c in df.columns:
        s = df[c]
        out[f'{c}__nulls'] = int(s.isna().sum())
        out[f'{c}__unique'] = int(s.nunique(dropna=True))
    return pd.Series(out, name=name)

def main():
    ap = argparse.ArgumentParser(description="Quick DQ profiles for clean CSVs")
    ap.add_argument("--forecast", default="./out/clean_forecast.csv")
    ap.add_argument("--actuals", default="./out_actuals/clean_actuals.csv")
    ap.add_argument("--outdir", default="./out_dq")
    args = ap.parse_args()

    Path(args.outdir).mkdir(parents=True, exist_ok=True)
    fc = pd.read_csv(args.forecast)
    ac = pd.read_csv(args.actuals)

    prof = pd.concat([profile(fc, 'forecast'), profile(ac, 'actuals')], axis=1)
    prof.to_csv(Path(args.outdir)/"dq_profile.csv")

    # Key duplication check after last-wins (should be 0)
    fc['key'] = fc[['product_nk','bu_code','market_code','plan_month_key','forecast_type']].astype(str).agg('|'.join, axis=1)
    ac['key'] = ac[['product_nk','bu_code','market_code','month_key']].astype(str).agg('|'.join, axis=1)
    dup_fc = fc['key'].duplicated().sum()
    dup_ac = ac['key'].duplicated().sum()
    with open(Path(args.outdir)/"dq_notes.txt","w", encoding="utf-8") as f:
        f.write(f"Duplicate keys after last-wins (should be 0): forecast={dup_fc}, actuals={dup_ac}\n")

    print("Wrote DQ profile and notes in", args.outdir)

if __name__ == "__main__":
    main()
