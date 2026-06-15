"""Score as-of backtest cells against closed actuals and compare variants.

score:   join one cell's forecast_library.parquet to current closed actuals and
         emit scores.csv + summary.json (WAPE pooled / by horizon bucket / by BU /
         by SKU, signed bias, spike-artifact metric).
compare: roll up scored cells into a variant x cutoff WAPE delta table plus a
         per-SKU catastrophic-regression list vs the baseline variant.

Scored series per SKU: BLENDED_SOFTMAX rows when present (the production-facing
forecast), otherwise the recommended model's rows.

Examples:
  python -m scripts.analysis.score_asof_backtest score --variant baseline --cutoff 2025-05
  python -m scripts.analysis.score_asof_backtest compare --variants baseline,expA ^
      --cutoffs 2025-05,2025-08,2025-11
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.data_prep import aggregate_monthly_duplicates, normalize_code  # noqa: E402
from src.demand_forecast.metrics import compute_wape  # noqa: E402

BACKTESTS_ROOT = REPO_ROOT / "outputs" / "backtests"
BLEND_MODEL_NAME = "BLENDED_SOFTMAX"
HORIZON_BUCKETS = [(1, 3, "h1-3"), (4, 6, "h4-6"), (7, 12, "h7-12")]


def _default_score_through() -> str:
    today = pd.Timestamp.today().normalize()
    return (pd.Period(today, freq="M") - 1).strftime("%Y-%m")


def _load_actuals(actuals_path: Path) -> pd.DataFrame:
    df = pd.read_excel(actuals_path)
    df = aggregate_monthly_duplicates(df)
    df["Month"] = pd.to_datetime(df["Month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    df["_prod"] = df["Product"].apply(normalize_code)
    df["_div"] = df["Division"].astype(str).apply(normalize_code)
    return df[["_prod", "_div", "Month", "Actuals"]]


def _pick_scored_series(forecasts: pd.DataFrame) -> pd.DataFrame:
    """Per SKU keep BLENDED_SOFTMAX rows when present, else the recommended rows."""
    frames = []
    for (prod, div), g in forecasts.groupby(["_prod", "_div"], dropna=False):
        blend = g[g["model_type"] == BLEND_MODEL_NAME]
        if not blend.empty:
            chosen = blend.copy()
            chosen["scored_series"] = BLEND_MODEL_NAME
        else:
            rec = g[g.get("recommended_model", False) == True]  # noqa: E712
            if rec.empty:
                continue
            chosen = rec.copy()
            chosen["scored_series"] = "RECOMMENDED:" + str(chosen["model_type"].iloc[0])
        frames.append(chosen)
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def _spike_metric(values: pd.Series) -> float:
    """Max month-over-month jump relative to the mean of the forecast path."""
    v = pd.to_numeric(values, errors="coerce").dropna().to_numpy(dtype=float)
    if len(v) < 2:
        return np.nan
    base = max(float(np.mean(np.abs(v))), 1e-9)
    return float(np.max(np.abs(np.diff(v))) / base)


def _bucket_for_horizon(h: float) -> Optional[str]:
    if not np.isfinite(h):
        return None
    for lo, hi, label in HORIZON_BUCKETS:
        if lo <= h <= hi:
            return label
    return None


def score_cell(
    variant: str,
    cutoff: str,
    actuals_path: Path,
    score_through: str,
) -> dict:
    cell_dir = BACKTESTS_ROOT / variant / cutoff
    parquet = cell_dir / "forecast_library.parquet"
    if not parquet.exists():
        raise FileNotFoundError(f"Missing forecast parquet: {parquet} (run the backtest cell first).")

    fc = pd.read_parquet(parquet)
    fc["forecast_month"] = (
        pd.to_datetime(fc["forecast_month"], errors="coerce").dt.to_period("M").dt.to_timestamp()
    )
    fc["_prod"] = fc["product_id"].apply(normalize_code)
    fc["_div"] = fc["bu_id"].astype(str).apply(normalize_code)
    if "model_status" in fc.columns:
        fc = fc[fc["model_status"] == "ok"]

    scored = _pick_scored_series(fc)
    if scored.empty:
        raise ValueError(f"No scoreable forecast rows in {parquet}")

    cutoff_ts = pd.Period(cutoff, freq="M").to_timestamp()
    through_ts = pd.Period(score_through, freq="M").to_timestamp()
    scored = scored[(scored["forecast_month"] > cutoff_ts) & (scored["forecast_month"] <= through_ts)]

    actuals = _load_actuals(actuals_path)
    merged = scored.merge(
        actuals,
        left_on=["_prod", "_div", "forecast_month"],
        right_on=["_prod", "_div", "Month"],
        how="left",
    )
    merged["horizon"] = (
        (merged["forecast_month"].dt.year - cutoff_ts.year) * 12
        + (merged["forecast_month"].dt.month - cutoff_ts.month)
    )
    merged["horizon_bucket"] = merged["horizon"].apply(_bucket_for_horizon)
    merged["forecast_value"] = pd.to_numeric(merged["forecast_value"], errors="coerce")
    merged["Actuals"] = pd.to_numeric(merged["Actuals"], errors="coerce")

    scores = merged[
        ["_prod", "_div", "forecast_month", "horizon", "horizon_bucket",
         "scored_series", "model_type", "forecast_value", "Actuals"]
    ].rename(columns={"_prod": "product", "_div": "bu", "Actuals": "actual"})
    scores = scores.sort_values(["product", "bu", "forecast_month"]).reset_index(drop=True)
    scores.to_csv(cell_dir / "scores.csv", index=False)

    valid = scores[scores["actual"].notna() & scores["forecast_value"].notna()]

    def _wape(g: pd.DataFrame) -> float:
        return compute_wape(g["actual"], g["forecast_value"])

    def _bias_pct(g: pd.DataFrame) -> float:
        denom = g["actual"].abs().sum()
        if denom <= 1e-9:
            return np.nan
        return float((g["forecast_value"] - g["actual"]).sum() / denom)

    by_bucket = {
        label: _wape(valid[valid["horizon_bucket"] == label])
        for _, _, label in [(lo, hi, lab) for lo, hi, lab in HORIZON_BUCKETS]
    }
    by_bu = {bu: _wape(g) for bu, g in valid.groupby("bu")}

    per_sku_rows = []
    for (prod, bu), g in valid.groupby(["product", "bu"]):
        per_sku_rows.append(
            {
                "product": prod,
                "bu": bu,
                "months_scored": int(len(g)),
                "actual_total": float(g["actual"].sum()),
                "abs_actual_total": float(g["actual"].abs().sum()),
                "abs_err_total": float((g["forecast_value"] - g["actual"]).abs().sum()),
                "wape": _wape(g),
                "bias_pct": _bias_pct(g),
                "spike_metric": _spike_metric(
                    g.sort_values("forecast_month")["forecast_value"]
                ),
                "scored_series": g["scored_series"].iloc[0],
            }
        )
    per_sku = pd.DataFrame(per_sku_rows).sort_values(["bu", "product"]).reset_index(drop=True)
    per_sku.to_csv(cell_dir / "wape_by_sku.csv", index=False)

    summary = {
        "variant": variant,
        "cutoff": cutoff,
        "score_through": score_through,
        "scored_at_utc": datetime.now(timezone.utc).isoformat(),
        "actuals_source": str(actuals_path),
        "sku_count": int(per_sku.shape[0]),
        "sku_month_rows": int(len(valid)),
        "rows_missing_actuals": int(len(scores) - len(valid)),
        "pooled_wape": _wape(valid),
        "pooled_bias_pct": _bias_pct(valid),
        "wape_by_horizon_bucket": by_bucket,
        "wape_by_bu": by_bu,
        "median_sku_spike_metric": float(per_sku["spike_metric"].median())
        if not per_sku.empty
        else np.nan,
        "max_sku_spike_metric": float(per_sku["spike_metric"].max()) if not per_sku.empty else np.nan,
    }
    (cell_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary


def compare_cells(variants: list[str], cutoffs: list[str], output_dir: Path) -> pd.DataFrame:
    output_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    sku_frames = {}
    for variant in variants:
        for cutoff in cutoffs:
            cell_dir = BACKTESTS_ROOT / variant / cutoff
            summary_path = cell_dir / "summary.json"
            if not summary_path.exists():
                print(f"[WARN] Missing summary for {variant}/{cutoff} - skipping.")
                continue
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
            row = {
                "variant": variant,
                "cutoff": cutoff,
                "pooled_wape": summary["pooled_wape"],
                "pooled_bias_pct": summary["pooled_bias_pct"],
                "sku_count": summary["sku_count"],
                "sku_month_rows": summary["sku_month_rows"],
                "median_spike": summary.get("median_sku_spike_metric"),
            }
            for label, val in (summary.get("wape_by_horizon_bucket") or {}).items():
                row[f"wape_{label}"] = val
            rows.append(row)
            sku_path = cell_dir / "wape_by_sku.csv"
            if sku_path.exists():
                df = pd.read_csv(sku_path, dtype={"product": str, "bu": str})
                df["variant"] = variant
                df["cutoff"] = cutoff
                sku_frames[(variant, cutoff)] = df

    table = pd.DataFrame(rows)
    if table.empty:
        raise ValueError("No scored cells found for the requested variants/cutoffs.")

    # Pooled-across-cutoffs row per variant, recomputed exactly from per-SKU error sums.
    pooled_rows = []
    for variant in variants:
        frames = [df for (v, _), df in sku_frames.items() if v == variant]
        if not frames:
            continue
        allsku = pd.concat(frames, ignore_index=True)
        denom = allsku["abs_actual_total"].sum()
        pooled_rows.append(
            {
                "variant": variant,
                "cutoff": "ALL",
                "pooled_wape": allsku["abs_err_total"].sum() / denom if denom > 0 else np.nan,
                "sku_count": int(allsku[["product", "bu"]].drop_duplicates().shape[0]),
                "sku_month_rows": int(allsku["months_scored"].sum()),
            }
        )
    table = pd.concat([table, pd.DataFrame(pooled_rows)], ignore_index=True)
    table = table.sort_values(["cutoff", "variant"]).reset_index(drop=True)
    table.to_csv(output_dir / "wape_delta_table.csv", index=False)

    # Catastrophic-regression check vs the first variant (treated as baseline).
    base = variants[0]
    regression_rows = []
    for challenger in variants[1:]:
        for cutoff in cutoffs:
            b = sku_frames.get((base, cutoff))
            c = sku_frames.get((challenger, cutoff))
            if b is None or c is None:
                continue
            j = b.merge(c, on=["product", "bu"], suffixes=("_base", "_chal"))
            j["wape_delta_pp"] = (j["wape_chal"] - j["wape_base"]) * 100.0
            worse = j[j["wape_delta_pp"] > 5.0].copy()
            worse["variant"] = challenger
            worse["cutoff"] = cutoff
            regression_rows.append(
                worse[
                    ["variant", "cutoff", "product", "bu", "actual_total_base",
                     "wape_base", "wape_chal", "wape_delta_pp"]
                ]
            )
    if regression_rows:
        regressions = pd.concat(regression_rows, ignore_index=True).sort_values(
            "wape_delta_pp", ascending=False
        )
    else:
        regressions = pd.DataFrame(
            columns=["variant", "cutoff", "product", "bu", "actual_total_base",
                     "wape_base", "wape_chal", "wape_delta_pp"]
        )
    regressions.to_csv(output_dir / "sku_regressions.csv", index=False)

    print("\n=== WAPE table (variant x cutoff) ===")
    print(table.to_string(index=False))
    print(f"\nSKU regressions >5pp vs '{base}': {len(regressions)} rows -> {output_dir / 'sku_regressions.csv'}")
    return table


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Score and compare as-of backtest cells.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_score = sub.add_parser("score", help="Score one (variant, cutoff) cell.")
    p_score.add_argument("--variant", required=True)
    p_score.add_argument("--cutoff", required=True)
    p_score.add_argument(
        "--actuals",
        default=str(REPO_ROOT / "data" / "raw" / "all_products_actuals_and_bookings.xlsx"),
        help="Closed-actuals workbook used as scoring truth.",
    )
    p_score.add_argument(
        "--score-through",
        default=_default_score_through(),
        help="Last closed month to score YYYY-MM (default: last completed month).",
    )

    p_cmp = sub.add_parser("compare", help="Compare scored cells across variants/cutoffs.")
    p_cmp.add_argument("--variants", required=True, help="Comma list; FIRST one is the baseline.")
    p_cmp.add_argument("--cutoffs", required=True, help="Comma list of cutoffs.")
    p_cmp.add_argument("--output-dir", default=str(BACKTESTS_ROOT / "report"))
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    if args.command == "score":
        summary = score_cell(
            variant=args.variant,
            cutoff=args.cutoff,
            actuals_path=Path(args.actuals),
            score_through=args.score_through,
        )
        print(json.dumps(summary, indent=2, default=str))
        return 0
    if args.command == "compare":
        compare_cells(
            variants=[v.strip() for v in args.variants.split(",") if v.strip()],
            cutoffs=[c.strip() for c in args.cutoffs.split(",") if c.strip()],
            output_dir=Path(args.output_dir),
        )
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
