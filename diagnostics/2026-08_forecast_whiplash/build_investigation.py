"""
Forecast whiplash review - month-over-month revision volatility across the whole
portfolio (all SKUs x BUs), 2026-03..2026-08 snapshots.

Cody observed stats forecasts "jolting" back and forth across monthly runs -
each run overcorrecting for the prior month's miss out of proportion to the
miss. This investigation quantifies that behavior portfolio-wide, ranks the
worst offenders, and attributes jolt events to model mechanisms (recommended-
model switches, spec churn, blend-internal re-weighting).

Data notes
----------
- Published series = fact_forecast_monthly rows with recommended_model = TRUE.
  There is no snapshot column; the snapshot month is parsed from run_id
  ('RUN_YYYYMMDD...' era; the Jan/Feb-2026 per-SKU 'YYYYMMDDT...' era is kept
  out of the metrics and only used as chart context).
- Per (SKU, snapshot month) the latest containing production run wins, so
  scoped hotfix reloads (e.g. RUN_20260407_*) and the mid-month April full
  rerun (RUN_20260414) resolve exactly like vw_forecast_upload_monthly.
- Runs cover forecast_month = run month (h=1) through +11 (h=12). Revisions
  are measured at h1-3 of the LATER snapshot: r_T(M) = (F_T(M) - F_{T-1}(M)) /
  max(|F_{T-1}(M)|, eps) for M in {T, T+1, T+2}.
- Actuals are native-measure (units for most SKUs, dollars for dollar-mode
  SKUs per dim_product_bu_attributes.salesforce_feature_mode). Revisions are
  percentages of the prior forecast, so both modes stay in the sweep.
- fact_actuals_monthly carries casing-duplicate rows for some D200/D300 SKUs;
  actuals are deduped to the newest load per canonical key before use.

Run from the v4 repo root:
    python "diagnostics/2026-08_forecast_whiplash/build_investigation.py"

Helper provenance: normalize_code / normalize_bu / parse_run_date /
is_production_run / catalog + canonical-case loaders are copied from
demand_forecast_model_v4_dev/scripts/analysis/build_fva_monthly.py (the
canonical implementations; factoring them into a shared module is a
recommendation of this report, not done here).
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

REPO_ROOT = Path(__file__).resolve().parents[2]
DIAG_DIR = Path(__file__).resolve().parent
DATA_DIR = DIAG_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.config import load_sql_defaults  # noqa: E402
from src.demand_forecast.sql import connect  # noqa: E402

DEEP_DIVE_HISTORY_START = date(2025, 1, 1)

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
METRIC_SNAPSHOTS = [date(2026, m, 1) for m in range(3, 9)]  # 2026-03 .. 2026-08
CONTEXT_SNAPSHOTS = [date(2026, 1, 1), date(2026, 2, 1)]    # charts only, never metrics
H_PANEL_MAX = 6         # horizons kept in the revision panel
H_METRIC_MAX = 3        # horizons scored in the whiplash metrics (h1-3)
REV_CAP = 5.0           # cap |revision| at 500% for display / scoring
FLIP_MIN_ABS = 0.02     # a revision below 2% is noise, not a "jolt direction"
MIN_REV_OBS = 4         # eligibility: at least 4 h1-3 revision observations
JOLT_THRESHOLD = 0.25   # |revision| above this at h1-3 = a jolt event (CLI-tunable)
VOLUME_FLOOR_UNITS = 2.0     # trailing-6-mo mean actual floor, units mode
VOLUME_FLOOR_DOLLARS = 2000.0  # trailing-6-mo mean actual floor, dollar mode

VETLIGHTS_BU = "D300"
VETLIGHTS_FAMILY = "Lights"

PRICE_FILE = (
    REPO_ROOT.parent.parent.parent
    / "Reporting" / "Ad Hoc Reports" / "Forecast Reports" / "docs"
    / "Price and Cost Data.xlsx"
)
# List-price proxy precedent: 2026-05_may_revenue_miss_leaderboard + FVA report card.
PROXY_PRICES: dict[tuple[str, str], float] = {
    ("M11-050", "D200"): 6550.04,
}

TRAILING_REVENUE_MONTHS = [date(2026, 5, 1), date(2026, 6, 1), date(2026, 7, 1)]

# run_id date prefixes (see build_fva_monthly.py)
_RUN_PREFIX_RE = re.compile(r"^RUN_(\d{8})")
_TSTAMP_RE = re.compile(r"^(\d{8})T\d")
_EXCLUDED_RUN_TOKENS = ("SHADOW", "OPT1", "TEST", "DEV", "VALIDATION", "OLDSET", "PGTEST")

SQL_DEFAULTS = load_sql_defaults()


# --------------------------------------------------------------------------- #
# Helpers copied from build_fva_monthly.py (see module docstring)
# --------------------------------------------------------------------------- #
def month_floor(d: date) -> date:
    return date(d.year, d.month, 1)


def add_months(d: date, n: int) -> date:
    y, m = divmod((d.year * 12 + d.month - 1) + n, 12)
    return date(y, m + 1, 1)


def months_between(later: date, earlier: date) -> int:
    return (later.year - earlier.year) * 12 + (later.month - earlier.month)


def normalize_code(value: object) -> str:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip().upper()
    raw = str(value).strip()
    if raw.endswith(".0") and raw.replace(".", "", 1).isdigit():
        raw = raw[:-2]
    return raw.upper()


def normalize_bu(value: object) -> str:
    bu = normalize_code(value)
    return "D200" if bu == "DIVISION" else bu


def parse_run_date(run_id: object) -> Optional[date]:
    if run_id is None:
        return None
    text = str(run_id).strip()
    match = _RUN_PREFIX_RE.match(text) or _TSTAMP_RE.match(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def is_production_run(run_id: object) -> bool:
    if parse_run_date(run_id) is None:
        return False
    upper = str(run_id).upper()
    return not any(token in upper for token in _EXCLUDED_RUN_TOKENS)


def _to_float(value: object) -> Optional[float]:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(result) else result


def load_canonical_case_map(cur) -> dict[str, str]:
    cur.execute("SELECT DISTINCT product_code FROM dbo.dim_product WHERE product_code IS NOT NULL")
    canon: dict[str, str] = {}
    for (code,) in cur.fetchall():
        text = str(code).strip()
        if text:
            canon.setdefault(text.lower(), text)
    return canon


def apply_canonical_case(code: str, canon_map: dict[str, str]) -> str:
    return canon_map.get(code.strip().lower(), code)


def load_catalog_maps(cur) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    """(uom_map, family_map) keyed by (group_key, bu)."""
    cur.execute(
        "SELECT product_code, bu_code, salesforce_feature_mode, product_family "
        "FROM dbo.dim_product_bu_attributes"
    )
    uom_map: dict[tuple[str, str], str] = {}
    family_map: dict[tuple[str, str], str] = {}
    for group_key, bu_code, mode, family in cur.fetchall():
        group = str(group_key).strip() if group_key is not None else ""
        bu = normalize_bu(bu_code)
        if not group or not bu:
            continue
        uom_map[(group, bu)] = str(mode).strip().lower() if mode is not None else ""
        family_map[(group, bu)] = str(family).strip() if family is not None else ""
    return uom_map, family_map


# --------------------------------------------------------------------------- #
# Stage A - revision panel
# --------------------------------------------------------------------------- #
def pull_published_rows(cur, canon_map: dict[str, str]) -> pd.DataFrame:
    """The PUBLISHED series per (product, bu, snapshot_month, forecast_month).

    Matches vw_forecast_upload_monthly's row preference (the series planners
    actually consume via the upload CSV / accuracy dashboard): when a run holds
    multiple model rows for a month, the BLEND row wins even if the pipeline
    recommended a single model; otherwise the recommended row. The
    recommended-vs-published divergence is preserved in ``published_rule`` /
    ``recommended_model`` for the governance finding."""
    cur.execute(
        "SELECT product_code, bu_code, forecast_month, forecast_value, run_id, load_dtm, "
        "       horizon_months_ahead, model_type, recommended_model, model_group, "
        "       p_order, d_order, q_order, sp_order, sd_order, sq_order, season_period "
        "FROM dbo.fact_forecast_monthly"
    )
    rows = []
    for r in cur.fetchall():
        rid = str(r[4]).strip()
        if not is_production_run(rid):
            continue
        run_date = parse_run_date(rid)
        snapshot = month_floor(run_date)
        product = apply_canonical_case(normalize_code(r[0]), canon_map)
        bu = normalize_bu(r[1])
        if not product or not bu:
            continue
        fm = pd.Timestamp(r[2]).date()
        value = _to_float(r[3])
        spec = "({},{},{})({},{},{},{})".format(
            r[10], r[11], r[12], r[13], r[14], r[15], r[16]
        )
        rows.append(
            (product, bu, snapshot, fm, value, rid, run_date, r[5], r[6],
             str(r[7] or ""), bool(r[8]), str(r[9] or ""), spec)
        )
    df = pd.DataFrame(
        rows,
        columns=[
            "product_code", "bu_code", "snapshot_month", "forecast_month",
            "forecast_value", "run_id", "run_date", "load_dtm", "horizon",
            "model_type", "recommended_model", "model_group", "spec",
        ],
    )
    # per (SKU, snapshot): the latest containing run wins (run_date, then run_id)
    df["_rank_key"] = list(zip(df["run_date"], df["run_id"]))
    best = (
        df.groupby(["product_code", "bu_code", "snapshot_month"])["_rank_key"]
        .transform("max")
    )
    df = df[df["_rank_key"] == best].drop(columns=["_rank_key"])
    # view-matching row preference within (SKU, snapshot, month):
    # BLEND first, then recommended, then anything else; freshest load breaks ties
    pref = np.where(
        df["model_type"].str.upper().str.contains("BLEND"), 0,
        np.where(df["recommended_model"], 1, 2),
    )
    df["_pref"] = pref
    df = (
        df.sort_values(["_pref", "load_dtm"], ascending=[True, False])
        .groupby(["product_code", "bu_code", "snapshot_month", "forecast_month"], as_index=False)
        .first()
    )
    df["published_rule"] = np.where(
        df["_pref"] == 0,
        np.where(df["recommended_model"], "blend_recommended", "blend_preferred_over_recommended"),
        np.where(df["_pref"] == 1, "recommended", "fallback"),
    )
    df = df.drop(columns=["_pref"])
    df["h_offset"] = [
        months_between(fm, sm) for fm, sm in zip(df["forecast_month"], df["snapshot_month"])
    ]
    df = df[(df["h_offset"] >= 0) & (df["h_offset"] < H_PANEL_MAX)]
    df["in_metrics"] = df["snapshot_month"].isin(METRIC_SNAPSHOTS)
    return df.reset_index(drop=True)


def pull_actuals_dedup(cur, canon_map: dict[str, str]) -> pd.DataFrame:
    """Native-measure actuals per canonical (product, bu, month), newest load only.

    Mirrors build_fva_report_card.fetch_actuals_dedup: casing twins from an older
    load are dropped, genuinely distinct raw codes sharing the newest load sum.
    """
    cur.execute(
        "SELECT product_code, bu_code, month_start, actuals, load_dtm FROM dbo.fact_actuals_monthly"
    )
    latest: dict[tuple[str, str, date], datetime] = {}
    buckets: dict[tuple[str, str, date], dict[str, float]] = {}
    n_raw = 0
    for product_code, bu_code, month_start, actuals, load_dtm in cur.fetchall():
        n_raw += 1
        product = apply_canonical_case(normalize_code(product_code), canon_map)
        bu = normalize_bu(bu_code)
        value = _to_float(actuals)
        if not product or not bu or value is None:
            continue
        key = (product, bu, pd.Timestamp(month_start).date())
        ld = load_dtm or datetime.min
        raw = normalize_code(product_code)
        current = latest.get(key)
        if current is None or ld > current:
            latest[key] = ld
            buckets[key] = {raw: value}
        elif ld == current:
            buckets[key][raw] = value
    records = [
        {"product_code": p, "bu_code": b, "month_start": m, "actual": sum(v.values())}
        for (p, b, m), v in buckets.items()
    ]
    out = pd.DataFrame(records)
    print(f"  actuals: {n_raw:,} raw rows -> {len(out):,} deduped (product, bu, month) rows")
    return out


def load_prices() -> dict[tuple[str, str], float]:
    prices: dict[tuple[str, str], float] = dict(PROXY_PRICES)
    if not PRICE_FILE.exists():
        print(f"  WARNING: price file not found at {PRICE_FILE}; revenue weighting degraded")
        return prices
    df = pd.read_excel(PRICE_FILE, sheet_name="dim_product")
    cols = {c.strip().lower(): c for c in df.columns}
    code_col = cols.get("product_code") or cols.get("product")
    bu_col = cols.get("bu_code") or cols.get("bu")
    price_col = cols.get("sales price") or cols.get("sales_price")
    for _, row in df.iterrows():
        code = normalize_code(row[code_col])
        bu = normalize_bu(row[bu_col]) if bu_col else ""
        price = _to_float(row[price_col])
        if code and price and price > 0:
            prices.setdefault((code, bu), float(price))
    return prices


def build_revision_table(panel: pd.DataFrame, actuals: pd.DataFrame) -> pd.DataFrame:
    """One row per (SKU, snapshot T, target month M) revision vs snapshot T-1,
    limited to metric snapshots and h1-3 of the later snapshot."""
    eps_map = _epsilon_map(actuals)
    f = panel[panel["in_metrics"]].set_index(
        ["product_code", "bu_code", "snapshot_month", "forecast_month"]
    )["forecast_value"]
    act = actuals.set_index(["product_code", "bu_code", "month_start"])["actual"]

    rows = []
    for t_idx in range(1, len(METRIC_SNAPSHOTS)):
        T, T_prev = METRIC_SNAPSHOTS[t_idx], METRIC_SNAPSHOTS[t_idx - 1]
        for offset in range(H_METRIC_MAX):  # M in {T, T+1, T+2} -> h1-3 at T
            M = add_months(T, offset)
            cur_slice = f.xs(T, level="snapshot_month", drop_level=True)
            try:
                cur_m = cur_slice.xs(M, level="forecast_month", drop_level=True)
            except KeyError:
                continue
            prev_slice = f.xs(T_prev, level="snapshot_month", drop_level=True)
            try:
                prev_m = prev_slice.xs(M, level="forecast_month", drop_level=True)
            except KeyError:
                continue
            joined = pd.concat(
                {"f_cur": cur_m, "f_prev": prev_m}, axis=1, join="inner"
            ).dropna()
            for (product, bu), rec in joined.iterrows():
                eps = eps_map.get((product, bu), 1.0)
                denom = max(abs(rec["f_prev"]), eps)
                r = (rec["f_cur"] - rec["f_prev"]) / denom
                a = act.get((product, bu, M))
                rows.append(
                    {
                        "product_code": product,
                        "bu_code": bu,
                        "snapshot_month": T,
                        "target_month": M,
                        "h_at_T": offset + 1,
                        "f_prev": rec["f_prev"],
                        "f_cur": rec["f_cur"],
                        "revision_pct": r,
                        "revision_pct_capped": float(np.clip(r, -REV_CAP, REV_CAP)),
                        "actual": None if a is None or pd.isna(a) else float(a),
                    }
                )
    return pd.DataFrame(rows)


def _epsilon_map(actuals: pd.DataFrame) -> dict[tuple[str, str], float]:
    """eps per SKU = max(1, 2% of trailing-6-month mean actual through Jul 2026)."""
    window_start, window_end = date(2026, 2, 1), date(2026, 7, 1)
    w = actuals[(actuals["month_start"] >= window_start) & (actuals["month_start"] <= window_end)]
    means = w.groupby(["product_code", "bu_code"])["actual"].mean()
    return {k: max(1.0, 0.02 * abs(v)) for k, v in means.items()}


# --------------------------------------------------------------------------- #
# Stage B - metrics, leaderboards, gate
# --------------------------------------------------------------------------- #
def compute_sku_metrics(
    revisions: pd.DataFrame,
    panel: pd.DataFrame,
    actuals: pd.DataFrame,
    uom_map: dict[tuple[str, str], str],
    family_map: dict[tuple[str, str], str],
    prices: dict[tuple[str, str], float],
) -> pd.DataFrame:
    eps_map = _epsilon_map(actuals)
    act = actuals.set_index(["product_code", "bu_code", "month_start"])["actual"]
    f = panel[panel["in_metrics"]].set_index(
        ["product_code", "bu_code", "snapshot_month", "forecast_month"]
    )["forecast_value"]

    trailing_mean = {
        k: v for k, v in
        actuals[(actuals["month_start"] >= date(2026, 2, 1)) & (actuals["month_start"] <= date(2026, 7, 1))]
        .groupby(["product_code", "bu_code"])["actual"].mean().items()
    }

    out = []
    for (product, bu), grp in revisions.groupby(["product_code", "bu_code"]):
        r = grp["revision_pct_capped"]
        n_obs = len(grp)
        median_abs = float(r.abs().median())

        # flip rate: consecutive revisions of the SAME target month, opposite signs
        flips, pairs = 0, 0
        for _, tgrp in grp.groupby("target_month"):
            seq = tgrp.sort_values("snapshot_month")["revision_pct_capped"].tolist()
            for a, b in zip(seq, seq[1:]):
                if abs(a) < FLIP_MIN_ABS or abs(b) < FLIP_MIN_ABS:
                    continue
                pairs += 1
                if a * b < 0:
                    flips += 1
        flip_rate = flips / pairs if pairs else np.nan

        wi = median_abs * np.sqrt(flip_rate) if pairs else np.nan

        # overcorrection: miss on the just-closed month vs mean response this snapshot
        oc_pairs = []
        for T in sorted(grp["snapshot_month"].unique()):
            m_prev = add_months(T, -1)
            a_prev = act.get((product, bu, m_prev))
            f_prev = f.get((product, bu, add_months(T, -1), m_prev))  # h1 at T-1
            if a_prev is None or f_prev is None or pd.isna(a_prev) or pd.isna(f_prev):
                continue
            eps = eps_map.get((product, bu), 1.0)
            miss = (float(a_prev) - float(f_prev)) / max(abs(float(a_prev)), eps)
            resp = grp[grp["snapshot_month"] == T]["revision_pct_capped"].mean()
            if pd.isna(resp):
                continue
            oc_pairs.append((miss, float(resp)))
        ocr = np.nan
        if oc_pairs:
            ratios = [resp / miss for miss, resp in oc_pairs if abs(miss) > 0.02 and resp * miss > 0]
            ocr = float(np.median(ratios)) if ratios else np.nan

        # revision FVA: among actualized target months, did the revision help?
        scored = grp.dropna(subset=["actual"])
        n_scored = len(scored)
        improved = np.nan
        if n_scored:
            better = (scored["actual"] - scored["f_cur"]).abs() < (scored["actual"] - scored["f_prev"]).abs()
            improved = float(better.mean())

        mode = uom_map.get((product, bu), "") or "quantity"
        t3 = [act.get((product, bu, m)) for m in TRAILING_REVENUE_MONTHS]
        t3_sum = float(np.nansum([v for v in t3 if v is not None])) if any(v is not None for v in t3) else 0.0
        if "quantity" in mode:
            price = prices.get((product, bu)) or prices.get((product, ""))
            revenue3 = t3_sum * price if price else np.nan
        else:
            revenue3 = t3_sum

        out.append(
            {
                "product_code": product,
                "bu_code": bu,
                "product_family": family_map.get((product, bu), ""),
                "uom_mode": mode,
                "n_revisions": n_obs,
                "n_flip_pairs": pairs,
                "median_abs_revision_pct": median_abs,
                "flip_rate": flip_rate,
                "whiplash_index": wi,
                "overcorrection_ratio": ocr,
                "oc_pairs": len(oc_pairs),
                "n_scored_revisions": n_scored,
                "revision_improved_share": improved,
                "trailing3mo_actual": t3_sum,
                "trailing3mo_revenue": revenue3,
                "trailing6mo_mean_actual": trailing_mean.get((product, bu), np.nan),
                "eligible": False,  # set below
            }
        )
    df = pd.DataFrame(out)

    floor = np.where(
        df["uom_mode"].str.contains("quantity"), VOLUME_FLOOR_UNITS, VOLUME_FLOOR_DOLLARS
    )
    df["eligible"] = (
        (df["n_revisions"] >= MIN_REV_OBS)
        & (df["trailing6mo_mean_actual"].fillna(0).abs() >= floor)
        & df["whiplash_index"].notna()
    )
    df["wi_rank"] = df.loc[df["eligible"], "whiplash_index"].rank(ascending=False, method="min")
    df["revenue_weighted_wi"] = df["whiplash_index"] * df["trailing3mo_revenue"].fillna(0).clip(lower=0)
    df.loc[~df["eligible"], "revenue_weighted_wi"] = np.nan
    df["rev_wi_rank"] = df.loc[df["eligible"], "revenue_weighted_wi"].rank(ascending=False, method="min")
    return df.sort_values("whiplash_index", ascending=False)


def portfolio_regression(revisions: pd.DataFrame, panel: pd.DataFrame, actuals: pd.DataFrame) -> dict:
    """Portfolio-level response% ~ miss% OLS across (SKU, snapshot) pairs."""
    eps_map = _epsilon_map(actuals)
    act = actuals.set_index(["product_code", "bu_code", "month_start"])["actual"]
    f = panel[panel["in_metrics"]].set_index(
        ["product_code", "bu_code", "snapshot_month", "forecast_month"]
    )["forecast_value"]
    xs, ys = [], []
    for (product, bu, T), grp in revisions.groupby(["product_code", "bu_code", "snapshot_month"]):
        m_prev = add_months(T, -1)
        a_prev = act.get((product, bu, m_prev))
        f_prev = f.get((product, bu, m_prev, m_prev))
        if a_prev is None or f_prev is None or pd.isna(a_prev) or pd.isna(f_prev):
            continue
        eps = eps_map.get((product, bu), 1.0)
        miss = (float(a_prev) - float(f_prev)) / max(abs(float(a_prev)), eps)
        resp = grp["revision_pct_capped"].mean()
        if pd.isna(resp):
            continue
        xs.append(np.clip(miss, -REV_CAP, REV_CAP))
        ys.append(float(resp))
    xs_a, ys_a = np.array(xs), np.array(ys)
    pd.DataFrame({"miss_pct": xs_a, "response_pct": ys_a}).to_csv(
        DATA_DIR / "response_vs_miss.csv", index=False
    )
    if len(xs_a) < 10:
        return {"n": len(xs_a)}
    slope, intercept = np.polyfit(xs_a, ys_a, 1)
    corr = float(np.corrcoef(xs_a, ys_a)[0, 1])
    return {
        "n": int(len(xs_a)),
        "beta": float(slope),
        "intercept": float(intercept),
        "corr": corr,
        "same_sign_share": float(np.mean(xs_a * ys_a > 0)),
    }


def revision_fva_by_bucket(revisions: pd.DataFrame) -> pd.DataFrame:
    scored = revisions.dropna(subset=["actual"]).copy()
    bins = [0, 0.10, 0.25, np.inf]
    labels = ["small <10%", "medium 10-25%", "large >25%"]
    scored["size_bucket"] = pd.cut(scored["revision_pct_capped"].abs(), bins=bins, labels=labels)
    out = []
    for bucket, grp in scored.groupby("size_bucket", observed=True):
        err_cur = (grp["actual"] - grp["f_cur"]).abs()
        err_prev = (grp["actual"] - grp["f_prev"]).abs()
        denom = grp["actual"].abs().sum()
        out.append(
            {
                "size_bucket": str(bucket),
                "n": len(grp),
                "improved_share": float((err_cur < err_prev).mean()),
                "wape_after_pct": float(err_cur.sum() / denom * 100) if denom else np.nan,
                "wape_if_left_alone_pct": float(err_prev.sum() / denom * 100) if denom else np.nan,
            }
        )
    return pd.DataFrame(out)


# --------------------------------------------------------------------------- #
# Stage D - jolt-event mechanism attribution
# --------------------------------------------------------------------------- #
def _model_identity(panel: pd.DataFrame) -> pd.DataFrame:
    """One row per (SKU, snapshot): the published model's identity that cycle."""
    ident = (
        panel[panel["in_metrics"]]
        .groupby(["product_code", "bu_code", "snapshot_month"])
        .agg(
            model_type=("model_type", "first"),
            published_rule=("published_rule", "first"),
            model_group=("model_group", "first"),
            spec=("spec", "first"),
            run_id=("run_id", "first"),
        )
        .reset_index()
    )
    return ident


