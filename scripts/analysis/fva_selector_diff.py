"""Read-only: how the FVA published-row fix changes graded stats forecasts.

Compares, for each target month and lag, the stats value FVA graded under the
old rule (recommended_model rows only) with the new rule (the row the upload
view publishes: BLEND > recommended > other). Reads ODS, writes only a CSV +
summary to --out-dir; never touches fact_forecast_fva_monthly.

    python -m scripts.analysis.fva_selector_diff --months 2026-01..2026-10 --lags 1,3 --out-dir <dir>
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

from scripts.analysis import build_fva_monthly as fva
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.sql import connect

SQL_DEFAULTS = load_sql_defaults()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--months", default="2026-01..2026-10")
    ap.add_argument("--lags", default="1,3")
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()
    months = fva.parse_months(args.months)
    lags = fva.parse_lags(args.lags)
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)

    conn = connect(SQL_DEFAULTS.server, SQL_DEFAULTS.database, SQL_DEFAULTS.driver)
    rows_out = []
    try:
        cur = conn.cursor()
        run_dates = fva.fetch_run_dates(cur)
        canon = fva.load_canonical_case_map(cur)
        for tm in months:
            all_rows = fva.fetch_stats_rows(cur, tm)  # every model row (new fetch)
            old_rows = [r[:5] for r in all_rows if bool(r[6])]  # the old query: recommended only
            actual = fva.fetch_actuals_map(cur, tm, canon)
            for lag in lags:
                cutoff = fva.add_months(tm, -lag)
                old = fva.build_stats_map(old_rows, run_dates, cutoff, canon)
                new = fva.build_stats_map(all_rows, run_dates, cutoff, canon)
                for key in sorted(set(old) | set(new)):
                    ov, orun = old.get(key, (None, None))
                    nv, nrun = new.get(key, (None, None))
                    a = actual.get(key)
                    rows_out.append({
                        "target_month": tm.isoformat(), "lag": lag, "product_code": key[0], "bu_code": key[1],
                        "old_value": ov, "new_value": nv, "old_run": orun, "new_run": nrun, "actual": a,
                        "old_abs_err": None if ov is None or a is None else abs(ov - a),
                        "new_abs_err": None if nv is None or a is None else abs(nv - a),
                    })
    finally:
        conn.close()

    df = pd.DataFrame(rows_out)
    df["changed"] = (df["old_value"].fillna(-1e18) - df["new_value"].fillna(-1e18)).abs() > 1e-9
    ch = df[df["changed"]]
    ch.to_csv(out / "fva_selector_changed_rows.csv", index=False)
    graded = ch.dropna(subset=["old_abs_err", "new_abs_err"])
    by_sku = (graded.groupby(["product_code", "bu_code", "lag"])
              .agg(months=("target_month", "nunique"), actual=("actual", lambda s: s.abs().sum()),
                   old_err=("old_abs_err", "sum"), new_err=("new_abs_err", "sum"))
              .reset_index())
    by_sku["old_wape"] = by_sku["old_err"] / by_sku["actual"].where(by_sku["actual"] > 0)
    by_sku["new_wape"] = by_sku["new_err"] / by_sku["actual"].where(by_sku["actual"] > 0)
    by_sku.sort_values(["lag", "product_code"]).to_csv(out / "fva_selector_by_sku.csv", index=False)
    summary = {
        "months": [m.isoformat() for m in months], "lags": lags,
        "rows_total": int(len(df)), "rows_changed": int(len(ch)),
        "skus_changed": int(ch[["product_code", "bu_code"]].drop_duplicates().shape[0]),
        "rows_newly_graded": int((df["old_value"].isna() & df["new_value"].notna()).sum()),
        "rows_no_longer_graded": int((df["old_value"].notna() & df["new_value"].isna()).sum()),
        "changed_abs_err_old": float(graded["old_abs_err"].sum()),
        "changed_abs_err_new": float(graded["new_abs_err"].sum()),
        "changed_skus_better": int((by_sku["new_err"] < by_sku["old_err"]).sum()),
        "changed_skus_worse": int((by_sku["new_err"] > by_sku["old_err"]).sum()),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
