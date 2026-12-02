"""Ensemble-blend stage: rewrite the published row of a stage-3 forecast library.

File in, file out. No SQL. Reads
  * the stage-3 ``forecast_library.parquet``
  * the stitched history stage 3 wrote next to it
    (``all_products_actuals_and_bookings_revised.xlsx``, sheet "Revised Actuals": product
    transitions applied, pre-launch months blank). This must be the SAME history the stage-3
    models used, so a successor product (e.g. 228/229) carries its legacy history.
and writes, into ``--out-dir``:
  * ``forecast_library_ensemble.parquet`` - identical schema and rows; only the published
    row's ``forecast_value`` changes (published = BLEND when present, else the recommended model)
  * ``ensemble_audit.parquet`` - one row per changed value with every component

The published value becomes the equal-weight mean of (published, pooled cross-series model,
mean of five simple methods). See src/demand_forecast/ensemble_blend.py.

Example:
  python -m scripts.forecast.run_ensemble_blend --forecast-library <run>/forecast_library.parquet ^
      --actuals <run>/all_products_actuals_and_bookings_revised.xlsx --out-dir <run>
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Tuple

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast import ensemble_blend as eb  # noqa: E402

BLEND_TYPE = "BLEND"
REVISED_SHEET = "Revised Actuals"


def _norm(s: pd.Series) -> pd.Series:
    return s.astype(str).str.strip().str.upper()


def load_actuals(path: Path) -> pd.DataFrame:
    path = Path(path)
    if path.suffix.lower() == ".parquet":
        return pd.read_parquet(path)
    xls = pd.ExcelFile(path)
    sheet = REVISED_SHEET if REVISED_SHEET in xls.sheet_names else xls.sheet_names[0]
    return pd.read_excel(xls, sheet_name=sheet)


def published_mask(lib: pd.DataFrame) -> pd.Series:
    """True on the row ``vw_forecast_upload_monthly`` publishes for each (product, bu, month)
    of one run. Mirrors the view's ranked_in_run ORDER BY (and select_published_rows in
    publish_stabilizer.py): with more than one row for the month, a ``%BLEND%`` model_type
    first, then recommended_model, then the rest; ties on source_row_number DESC (absent in
    stage-3 output, so equal) then model_type ascending. A month with a single row publishes
    that row, flagged or not."""
    if lib.empty:
        return pd.Series(dtype=bool, index=lib.index)
    mt = lib["model_type"].astype(str)
    rec = lib["recommended_model"].fillna(False).astype(bool) if "recommended_model" in lib else False
    order = pd.DataFrame({
        "p": _norm(lib["product_id"]), "b": _norm(lib["bu_id"]), "m": pd.to_datetime(lib["forecast_month"]),
        "mt": mt,
        "src": pd.to_numeric(lib["source_row_number"], errors="coerce").fillna(0) if "source_row_number" in lib else 0,
    }, index=lib.index)
    n_rows = order.groupby(["p", "b", "m"])["p"].transform("size")
    pref = np.where(mt.str.upper().str.contains("BLEND"), 0, np.where(rec, 1, 2))
    order["rank"] = np.where(n_rows > 1, pref, 0)
    order = order.sort_values(["p", "b", "m", "rank", "src", "mt"], ascending=[True, True, True, True, False, True])
    first = order.drop_duplicates(["p", "b", "m"], keep="first").index
    return pd.Series(lib.index.isin(first), index=lib.index)


def apply_ensemble(lib: pd.DataFrame, actuals: pd.DataFrame, cutoff: Optional[pd.Timestamp] = None,
                   seeds: int = 3, long_horizon: str = "error") -> Tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Return (new library, audit rows, summary). Pure given its inputs.

    The pooled model covers leads 1-12 only. A library with longer leads (the 24-month planning
    run) is refused unless ``long_horizon="keep"``, which leaves leads 13+ at their stage-3 value
    and so leaves a visible seam between months 12 and 13."""
    lib = lib.copy()
    months = pd.to_datetime(lib["forecast_month"])
    if cutoff is None:
        cutoff = (months.min().to_period("M") - 1).to_timestamp()
    cutoff = pd.Timestamp(cutoff).to_period("M").to_timestamp()
    last_data_month = pd.to_datetime(actuals["Month"]).dt.to_period("M").dt.to_timestamp()
    last_data_month = last_data_month[last_data_month <= cutoff].max()
    if pd.isna(last_data_month) or last_data_month != cutoff:
        raise ValueError(f"History ends {last_data_month}, expected {cutoff.date()} (month before the first forecast month).")
    W, B = eb.history_panels(actuals, cutoff)
    # an unclosed month arrives as placeholder zeros; blending on it would drag every level down
    active = (W != 0).sum(axis=0)
    if len(active) > 6 and active.iloc[-1] < 0.5 * active.iloc[-7:-1].median():
        raise ValueError(
            f"Cutoff month {cutoff.date()} has {int(active.iloc[-1])} active series vs a trailing median of "
            f"{active.iloc[-7:-1].median():.0f}; it does not look closed."
        )
    members = eb.member_forecasts(W, B, seeds=seeds)
    mask = published_mask(lib)
    pub = lib.loc[mask, ["product_id", "bu_id", "model_type"]].copy()
    pub["product"] = _norm(pub["product_id"])
    pub["bu"] = _norm(pub["bu_id"])
    pub["month"] = months[mask]
    pub["h"] = (pub["month"].dt.year - cutoff.year) * 12 + pub["month"].dt.month - cutoff.month
    pub["published_raw"] = pd.to_numeric(lib.loc[mask, "forecast_value"], errors="coerce")
    pub["_row"] = pub.index
    j = pub.merge(members, on=["product", "bu", "h"], how="left")
    b = eb.blend_values(j["published_raw"], j)
    j["simple"] = b["simple"].values
    j["n_components"] = b["n_components"].values
    j["published_value"] = np.where(j["published_raw"].notna(), b["blended"].values, np.nan)
    in_range = j["h"].between(1, eb.HMAX)
    if (j["h"] > eb.HMAX).any() and long_horizon != "keep":
        raise ValueError(
            f"Forecast library has leads beyond {eb.HMAX} months; the ensemble blend covers 1-{eb.HMAX} only. "
            "Run it on 12-month libraries, or pass long_horizon='keep' to leave later months unblended."
        )
    j.loc[~in_range, "published_value"] = j.loc[~in_range, "published_raw"]
    j.loc[~in_range, "n_components"] = 1
    lib.loc[j["_row"].values, "forecast_value"] = j["published_value"].values
    audit_cols = ["product_id", "bu_id", "month", "h", "model_type", "published_raw", "pooled", "simple",
                  *eb.SIMPLE_MEMBERS, "hist_months", "n_components", "published_value"]
    audit = j[audit_cols].rename(columns={"month": "forecast_month"})
    summary = {
        "cutoff": str(cutoff.date()),
        "series": int(pub[["product", "bu"]].drop_duplicates().shape[0]),
        "published_rows": int(len(j)),
        "rows_three_way": int((j["n_components"] == 3).sum()),
        "rows_two_way": int((j["n_components"] == 2).sum()),
        "rows_unchanged": int((j["n_components"] <= 1).sum()),
        "train_rows": int(members.attrs.get("train_rows", 0)),
    }
    return lib, audit, summary


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--forecast-library", required=True)
    ap.add_argument("--actuals", required=True, help="Stitched history (stage-3 revised actuals workbook or parquet).")
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--cutoff", default=None, help="Last history month YYYY-MM (default: month before the first forecast month).")
    ap.add_argument("--seeds", type=int, default=3)
    ap.add_argument("--long-horizon", choices=["error", "keep"], default="error",
                    help="Libraries with leads beyond 12 months: refuse (default) or leave those months unblended.")
    ap.add_argument("--library-out", default=None,
                    help="Where to write the blended library (default: <out-dir>/forecast_library_ensemble.parquet). "
                         "The orchestrator puts it in the stage-3 run folder and keeps the audit in --out-dir.")
    args = ap.parse_args(argv)

    lib = pd.read_parquet(args.forecast_library)
    actuals = load_actuals(Path(args.actuals))
    cutoff = pd.Timestamp(args.cutoff + "-01") if args.cutoff else None
    new_lib, audit, summary = apply_ensemble(lib, actuals, cutoff=cutoff, seeds=args.seeds, long_horizon=args.long_horizon)
    if len(new_lib) != len(lib) or list(new_lib.columns) != list(lib.columns):
        raise RuntimeError("Ensemble blend changed the library's rows or columns; refusing to write it.")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    library_out = Path(args.library_out) if args.library_out else out_dir / "forecast_library_ensemble.parquet"
    library_out.parent.mkdir(parents=True, exist_ok=True)
    new_lib.to_parquet(library_out, index=False)
    audit.to_parquet(out_dir / "ensemble_audit.parquet", index=False)
    summary = {**summary, "forecast_library_in": str(args.forecast_library), "forecast_library_out": str(library_out),
               "actuals": str(args.actuals), "seeds": args.seeds}
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (out_dir / "metrics.json").write_text(json.dumps({"stage": "ensemble_blend", **summary}, indent=2, default=str),
                                          encoding="utf-8")
    # stage 3's own files in a run folder still hold the pre-blend values; say so beside them
    (library_out.parent / "ENSEMBLE_BLEND_APPLIED.txt").write_text(
        "The ensemble blend was applied to this run.\n"
        "Loaded / published values: forecast_library_ensemble.parquet (components in ensemble_audit.parquet).\n"
        "PRE-BLEND, do not publish or compare against the loaded table: forecast_library.parquet and any "
        "stats_model_forecasts_*.xlsx in this folder.\n", encoding="utf-8")
    print("[ensemble] " + " ".join(f"{k}={v}" for k, v in summary.items()))
    print(f"[ensemble] wrote {library_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