def fetch_recommended_reasons(cur) -> dict[tuple[str, str, str], str]:
    """(product, bu, run_id) -> selection reason from fact_recommended_model_summary."""
    cur.execute(
        "SELECT product_code, bu_code, run_id, reason FROM dbo.fact_recommended_model_summary"
    )
    return {
        (normalize_code(p), normalize_bu(b), str(r).strip()): str(reason or "").strip()
        for p, b, r, reason in cur.fetchall()
    }


def check_bias_corrector(cur) -> str:
    """Confirm the (rejected) bias-streak corrector is not active in live runs.

    The corrector audits itself via a non-null bias_corrector_factor on the fact
    rows; absence across the metric-window runs = OFF, matching
    forward_guards_202607.md."""
    try:
        cur.execute(
            "SELECT COUNT(*) FROM dbo.fact_forecast_monthly "
            "WHERE bias_corrector_factor IS NOT NULL"
        )
        n = cur.fetchone()[0]
        return f"bias_corrector_factor non-null rows: {n} (0 = corrector OFF, as documented)"
    except Exception as exc:  # column may not exist at all -> also OFF
        return f"bias_corrector_factor column not present ({type(exc).__name__}) -> corrector OFF"


def classify_jolts(
    revisions: pd.DataFrame,
    ident: pd.DataFrame,
    reasons: dict[tuple[str, str, str], str],
    threshold: float,
) -> pd.DataFrame:
    """Classify each |revision| > threshold at h1-3 by the most observable cause.

    Categories (precedence order):
      model_switch    - published model_type changed between T-1 and T
      spec_churn      - same label, SARIMA/ETS order spec changed (re-selection)
      blend_internal  - same label+spec and the published row is the softmax blend:
                        re-weighting and/or constituent movement (weights are not
                        persisted, so the two cannot be separated historically)
      re_estimation   - same single model + spec, refit on one more month of data
    """
    key = ["product_code", "bu_code", "snapshot_month"]
    ident_idx = ident.set_index(key)
    jolts = revisions[revisions["revision_pct_capped"].abs() > threshold].copy()
    cats, labels_prev, labels_cur, reasons_out = [], [], [], []
    for _, row in jolts.iterrows():
        T = row["snapshot_month"]
        T_prev = add_months(T, -1)
        k_cur = (row["product_code"], row["bu_code"], T)
        k_prev = (row["product_code"], row["bu_code"], T_prev)
        try:
            cur_i = ident_idx.loc[k_cur]
            prev_i = ident_idx.loc[k_prev]
        except KeyError:
            cats.append("unknown")
            labels_prev.append("")
            labels_cur.append("")
            reasons_out.append("")
            continue
        # model_label is unpopulated in fact_forecast_monthly; model_type
        # (BLEND/ETS/SARIMA/SARIMAX/SBA/ML) is the published-model identity
        if str(cur_i["model_type"]) != str(prev_i["model_type"]):
            cat = "model_switch"
        elif str(cur_i["spec"]) != str(prev_i["spec"]):
            cat = "spec_churn"
        elif "BLEND" in str(cur_i["model_type"]).upper():
            cat = "blend_internal"
        else:
            cat = "re_estimation"
        cats.append(cat)
        labels_prev.append(str(prev_i["model_type"]))
        labels_cur.append(str(cur_i["model_type"]))
        reasons_out.append(reasons.get((row["product_code"], row["bu_code"], str(cur_i["run_id"])), ""))
    jolts["cause"] = cats
    jolts["model_prev"] = labels_prev
    jolts["model_cur"] = labels_cur
    jolts["selection_reason"] = reasons_out
    return jolts


def model_switch_context(ident: pd.DataFrame, revisions: pd.DataFrame) -> dict:
    """Portfolio context: how often does the published model change at all, and do
    switches produce bigger revisions than non-switches?"""
    ident_s = ident.sort_values("snapshot_month")
    switches, stays = 0, 0
    switch_keys = set()
    for (product, bu), grp in ident_s.groupby(["product_code", "bu_code"]):
        seq = list(grp[["snapshot_month", "model_type"]].itertuples(index=False))
        for (t0, m0), (t1, m1) in zip(seq, seq[1:]):
            if months_between(t1, t0) != 1:
                continue
            if str(m0) != str(m1):
                switches += 1
                switch_keys.add((product, bu, t1))
            else:
                stays += 1
    rev = revisions.copy()
    rev["switched"] = [
        (p, b, t) in switch_keys
        for p, b, t in zip(rev["product_code"], rev["bu_code"], rev["snapshot_month"])
    ]
    mag = rev.groupby("switched")["revision_pct_capped"].apply(lambda s: float(s.abs().median()))
    return {
        "sku_snapshot_pairs": switches + stays,
        "switches": switches,
        "switch_rate": switches / (switches + stays) if (switches + stays) else np.nan,
        "median_abs_revision_when_switched": mag.get(True, np.nan),
        "median_abs_revision_when_stayed": mag.get(False, np.nan),
    }


# --------------------------------------------------------------------------- #
# Stage C - deep-dive exports (top offenders + Vet lights family)
# --------------------------------------------------------------------------- #
def select_deep_dive_skus(metrics: pd.DataFrame) -> list[tuple[str, str]]:
    elig = metrics[metrics["eligible"]]
    top_raw = list(
        elig.sort_values("whiplash_index", ascending=False)
        .head(5)[["product_code", "bu_code"]].itertuples(index=False, name=None)
    )
    top_rev = list(
        elig.sort_values("revenue_weighted_wi", ascending=False)
        .head(5)[["product_code", "bu_code"]].itertuples(index=False, name=None)
    )
    vet = list(
        metrics[(metrics["bu_code"] == VETLIGHTS_BU) & (metrics["product_family"] == VETLIGHTS_FAMILY)][
            ["product_code", "bu_code"]
        ].itertuples(index=False, name=None)
    )
    seen, out = set(), []
    for key in top_raw + top_rev + vet:
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def export_deep_dives(
    skus: list[tuple[str, str]],
    panel: pd.DataFrame,
    actuals: pd.DataFrame,
    ident: pd.DataFrame,
    jolts: pd.DataFrame,
) -> None:
    fan = panel.merge(
        pd.DataFrame(skus, columns=["product_code", "bu_code"]),
        on=["product_code", "bu_code"],
    )[
        ["product_code", "bu_code", "snapshot_month", "forecast_month",
         "forecast_value", "h_offset", "in_metrics", "model_type", "published_rule", "spec", "run_id"]
    ].sort_values(["product_code", "bu_code", "snapshot_month", "forecast_month"])
    fan.to_csv(DATA_DIR / "deep_dive_fans.csv", index=False)

    act = actuals.merge(
        pd.DataFrame(skus, columns=["product_code", "bu_code"]),
        on=["product_code", "bu_code"],
    )
    act = act[act["month_start"] >= DEEP_DIVE_HISTORY_START].sort_values(
        ["product_code", "bu_code", "month_start"]
    )
    act.to_csv(DATA_DIR / "deep_dive_actuals.csv", index=False)

    ident.merge(
        pd.DataFrame(skus, columns=["product_code", "bu_code"]),
        on=["product_code", "bu_code"],
    ).sort_values(["product_code", "bu_code", "snapshot_month"]).to_csv(
        DATA_DIR / "deep_dive_model_identity.csv", index=False
    )

    jolts.merge(
        pd.DataFrame(skus, columns=["product_code", "bu_code"]),
        on=["product_code", "bu_code"],
    ).to_csv(DATA_DIR / "deep_dive_jolts.csv", index=False)
    print(f"  deep-dive exports written for {len(skus)} SKUs: "
          + ", ".join(f"{p} ({b})" for p, b in skus))


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--jolt-threshold", type=float, default=JOLT_THRESHOLD)
    args = ap.parse_args()

    conn = connect(SQL_DEFAULTS.server, SQL_DEFAULTS.database, SQL_DEFAULTS.driver)
    cur = conn.cursor()

    print("=== Stage A: revision panel ===")
    canon_map = load_canonical_case_map(cur)
    uom_map, family_map = load_catalog_maps(cur)
    panel = pull_published_rows(cur, canon_map)
    actuals = pull_actuals_dedup(cur, canon_map)
    reasons = fetch_recommended_reasons(cur)
    bias_check = check_bias_corrector(cur)
    conn.close()

    n_snap = panel[panel["in_metrics"]]["snapshot_month"].nunique()
    print(f"  panel: {len(panel):,} rows; metric snapshots present: {n_snap} "
          f"({sorted(str(s) for s in panel[panel['in_metrics']]['snapshot_month'].unique())})")
    dupes = panel.duplicated(["product_code", "bu_code", "snapshot_month", "forecast_month"]).sum()
    assert dupes == 0, f"panel not unique: {dupes} duplicate rows"
    assert n_snap == len(METRIC_SNAPSHOTS), "expected all six metric snapshots"

    # governance finding: where the upload view's BLEND preference overrides the
    # pipeline's recommended single model
    div = panel[panel["in_metrics"] & (panel["published_rule"] == "blend_preferred_over_recommended")]
    div_skus = div.groupby(["product_code", "bu_code"]).ngroups
    print(f"  published-vs-recommended divergence: {len(div):,} rows across {div_skus} SKUs "
          f"(upload view publishes the non-recommended BLEND row)")
    div.groupby(["product_code", "bu_code", "snapshot_month"]).size().reset_index(name="n_months").to_csv(
        DATA_DIR / "published_vs_recommended_divergence.csv", index=False
    )

    revisions = build_revision_table(panel, actuals)
    print(f"  revisions (h1-3, consecutive snapshot pairs): {len(revisions):,} rows, "
          f"{revisions.groupby(['product_code', 'bu_code']).ngroups} SKUs")

    print("\n=== Stage B: metrics + leaderboards ===")
    prices = load_prices()
    metrics = compute_sku_metrics(revisions, panel, actuals, uom_map, family_map, prices)
    port = portfolio_regression(revisions, panel, actuals)
    fva_buckets = revision_fva_by_bucket(revisions)

    panel.to_parquet(DATA_DIR / "revision_panel.parquet", index=False)
    revisions.to_csv(DATA_DIR / "revisions_h1_3.csv", index=False)
    metrics.to_csv(DATA_DIR / "whiplash_leaderboard.csv", index=False)
    fva_buckets.to_csv(DATA_DIR / "revision_fva_by_bucket.csv", index=False)
    (DATA_DIR / "portfolio_regression.json").write_text(json.dumps(port, indent=2))

    elig = metrics[metrics["eligible"]]
    print(f"  SKUs total: {len(metrics)}; eligible: {len(elig)}")
    print(f"  portfolio response~miss regression: {port}")
    print("\n  revision FVA by size bucket:")
    print(fva_buckets.to_string(index=False))

    print("\n  TOP 15 by Whiplash Index (raw):")
    cols = ["product_code", "bu_code", "product_family", "median_abs_revision_pct",
            "flip_rate", "whiplash_index", "overcorrection_ratio",
            "revision_improved_share", "trailing3mo_revenue", "wi_rank", "rev_wi_rank"]
    print(elig.head(15)[cols].to_string(index=False))

    print("\n  TOP 15 by revenue-weighted WI:")
    print(elig.sort_values("revenue_weighted_wi", ascending=False).head(15)[cols].to_string(index=False))

    print("\n=== Stage D: jolt-event mechanism attribution ===")
    print(f"  {bias_check}")
    ident = _model_identity(panel)
    jolts = classify_jolts(revisions, ident, reasons, args.jolt_threshold)
    jolts.to_csv(DATA_DIR / "jolt_events.csv", index=False)
    print(f"  jolt events (|revision| > {args.jolt_threshold:.0%} at h1-3): {len(jolts):,}")
    cause_counts = jolts["cause"].value_counts()
    for cause, n in cause_counts.items():
        print(f"    {cause:<16} {n:>5}  ({n / len(jolts):.0%})")
    # per-cause revision magnitude + did-it-help
    scored_j = jolts.dropna(subset=["actual"])
    if len(scored_j):
        helped = (
            scored_j.assign(
                improved=(scored_j["actual"] - scored_j["f_cur"]).abs()
                < (scored_j["actual"] - scored_j["f_prev"]).abs()
            )
            .groupby("cause")["improved"]
            .agg(["mean", "count"])
        )
        print("  improved-share by cause (actualized jolts):")
        print(helped.to_string())

    switch_ctx = model_switch_context(ident, revisions)
    (DATA_DIR / "model_switch_context.json").write_text(json.dumps(switch_ctx, indent=2))
    print(f"  model-switch context: {switch_ctx}")

    print("\n=== Stage C: deep-dive exports ===")
    dd_skus = select_deep_dive_skus(metrics)
    export_deep_dives(dd_skus, panel, actuals, ident, jolts)

    print("\n=== Vet lights gate (D300 family 'Lights') ===")
    vet = metrics[(metrics["bu_code"] == VETLIGHTS_BU) & (metrics["product_family"] == VETLIGHTS_FAMILY)]
    n_elig = int(metrics["eligible"].sum())
    for _, row in vet.iterrows():
        decile_raw = row["wi_rank"] / n_elig if pd.notna(row["wi_rank"]) else np.nan
        decile_rev = row["rev_wi_rank"] / n_elig if pd.notna(row["rev_wi_rank"]) else np.nan
        print(f"  {row['product_code']:<16} eligible={row['eligible']} "
              f"WI={row['whiplash_index']:.3f} raw-rank={row['wi_rank']:.0f}/{n_elig} "
              f"(pctile {decile_raw:.2f})  rev-rank={row['rev_wi_rank'] if pd.notna(row['rev_wi_rank']) else float('nan'):.0f} "
              f"(pctile {decile_rev:.2f})")
    top_decile = vet[
        ((vet["wi_rank"] / n_elig) <= 0.10) | ((vet["rev_wi_rank"] / n_elig) <= 0.10)
    ]
    print(f"  GATE {'PASS' if len(top_decile) else 'FAIL'}: "
          f"{len(top_decile)}/{len(vet)} Vet lights SKUs in top decile of either leaderboard")

    print("\n=== Stage E: render investigation HTML ===")
    import render_html  # local sibling module; also runnable standalone from data/
    render_html.main()


if __name__ == "__main__":
    main()
