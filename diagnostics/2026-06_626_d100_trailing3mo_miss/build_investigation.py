"""
626 D100 trailing-3-month (Mar-Apr-May 2026) cumulative forecast-miss
investigation.

Companion to the single-month 2026-04_626_d100 report. Where that report
explained one month, this one reviews the trailing Mar-May 2026 quarter, where
the revenue-miss ranking flagged 626 as a marketing-driven over-forecast.
The spine is divergence, not consistency: across the quarter MARKETING ran
persistently and sharply over actuals while the STATS model tracked actuals
far more closely. 626 is one of the cleanest "marketing high, stats roughly
flat" cases in the Med Tables portfolio.

Pulls history, per-target-month snapshot reconstruction, marketing trajectory,
SF pipeline features, and the Med Tables head-to-head panel (the May-window
sibling, extended through May 2026) from Forecast_Database. Writes intermediate
CSVs to ./data/ and renders ./626_d100_trailing3mo_investigation.html with
Midmark-branded Chart.js visuals.

626's Salesforce pipeline rows are stored under names like '626 Non Scale
Wired' / '626-001/002' and only map to group_key '626' via the reference-table
JOIN in pull_sf_pipeline_forward().

Run from the v4 repo root:
    python diagnostics/2026-06_626_d100_trailing3mo_miss/build_investigation.py
"""
from __future__ import annotations

import json
import sys
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyodbc

warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy")
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO_ROOT = Path(__file__).resolve().parents[2]
DIAG_DIR = Path(__file__).resolve().parent
DATA_DIR = DIAG_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

SQL_CONN_PATH = REPO_ROOT / ".local" / "sql_connection.json"

PRIMARY_PRODUCT = "626"
PRIMARY_BU = "D100"
HISTORY_START = pd.Timestamp("2024-01-01")

# Investigation window: the trailing three consecutive target months Mar-May
# 2026. The whole report is parameterized off these constants instead of a
# single-month anchor, so the cumulative-quarter view and the per-target-month
# "last cycle that could set this month" treatments fall out of one source of
# truth.
WINDOW_START = pd.Timestamp("2026-03-01")          # first target month
WINDOW_END = pd.Timestamp("2026-05-01")            # last target month (May landed)
INVESTIGATION_MONTHS = [pd.Timestamp("2026-03-01"), pd.Timestamp("2026-04-01"),
                        pd.Timestamp("2026-05-01")]
# Cohort-constant month for any horizon / lead-time chart. May is the freshest
# target and carries the longest snapshot ladder (Jan->May), so holding it
# constant keeps WAPE-by-lead-time apples-to-apples (see SKILL cohort rule).
FOCAL_MONTH = pd.Timestamp("2026-05-01")
ACTUALS_UPPER_BOUND = pd.Timestamp("2026-05-01")

# Reuse the May-window head-to-head sibling's pulls + grid/scorecard helpers so
# the "would the stats model have done better?" section pulls fresh data from
# the same code path, with the panel forecast-month window extended through May.
# (The 2026-04 sibling is capped at Jan-Apr and is intentionally left frozen.)
# The May sibling lives under diagnostics/Archive/; this active investigation
# folder is one level up under diagnostics/, so reach across into Archive.
_H2H_DIR = DIAG_DIR.parent / "Archive" / "2026-05_med_tables_head_to_head"
if str(_H2H_DIR) not in sys.path:
    sys.path.insert(0, str(_H2H_DIR))
import build_head_to_head as _h2h_mod  # noqa: E402
from build_head_to_head import (  # noqa: E402
    PANEL_SKUS as H2H_PANEL_SKUS,
    PANEL_FORECAST_MONTHS as H2H_FORECAST_MONTHS,
    pull_marketing as h2h_pull_marketing,
    pull_stats as h2h_pull_stats,
    build_primary_grid as h2h_build_primary_grid,
    build_horizon_grid as h2h_build_horizon_grid,
    scorecard as h2h_scorecard,
    cohorted_scorecards as h2h_cohorted_scorecards,
    diagnose_loser as h2h_diagnose_loser,
)

# The May head-to-head sibling computes REPO_ROOT as parents[2] of its own
# file. Because it now lives under diagnostics/Archive/ (one level deeper than
# when it was written), its REPO_ROOT resolves to diagnostics/ and its
# SQL_CONN_PATH points at a non-existent .local. Repoint it at the real
# .local this generator already resolved, so the sibling's q()/conn_str()
# connect to the same frozen SQL Server LocalDB copy.
_h2h_mod.SQL_CONN_PATH = SQL_CONN_PATH


def conn_str() -> str:
    cfg = json.loads(SQL_CONN_PATH.read_text())
    return (
        f"DRIVER={{{cfg['driver']}}};"
        f"SERVER={cfg['server']};"
        f"DATABASE={cfg['database']};"
        f"Trusted_Connection=yes;"
    )


def q(sql: str, params: tuple | None = None) -> pd.DataFrame:
    with pyodbc.connect(conn_str()) as c:
        return pd.read_sql(sql, c, params=params or ())


# ---------------------------------------------------------------------------
# DATA PULLS
# ---------------------------------------------------------------------------

def pull_august_portfolio() -> pd.DataFrame:
    return q(
        """
        SELECT product_code, business_unit_code AS bu_code, product_family,
               marketing_manager, forecast_status
          FROM dim_product
         WHERE marketing_manager LIKE '%August%Boehnlein%'
           AND business_unit_code = 'D100'
           AND forecast_status = 'active'
           AND product_family = 'Medical Tables'
         ORDER BY product_code
        """
    )


def pull_actuals(products: list[str]) -> pd.DataFrame:
    placeholders = ",".join(["?"] * len(products))
    return q(
        f"""
        SELECT product_code, bu_code, month_start, actuals, bookings
          FROM fact_actuals_monthly
         WHERE bu_code = 'D100'
           AND product_code IN ({placeholders})
           AND month_start >= ?
           AND month_start <= ?
         ORDER BY product_code, month_start
        """,
        tuple(products) + (HISTORY_START.date(), ACTUALS_UPPER_BOUND.date()),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational stats forecast per forecast_month for SKU 626.

    Reads directly from vw_forecast_upload_monthly (forecast_version='current')
    so the series matches the production rule: latest run within run_month,
    where run_month = forecast_month for historical buckets. One row per
    forecast_month; no multiple runs per month for the reader to disambiguate.
    """
    return q(
        """
        SELECT forecast_month, run_id, forecast_value AS stats_published,
               horizon_months_ahead, training_end, load_dtm
          FROM vw_forecast_upload_monthly
         WHERE forecast_version = 'current'
           AND product_code = ?
           AND bu_code = ?
           AND forecast_month <= ?
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, WINDOW_END.date()),
    )


def pull_marketing_history_2026(products: list[str]) -> pd.DataFrame:
    placeholders = ",".join(["?"] * len(products))
    raw_codes = [f"PROD_{p}" for p in products]
    return q(
        f"""
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity, forecast_dollars, budget_qty, budget_dollars,
               source_file, load_dtm, is_latest_snapshot
          FROM vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = 'D100'
           AND product_code_raw IN ({placeholders})
           AND forecast_month >= '2026-01-01'
           AND forecast_month <= '2026-05-01'
         ORDER BY product_code_raw, snapshot_month, forecast_month
        """,
        tuple(raw_codes),
    )


def pull_sf_summary() -> pd.DataFrame:
    rows = q(
        f"""
        SELECT month_value AS month_start, group_key AS product_code, bu_code, row_payload_json
          FROM fact_salesforce_monthly_summary_raw
         WHERE bu_code = '{PRIMARY_BU}' AND group_key = '{PRIMARY_PRODUCT}'
           AND month_value >= '2024-01-01'
           AND month_value <= '2026-05-01'
         ORDER BY month_value
        """
    )
    if rows.empty:
        return rows
    parsed = rows["row_payload_json"].apply(json.loads).apply(pd.Series)
    return pd.concat([rows.drop(columns=["row_payload_json"]).reset_index(drop=True),
                     parsed.reset_index(drop=True)], axis=1)


def pull_sf_pipeline_forward() -> pd.DataFrame:
    # Forward-pipeline view: for every snapshot in the window, sum factored
    # units by the close month of each opportunity. Raw line-level table is
    # parsed via JSON_VALUE since the materialized stage_4_7 totals table only
    # carries snapshot grain, not (snapshot x close_month).
    #
    # Group-key resolution mirrors build_stage_4_7_monthly_totals: a raw row
    # maps to its group_key via fact_sf_product_reference_raw, matching first
    # by Current OSC Product Name, then by Product Code. For some SKUs the
    # raw "Product Code" column equals the group_key directly (e.g., 225);
    # for others it does not (e.g., 626 spans '626 Non Scale Wired' /
    # '626-001/002'; Sani-Kennels uses 'Sani-Kennels - All Models'). The
    # join handles both cases uniformly.
    #
    # Filters:
    #   - stage_num between 4 and 7: matches build_stage_4_7_monthly_totals
    #     using the leading digit of the Stage string ("4-Pipeline" -> 4).
    #   - close_date >= snapshot_month: only forward-looking close dates;
    #     stale past-dated opps would distort the forward outlook.
    return q(
        """
        WITH ref AS (
            SELECT DISTINCT business_unit_code,
                   UPPER(salesforce_product_name) AS spn_upper,
                   group_key
              FROM fact_sf_product_reference_raw
             WHERE group_key IS NOT NULL
               AND salesforce_product_name IS NOT NULL
        ), parsed AS (
            SELECT
                p.month_value AS snapshot_month,
                p.business_unit,
                p.product_code AS raw_product_code,
                TRY_CAST(JSON_VALUE(p.row_payload_json, '$."Close Date"') AS date) AS close_date,
                TRY_CAST(JSON_VALUE(p.row_payload_json, '$."Factored Quantity"') AS float) AS factored_qty,
                TRY_CAST(JSON_VALUE(p.row_payload_json, '$.Quantity') AS float) AS qty,
                TRY_CAST(SUBSTRING(JSON_VALUE(p.row_payload_json, '$.Stage'), 1, 1) AS int) AS stage_num,
                UPPER(JSON_VALUE(p.row_payload_json, '$."Current OSC Product Name"')) AS osc_name_upper
              FROM fact_salesforce_pipeline_snapshot_raw p
             WHERE p.business_unit = ?
               AND p.month_value >= '2026-01-01'
               AND p.month_value <= '2026-05-01'
        ), keyed AS (
            SELECT parsed.*,
                   COALESCE(r_name.group_key, r_code.group_key) AS group_key
              FROM parsed
              LEFT JOIN ref r_name
                ON r_name.business_unit_code = parsed.business_unit
               AND r_name.spn_upper = parsed.osc_name_upper
              LEFT JOIN ref r_code
                ON r_code.business_unit_code = parsed.business_unit
               AND r_code.spn_upper = UPPER(parsed.raw_product_code)
        )
        SELECT
            snapshot_month,
            DATEFROMPARTS(YEAR(close_date), MONTH(close_date), 1) AS close_month,
            SUM(factored_qty) AS sum_factored_quantity,
            SUM(qty)          AS sum_quantity,
            COUNT(*)          AS opp_count
          FROM keyed
         WHERE close_date IS NOT NULL
           AND stage_num BETWEEN 4 AND 7
           AND close_date >= snapshot_month
           AND group_key = ?
         GROUP BY snapshot_month, YEAR(close_date), MONTH(close_date)
         ORDER BY snapshot_month, close_month
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT),
    )


# ---------------------------------------------------------------------------
# HEAD-TO-HEAD PAYLOAD
# ---------------------------------------------------------------------------

# Three pattern SKUs whose FOCAL_MONTH trajectory illustrates how the over-bias
# is panel-wide, not specific to 626. The pattern note for each is generated
# from the actual snapshot trajectory (see _traj_note) rather than hardcoded,
# so it always matches the data the chart shows.
H2H_TRAJ_SKUS = ("626", "225", "224")
H2H_TRAJ_FM = FOCAL_MONTH


def _traj_note(pts: list[dict], actual, fm_label: str) -> str:
    """Generate a one-line trajectory note from the actual snapshot points.

    Describes how marketing and stats moved across cycles vs the realized
    actual for FOCAL_MONTH, so the note always matches the chart instead of
    asserting a hand-written pattern.
    """
    mkt_vals = [p["mkt"] for p in pts if p["mkt"] is not None]
    stats_vals = [p["stats"] for p in pts if p["stats"] is not None]
    if not mkt_vals or actual is None:
        return ""
    m0, m1 = mkt_vals[0], mkt_vals[-1]
    move = "raised" if m1 > m0 else ("cut" if m1 < m0 else "held")
    bits = [f"Marketing {move} its {fm_label} forecast {m0} -> {m1} across cycles"]
    if stats_vals:
        bits.append(f"stats ended at {stats_vals[-1]}")
    over_under = "over" if m1 > actual else ("under" if m1 < actual else "on")
    bits.append(f"actual landed at {actual} ({over_under})")
    return ". ".join(bits) + "."


def _summarize_scorecard(score: dict) -> dict:
    """Convert a head-to-head scorecard row into UI-friendly numbers."""
    def pct(v, ndigits=1):
        return None if v is None or not np.isfinite(v) else round(float(v) * 100, ndigits)
    return {
        "n_cells": int(score.get("n_cells", 0) or 0),
        "mkt_wape_pct": pct(score.get("marketing_wape")),
        "stats_wape_pct": pct(score.get("stats_wape")),
        "mkt_bias_pct": pct(score.get("marketing_bias_pct")),
        "stats_bias_pct": pct(score.get("stats_bias_pct")),
        "mkt_wins": int(score.get("marketing_wins", 0) or 0),
        "stats_wins": int(score.get("stats_wins", 0) or 0),
        "ties": int(score.get("ties", 0) or 0),
        "stats_winrate": (None if score.get("stats_winrate_decisive") is None
                          or not np.isfinite(score.get("stats_winrate_decisive"))
                          else round(float(score["stats_winrate_decisive"]) * 100, 1)),
        "binom_p": (None if score.get("binom_p_two_sided") is None
                    or not np.isfinite(score.get("binom_p_two_sided"))
                    else round(float(score["binom_p_two_sided"]), 3)),
    }


def build_head_to_head_payload(actuals: pd.DataFrame) -> dict:
    """Pull head-to-head data, build grids/scorecard, return JSON-ready dict."""
    print("  pulling marketing + stats forecasts for 14 SKUs x 4 forecast_months", flush=True)
    h2h_actuals = actuals[actuals["product_code"].isin(H2H_PANEL_SKUS)][
        ["product_code", "bu_code", "month_start", "actuals"]
    ].copy()
    mkt = h2h_pull_marketing(list(H2H_PANEL_SKUS))
    stats_df = h2h_pull_stats(list(H2H_PANEL_SKUS))
    primary = h2h_build_primary_grid(mkt, stats_df, h2h_actuals)
    horizon = h2h_build_horizon_grid(mkt, stats_df, h2h_actuals)

    # Persist the same CSVs the standalone analysis emits, so the existing
    # data/ folder carries the head-to-head trace too.
    primary.to_csv(DATA_DIR / "h2h_primary_grid.csv", index=False)
    horizon.to_csv(DATA_DIR / "h2h_horizon_grid.csv", index=False)

    overall = _summarize_scorecard(h2h_scorecard(primary, "primary_56cell"))

    by_month_df = h2h_cohorted_scorecards(
        primary, "forecast_month",
        lambda k: pd.Timestamp(k).strftime("%Y-%m"),
    )
    by_month = []
    for _, row in by_month_df.iterrows():
        s = _summarize_scorecard(row.to_dict())
        s["label"] = row["cohort"]
        by_month.append(s)
    by_month_df.to_csv(DATA_DIR / "h2h_scorecard_by_forecast_month.csv", index=False)

    # WAPE-by-lead-time must be apples-to-apples: hold forecast_month constant
    # (= the month under investigation) so each horizon bar refers to the SAME
    # target month at different snapshot lead times. Aggregating across all
    # forecast_months without this filter is a Simpson-style compositional
    # confound — h=3 mechanically contains ONLY the investigation month, while
    # h=0 contains every month, so any cross-month WAPE gradient shows up as a
    # spurious horizon effect.
    horizon_fm = horizon[horizon["forecast_month"] == H2H_TRAJ_FM].copy()
    by_horizon_df = h2h_cohorted_scorecards(
        horizon_fm, "horizon_months",
        lambda k: int(k),
    )
    by_horizon = []
    for _, row in by_horizon_df.iterrows():
        s = _summarize_scorecard(row.to_dict())
        s["horizon"] = int(row["cohort"])
        by_horizon.append(s)
    by_horizon_df.to_csv(DATA_DIR / "h2h_scorecard_by_horizon.csv", index=False)
    investigation_fm_label = H2H_TRAJ_FM.strftime("%B %Y")

    # Per-SKU bias direction (sign of cumulative forecast - actual).
    pg = primary.dropna(subset=["actual_units", "marketing_qty", "stats_qty"]).copy()
    bias = (
        pg.groupby("product_code", as_index=False)
        .agg(mkt_bias=("marketing_err", "sum"),
             stats_bias=("stats_err", "sum"),
             actual_sum=("actual_units", "sum"))
    )
    def _dir(v):
        if v > 0: return "over"
        if v < 0: return "under"
        return "flat"
    bias["mkt_dir"] = bias["mkt_bias"].apply(_dir)
    bias["stats_dir"] = bias["stats_bias"].apply(_dir)
    bias.to_csv(DATA_DIR / "h2h_bias_direction_by_sku.csv", index=False)

    bias_direction = {
        "mkt_over": int((bias["mkt_dir"] == "over").sum()),
        "mkt_under": int((bias["mkt_dir"] == "under").sum()),
        "stats_over": int((bias["stats_dir"] == "over").sum()),
        "stats_under": int((bias["stats_dir"] == "under").sum()),
        "n_skus": int(len(bias)),
        "rows": [
            {
                "product_code": str(r["product_code"]),
                "mkt_bias": int(round(r["mkt_bias"])),
                "stats_bias": int(round(r["stats_bias"])),
                "mkt_dir": r["mkt_dir"],
                "stats_dir": r["stats_dir"],
            }
            for _, r in bias.iterrows()
        ],
    }

    # Top SKU contributors to marketing absolute error.
    diag = h2h_diagnose_loser(primary)
    contrib_df = diag.get("marketing_sku_contribution")
    contrib_rows = []
    if contrib_df is not None and not contrib_df.empty:
        for _, r in contrib_df.head(6).iterrows():
            contrib_rows.append({
                "product_code": str(r["product_code"]),
                "abs_err_sum": int(round(r["abs_err_sum"])),
                "actual_sum": int(round(r["actual_sum"])),
                "wape_pct": round(float(r["wape"]) * 100, 1),
                "bias_units": int(round(r["bias_units"])),
                "share_pct": round(float(r["share_of_total_abs_err"]) * 100, 1),
            })
        contrib_df.to_csv(DATA_DIR / "h2h_marketing_top_contributors.csv", index=False)

    # FOCAL_MONTH trajectory across snapshot cycles for the three pattern SKUs.
    fm_label = FOCAL_MONTH.strftime("%b")
    trajectories = {}
    for sku in H2H_TRAJ_SKUS:
        sub = horizon[(horizon["product_code"] == sku)
                      & (horizon["forecast_month"] == FOCAL_MONTH)].copy()
        sub = sub.sort_values("snapshot_month")
        actual_val = None
        if not sub.empty and pd.notna(sub.iloc[0]["actual_units"]):
            actual_val = int(round(float(sub.iloc[0]["actual_units"])))
        pts = []
        for _, r in sub.iterrows():
            pts.append({
                "snap": pd.Timestamp(r["snapshot_month"]).strftime("%b"),
                "mkt": (None if pd.isna(r["marketing_qty"])
                        else int(round(float(r["marketing_qty"])))),
                "stats": (None if pd.isna(r["stats_qty"])
                          else int(round(float(r["stats_qty"])))),
            })
        trajectories[sku] = {
            "forecast_month": FOCAL_MONTH.strftime("%Y-%m"),
            "actual": actual_val,
            "snapshots": pts,
            "pattern_note": _traj_note(pts, actual_val, fm_label),
        }

    payload = {
        "overall": overall,
        "by_month": by_month,
        "by_horizon": by_horizon,
        "investigation_fm_label": investigation_fm_label,
        "investigation_fm_month": H2H_TRAJ_FM.strftime("%B"),
        "bias_direction": bias_direction,
        "top_contributors": contrib_rows,
        "trajectories": trajectories,
        "panel_skus": list(H2H_PANEL_SKUS),
        "loser": diag.get("loser"),
        "wape_gap_pp": round(abs(overall["mkt_wape_pct"] - overall["stats_wape_pct"]), 1),
    }
    print(f"  overall: mkt_wape={overall['mkt_wape_pct']}% stats_wape={overall['stats_wape_pct']}% "
          f"loser={payload['loser']} bias_dir={bias_direction['mkt_over']}/{bias_direction['mkt_under']} "
          f"vs {bias_direction['stats_over']}/{bias_direction['stats_under']}")
    return payload, primary, horizon


# ---------------------------------------------------------------------------
# SKU 626 QUARTERLY (Mar-May) SERIES
# ---------------------------------------------------------------------------

def build_q626_quarterly(primary: pd.DataFrame, horizon: pd.DataFrame) -> dict:
    """SKU 626 cumulative Mar-May series, sourced from the head-to-head grids.

    Using the same primary/horizon grids that drive the head-to-head section
    guarantees the headline cumulative numbers and that section agree. For each
    target month the primary grid already holds the committed stats forecast
    (latest run <= month) and committed marketing forecast (latest snapshot <=
    month) alongside the actual.

    Returns:
      monthly      one row per target month with both forecasts + signed errors
      cum          cumulative actual / stats / marketing + misses, WAPE, bias,
                   and months-over-forecast counts (the consistency headline)
      trajectories per-target-month snapshot ladder for Chart A (4-up small
                   multiples), continuity-correct (snapshot_month <= month)
    """
    p = primary[(primary["product_code"] == PRIMARY_PRODUCT)
                & (primary["forecast_month"].isin(INVESTIGATION_MONTHS))].copy()
    p = p.sort_values("forecast_month")

    def _dir(v):
        if v is None or pd.isna(v):
            return "none"
        return "over" if v > 0 else ("under" if v < 0 else "flat")

    monthly = []
    for _, r in p.iterrows():
        actual = None if pd.isna(r["actual_units"]) else float(r["actual_units"])
        stats = None if pd.isna(r["stats_qty"]) else float(r["stats_qty"])
        mkt = None if pd.isna(r["marketing_qty"]) else float(r["marketing_qty"])
        stats_err = (stats - actual) if (stats is not None and actual is not None) else None
        mkt_err = (mkt - actual) if (mkt is not None and actual is not None) else None
        monthly.append({
            "month": pd.Timestamp(r["forecast_month"]).strftime("%Y-%m-%d"),
            "actual": None if actual is None else int(round(actual)),
            "stats": None if stats is None else int(round(stats)),
            "marketing": None if mkt is None else int(round(mkt)),
            "stats_err": None if stats_err is None else int(round(stats_err)),
            "mkt_err": None if mkt_err is None else int(round(mkt_err)),
            "stats_dir": _dir(stats_err),
            "mkt_dir": _dir(mkt_err),
        })

    full = p.dropna(subset=["actual_units", "stats_qty", "marketing_qty"])
    sum_actual = float(full["actual_units"].sum())
    sum_stats = float(full["stats_qty"].sum())
    sum_mkt = float(full["marketing_qty"].sum())
    stats_abs = float((full["stats_qty"] - full["actual_units"]).abs().sum())
    mkt_abs = float((full["marketing_qty"] - full["actual_units"]).abs().sum())

    def _pct(num, den):
        return round(num / den * 100, 1) if den else None

    cum = {
        "actual": int(round(sum_actual)),
        "stats": int(round(sum_stats)),
        "marketing": int(round(sum_mkt)),
        "stats_miss": int(round(sum_stats - sum_actual)),
        "mkt_miss": int(round(sum_mkt - sum_actual)),
        "stats_wape_pct": _pct(stats_abs, sum_actual),
        "mkt_wape_pct": _pct(mkt_abs, sum_actual),
        "stats_signed_pct": _pct(sum_stats - sum_actual, sum_actual),
        "mkt_signed_pct": _pct(sum_mkt - sum_actual, sum_actual),
        "stats_months_over": int(sum(1 for m in monthly if m["stats_dir"] == "over")),
        "mkt_months_over": int(sum(1 for m in monthly if m["mkt_dir"] == "over")),
        "n_months": int(len(monthly)),
    }

    # Chart A: per-target-month snapshot ladder for 626 (both forecasters).
    trajectories = {}
    for fm in INVESTIGATION_MONTHS:
        sub = horizon[(horizon["product_code"] == PRIMARY_PRODUCT)
                      & (horizon["forecast_month"] == fm)].copy()
        sub = sub.sort_values("snapshot_month")
        actual_val = None
        if not sub.empty and pd.notna(sub.iloc[0]["actual_units"]):
            actual_val = int(round(float(sub.iloc[0]["actual_units"])))
        pts = []
        for _, r in sub.iterrows():
            pts.append({
                "snap": pd.Timestamp(r["snapshot_month"]).strftime("%b"),
                "mkt": (None if pd.isna(r["marketing_qty"])
                        else int(round(float(r["marketing_qty"])))),
                "stats": (None if pd.isna(r["stats_qty"])
                          else int(round(float(r["stats_qty"])))),
            })
        trajectories[fm.strftime("%Y-%m-%d")] = {
            "label": fm.strftime("%b %Y"),
            "actual": actual_val,
            "snapshots": pts,
        }

    pd.DataFrame(monthly).to_csv(DATA_DIR / "sku626_quarterly_monthly.csv", index=False)
    print("\nSKU 626 quarterly Mar-May series:")
    print(pd.DataFrame(monthly).to_string(index=False))
    print(f"  cumulative: actual={cum['actual']} stats={cum['stats']} (+{cum['stats_signed_pct']}%, "
          f"WAPE {cum['stats_wape_pct']}%) marketing={cum['marketing']} (+{cum['mkt_signed_pct']}%, "
          f"WAPE {cum['mkt_wape_pct']}%); months over: mkt {cum['mkt_months_over']}/{cum['n_months']}, "
          f"stats {cum['stats_months_over']}/{cum['n_months']}")

    return {"monthly": monthly, "cum": cum, "trajectories": trajectories}


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    print("== Pulling August's portfolio (Medical Tables) ==", flush=True)
    portfolio = pull_august_portfolio()
    products = portfolio["product_code"].tolist()
    print(f"  {len(products)} SKUs", flush=True)
    portfolio.to_csv(DATA_DIR / "august_portfolio.csv", index=False)

    print("== Actuals + bookings history ==", flush=True)
    actuals = pull_actuals(products)
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    actuals["bookings"] = pd.to_numeric(actuals["bookings"])
    actuals.to_csv(DATA_DIR / "actuals_bookings.csv", index=False)

    print("== Published stats forecast per month (production runs only) ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "sku626_published_stats.csv", index=False)
    print(stats_pub.to_string(index=False))

    print("== Marketing snapshot history ==", flush=True)
    mkt_hist = pull_marketing_history_2026(products)
    mkt_hist["forecast_quantity"] = pd.to_numeric(mkt_hist["forecast_quantity"])
    mkt_hist["forecast_dollars"] = pd.to_numeric(mkt_hist["forecast_dollars"])
    mkt_hist["forecast_month"] = pd.to_datetime(mkt_hist["forecast_month"])
    mkt_hist["snapshot_month"] = pd.to_datetime(mkt_hist["snapshot_month"])
    mkt_hist.to_csv(DATA_DIR / "marketing_history.csv", index=False)

    print("== SF summary features for SKU 626 ==", flush=True)
    sf = pull_sf_summary()
    sf.to_csv(DATA_DIR / "sf_summary_626.csv", index=False)

    # ---- Canonical SKU-626 monthly table ----
    sku626_act = actuals[actuals["product_code"] == PRIMARY_PRODUCT].copy()
    sku626_act["month_start"] = pd.to_datetime(sku626_act["month_start"])

    mkt_hist_primary = mkt_hist[mkt_hist["product_code_raw"] == f"PROD_{PRIMARY_PRODUCT}"].copy()
    mkt_hist_primary = mkt_hist_primary.rename(columns={"forecast_quantity": "marketing_qty"})
    mkt_latest = (
        mkt_hist_primary.sort_values("snapshot_month")
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "marketing_qty", "snapshot_month"]]
    )

    canonical = sku626_act.merge(
        mkt_latest, left_on="month_start", right_on="forecast_month", how="left"
    ).drop(columns=["forecast_month"])
    canonical = canonical.merge(
        stats_pub[["forecast_month", "stats_published"]].rename(
            columns={"forecast_month": "month_start", "stats_published": "stats_qty"}
        ),
        on="month_start", how="left"
    )
    canonical.to_csv(DATA_DIR / "sku626_canonical.csv", index=False)
    print("\nCanonical SKU 626 series:")
    print(canonical[["month_start", "actuals", "stats_qty", "marketing_qty"]].to_string(index=False))

    raw_map = {p: f"PROD_{p}" for p in products}
    raw_map["103/203"] = "103/203 TREATMENT TABLES"

    # ---- Cross-section x time grid: 14 SKUs x Mar-May 2026.
    # For each (SKU, forecast_month) cell, marketing's committed forecast = the
    # latest snapshot whose snapshot_month <= forecast_month (the value marketing
    # locked for that month in its final cycle). This grid drives both the
    # per-month portfolio over/under counts and the per-SKU cumulative comparison.
    grid_months = list(INVESTIGATION_MONTHS)
    # 103/203 is in dim_product but marketing's production spreadsheet has not
    # been actively forecasting it; exclude it so the grid is the 14 SKUs
    # marketing actively forecasts (matches the head-to-head panel).
    grid_products = [p for p in products if p != "103/203"]
    grid_rows = []
    for prod in grid_products:
        raw = raw_map.get(prod, f"PROD_{prod}")
        sku_hist = mkt_hist[mkt_hist["product_code_raw"] == raw]
        for fm in grid_months:
            eligible = sku_hist[
                (sku_hist["forecast_month"] == fm) & (sku_hist["snapshot_month"] <= fm)
            ]
            if eligible.empty:
                grid_rows.append({
                    "product_code": prod, "forecast_month": fm,
                    "marketing_qty": None, "snapshot_used": pd.NaT,
                })
                continue
            latest = eligible.sort_values("snapshot_month").iloc[-1]
            grid_rows.append({
                "product_code": prod, "forecast_month": fm,
                "marketing_qty": float(latest["forecast_quantity"]),
                "snapshot_used": pd.Timestamp(latest["snapshot_month"]),
            })
    portfolio_grid = pd.DataFrame(grid_rows)

    # actuals.month_start arrives as datetime.date from pyodbc; portfolio_grid
    # uses pd.Timestamp. Normalize before joining.
    act_for_grid = actuals[["product_code", "month_start", "actuals"]].copy()
    act_for_grid["forecast_month"] = pd.to_datetime(act_for_grid["month_start"])
    act_for_grid = act_for_grid[act_for_grid["forecast_month"].isin(grid_months)]
    act_for_grid = act_for_grid[["product_code", "forecast_month", "actuals"]].rename(
        columns={"actuals": "actual_units"}
    )
    portfolio_grid = portfolio_grid.merge(
        act_for_grid, on=["product_code", "forecast_month"], how="left"
    )
    portfolio_grid["err"] = portfolio_grid["marketing_qty"] - portfolio_grid["actual_units"]
    portfolio_grid["err_pct"] = (
        portfolio_grid["err"] / portfolio_grid["actual_units"] * 100
    ).where(portfolio_grid["actual_units"] > 0)

    def _direction(row):
        if pd.isna(row["marketing_qty"]) or pd.isna(row["actual_units"]):
            return "none"
        if row["err"] > 0:
            return "over"
        if row["err"] < 0:
            return "under"
        return "flat"

    portfolio_grid["direction"] = portfolio_grid.apply(_direction, axis=1)
    portfolio_grid = portfolio_grid.sort_values(
        ["forecast_month", "product_code"]
    ).reset_index(drop=True)
    portfolio_grid.to_csv(DATA_DIR / "sku_med_tables_portfolio_grid.csv", index=False)

    print("\nMed Tables portfolio cross-section x time (Mar-May 2026):")
    month_summary = (
        portfolio_grid.groupby("forecast_month")["direction"]
        .value_counts().unstack(fill_value=0)
        .reindex(columns=["over", "under", "flat", "none"], fill_value=0)
    )
    print(month_summary.to_string())

    # ---- Per-SKU CUMULATIVE comparison across Mar-May (sum of committed
    # marketing vs sum of actual). This is the "whole quarter of revenue
    # missed" framing for the portfolio bar chart and KPI cards. ----
    port_cmp = (
        portfolio_grid.dropna(subset=["actual_units"])
        .groupby("product_code", as_index=False)
        .agg(cum_actual=("actual_units", "sum"),
             cum_marketing=("marketing_qty", "sum"))
    )
    port_cmp["err"] = port_cmp["cum_marketing"] - port_cmp["cum_actual"]
    port_cmp["err_pct"] = (port_cmp["err"] / port_cmp["cum_actual"] * 100).where(port_cmp["cum_actual"] > 0)
    port_cmp = port_cmp.sort_values("cum_actual", ascending=False)
    port_cmp.to_csv(DATA_DIR / "august_portfolio_cumulative_marketing_vs_actual.csv", index=False)

    port_total_actual = port_cmp["cum_actual"].sum()
    port_total_mkt = port_cmp["cum_marketing"].sum()
    port_wape = port_cmp["err"].abs().sum() / port_total_actual if port_total_actual else None
    port_signed = (port_total_mkt - port_total_actual) / port_total_actual if port_total_actual else None
    n_over = int((port_cmp["err"] > 0).sum())
    n_under = int((port_cmp["err"] < 0).sum())
    print("\nMed Tables portfolio -- cumulative Mar-May marketing vs actual:")
    print(port_cmp[["product_code", "cum_actual", "cum_marketing", "err", "err_pct"]].to_string(index=False))
    print(f"  totals: actual={port_total_actual:.0f} marketing={port_total_mkt:.0f} "
          f"err=+{port_total_mkt - port_total_actual:.0f} signed={port_signed*100:+.1f}% WAPE={port_wape*100:.1f}%")

    # ---- Head-to-head: marketing vs stats, Med Tables Jan-May 2026 panel ----
    print("\n== Head-to-head: marketing vs stats on the Med Tables panel ==", flush=True)
    head_to_head_payload, h2h_primary, h2h_horizon = build_head_to_head_payload(actuals)

    # ---- SKU 626 quarterly series (single source of truth = the H2H primary
    # grid, so the headline numbers and the head-to-head section agree). For
    # each target month: actual, stats' committed forecast (latest run <= month),
    # marketing's committed forecast (latest snapshot <= month). ----
    q626 = build_q626_quarterly(h2h_primary, h2h_horizon)

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, sf, port_cmp,
                      port_total_actual, port_total_mkt, port_wape, port_signed,
                      n_over, n_under, portfolio_grid,
                      head_to_head_payload, q626)
    out_html = DIAG_DIR / "626_d100_trailing3mo_investigation.html"
    out_html.write_text(html, encoding="utf-8")
    print(f"  wrote {out_html}  ({out_html.stat().st_size // 1024} KB)")


# ---------------------------------------------------------------------------
# HTML / JS RENDERING
# ---------------------------------------------------------------------------

def jsonify(df: pd.DataFrame, cols: list[str] | None = None) -> str:
    if df is None or df.empty:
        return "[]"
    out = df.copy()
    if cols:
        out = out[cols]
    for c in out.select_dtypes(include=["datetime64[ns]"]).columns:
        out[c] = out[c].dt.strftime("%Y-%m-%d")
    for c in out.columns:
        if out[c].dtype == "object":
            try:
                conv = pd.to_datetime(out[c])
                out[c] = conv.dt.strftime("%Y-%m-%d")
            except Exception:
                pass
    return out.to_json(orient="records", default_handler=str)


def build_html(canonical, sf, port_cmp,
               port_total_actual, port_total_mkt, port_wape, port_signed,
               n_over, n_under, portfolio_grid,
               head_to_head_payload, q626) -> str:
    can = canonical.copy()
    can["month_start"] = pd.to_datetime(can["month_start"])
    can = can.sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "stats_qty", "marketing_qty", "bookings"]].copy()
    can_json = jsonify(can_for_chart)

    sfd = sf.copy()
    if not sfd.empty:
        sfd["month_start"] = pd.to_datetime(sfd["month_start"])
        for c in ["Open_Opportunities", "New_Opportunities",
                  "Pct_Open_Not_Modified_90_Days", "Median_Months_Since_Last_Activity"]:
            sfd[c] = pd.to_numeric(sfd[c], errors="coerce")
        sf_json = jsonify(sfd[["month_start", "Open_Opportunities", "New_Opportunities",
                                "Pct_Open_Not_Modified_90_Days",
                                "Median_Months_Since_Last_Activity"]])
    else:
        sf_json = "[]"

    # Forward-pipeline view per snapshot. For each snapshot in the window,
    # keep only the 4 close months immediately ahead (matching the user's
    # framing: "Jan snapshot should show Mar-May"). Powers chSfPipelineVol.
    sf_fwd = pull_sf_pipeline_forward()
    pipeline_fwd = []
    if not sf_fwd.empty:
        sf_fwd["snapshot_month"] = pd.to_datetime(sf_fwd["snapshot_month"])
        sf_fwd["close_month"]    = pd.to_datetime(sf_fwd["close_month"])
        sf_fwd["sum_factored_quantity"] = pd.to_numeric(
            sf_fwd["sum_factored_quantity"], errors="coerce").round(1)
        FORWARD_WINDOW = 4
        for snap, grp in sf_fwd.groupby("snapshot_month", sort=True):
            window_end = (snap + pd.DateOffset(months=FORWARD_WINDOW)).replace(day=1)
            in_window = grp[(grp["close_month"] > snap) & (grp["close_month"] <= window_end)]
            in_window = in_window.sort_values("close_month").head(FORWARD_WINDOW)
            pipeline_fwd.append({
                "snapshot_month": snap.strftime("%Y-%m-%d"),
                "points": [
                    {"close_month": r["close_month"].strftime("%Y-%m-%d"),
                     "factored_qty": float(r["sum_factored_quantity"])}
                    for _, r in in_window.iterrows()
                ],
            })
    pipeline_fwd_json = json.dumps(pipeline_fwd)

    # Actuals overlay — units shipped by close month, for months we know about.
    # Reuse the canonical series the rest of the report already pulls.
    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01")]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    port = port_cmp.copy().dropna(subset=["cum_marketing"])
    for c in ["cum_actual", "cum_marketing", "err"]:
        port[c] = pd.to_numeric(port[c], errors="coerce").round(0)
    port["err_pct"] = pd.to_numeric(port["err_pct"], errors="coerce").round(0)
    port = port.sort_values("cum_actual", ascending=False)
    port_json = jsonify(port[["product_code", "cum_actual", "cum_marketing", "err", "err_pct"]])

    # ---- Headline KPI quartet: SKU 626 CUMULATIVE Mar-May. The divergence
    # (marketing over, stats close) is the headline, not the consistency. The
    # dollar conversion below is for ranking context only; the report stays
    # units-denominated. STD_PRICE = 626 standard price from the trailing-3mo
    # revenue workbook (dim_product carries no price column in this frozen copy;
    # cross-checked vs forecast_revenue_accuracy_by_sku_quarter_dollar_units).
    STD_PRICE = 7292.98
    c = q626["cum"]
    mkt_over_m = round((c["marketing"] - c["actual"]) * STD_PRICE / 1e6, 1)
    stats_signed_m = round((c["stats"] - c["actual"]) * STD_PRICE / 1e6, 1)
    kpi = {
        "actual": c["actual"],
        "stats": c["stats"],
        "stats_pct": c["stats_signed_pct"],
        "stats_wape_pct": c["stats_wape_pct"],
        "marketing": c["marketing"],
        "marketing_pct": c["mkt_signed_pct"],
        "marketing_wape_pct": c["mkt_wape_pct"],
        "stats_miss": c["stats_miss"],
        "mkt_miss": c["mkt_miss"],
        "mkt_months_over": c["mkt_months_over"],
        "stats_months_over": c["stats_months_over"],
        "n_months": c["n_months"],
        "dollar_over_m": mkt_over_m,        # marketing over-commitment, $M
        "stats_dollar_m": stats_signed_m,   # stats signed $ error, $M
        "port_actual": int(round(port_total_actual)),
        "port_marketing": int(round(port_total_mkt)),
        "port_signed_pct": round(port_signed * 100, 1),
        "port_wape_pct": round(port_wape * 100, 1),
        "n_over": n_over,
        "n_under": n_under,
    }
    kpi_json = json.dumps(kpi)

    # q626 drives Chart A (per-month trajectories), Chart B (cumulative running
    # total, derived in JS), Chart C (per-month bias), the per-month table, and
    # the key-finding banner.
    q626_json = json.dumps(q626, default=str)

    # ---- Timeline events: one beat per target month Mar->May. Each month was
    # set in its own final cycle. The per-month summary ("marketing over, stats
    # close" vs "both over") is generated from the realized errors, so it tracks
    # 626's marketing-high / stats-flat divergence rather than asserting it.
    # Cadence rule: name cycles by month, never an intra-month date. ----
    prior_name = {"2026-03-01": "February", "2026-04-01": "March",
                  "2026-05-01": "April"}
    events = []
    for m in q626["monthly"]:
        iso = m["month"]
        ts = pd.Timestamp(iso)
        mname = ts.strftime("%B")
        prior = prior_name.get(iso, (ts - pd.DateOffset(months=1)).strftime("%B"))
        actual = m["actual"]; stats = m["stats"]; mkt = m["marketing"]
        se = m["stats_err"]; me = m["mkt_err"]
        def _word(e):
            return "over" if e > 0 else ("under" if e < 0 else "on")
        if me is not None and se is not None:
            if _word(me) == _word(se):
                summ = f"both ran {_word(me)}"
            else:
                summ = f"marketing {_word(me)}, stats {_word(se)}"
        else:
            summ = ""
        bits = [f"{mname} was locked in the {prior} cycle"]
        if mkt is not None:
            bits.append(f"marketing committed {mkt}")
        if stats is not None:
            bits.append(f"stats published {stats}")
        if actual is not None:
            tail = f"actual landed {actual}"
            if summ:
                tail += f" ({summ})"
            bits.append(tail)
        kind = "marketing" if (me is not None and me > 0) else (
            "stats" if (me is not None and me < 0) else "actual")
        events.append({
            "month": ts.strftime("%Y-%m"),
            "kind": kind,
            "label": "; ".join(bits) + ".",
        })
    events_json = json.dumps(events)

    # ---- Portfolio cross-section x time payload: 14 SKUs x Mar-May 2026.
    # Powers the per-month over/under subsection inside #portfolio. ----
    pg = portfolio_grid.copy()
    pg["forecast_month_iso"] = pg["forecast_month"].dt.strftime("%Y-%m-%d")
    pg["marketing_qty_r"] = pd.to_numeric(pg["marketing_qty"]).round(0)
    pg["actual_units_r"]  = pd.to_numeric(pg["actual_units"]).round(0)
    pg["err_pct_r"]       = pd.to_numeric(pg["err_pct"]).round(1)
    pg_out = pg[["product_code", "forecast_month_iso", "marketing_qty_r",
                 "actual_units_r", "err_pct_r", "direction"]].rename(
        columns={
            "forecast_month_iso": "forecast_month",
            "marketing_qty_r":   "marketing_qty",
            "actual_units_r":    "actual_units",
            "err_pct_r":         "err_pct",
        }
    )
    portfolio_grid_json = jsonify(pg_out)

    pg_counts = (
        pg.groupby(["forecast_month", "direction"]).size()
        .unstack(fill_value=0)
        .reindex(columns=["over", "under", "flat", "none"], fill_value=0)
        .reset_index()
    )
    pg_counts["forecast_month"] = pg_counts["forecast_month"].dt.strftime("%Y-%m-%d")

    n_cells_total = int(len(pg))
    n_over_total  = int((pg["direction"] == "over").sum())
    n_under_total = int((pg["direction"] == "under").sum())
    n_none_total  = int((pg["direction"] == "none").sum())
    portfolio_size = int(pg["product_code"].nunique())
    portfolio_midpoint = portfolio_size / 2 if portfolio_size else 7
    months_majority_over = int(((pg_counts["over"] > pg_counts["under"])
                                & (pg_counts["over"] > portfolio_midpoint)).sum())
    worst_idx = pg_counts["over"].idxmax()
    worst_month_iso = pg_counts.loc[worst_idx, "forecast_month"]
    worst_month_over = int(pg_counts.loc[worst_idx, "over"])

    portfolio_grid_kpis = {
        "n_cells_total": n_cells_total,
        "n_over_total": n_over_total,
        "n_under_total": n_under_total,
        "n_none_total": n_none_total,
        "months_majority_over": months_majority_over,
        "n_months": int(len(pg_counts)),
        "portfolio_size": portfolio_size,
        "portfolio_midpoint": portfolio_midpoint,
        "worst_month": worst_month_iso,
        "worst_month_over": worst_month_over,
        "by_month": pg_counts.to_dict(orient="records"),
    }
    portfolio_grid_kpis_json = json.dumps(portfolio_grid_kpis)

    head_to_head_json = json.dumps(head_to_head_payload, default=str)

    generated_date = datetime.now().strftime("%Y-%m-%d")

    return HTML_TEMPLATE.format(
        can_json=can_json,
        sf_json=sf_json,
        pipeline_fwd_json=pipeline_fwd_json,
        actuals_fwd_json=actuals_fwd_json,
        port_json=port_json, kpi_json=kpi_json,
        q626_json=q626_json, events_json=events_json,
        portfolio_grid_json=portfolio_grid_json,
        portfolio_grid_kpis_json=portfolio_grid_kpis_json,
        head_to_head_json=head_to_head_json,
        generated_date=generated_date,
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - SKU 626 - Mar-May 2026 cumulative</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --navy: #0E2A47;
    --navy-deep: #0a1f36;
    --mm-blue: #236192;
    --sky: #4FB6E0;
    --sky-light: #8FD0EC;
    --coral: #DF4661;
    --plum: #8A1B61;
    --orange: #FF8200;
    --teal: #00A499;
    --teal-dark: #1F9D8E;
    --gold: #F2A93B;
    --ink: #1a2230;
    --muted: #5b6b80;
    --line: #e3e8ef;
    --bg: #f5f8fb;
    --card: #ffffff;
    --good: #00A499;
    --bad: #DF4661;
    /* Legacy aliases so inline var() references in the body keep resolving */
    --mm-light-blue: var(--sky);
    --mm-orange: var(--orange);
    --shadow-sm: 0 1px 2px rgba(14,42,71,.06), 0 1px 3px rgba(14,42,71,.04);
    --shadow-md: 0 4px 12px rgba(14,42,71,.08), 0 2px 4px rgba(14,42,71,.05);
    --shadow-lg: 0 14px 40px rgba(14,42,71,.12), 0 4px 12px rgba(14,42,71,.06);
  }}
  * {{ box-sizing: border-box; }}
  html {{ scroll-behavior: smooth; }}
  html, body {{ margin: 0; padding: 0; }}
  body {{
    font-family: 'Century Gothic', 'Apple Gothic', 'AppleGothic', 'URW Gothic', 'Avant Garde', 'Segoe UI', Arial, sans-serif;
    background:
      radial-gradient(1200px 600px at 90% -10%, rgba(79,182,224,.18), transparent 60%),
      radial-gradient(900px 500px at -10% 110%, rgba(0,164,153,.12), transparent 60%),
      var(--bg);
    color: var(--ink);
    -webkit-font-smoothing: antialiased;
    line-height: 1.48;
    min-height: 100vh;
  }}
  .container {{ max-width: 1180px; margin: 0 auto; padding: 32px 24px 64px; }}

  /* HERO HEADER */
  .header {{
    background: linear-gradient(135deg, var(--navy) 0%, var(--navy-deep) 100%);
    color: #fff;
    border-radius: 18px;
    padding: 32px 36px;
    position: relative;
    overflow: hidden;
    box-shadow: var(--shadow-lg);
  }}
  .header::before {{
    content: '';
    position: absolute; inset: 0;
    background:
      radial-gradient(400px 200px at 100% 0%, rgba(79,182,224,.25), transparent 70%),
      radial-gradient(300px 200px at 0% 100%, rgba(223,70,97,.15), transparent 70%);
    pointer-events: none;
  }}
  .header-row {{ display: flex; align-items: center; justify-content: space-between; gap: 24px; position: relative; z-index: 1; flex-wrap: wrap; }}
  .brand {{ display: flex; align-items: center; gap: 14px; position: relative; z-index: 1; }}
  .logo {{
    width: 44px; height: 44px;
    background: linear-gradient(135deg, var(--coral), #b51b32);
    border-radius: 10px;
    display: grid; place-items: center;
    font-weight: 900; font-size: 22px;
    box-shadow: 0 4px 14px rgba(223,70,97,.4);
  }}
  .brand-text {{ line-height: 1.15; }}
  .brand-text .name, .wordmark {{ font-weight: 700; font-size: 18px; letter-spacing: .5px; text-transform: lowercase; }}
  .brand-text .sub {{ font-size: 12px; opacity: .75; letter-spacing: 1.4px; text-transform: uppercase; }}
  .wordmark::after {{ display: none; }}
  .header h1, h1 {{
    font-size: clamp(28px, 4vw, 40px);
    font-weight: 700;
    margin: 14px 0 4px;
    letter-spacing: -.5px;
    line-height: 1.1;
    position: relative; z-index: 1;
  }}
  .header h1 .accent, h1 .accent {{ color: var(--sky-light); display: block; font-weight: 400; font-size: 1em; margin-top: 2px; }}
  .meta {{
    font-size: 13px; color: rgba(255,255,255,.72);
    margin-top: 12px;
    display: flex; gap: 18px; flex-wrap: wrap;
    position: relative; z-index: 1;
  }}
  .meta span strong, .meta strong {{ color: #fff; font-weight: 600; }}
  .pill {{
    background: linear-gradient(135deg, #6b1d4e, var(--plum));
    color: #fff;
    padding: 12px 18px;
    border-radius: 12px;
    font-weight: 700;
    font-size: 14px;
    display: flex; align-items: center; gap: 10px;
    box-shadow: 0 4px 14px rgba(138,27,97,.35);
  }}
  .pill .icon {{ font-size: 18px; }}

  /* NAV */
  nav {{
    position: sticky; top: 0; z-index: 10;
    display: flex; flex-wrap: wrap; gap: 6px;
    background: rgba(245,248,251,.86); backdrop-filter: blur(10px);
    padding: 10px; margin: 18px 0 0;
    border: 1px solid rgba(227,232,239,.85);
    border-radius: 14px;
    box-shadow: var(--shadow-sm);
  }}
  nav a {{
    color: var(--muted); text-decoration: none;
    padding: 8px 12px; border-radius: 9px;
    font-size: 12px; font-weight: 700; letter-spacing: .2px;
    transition: all .2s ease;
  }}
  nav a:hover, nav a.active {{ background: #fff; color: var(--navy); box-shadow: 0 1px 3px rgba(0,0,0,.08); }}

  /* EXEC SUMMARY / BIG PICTURE */
  .big-picture {{
    background: var(--card);
    border-radius: 14px;
    padding: 22px 28px;
    margin-top: 22px;
    display: flex; gap: 22px; align-items: center;
    border-left: 5px solid var(--sky);
    box-shadow: var(--shadow-md);
  }}
  .big-picture .icon-box {{
    width: 56px; height: 56px;
    background: linear-gradient(135deg, var(--sky), var(--teal));
    border-radius: 14px;
    display: grid; place-items: center;
    color: #fff;
    flex-shrink: 0;
    box-shadow: 0 4px 14px rgba(79,182,224,.35);
  }}
  .big-picture h3 {{ margin: 0 0 4px; color: var(--navy); font-size: 14px; letter-spacing: 2px; text-transform: uppercase; font-weight: 700; }}
  .big-picture p {{ margin: 0; color: var(--muted); font-size: 15px; line-height: 1.55; }}

  section {{ margin-top: 24px; }}
  .panel, .card {{
    background: var(--card);
    border-radius: 14px;
    padding: 26px;
    box-shadow: var(--shadow-md);
    border: 1px solid rgba(227,232,239,.9);
    position: relative;
    overflow: hidden;
  }}
  .panel.accent {{ border-left: 5px solid var(--sky); }}
  .panel::before {{
    content: '';
    position: absolute;
    top: 0; left: 0; right: 0; height: 3px;
    background: linear-gradient(90deg, var(--sky), var(--teal), var(--orange));
    opacity: 0;
    transition: opacity .25s ease;
  }}
  .panel:hover::before {{ opacity: 1; }}
  .panel h2, .card-title {{
    font-size: 13px;
    font-weight: 700;
    color: var(--navy);
    letter-spacing: 1.8px;
    text-transform: uppercase;
    margin: 0 0 4px;
  }}
  .panel h3 {{
    color: var(--navy); font-size: 12px; font-weight: 700;
    text-transform: uppercase; letter-spacing: 1.4px; margin: 20px 0 10px;
  }}
  .panel p {{ font-size: 14px; color: var(--ink); margin: 8px 0; }}
  .panel p.small, .card-subtitle {{ font-size: 12px; color: var(--muted); margin: 0 0 18px; line-height: 1.5; }}

  .takeaway, .recommend, .warn, .insight {{
    border-radius: 10px;
    padding: 15px 17px;
    margin-top: 16px;
    display: block;
    font-size: 13.5px;
    line-height: 1.55;
  }}
  .takeaway {{
    background: linear-gradient(135deg, rgba(79,182,224,.08), rgba(0,164,153,.06));
    border-left: 3px solid var(--sky);
  }}
  .recommend {{
    background: linear-gradient(135deg, rgba(0,164,153,.09), rgba(79,182,224,.05));
    border-left: 3px solid var(--teal);
  }}
  .warn {{
    background: linear-gradient(135deg, rgba(223,70,97,.08), rgba(255,130,0,.04));
    border-left: 3px solid var(--coral);
  }}

  /* KPI GRID */
  .kpi-grid {{
    display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-top: 18px;
  }}
  .kpi {{
    background: var(--card);
    border-radius: 14px;
    padding: 22px 20px;
    box-shadow: var(--shadow-md);
    transition: transform .25s ease, box-shadow .25s ease, border-color .25s ease;
    cursor: default;
    position: relative;
    overflow: hidden;
    border: 1px solid rgba(227,232,239,.88);
    border-left: 0;
    --accent: var(--sky);
    --accent-bg: rgba(79,182,224,.10);
  }}
  .kpi.actual {{ --accent: var(--navy); --accent-bg: rgba(14,42,71,.08); }}
  .kpi.stats {{ --accent: var(--sky); --accent-bg: rgba(79,182,224,.11); }}
  .kpi.stats-rerun {{ --accent: var(--teal); --accent-bg: rgba(0,164,153,.11); }}
  .kpi.marketing {{ --accent: var(--orange); --accent-bg: rgba(255,130,0,.12); }}
  .kpi:hover {{ transform: translateY(-4px); box-shadow: var(--shadow-lg); }}
  .kpi::after {{
    content: '';
    position: absolute; bottom: 0; left: 0; right: 0; height: 3px;
    background: var(--accent, var(--sky));
    transform: scaleX(0); transform-origin: left;
    transition: transform .35s ease;
  }}
  .kpi:hover::after {{ transform: scaleX(1); }}
  .kpi-label {{
    font-size: 11px; font-weight: 700; color: var(--muted);
    text-transform: uppercase; letter-spacing: 1.5px;
    min-height: 28px;
    display: flex; align-items: center; gap: 10px;
  }}
  .kpi-label::before {{
    content: var(--kpi-icon, '\25CE');
    width: 34px; height: 34px; border-radius: 50%;
    display: inline-grid; place-items: center;
    background: var(--accent); color: #fff;
    font-size: 15px; letter-spacing: 0;
    flex-shrink: 0;
  }}
  .kpi.actual {{ --kpi-icon: '\2713'; }}
  .kpi.stats {{ --kpi-icon: '\25CE'; }}
  .kpi.marketing {{ --kpi-icon: '\2197'; }}
  .kpi.stats-rerun {{ --kpi-icon: '\25C6'; }}
  .kpi-value {{
    font-size: 38px; font-weight: 700; letter-spacing: -1.4px;
    color: var(--accent); line-height: 1; margin-top: 12px;
    font-variant-numeric: tabular-nums;
  }}
  .kpi-delta {{
    margin-top: 14px; font-size: 12px; font-weight: 700;
    display: inline-flex; align-items: center; gap: 8px;
    padding: 9px 11px; border-radius: 8px;
    background: var(--accent-bg); color: var(--accent);
  }}
  .kpi-delta.good {{ background: rgba(0,164,153,.12); color: var(--teal); }}
  .kpi-delta.bad {{ background: rgba(223,70,97,.11); color: var(--coral); }}
  .kpi-delta.warn {{ background: rgba(255,130,0,.14); color: var(--orange); }}

  .chart-wrap {{ position: relative; height: 340px; margin: 16px 0; }}
  .chart-wrap.tall {{ height: 470px; }}
  .chart-wrap.short {{ height: 285px; }}
  .h2h-traj-row {{
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px;
    margin: 12px 0 6px;
  }}
  .h2h-traj h4 {{ margin: 0 0 6px; font-size: 14px; color: var(--mm-blue); }}
  .h2h-traj .chart-wrap {{ height: 250px; margin: 8px 0; }}
  @media (max-width: 1100px) {{ .h2h-traj-row {{ grid-template-columns: 1fr; }} }}
  .traj-grid-4 {{
    display: grid; grid-template-columns: repeat(2, 1fr); gap: 18px; margin: 12px 0 6px;
  }}
  .traj-grid-4 .h2h-traj .chart-wrap {{ height: 230px; }}
  @media (max-width: 760px) {{ .traj-grid-4 {{ grid-template-columns: 1fr; }} }}
  .kpi-value .kpi-bias-row {{
    display: block; line-height: 1.15;
  }}
  .kpi-value .kpi-bias-stats {{
    font-size: 0.55em; font-weight: 500; color: var(--muted); margin-top: 4px;
  }}
  .legend-row {{
    display: flex; gap: 18px; flex-wrap: wrap; align-items: center;
    margin: 10px 0 4px; font-size: 12px; color: var(--muted);
  }}
  .legend-swatch {{ display: inline-block; width: 14px; height: 14px; border-radius: 3px; margin-right: 6px; vertical-align: middle; }}

  .toggle-row {{
    display: flex; gap: 6px; margin: 14px 0 8px;
    background: #eef2f7; padding: 4px; border-radius: 10px;
    width: fit-content;
  }}
  .toggle-btn {{
    background: transparent; border: 0; cursor: pointer;
    padding: 6px 14px;
    font-size: 12px; font-weight: 700;
    color: var(--muted);
    border-radius: 7px;
    font-family: inherit;
    transition: all .2s ease;
  }}
  .toggle-btn.active {{ background: #fff; color: var(--navy); box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  .toggle-btn:hover:not(.active) {{ color: var(--navy); }}

  table {{
    width: 100%; border-collapse: collapse; margin: 12px 0;
    font-size: 13px; font-variant-numeric: tabular-nums;
    overflow: hidden; border-radius: 10px;
  }}
  thead th {{
    background: #fafbfd; color: var(--muted); text-align: left;
    padding: 12px 14px; font-weight: 700; font-size: 11px;
    text-transform: uppercase; letter-spacing: 1px;
    border-bottom: 1px solid var(--line);
  }}
  tbody td {{ padding: 12px 14px; border-bottom: 1px solid var(--line); }}
  tbody tr {{ transition: background .15s ease; cursor: default; }}
  tbody tr:hover {{ background: rgba(79,182,224,.06); }}
  td.num, th.num {{ text-align: right; }}
  td.bad {{ color: var(--coral); font-weight: 700; }}
  td.good {{ color: var(--teal); font-weight: 700; }}

  details {{ margin: 12px 0; padding: 14px 16px; border: 1px solid var(--line); border-radius: 10px; background: #FAFCFD; }}
  summary {{ cursor: pointer; font-weight: 700; color: var(--navy); font-size: 13px; letter-spacing: .2px; }}
  ol, ul {{ line-height: 1.6; padding-left: 22px; }}
  li {{ margin: 6px 0; }}

  .footer {{
    margin-top: 28px;
    display: flex; justify-content: space-between; align-items: center;
    flex-wrap: wrap; gap: 12px;
    font-size: 11px; color: var(--muted);
  }}
  .footer-logo {{ display: flex; align-items: center; gap: 8px; font-weight: 700; color: var(--navy); }}
  .footer-logo-mark {{
    width: 24px; height: 24px; border-radius: 6px;
    background: linear-gradient(135deg, var(--coral), #b51b32);
    display: grid; place-items: center;
    color: #fff; font-weight: 900; font-size: 13px;
  }}

  @keyframes fadeUp {{ from {{ opacity: 0; transform: translateY(12px); }} to {{ opacity: 1; transform: translateY(0); }} }}
  .kpi {{ animation: fadeUp .6s ease both; }}
  .kpi:nth-child(1) {{ animation-delay: .05s; }}
  .kpi:nth-child(2) {{ animation-delay: .12s; }}
  .kpi:nth-child(3) {{ animation-delay: .19s; }}
  .kpi:nth-child(4) {{ animation-delay: .26s; }}
  .reveal {{ opacity: 0; transform: translateY(14px); transition: opacity .55s ease, transform .55s ease; }}
  .reveal.is-visible {{ opacity: 1; transform: translateY(0); }}

  /* KEY-FINDING coral banner (above headline) */
  .key-finding {{
    background: linear-gradient(135deg, rgba(223,70,97,.10), rgba(255,130,0,.05));
    border-left: 5px solid var(--coral);
    border-radius: 14px;
    padding: 18px 24px;
    margin-top: 22px;
    font-size: 14px; line-height: 1.55;
    color: var(--ink);
    box-shadow: var(--shadow-sm);
  }}
  .key-finding strong:first-child {{
    color: var(--coral);
    text-transform: uppercase;
    letter-spacing: 1.4px;
    font-size: 11px;
    display: inline-block;
    margin-right: 6px;
  }}

  /* WHY (3-beat) section */
  .beat-grid {{
    display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; margin-top: 16px;
  }}
  .beat {{
    background: #fff;
    border: 1px solid rgba(227,232,239,.85);
    border-radius: 12px;
    padding: 20px 18px;
    box-shadow: var(--shadow-sm);
    transition: transform .25s ease, box-shadow .25s ease;
    display: flex; flex-direction: column; gap: 6px;
    position: relative;
  }}
  .beat:hover {{ transform: translateY(-3px); box-shadow: var(--shadow-md); }}
  .beat-num {{
    width: 36px; height: 36px; border-radius: 50%;
    background: linear-gradient(135deg, var(--sky), var(--teal));
    color: #fff; display: grid; place-items: center;
    font-weight: 800; font-size: 16px;
    box-shadow: 0 3px 10px rgba(79,182,224,.35);
    margin-bottom: 4px;
  }}
  .beat h3 {{
    color: var(--navy); font-size: 13px; font-weight: 700;
    text-transform: uppercase; letter-spacing: 1.2px;
    margin: 4px 0 6px;
  }}
  .beat p {{ margin: 0 0 10px; font-size: 13.5px; color: var(--ink); line-height: 1.55; }}
  .beat-link {{
    color: var(--teal); text-decoration: none;
    font-weight: 700; font-size: 12px; letter-spacing: .3px;
    margin-top: auto;
    transition: color .15s ease;
  }}
  .beat-link:hover {{ color: var(--teal-dark); text-decoration: underline; }}

  /* TIMELINE widget */
  ol.timeline {{
    list-style: none; padding: 6px 0 0 14px; margin: 12px 0 0;
    position: relative;
  }}
  ol.timeline::before {{
    content: ''; position: absolute; left: 8px; top: 12px; bottom: 6px;
    width: 2px; background: linear-gradient(180deg, var(--sky), var(--teal));
    opacity: .35;
  }}
  ol.timeline li {{
    position: relative;
    margin: 0 0 14px 0;
    padding: 4px 0 4px 28px;
    font-size: 13.5px; line-height: 1.45;
    color: var(--ink);
  }}
  ol.timeline li::before {{
    content: '';
    position: absolute; left: -1px; top: 8px;
    width: 12px; height: 12px; border-radius: 50%;
    background: var(--muted);
    box-shadow: 0 0 0 3px var(--card);
  }}
  ol.timeline li.actual::before    {{ background: var(--mm-blue); }}
  ol.timeline li.stats::before     {{ background: var(--sky); }}
  ol.timeline li.marketing::before {{ background: var(--orange); }}
  ol.timeline li.inflection {{
    background: rgba(223,70,97,.07);
    border-radius: 8px;
    padding: 10px 12px 10px 28px;
    margin-left: -4px;
    border-left: 3px solid var(--coral);
  }}
  ol.timeline li.inflection::before {{
    background: var(--coral); width: 16px; height: 16px; top: 12px; left: -3px;
  }}
  ol.timeline li .tl-date {{
    display: inline-block;
    font-weight: 700; color: var(--muted);
    font-size: 11px; letter-spacing: 1px;
    text-transform: uppercase;
    margin-right: 8px;
    min-width: 64px;
  }}
  ol.timeline li.inflection .tl-date {{ color: var(--coral); }}

  /* TREND CONTEXT (demoted) */
  details#trend-context {{
    margin-top: 28px;
    background: var(--card);
    border: 1px solid rgba(227,232,239,.85);
    border-radius: 14px;
    padding: 0;
    box-shadow: var(--shadow-sm);
  }}
  details#trend-context > summary {{
    list-style: none;
    cursor: pointer;
    padding: 14px 20px;
    font-weight: 700; color: var(--navy);
    font-size: 13px;
    letter-spacing: 1.4px;
    text-transform: uppercase;
    display: flex; align-items: center; gap: 10px;
  }}
  details#trend-context > summary::-webkit-details-marker {{ display: none; }}
  details#trend-context > summary::before {{
    content: '▸';
    color: var(--sky);
    transition: transform .2s ease;
    display: inline-block;
  }}
  details#trend-context[open] > summary::before {{ transform: rotate(90deg); }}
  details#trend-context > .panel {{
    margin: 0 14px 14px 14px;
    box-shadow: none;
    border: 1px solid rgba(227,232,239,.6);
  }}

  @media (max-width: 980px) {{ .kpi-grid {{ grid-template-columns: repeat(2, 1fr) !important; }} .beat-grid {{ grid-template-columns: 1fr; }} }}
  @media (max-width: 900px) {{ .header {{ padding: 24px; }} .big-picture {{ align-items: flex-start; }} }}
  @media (max-width: 560px) {{
    .kpi-grid {{ grid-template-columns: 1fr !important; }}
    .container {{ padding: 16px 12px 32px; }}
    .header h1, h1 {{ font-size: 27px; }}
    .big-picture {{ flex-direction: column; padding: 20px; }}
    nav {{ position: relative; }}
  }}
</style>
</head>
<body>
<div class="container">

  <header class="header">
    <div class="header-row">
      <div>
        <div class="brand">
          <div class="logo">M</div>
          <div class="brand-text">
            <div class="name">midmark</div>
            <div class="sub">forecast investigation</div>
          </div>
        </div>
        <h1>Mar&ndash;May 2026 cumulative forecast investigation
          <span class="accent">SKU 626 - Medical procedure table - a marketing-driven over-forecast</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D100 Medical</strong></span>
          <span>Product family <strong>Medical Tables</strong></span>
          <span>Window <strong>Mar&ndash;May 2026</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> Trailing 3-mo &middot; SKU deep dive</div>
    </div>
  </header>

  <nav>
    <a href="#headline">Headline</a>
    <a href="#why">Why</a>
    <a href="#timeline">Timeline</a>
    <a href="#comparison">Comparison</a>
    <a href="#snapshots">Snapshots</a>
    <a href="#signals">Signals</a>
    <a href="#portfolio">Portfolio</a>
    <a href="#headtohead">Head-to-head</a>
    <a href="#brief">Brief</a>
    <a href="#deepdive">Deep dive</a>
  </nav>

  <div class="key-finding" id="keyFinding"></div>

  <section id="headline">
    <div class="panel accent">
      <h2>Headline - the whole quarter, not just one month</h2>
      <p class="small">On the trailing-3-month revenue-miss ranking, SKU 626 surfaced as a <strong>marketing-driven over-forecast</strong>. Across the three target months Mar&ndash;May 2026, marketing committed far above what 626 shipped, while the stats model landed close to actuals. This is the opposite of a shared miss: the two estimators diverged sharply, and the gap is almost entirely marketing's.</p>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Cumulative actual</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">units shipped, Mar&ndash;May</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Cumulative stats forecast</div>
          <div class="kpi-value" id="kpiStats"></div>
          <span class="kpi-delta" id="kpiStatsDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Cumulative marketing forecast</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">Months marketing over-forecast</div>
          <div class="kpi-value" id="kpiMonthsOver"></div>
          <span class="kpi-delta" id="kpiMonthsOverDelta"></span>
        </div>
      </div>
      <h3>Month by month</h3>
      <table id="tblMonthly"></table>
      <div class="takeaway">
        <strong>Both forecasts are estimators with different blind spots &mdash; and over this quarter they pointed in opposite directions.</strong> <span id="headlineTakeaway"></span> The story is the <em>divergence</em>: 626 was over-forecast by marketing in every month while stats tracked the realized run-rate, so the cumulative miss is overwhelmingly a marketing over-commitment, not a shared calibration error.
      </div>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why 626 missed &mdash; three beats</h2>
      <p class="small">The miss is not a model failure; it is a one-sided over-commitment. Each beat anchors to the section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>Marketing over every month, stats close</h3>
          <p>Across Mar&ndash;May, marketing landed <strong>over</strong> actuals in every month while the stats model stayed within a tight band of what shipped. The error is concentrated on one side &mdash; this is a marketing-bias signal, not shared noise.</p>
          <a href="#comparison" class="beat-link">See the per-month bias &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>Marketing ramped each month higher</h3>
          <p>Every target month was set in the cycle before it (March in the February cycle, and so on). Rather than ease toward the run-rate, marketing's committed number stepped up cycle over cycle &mdash; the over-gap widened into May rather than closing.</p>
          <a href="#timeline" class="beat-link">See the cycle-by-cycle timeline &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>The pipeline did not justify the ramp</h3>
          <p>626's actuals climbed steadily through the quarter, but the stats model captured that climb from bookings and pipeline signal. Marketing went well above where the same leading indicators &mdash; and the realized actuals &mdash; landed.</p>
          <a href="#signals" class="beat-link">See the signals &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: Each month was set in its own final cycle &mdash; what was committed?</h2>
      <p class="small">One beat per target month, Mar&rarr;May. Each month was locked in the cycle before it. Read the marketing number against the actual and the stats number: marketing sits above both, every month, and the gap grows toward May.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="comparison">
    <div class="panel accent">
      <h2>Q: How big was the cumulative miss, and was it one-directional?</h2>
      <p class="small">Three views of the same quarter. <strong>Cumulative running total:</strong> the gap between forecast and actual as it accrues Mar&rarr;May &mdash; this is the "quarter of revenue over-committed" that the ranking flagged. <strong>Per-month bias:</strong> signed error (forecast &minus; actual) for each estimator each month &mdash; bars above zero are over-forecasts. <strong>Per-month trajectories:</strong> how each month's forecast evolved across its planning cycles vs the realized actual.</p>

      <h3>Cumulative running total &mdash; the gap accrues</h3>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actual (cumulative)</span>
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats (cumulative)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing (cumulative)</span>
      </div>
      <div class="chart-wrap"><canvas id="chCumulative"></canvas></div>

      <h3>Per-month bias &mdash; marketing high, stats near zero</h3>
      <p class="small">Signed error in units (forecast &minus; actual). Bars above the zero line are over-forecasts. The divergence is the finding: marketing's orange bars sit well above zero every month, while the stats bars hug the zero line &mdash; the miss is on one side.</p>
      <div class="chart-wrap"><canvas id="chMonthlyBias"></canvas></div>

      <h3>Per-month trajectories &mdash; how each month's forecast evolved</h3>
      <p class="small">Each panel holds one target month and walks its planning cycles left to right. Marketing (orange) and stats (sky) are the committed forecasts at each cycle; the dashed line is the realized actual. Every series includes all cycles through the target month inclusive.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actual</span>
      </div>
      <div class="traj-grid-4" id="trajGrid4"></div>
    </div>
  </section>

  <section id="snapshots">
    <div class="panel">
      <h2>Reading the quarter</h2>
      <p class="small"><strong>The cumulative picture first.</strong> Over Mar&ndash;May, 626 shipped well below what marketing committed but close to what stats committed. The per-month table at the top of this report carries the exact figures; the running-total chart above shows the marketing line pulling away from both the actual and the stats line as the quarter accrues. This separation is what put 626 at the top of the trailing-3-month revenue-miss ranking.</p>
      <p class="small"><strong>Per-month, one-sided.</strong> Stripped to each month's final-cycle commitment vs the realized actual, marketing sits well above zero in every month while stats hugs the line. 626 is not a shared-blind-spot miss like some Med Tables SKUs &mdash; here the production stats model already captured the run-rate, and the over-commitment is marketing's alone.</p>

      <div class="warn">
        <strong>Investigation question for marketing:</strong> what justified committing above both the run-rate and the stats baseline three cycles running, and widening that gap into May? If a specific event drove it (a channel order, a promo, large-deal timing the model cannot see), it belongs in the marketing override with a reason code. Absent such an event, a one-sided over-gap of this size is the calibration issue the ranking is meant to catch.
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What leading signals were available across the quarter &mdash; and what did they say?</h2>
      <p class="small">Every SKU investigation has to weigh the Salesforce pipeline. For 626 the actuals climbed steadily through the quarter (March to May), so the question is whether the pipeline supported the <em>level</em> marketing committed, or only the <em>direction</em>. The stats model reads the same pipeline and bookings as SARIMAX exogenous features &mdash; and it captured the climb without over-shooting. The chart below tests whether the factored pipeline backed marketing's higher number or sat closer to where stats and the actuals landed.</p>

      <h3>Salesforce pipeline trajectory</h3>
      <p class="small"><em>What this chart shows:</em> Open Opportunities and new-opportunity inflow from 2024 through the investigation window. The stats model consumes these as SARIMAX exog features; read whether the opportunity base was building into the spring (consistent with the rising actuals) or whether marketing's ramp outran it.</p>
      <div class="chart-wrap"><canvas id="chSfOpen"></canvas></div>

      <h3>Pipeline predictions vs actuals &mdash; did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (faded to vivid, oldest to newest). Each bar is the probability-weighted (factored) pipeline units that snapshot carried for that close month. The bold dark markers are <strong>actual shipments</strong>. At any close month with an actual, compare the bars to the marker: bars landing near the marker mean the factored pipeline was a calibrated lead signal; bars sitting well below the marker mean shipments out-ran the factored pipeline. This is the chart that tests whether marketing's higher number had pipeline support behind it.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <h3>Bookings vs shipments ratio (ASP proxy)</h3>
      <p class="small"><em>What this chart shows:</em> Monthly $bookings divided by units shipped, a rough proxy for average selling price (~$7K/unit in normal months). 626's bookings are dollar-denominated; the ratio confirms the quarter's movement is a volume story, not a mix shift.</p>
      <div class="chart-wrap"><canvas id="chRatio"></canvas></div>

      <div class="takeaway" id="signalsSynthesis">
        <strong>Synthesis.</strong> <span id="signalsSynthesisText"></span>
      </div>
    </div>
  </section>

  <section id="portfolio">
    <div class="panel">
      <h2>Q: Was 626 a one-off, or systemic across the portfolio?</h2>
      <div class="takeaway">
        <strong>626 is the largest single-SKU marketing over-commitment, but it sits inside a broader marketing over-bias.</strong> Summed across the Mar&ndash;May window, the Med Tables portfolio's committed marketing forecast ran over actuals at the rollup, and a majority of SKUs over-shot cumulatively. 626 is the sharpest contributor &mdash; the KPI cards and chart below are the evidence (all figures are cumulative Mar&ndash;May).
      </div>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Portfolio actual (Mar&ndash;May)</div>
          <div class="kpi-value" id="kpiPortActual"></div>
          <span class="kpi-delta" id="kpiPortActualDelta" style="background:#F1F5F9;color:var(--mm-blue);"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Portfolio marketing (Mar&ndash;May)</div>
          <div class="kpi-value" id="kpiPortMkt"></div>
          <span class="kpi-delta" id="kpiPortMktDelta"></span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Portfolio WAPE</div>
          <div class="kpi-value" id="kpiPortWape"></div>
          <span class="kpi-delta warn">aggregate error</span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">SKUs over / under (cumulative)</div>
          <div class="kpi-value" id="kpiPortSplit"></div>
          <span class="kpi-delta" id="kpiPortSplitDelta"></span>
        </div>
      </div>
      <div class="chart-wrap tall"><canvas id="chPortfolio"></canvas></div>
      <table id="tblPort"></table>
      <p class="small">Bars are each SKU's cumulative Mar&ndash;May actual vs cumulative committed marketing. Positive and negative SKUs partially offset at the rollup, but the directional bias is portfolio-wide, and 626 is the single largest over-contributor.</p>

      <hr class="section-rule" style="border:none;border-top:1px solid var(--line);margin:1.75rem 0 1.25rem;" />

      <h3>Q: How does the over/under split look month by month?</h3>
      <p class="small">Same 14 Med Tables SKUs, across the three target months Mar&ndash;May 2026. Each cell is one (SKU, month) committed marketing forecast (latest snapshot &le; that month) vs the realized actual. The chart counts how many of the 14 SKUs over-shot vs under-shot in each month &mdash; a portfolio-wide read on whether the over-bias is broad or carried by a few SKUs.</p>

      <div class="kpi-grid" style="grid-template-columns:repeat(3,1fr);">
        <div class="kpi marketing">
          <div class="kpi-label">SKU-month cells over</div>
          <div class="kpi-value" id="kpiGridOver">&mdash;</div>
          <span class="kpi-delta" id="kpiGridOverDelta" style="background:#F1F5F9;color:var(--mm-blue);">of 42 portfolio cells</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Months majority over</div>
          <div class="kpi-value" id="kpiGridMonthsOver">&mdash;</div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">of 3 months</span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Worst-direction month</div>
          <div class="kpi-value" id="kpiGridWorstMonth">&mdash;</div>
          <span class="kpi-delta" id="kpiGridWorstMonthDelta">SKUs over-shot</span>
        </div>
      </div>

      <div class="chart-wrap"><canvas id="chPortfolioGrid"></canvas></div>
      <p class="small"><em>Reading the chart:</em> Each month has a stacked column of 14 SKUs split into over-shot (orange), under-shot (sky), and no-forecast-on-record (gray). The dashed line at 7 marks the portfolio midpoint &mdash; columns where the orange stack crosses it mean a majority of the portfolio over-shot that month.</p>

      <div class="takeaway" id="portfolioGridTakeaway">&mdash;</div>
    </div>
  </section>

  <section id="headtohead">
    <div class="panel">
      <h2>Q: Would the stats model have done better?</h2>
      <p class="small">626's headline already answers this for the SKU itself &mdash; the stats model landed close while marketing over-shot. This section widens the lens: marketing's committed forecast vs the production stats model on the full 14-SKU Med Tables panel, forecast months Jan&ndash;May 2026, same actuals. The grid is 70 cells per forecaster. It shows whether 626's pattern &mdash; stats milder, marketing over &mdash; holds across the portfolio or is specific to this SKU.</p>

      <div class="kpi-grid">
        <div class="kpi stats">
          <div class="kpi-label">Marketing WAPE</div>
          <div class="kpi-value" id="kpiH2HMktWape">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HMktWapeDelta">aggregate</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats WAPE</div>
          <div class="kpi-value" id="kpiH2HStatsWape">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HStatsWapeDelta">aggregate</span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Bias direction (per SKU)</div>
          <div class="kpi-value" id="kpiH2HBiasDir">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HBiasDirDelta">marketing vs stats</span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label" id="kpiH2HHorizonWinLabel">Stats win-rate, 2 months ahead</div>
          <div class="kpi-value" id="kpiH2HHorizonWin">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HHorizonWinDelta">stats wins, p-value</span>
        </div>
      </div>

      <div class="takeaway" id="h2hHeadlineTakeaway">&mdash;</div>

      <h3>WAPE by forecast month</h3>
      <p class="small">Stratifying the aggregate by forecast_month surfaces how the gap moves month to month across the window. This cohorts <em>by month</em> (not by horizon), so it is a safe cross-month view.</p>
      <div class="chart-wrap"><canvas id="chH2HByMonth"></canvas></div>

      <h3 id="h2hByHorizonHeading">WAPE by lead time &mdash; May-2026 forecasts only</h3>
      <p class="small" id="h2hByHorizonIntro">Each bar holds the forecast month constant (May 2026, the freshest target with the longest snapshot ladder) and walks the snapshot back one cycle at a time: same-month, 1, 2, 3, 4 months ahead. This is the apples-to-apples view of how accuracy changes with lead time. Pooling WAPE across <em>different</em> forecast months at each lead time would mechanically advantage the longer-lead bars (the longest horizon ends up being May alone, while same-month is a mix of all target months), so we hold May constant instead.</p>
      <div class="chart-wrap"><canvas id="chH2HByHorizon"></canvas></div>

      <h3>Where marketing's miss is concentrated</h3>
      <p class="small">Top contributors to marketing's total absolute error across the Jan&ndash;May panel. The 626 family (626 + 626_S_WD + 626_S_WS) leads the list; the largest SKUs by volume naturally contribute the most absolute units, so read the WAPE and net-bias columns alongside the absolute total to confirm 626's over-bias is rate-driven, not just size-driven.</p>
      <table id="tblH2HContrib"></table>

      <h3>How the over-bias looks across SKUs &mdash; three examples</h3>
      <p class="small">Each chart holds one SKU's May-2026 forecast and walks it across its planning cycles. The horizontal anchor is the realized May actual. The notes are generated from the data shown. 626 is the focal SKU; 225 and 224 are included as portfolio context.</p>

      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing May forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats May forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>May actual</span>
      </div>

      <div class="h2h-traj-row">
        <div class="h2h-traj">
          <h4>SKU 626</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj626"></canvas></div>
          <p class="small" id="h2hTraj626Note"></p>
        </div>
        <div class="h2h-traj">
          <h4>SKU 225</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj225"></canvas></div>
          <p class="small" id="h2hTraj225Note"></p>
        </div>
        <div class="h2h-traj">
          <h4>SKU 224</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj224"></canvas></div>
          <p class="small" id="h2hTraj224Note"></p>
        </div>
      </div>

      <h3>What could improve next cycle</h3>
      <ol>
        <li><strong>Treat a persistent one-sided override gap as a calibration signal.</strong> When marketing's committed forecast lands above both the actual and the stats baseline several months running &mdash; as 626 did &mdash; the override anchor, not the month, is the thing to revisit. Here the stats baseline was already close, so the correction is on the marketing side.</li>
        <li><strong>Flag large cycle-to-cycle revisions for a documented rationale.</strong> Revisions well beyond the model's typical WAPE that land on contrary actuals are the moves worth a reason code.</li>
        <li><strong>Track the per-SKU over/under split each cycle.</strong> A split that drifts away from the roughly even stats baseline is evidence of anchor bias rather than information advantage &mdash; the KPI cards above carry the current split.</li>
        <li><strong>Encode known events in the marketing override; leave the rest to the baseline.</strong> If a high number reflects a real channel order, promo, or large deal the model cannot see, encode it with a reason. Absent such an event, a one-way gap is noise on top of the model.</li>
        <li><strong>Keep recommendations SKU-specific.</strong> Some SKUs are genuine marketing wins where stats is structurally weak; a panel-level WAPE gap should not override those.</li>
      </ol>

      <div class="warn">
        <strong>What this section cannot conclude.</strong> 70 cells, 14 SKUs, 5 months. A panel-level WAPE gap of a few points is borderline on cell-count significance &mdash; the binomial p-value is reported in the win-rate KPI. The directional findings are <em>patterns worth investigating</em>, not proof that marketing should be replaced by the stats model: across the panel both estimators lean over, and a few SKUs are marketing wins where stats is structurally weak.
      </div>
    </div>
  </section>

  <section id="brief">
    <div class="panel">
      <h2>Marketing brief - read this if you only have 2 minutes</h2>
      <div class="recommend">
        <strong>626 is a marketing over-commitment, not a model failure.</strong> Over Mar&ndash;May, the stats model committed close to what 626 actually shipped, while marketing committed well above it &mdash; every month, and by a widening margin. The durable improvement is narrow and specific: when the marketing number sits far above both the run-rate and the stats baseline with no event behind it, ease it toward the baseline or attach the reason that justifies the lift.
      </div>

      <h3>What happened, in one paragraph</h3>
      <p>626 shipped <span id="briefActual"></span> units across Mar&ndash;May. The stats model committed <span id="briefStats"></span> &mdash; close to actuals &mdash; while marketing committed <span id="briefMkt"></span>, well above. Marketing was over in every one of the three months, and the over-gap grew rather than closed as the quarter ran. This is the cleanest kind of finding the revenue-miss ranking surfaces: the internal baseline was already there, and the committed number drifted above it.</p>

      <h3>What the stats model already does well</h3>
      <ul>
        <li>Trend, seasonality, and short-cycle dynamics from monthly history</li>
        <li>Reacts to 24+ Salesforce pipeline features (open opps, staleness, mix, etc.)</li>
        <li>Bookings as a 1&ndash;2 month leading indicator</li>
        <li>Recalibrates automatically as fresher actuals land in training data</li>
      </ul>

      <h3>What the stats model literally cannot see</h3>
      <ul>
        <li>Promotions and discount calendars</li>
        <li>Capacity and supply constraints (manufacturing, component shortages)</li>
        <li>Competitor activity and market share moves</li>
        <li>Channel intelligence (rep feedback, large-deal timing, regional anomalies)</li>
        <li>Product lifecycle events not yet reflected in Salesforce</li>
      </ul>

      <h3>What should change going forward</h3>
      <ol>
        <li><strong>Anchor to the stats baseline on 626.</strong> The model already tracked 626's run-rate this quarter. When the committed number sits well above that baseline, the override is the thing to justify &mdash; not the baseline.</li>
        <li><strong>Reason-code the lift.</strong> When marketing's number deviates from stats by more than the model's typical WAPE, attach a one-line reason (promo, capacity hold, competitive event, large-deal timing). Reasons let us measure which override classes actually add accuracy.</li>
        <li><strong>Treat stats as the &quot;all-other-things-equal&quot; baseline,</strong> and marketing as &quot;baseline plus or minus events I know about that the model does not.&quot; This quarter, 626 had no event story on record that justified the size of the lift.</li>
      </ol>

      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> A three-month window on one SKU is a pattern, not proof of a permanent bias &mdash; and there are Med Tables SKUs where marketing's judgment beats the model. The value here is the early-warning signal: a one-sided over-gap of this size is worth correcting before it compounds into another quarter of missed plan.
      </div>
    </div>
  </section>

  <section id="deepdive">
    <div class="panel">
      <h2>Deep dive - additional context</h2>

      <details>
        <summary>Bookings as exogenous regressor - note on units</summary>
        <p>For SKU 626, the &quot;Bookings&quot; column in fact_actuals_monthly is denominated in <strong>dollars</strong>, not units (~$7.3K standard price). The SARIMAX_Bookings model uses the dollar-denominated lag regressor; the forecast value remains in units. A bookings spike or trough in month t propagates into the forecast a couple of months out, which is part of how the stats model tracked 626's rising run-rate this quarter.</p>
      </details>

      <details>
        <summary>How the SF pipeline rows map to 626</summary>
        <p>626's Salesforce pipeline rows are not stored under a bare &quot;626&quot; product code &mdash; they live under names like &quot;626 Non Scale Wired&quot; and &quot;626-001/002&quot; and only resolve to group_key 626 through fact_sf_product_reference_raw. The pipeline-vs-actuals chart uses the reference-table JOIN so those variants roll up correctly; a naive product_code filter would return zero rows and render the chart blank. The scale-wired sub-SKUs (626_S_WD / 626_S_WS) are separate group_keys and are excluded from this SKU's pipeline view.</p>
      </details>

      <details>
        <summary>Dollar magnitude of the over-commitment</summary>
        <p>At 626's standard price (~$7,293/unit), the cumulative Mar&ndash;May unit gap converts to roughly <strong>$4.7M of marketing over-commitment</strong> against ~$0.6M on the stats side &mdash; the dollar split that put 626 at the top of the trailing-3-month revenue-miss ranking. The unit figures above are the source of truth; the dollar conversion uses the dim_product standard price and is shown for ranking context.</p>
      </details>
    </div>
  </section>

  <details id="trend-context">
    <summary>Trend context (12-month view)</summary>
    <div class="panel">
      <h3>Q: How does the Mar&ndash;May window fit the broader 12-month picture?</h3>
      <p class="small">Same data, broader window. The stats line is the operational published forecast for each month (matching <code>vw_forecast_upload_monthly</code>). Across the trailing quarter the actuals climb and the stats line climbs with them, while the marketing line sits above both.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actuals</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats (published)</span>
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing (latest)</span>
      </div>
      <div class="chart-wrap"><canvas id="chTraj"></canvas></div>

      <h3>Q: What did bookings signal?</h3>
      <p class="small">Bookings ($, the right axis) track shipments with a lead; the model uses a lagged bookings SARIMAX regressor. Read this chart for whether bookings were building alongside the rising Mar&ndash;May actuals &mdash; the leading signal both estimators had to weigh.</p>
      <div class="chart-wrap"><canvas id="chBookings"></canvas></div>
    </div>
  </details>
</div>

<script>
const DATA = {{
  canonical: {can_json},
  sf: {sf_json},
  pipeline_fwd: {pipeline_fwd_json},
  actuals_fwd: {actuals_fwd_json},
  portfolio: {port_json},
  kpi: {kpi_json},
  q626: {q626_json},
  events: {events_json},
  portfolio_grid: {portfolio_grid_json},
  portfolio_grid_kpis: {portfolio_grid_kpis_json},
  head_to_head: {head_to_head_json}
}};

const COLOR = {{
  blue: '#0E2A47', blueDeep: '#0a1f36',
  lightBlue: '#4FB6E0', lightBlue2: '#8FD0EC',
  red: '#DF4661', plum: '#8A1B61',
  orange: '#FF8200', teal: '#00A499', gold: '#F2A93B',
  gray: '#898989', ink: '#1a2230', muted: '#5b6b80'
}};

Chart.defaults.font.family = "'Century Gothic','Apple Gothic','URW Gothic','Segoe UI',Arial,sans-serif";
Chart.defaults.font.size = 12;
Chart.defaults.color = COLOR.muted;
Chart.defaults.elements.point.borderWidth = 0;
Chart.defaults.elements.point.hoverBorderWidth = 0;
const tooltipBase = {{
  backgroundColor: COLOR.blue, padding: 10, cornerRadius: 8,
  titleFont: {{ weight: 'bold', size: 13 }}, bodyFont: {{ size: 12 }}, displayColors: true
}};

function monthLabel(d) {{
  // Parse YYYY-MM-DD as UTC and format in UTC to avoid local-timezone slippage
  // that would shift Jan-26 to Dec-25, Apr-26 to Mar-26, etc. (jsonify() always
  // emits ISO date strings, so the explicit UTC handling is safe for every
  // chart that uses this helper.)
  const dt = new Date(d);
  return dt.toLocaleString('en-US', {{ month: 'short', year: '2-digit', timeZone: 'UTC' }});
}}

/* -------- KPI POPULATOR (run BEFORE count-up observer attaches) -------- */
(function populateKpis() {{
  const kpi = DATA.kpi;
  if (!kpi) return;
  function setText(id, v) {{
    const el = document.getElementById(id);
    if (el && v != null) el.textContent = v;
  }}
  function fmtInt(v) {{ return Math.round(Number(v)).toLocaleString(); }}
  function fmtPctText(v) {{
    const n = Number(v);
    if (!isFinite(n)) return '';
    const sign = n >= 0 ? '+' : '';
    const dir = n >= 0 ? 'over' : 'under';
    return sign + Math.round(n) + '% ' + dir;
  }}
  function deltaClass(v) {{
    const a = Math.abs(Number(v));
    if (!isFinite(a)) return '';
    if (a < 5) return 'good';
    if (a < 15) return 'warn';
    return 'bad';
  }}
  function applyDelta(id, text, cls) {{
    const el = document.getElementById(id);
    if (!el) return;
    if (text != null) el.textContent = text;
    if (cls) el.classList.add(cls);
  }}

  // Headline — cumulative Mar-May quartet
  setText('kpiActual', fmtInt(kpi.actual));
  setText('kpiStats', fmtInt(kpi.stats));
  setText('kpiMkt', fmtInt(kpi.marketing));
  function deltaWithWape(pct, wape) {{
    let t = fmtPctText(pct);
    if (wape != null && isFinite(Number(wape))) t += ' · ' + Math.round(Number(wape)) + '% WAPE';
    return t;
  }}
  applyDelta('kpiStatsDelta', deltaWithWape(kpi.stats_pct, kpi.stats_wape_pct), deltaClass(kpi.stats_pct));
  applyDelta('kpiMktDelta', deltaWithWape(kpi.marketing_pct, kpi.marketing_wape_pct), deltaClass(kpi.marketing_pct));
  setText('kpiMonthsOver', Number(kpi.mkt_months_over) + ' / ' + Number(kpi.n_months));
  applyDelta('kpiMonthsOverDelta',
             'stats over ' + Number(kpi.stats_months_over) + ' / ' + Number(kpi.n_months),
             (Number(kpi.mkt_months_over) >= Number(kpi.n_months)) ? 'bad' : 'warn');

  // Headline takeaway sentence (divergence: stats close, marketing over)
  const ht = document.getElementById('headlineTakeaway');
  if (ht) {{
    ht.innerHTML = 'Across Mar&ndash;May, 626 shipped <strong>' + fmtInt(kpi.actual) +
      '</strong> units; stats committed <strong>' + fmtInt(kpi.stats) + '</strong> (' +
      fmtPctText(kpi.stats_pct) + ', ' + Math.round(Number(kpi.stats_wape_pct)) + '% WAPE) while marketing committed <strong>' +
      fmtInt(kpi.marketing) + '</strong> (' + fmtPctText(kpi.marketing_pct) + ', ' +
      Math.round(Number(kpi.marketing_wape_pct)) + '% WAPE) &mdash; roughly ' + (kpi.dollar_over_m != null ? '$' + Number(kpi.dollar_over_m).toFixed(1) + 'M' : 'several million dollars') +
      ' of marketing over-commitment at standard price.';
  }}
  // Brief paragraph spans
  setText('briefActual', fmtInt(kpi.actual));
  setText('briefStats', fmtInt(kpi.stats));
  setText('briefMkt', fmtInt(kpi.marketing));

  // Portfolio
  setText('kpiPortActual', fmtInt(kpi.port_actual));
  setText('kpiPortMkt', fmtInt(kpi.port_marketing));
  const wape = Number(kpi.port_wape_pct);
  setText('kpiPortWape', (isFinite(wape) ? wape.toFixed(1) : '0') + '%');
  setText('kpiPortSplit', Number(kpi.n_over) + ' / ' + Number(kpi.n_under));
  applyDelta('kpiPortActualDelta', (DATA.portfolio ? DATA.portfolio.length : 0) + ' SKUs', null);
  applyDelta('kpiPortMktDelta', fmtPctText(kpi.port_signed_pct), deltaClass(kpi.port_signed_pct));
  const splitText = Number(kpi.n_over) > Number(kpi.n_under) ? 'over-bias dominant'
                    : Number(kpi.n_over) < Number(kpi.n_under) ? 'under-bias dominant'
                    : 'balanced';
  const splitCls = Number(kpi.n_over) === Number(kpi.n_under) ? 'warn'
                   : (Number(kpi.n_over) > Number(kpi.n_under) ? 'bad' : 'good');
  applyDelta('kpiPortSplitDelta', splitText, splitCls);
}})();

/* -------- KEY-FINDING BANNER (populates from DATA.q626.cum) -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  if (!el || !DATA.q626 || !DATA.q626.cum) return;
  const c = DATA.q626.cum;
  function fi(v) {{ return Math.round(Number(v)).toLocaleString(); }}
  const parts = ['<strong>Key finding.</strong> '];
  parts.push('SKU 626 was over-forecast by marketing in <strong>' + c.mkt_months_over +
    ' of ' + c.n_months + ' months</strong>, while stats over-forecast in only ' + c.stats_months_over +
    ' of ' + c.n_months + ' across Mar&ndash;May 2026. ');
  parts.push('Cumulatively it shipped <strong>' + fi(c.actual) + '</strong> units against <strong>' +
    fi(c.stats) + '</strong> committed by stats (' + (c.stats_signed_pct >= 0 ? '+' : '') +
    Math.round(c.stats_signed_pct) + '%, close) and <strong>' + fi(c.marketing) + '</strong> by marketing (' +
    (c.mkt_signed_pct >= 0 ? '+' : '') + Math.round(c.mkt_signed_pct) + '%, well over). ');
  parts.push('The miss is the <strong>divergence</strong> &mdash; the stats baseline tracked the run-rate and the over-commitment is marketing\'s alone, set fresh in each cycle.');
  el.innerHTML = parts.join('');
}})();

/* -------- MONTH-BY-MONTH TABLE (DATA.q626.monthly) -------- */
(function renderMonthlyTable() {{
  const t = document.getElementById('tblMonthly');
  if (!t || !DATA.q626 || !DATA.q626.monthly) return;
  const rows = DATA.q626.monthly;
  function mlabel(iso) {{
    const dt = new Date(iso);
    return dt.toLocaleString('en-US', {{ month: 'short', year: '2-digit', timeZone: 'UTC' }});
  }}
  function signed(v) {{ return v == null ? '' : (Number(v) >= 0 ? '+' : '') + Number(v); }}
  function cls(v) {{ return (v != null && Number(v) > 0) ? 'bad' : ((v != null && Number(v) < 0) ? 'good' : ''); }}
  const head = '<thead><tr><th>Month</th><th class="num">Actual</th>' +
    '<th class="num">Stats</th><th class="num">Stats err</th>' +
    '<th class="num">Marketing</th><th class="num">Mkt err</th></tr></thead>';
  const body = '<tbody>' + rows.map(r =>
    '<tr><td>' + mlabel(r.month) + '</td>' +
    '<td class="num">' + (r.actual == null ? '' : Number(r.actual)) + '</td>' +
    '<td class="num">' + (r.stats == null ? '' : Number(r.stats)) + '</td>' +
    '<td class="num ' + cls(r.stats_err) + '">' + signed(r.stats_err) + '</td>' +
    '<td class="num">' + (r.marketing == null ? '' : Number(r.marketing)) + '</td>' +
    '<td class="num ' + cls(r.mkt_err) + '">' + signed(r.mkt_err) + '</td></tr>'
  ).join('') + '</tbody>';
  t.innerHTML = head + body;
}})();

/* -------- TIMELINE RENDERER -------- */
(function renderTimeline() {{
  const list = document.getElementById('timelineList');
  if (!list || !DATA.events || !DATA.events.length) return;
  function fmtMonth(ym) {{
    // ym is "YYYY-MM"; parse as UTC to avoid timezone slippage to prior month
    const parts = String(ym || '').split('-');
    if (parts.length < 2) return ym;
    const dt = new Date(Date.UTC(Number(parts[0]), Number(parts[1]) - 1, 1));
    if (isNaN(dt)) return ym;
    return dt.toLocaleString('en-US', {{ month: 'long', year: 'numeric', timeZone: 'UTC' }});
  }}
  list.innerHTML = DATA.events.map(ev => {{
    const cls = [ev.kind || 'actual'];
    if (ev.inflection) cls.push('inflection');
    return '<li class="' + cls.join(' ') + '">' +
           '<span class="tl-date">' + fmtMonth(ev.month) + '</span>' +
           (ev.label || '') + '</li>';
  }}).join('');
}})();

const can = DATA.canonical;
const trajLabels = can.map(r => monthLabel(r.month_start));
const stats   = can.map(r => r.stats_qty == null ? null : Number(r.stats_qty));
const actuals = can.map(r => r.actuals == null ? null : Number(r.actuals));
const mkt     = can.map(r => r.marketing_qty == null ? null : Number(r.marketing_qty));
const bookings= can.map(r => r.bookings == null ? null : Number(r.bookings));

new Chart(document.getElementById('chTraj'), {{
  type: 'line',
  data: {{ labels: trajLabels, datasets: [
    {{ label: 'Actuals', data: actuals, borderColor: COLOR.blue, backgroundColor: 'rgba(35,97,146,.08)',
       borderWidth: 3, pointRadius: 5, pointHoverRadius: 8, tension: 0.35, fill: false,
       pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
    {{ label: 'Stats (published)', data: stats, borderColor: COLOR.lightBlue,
       backgroundColor: 'rgba(89,203,232,.10)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
       tension: 0.35, fill: false, spanGaps: false,
       pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
    {{ label: 'Marketing (latest)', data: mkt, borderColor: COLOR.orange,
       backgroundColor: 'rgba(255,130,0,.10)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
       tension: 0.35, fill: false, spanGaps: false,
       pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0 }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{
      legend: {{ display: false }},
      tooltip: Object.assign({{}}, tooltipBase, {{
        callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : Math.round(c.parsed.y)) }}
      }})
    }},
    scales: {{
      y: {{ grid: {{ color: 'rgba(91,107,128,.10)' }}, title: {{ display: true, text: 'Units' }},
            ticks: {{ callback: v => Math.round(v) }} }},
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
    }},
    animation: {{ duration: 1100, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

new Chart(document.getElementById('chBookings'), {{
  type: 'bar',
  data: {{ labels: trajLabels, datasets: [
    {{ type: 'bar', label: 'Bookings ($)', data: bookings, backgroundColor: 'rgba(89,203,232,.55)',
       borderColor: COLOR.lightBlue, borderWidth: 0, borderRadius: 4, yAxisID: 'y2', order: 2,
       barPercentage: .75, categoryPercentage: .8 }},
    {{ type: 'line', label: 'Actuals (units)', data: actuals, borderColor: COLOR.blue,
       backgroundColor: 'rgba(35,97,146,.08)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
       tension: 0.35, yAxisID: 'y', order: 1,
       pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0, fill: false }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{
      legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
      tooltip: Object.assign({{}}, tooltipBase, {{
        callbacks: {{ label: c => {{
          const v = c.parsed.y;
          return ' ' + c.dataset.label + ': ' +
            (c.dataset.label.indexOf('$') >= 0 ? '$' + Math.round(v/1000).toLocaleString() + 'K' : Math.round(v));
        }} }}
      }})
    }},
    scales: {{
      y:  {{ position: 'left', title: {{ display: true, text: 'Units shipped' }},
             grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
      y2: {{ position: 'right', title: {{ display: true, text: 'Bookings ($)' }}, grid: {{ display: false }},
             ticks: {{ callback: v => '$' + (v/1e6).toFixed(1) + 'M' }} }},
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

/* -------- CHART B: cumulative running total across Feb->May -------- */
(function renderCumulative() {{
  const canvas = document.getElementById('chCumulative');
  if (!canvas || !DATA.q626 || !DATA.q626.monthly) return;
  const rows = DATA.q626.monthly;
  function mlabel(iso) {{
    const dt = new Date(iso);
    return dt.toLocaleString('en-US', {{ month: 'short', year: '2-digit', timeZone: 'UTC' }});
  }}
  const labels = rows.map(r => mlabel(r.month));
  let ca = 0, cs = 0, cm = 0;
  const cumA = [], cumS = [], cumM = [];
  rows.forEach(r => {{
    ca += Number(r.actual || 0); cs += Number(r.stats || 0); cm += Number(r.marketing || 0);
    cumA.push(ca); cumS.push(cs); cumM.push(cm);
  }});
  new Chart(canvas, {{
    type: 'line',
    data: {{ labels: labels, datasets: [
      {{ label: 'Actual (cumulative)', data: cumA, borderColor: COLOR.blue,
         backgroundColor: 'rgba(35,97,146,.08)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
         tension: 0.25, fill: false, pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent' }},
      {{ label: 'Stats (cumulative)', data: cumS, borderColor: COLOR.lightBlue,
         backgroundColor: 'rgba(89,203,232,.10)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
         tension: 0.25, fill: false, pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent' }},
      {{ label: 'Marketing (cumulative)', data: cumM, borderColor: COLOR.orange,
         backgroundColor: 'rgba(255,130,0,.10)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
         tension: 0.25, fill: false, pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent' }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + Math.round(c.parsed.y).toLocaleString() }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'Cumulative units (Feb -> month)' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v).toLocaleString() }} }},
        x: {{ grid: {{ display: false }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1100, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- CHART C: per-month signed bias (forecast - actual) -------- */
(function renderMonthlyBias() {{
  const canvas = document.getElementById('chMonthlyBias');
  if (!canvas || !DATA.q626 || !DATA.q626.monthly) return;
  const rows = DATA.q626.monthly;
  function mlabel(iso) {{
    const dt = new Date(iso);
    return dt.toLocaleString('en-US', {{ month: 'short', year: '2-digit', timeZone: 'UTC' }});
  }}
  const labels = rows.map(r => mlabel(r.month));
  new Chart(canvas, {{
    type: 'bar',
    data: {{ labels: labels, datasets: [
      {{ label: 'Stats (forecast - actual)', data: rows.map(r => r.stats_err == null ? null : Number(r.stats_err)),
         backgroundColor: COLOR.lightBlue, borderRadius: 4, barPercentage: .75, categoryPercentage: .7 }},
      {{ label: 'Marketing (forecast - actual)', data: rows.map(r => r.mkt_err == null ? null : Number(r.mkt_err)),
         backgroundColor: COLOR.orange, borderRadius: 4, barPercentage: .75, categoryPercentage: .7 }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y >= 0 ? '+' : '') + Math.round(c.parsed.y) + ' units' }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'Signed error (units) — above 0 = over' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => (v > 0 ? '+' : '') + Math.round(v) }} }},
        x: {{ grid: {{ display: false }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- CHART A: 4-up per-target-month trajectory small multiples -------- */
(function renderTrajGrid4() {{
  const host = document.getElementById('trajGrid4');
  if (!host || !DATA.q626 || !DATA.q626.trajectories) return;
  const trajs = DATA.q626.trajectories;
  Object.keys(trajs).forEach((iso, idx) => {{
    const tj = trajs[iso];
    const cell = document.createElement('div');
    cell.className = 'h2h-traj';
    const h4 = document.createElement('h4');
    h4.textContent = tj.label + (tj.actual != null ? ' — actual ' + tj.actual : '');
    const wrap = document.createElement('div');
    wrap.className = 'chart-wrap';
    const cv = document.createElement('canvas');
    cv.id = 'chTrajM' + idx;
    wrap.appendChild(cv);
    cell.appendChild(h4);
    cell.appendChild(wrap);
    host.appendChild(cell);

    const snaps = tj.snapshots || [];
    const labels = snaps.map(s => s.snap + ' cycle');
    const mkt = snaps.map(s => s.mkt == null ? null : Number(s.mkt));
    const stats = snaps.map(s => s.stats == null ? null : Number(s.stats));
    const actual = (tj.actual != null && isFinite(Number(tj.actual))) ? Number(tj.actual) : null;
    const actualLine = labels.map(_ => actual);
    const vals = mkt.concat(stats).filter(v => v != null && isFinite(v));
    if (actual != null) vals.push(actual);
    const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 30) / 25) * 25 : 0;
    const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 30) / 25) * 25 : 600;

    new Chart(cv, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing', data: mkt, borderColor: COLOR.orange,
           backgroundColor: 'rgba(255,130,0,.10)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
           pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', tension: 0.3, fill: false, spanGaps: false }},
        {{ label: 'Stats', data: stats, borderColor: COLOR.lightBlue,
           backgroundColor: 'rgba(89,203,232,.10)', borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
           pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', tension: 0.3, fill: false, spanGaps: false }},
        {{ label: actual != null ? 'Actual (' + actual + ')' : 'Actual', data: actualLine,
           borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2, pointRadius: 0, pointHoverRadius: 0, fill: false }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: false }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : Math.round(c.parsed.y)) }}
          }})
        }},
        scales: {{
          y: {{ title: {{ display: true, text: 'Forecast (units)' }}, min: yMin, max: yMax,
                grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
          x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 10 }} }} }}
        }},
        interaction: {{ mode: 'index', intersect: false }},
        animation: {{ duration: 900, easing: 'easeOutQuart' }}
      }}
    }});
  }});
}})();

const sf = DATA.sf;
new Chart(document.getElementById('chSfOpen'), {{
  type: 'line',
  data: {{ labels: sf.map(r => monthLabel(r.month_start)), datasets: [
    {{ label: 'Open Opportunities', data: sf.map(r => Number(r.Open_Opportunities)),
       borderColor: COLOR.blue, backgroundColor: 'rgba(35,97,146,.08)', borderWidth: 3,
       tension: 0.35, pointRadius: 4, pointHoverRadius: 7,
       pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
    {{ label: 'New Opportunities (per month)', data: sf.map(r => Number(r.New_Opportunities)),
       borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.08)', borderWidth: 3,
       tension: 0.35, pointRadius: 4, pointHoverRadius: 7,
       pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
       yAxisID: 'y2' }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{
      legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
      tooltip: Object.assign({{}}, tooltipBase, {{
        callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + Math.round(c.parsed.y) }}
      }})
    }},
    scales: {{
      y: {{ position: 'left', title: {{ display: true, text: 'Open Opportunities' }},
            grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
      y2: {{ position: 'right', title: {{ display: true, text: 'New Opportunities' }},
             grid: {{ display: false }}, ticks: {{ callback: v => Math.round(v) }} }},
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

/* -------- PIPELINE PREDICTIONS vs ACTUALS: grouped bars + actual markers ----
   X-axis = close month. Per close month, grouped bars colored by snapshot date
   (faded to vivid, oldest -> newest). Actuals overlaid as a bold dark line+
   marker dataset on the same chart. At any close month with an actual, the
   eye compares the bar group height to the actual marker to see how well
   pipeline predicted what eventually shipped. */
(function renderSfPipelineFwd() {{
  const ctx = document.getElementById('chSfPipelineVol');
  if (!ctx) return;
  const snaps = DATA.pipeline_fwd || [];
  const actuals = DATA.actuals_fwd || [];
  if (!snaps.length) return;

  // Global x-axis from the union of close months across all snaps + actuals.
  const allMonths = new Set();
  snaps.forEach(s => s.points.forEach(p => allMonths.add(p.close_month)));
  actuals.forEach(a => allMonths.add(a.month_start));
  const xMonths = Array.from(allMonths).sort();
  const xLabels = xMonths.map(m => monthLabel(m));
  const idxFor  = m => xMonths.indexOf(m);

  // Color ramp: oldest snapshot pale, newest vivid teal.
  function rampColor(i, n, alpha) {{
    if (n <= 1) return `hsla(180, 70%, 42%, ${{alpha}})`;
    const t = i / (n - 1);
    const sat   = 18 + 68 * t;
    const light = 70 - 30 * t;
    return `hsla(180, ${{sat}}%, ${{light}}%, ${{alpha}})`;
  }}

  // One BAR dataset per snapshot, aligned to the global x-axis. Chart.js will
  // group bars at each x position automatically when multiple bar datasets
  // share the same labels.
  const snapDatasets = snaps.map((s, i) => {{
    const data = new Array(xMonths.length).fill(null);
    s.points.forEach(p => {{
      const j = idxFor(p.close_month);
      if (j >= 0) data[j] = p.factored_qty;
    }});
    const fill   = rampColor(i, snaps.length, 0.85);
    const border = rampColor(i, snaps.length, 1.0);
    return {{
      type: 'bar',
      label: monthLabel(s.snapshot_month) + ' snap',
      data: data,
      backgroundColor: fill,
      borderColor: border,
      borderWidth: 1,
      borderRadius: 3,
      categoryPercentage: 0.78,
      barPercentage: 0.95,
      order: 2
    }};
  }});

  // Actuals overlay as a line+marker dataset on the same axis. Heavy dark
  // styling so it visually pops against the pastel bars.
  const actualsByMonth = new Map(actuals.map(a => [a.month_start, Number(a.actuals)]));
  const actualsData = xMonths.map(m => actualsByMonth.has(m) ? actualsByMonth.get(m) : null);
  const actualsDataset = {{
    type: 'line',
    label: 'Actual shipments',
    data: actualsData,
    borderColor: COLOR.ink,
    backgroundColor: COLOR.ink,
    borderWidth: 2.5,
    tension: 0.0,
    pointRadius: 7,
    pointHoverRadius: 9,
    pointStyle: 'rectRot',           // diamond marker, easy to distinguish from bars
    pointBackgroundColor: COLOR.ink,
    pointBorderColor: '#fff',
    pointBorderWidth: 2,
    spanGaps: true,
    fill: false,
    order: 1                          // drawn ABOVE the bars
  }};

  new Chart(ctx, {{
    type: 'bar',
    data: {{ labels: xLabels, datasets: [...snapDatasets, actualsDataset] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom',
                  labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          mode: 'index', intersect: false,
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' +
            (c.parsed.y == null ? '-' : Math.round(c.parsed.y).toLocaleString() + ' units') }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'Units (factored pipeline / actual shipped)' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => Math.round(v).toLocaleString() }},
              beginAtZero: true }},
        x: {{ title: {{ display: true, text: 'Close month' }},
              grid: {{ display: false }}, ticks: {{ autoSkip: false, font: {{ size: 11 }} }} }}
      }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }},
      interaction: {{ mode: 'index', intersect: false }}
    }}
  }});
}})();

/* -------- SIGNALS SYNTHESIS: pick the interpretive case from the data --------
   626's actuals climb across the quarter. We compare, for the close months that
   have actuals, the freshest pipeline snapshot's factored units to the actual.
   If the factored pipeline sits below actuals (shipments out-ran the factored
   pipeline) and stats still tracked actuals, the read is: the pipeline level
   did NOT support marketing's higher number — marketing went above both the
   factored-pipeline ceiling and the stats baseline. */
(function populateSignalsSynthesis() {{
  const el = document.getElementById('signalsSynthesisText');
  if (!el) return;
  const snaps = DATA.pipeline_fwd || [];
  const acts  = DATA.actuals_fwd || [];
  const kpi   = DATA.kpi || {{}};
  const actualByMonth = new Map(acts.map(a => [a.month_start, Number(a.actuals)]));
  // Freshest factored value per close month across all snapshots.
  const freshFactored = new Map();
  snaps.forEach(s => s.points.forEach(p => {{
    // snaps are emitted oldest->newest, so later writes win = freshest snapshot.
    freshFactored.set(p.close_month, Number(p.factored_qty));
  }}));
  // Count close months (with actuals) where factored pipeline < actual.
  let below = 0, total = 0;
  actualByMonth.forEach((av, m) => {{
    if (freshFactored.has(m)) {{ total++; if (freshFactored.get(m) < av) below++; }}
  }});
  const dollarTxt = (kpi.dollar_over_m != null)
    ? 'about $' + Number(kpi.dollar_over_m).toFixed(1) + 'M of over-commitment'
    : 'a multi-million-dollar over-commitment';
  let lead;
  if (total > 0 && below >= Math.ceil(total / 2)) {{
    lead = 'Demand strengthened through the quarter and the stats model captured it &mdash; but the factored pipeline sat <strong>below</strong> the realized shipments at the close months that mattered. ';
    lead += 'Marketing did not just ride the rising signal; it committed <strong>above</strong> both the factored-pipeline level and the stats baseline. ';
  }} else {{
    lead = 'Demand strengthened through the quarter and both the pipeline and the stats model moved with it. ';
    lead += 'Even so, marketing committed <strong>above</strong> where the factored pipeline and the stats baseline landed. ';
  }}
  el.innerHTML = lead +
    'The stats model already encoded the climb from bookings and pipeline and landed close to actuals; the ' +
    dollarTxt + ' is the distance between marketing\'s number and that calibrated baseline. ' +
    'This is the &quot;lean on the pipeline / stats baseline&quot; case: the signal to weight more heavily was already in the room.';
}})();

const ratioVals = can.map(r => {{
  const a = Number(r.actuals), b = Number(r.bookings);
  return (a > 0 ? Math.round(b / a) : null);
}});
new Chart(document.getElementById('chRatio'), {{
  type: 'line',
  data: {{ labels: trajLabels, datasets: [
    {{ label: '$ Bookings / unit shipped', data: ratioVals, borderColor: COLOR.teal,
       backgroundColor: 'rgba(0,164,153,.10)', borderWidth: 3,
       tension: 0.35, pointRadius: 4, pointHoverRadius: 7,
       pointBackgroundColor: COLOR.teal, pointBorderColor: 'transparent', pointBorderWidth: 0, fill: true }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{ legend: {{ display: false }},
      tooltip: Object.assign({{}}, tooltipBase, {{
        callbacks: {{ label: c => ' $/unit: $' + Math.round(c.parsed.y).toLocaleString() }}
      }}) }},
    scales: {{
      y: {{ title: {{ display: true, text: '$/unit' }}, grid: {{ color: 'rgba(91,107,128,.10)' }},
            ticks: {{ callback: v => '$' + Math.round(v).toLocaleString() }} }},
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }}
  }}
}});

const port = DATA.portfolio;
new Chart(document.getElementById('chPortfolio'), {{
  type: 'bar',
  data: {{ labels: port.map(r => r.product_code), datasets: [
    {{ label: 'Actual (Mar-May)', data: port.map(r => Number(r.cum_actual)),
       backgroundColor: COLOR.blue, borderRadius: 4, barPercentage: .85, categoryPercentage: .75 }},
    {{ label: 'Marketing committed (Mar-May)', data: port.map(r => r.cum_marketing == null ? null : Number(r.cum_marketing)),
       backgroundColor: COLOR.orange, borderRadius: 4, barPercentage: .85, categoryPercentage: .75 }}
  ] }},
  options: {{
    responsive: true, maintainAspectRatio: false,
    plugins: {{
      legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
      tooltip: Object.assign({{}}, tooltipBase, {{
        callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + Math.round(c.parsed.y) }}
      }})
    }},
    scales: {{
      y: {{ title: {{ display: true, text: 'Units' }}, grid: {{ color: 'rgba(91,107,128,.10)' }},
            ticks: {{ callback: v => Math.round(v) }} }},
      x: {{ grid: {{ display: false }}, ticks: {{ maxRotation: 35, minRotation: 25, font: {{ size: 11 }} }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

/* -------- PORTFOLIO GRID: cross-section x time (14 SKUs x 4 months) -------- */
(function renderPortfolioGrid() {{
  const ctx = document.getElementById('chPortfolioGrid');
  if (!ctx || !DATA.portfolio_grid_kpis) return;
  const counts = DATA.portfolio_grid_kpis.by_month || [];
  if (!counts.length) return;
  const labels = counts.map(r => monthLabel(r.forecast_month));
  const over   = counts.map(r => Number(r.over));
  const under  = counts.map(r => Number(r.under));
  const none   = counts.map(r => Number(r.none));
  const mid    = Number(DATA.portfolio_grid_kpis.portfolio_midpoint) || 7;
  const midline = counts.map(_ => mid);
  const portfolioMax = Number(DATA.portfolio_grid_kpis.portfolio_size) || 14;

  new Chart(ctx, {{
    type: 'bar',
    data: {{ labels: labels, datasets: [
      {{ label: 'Over-shot', data: over, backgroundColor: COLOR.orange,
         borderRadius: 4, stack: 'portfolio', barPercentage: .65, categoryPercentage: .8 }},
      {{ label: 'Under-shot', data: under, backgroundColor: COLOR.lightBlue,
         borderRadius: 4, stack: 'portfolio', barPercentage: .65, categoryPercentage: .8 }},
      {{ label: 'No fcst on record', data: none, backgroundColor: COLOR.gray,
         borderRadius: 4, stack: 'portfolio', barPercentage: .65, categoryPercentage: .8 }},
      {{ type: 'line', label: 'Portfolio midpoint (' + mid + ')', data: midline,
         borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2,
         pointRadius: 0, fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom',
                   labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + Math.round(c.parsed.y) +
            (c.dataset.type === 'line' ? '' : ' of ' + portfolioMax) }}
        }})
      }},
      scales: {{
        x: {{ stacked: true, grid: {{ display: false }} }},
        y: {{ stacked: true, beginAtZero: true, max: portfolioMax,
              title: {{ display: true, text: 'SKUs (of ' + portfolioMax + ')' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ stepSize: 2 }} }}
      }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }},
      interaction: {{ mode: 'index', intersect: false }}
    }}
  }});
}})();

(function hydratePortfolioGrid() {{
  const k = DATA.portfolio_grid_kpis;
  if (!k) return;
  const overEl   = document.getElementById('kpiGridOver');
  const monthsEl = document.getElementById('kpiGridMonthsOver');
  const worstEl  = document.getElementById('kpiGridWorstMonth');
  const worstDelta = document.getElementById('kpiGridWorstMonthDelta');
  if (overEl)   overEl.textContent   = k.n_over_total + ' / ' + k.n_cells_total;
  if (monthsEl) monthsEl.textContent = k.months_majority_over + ' / ' + k.n_months;
  if (worstEl && k.worst_month) {{
    // Year is irrelevant in this KPI — all three months belong to 2026.
    const dt = new Date(k.worst_month);
    worstEl.textContent = isNaN(dt)
      ? k.worst_month
      : dt.toLocaleString('en-US', {{ month: 'long', timeZone: 'UTC' }});
  }}
  if (worstDelta) worstDelta.textContent = k.worst_month_over + ' of ' + (k.portfolio_size || 14) + ' over';

  const t = document.getElementById('portfolioGridTakeaway');
  if (!t) return;
  const overPct = k.n_cells_total ? Math.round(k.n_over_total / k.n_cells_total * 100) : 0;
  if (k.n_over_total > k.n_under_total) {{
    t.innerHTML = '<strong>626 sits inside a portfolio-wide marketing over-bias &mdash; as its sharpest contributor.</strong> Across the ' +
      (k.portfolio_size || 14) + ' Med Tables SKUs &times; ' + k.n_months + ' months (Mar&ndash;May 2026), ' +
      'marketing over-shot in <strong>' + k.n_over_total + ' of ' + k.n_cells_total + ' cells (' + overPct + '%)</strong>, ' +
      'with <strong>' + k.months_majority_over + ' of ' + k.n_months + ' months</strong> showing a majority over-shoot. ' +
      '626 is the largest single-SKU over-commitment within that broader pattern.';
  }} else {{
    t.innerHTML = '<strong>626 stands out against the broader portfolio.</strong> Across the ' +
      (k.portfolio_size || 14) + ' Med Tables SKUs &times; ' + k.n_months + ' months (Mar&ndash;May 2026), marketing over-shot in only <strong>' +
      k.n_over_total + ' of ' + k.n_cells_total + ' cells (' + overPct + '%)</strong> &mdash; ' +
      '626&rsquo;s over-miss is sharper than the portfolio as a whole.';
  }}
}})();

function renderTable(elId, rows, cols) {{
  const t = document.getElementById(elId);
  if (!t || !rows || !rows.length) return;
  const head = '<thead><tr>' + cols.map(c => '<th class="' + (c.numeric ? 'num' : '') + '">' + c.label + '</th>').join('') + '</tr></thead>';
  const body = '<tbody>' + rows.map(r => '<tr>' + cols.map(c => {{
    let v = r[c.key];
    if (v == null || v === '' || (typeof v === 'number' && isNaN(v))) return '<td></td>';
    const fmt = c.fmt ? c.fmt(v, r) : v;
    const cls = (c.colorize ? c.colorize(v, r) : '') + (c.numeric ? ' num' : '');
    return '<td class="' + cls.trim() + '">' + fmt + '</td>';
  }}).join('') + '</tr>').join('') + '</tbody>';
  t.innerHTML = head + body;
}}

renderTable('tblPort', DATA.portfolio, [
  {{ key: 'product_code', label: 'SKU' }},
  {{ key: 'cum_actual', label: 'Actual (Mar-May)', numeric: true, fmt: v => Math.round(Number(v)) }},
  {{ key: 'cum_marketing', label: 'Marketing (Mar-May)', numeric: true, fmt: v => Math.round(Number(v)) }},
  {{ key: 'err', label: 'Err (units)', numeric: true,
     fmt: v => (Number(v) >= 0 ? '+' : '') + Math.round(Number(v)),
     colorize: v => Math.abs(Number(v)) > 30 ? 'bad' : '' }},
  {{ key: 'err_pct', label: 'Err (%)', numeric: true,
     fmt: v => (Number(v) >= 0 ? '+' : '') + Math.round(Number(v)) + '%',
     colorize: v => Math.abs(Number(v)) > 25 ? 'bad' : '' }}
]);


/* -------- HEAD-TO-HEAD: marketing vs stats on the Med Tables panel -------- */
(function renderHeadToHead() {{
  const H = DATA.head_to_head;
  if (!H) return;

  function fmtPctNum(v, decimals) {{
    if (v == null || !isFinite(v)) return '—';
    const d = decimals == null ? 1 : decimals;
    return Number(v).toFixed(d) + '%';
  }}
  function setText(id, v) {{
    const el = document.getElementById(id);
    if (el && v != null) el.textContent = v;
  }}
  function setDelta(id, text, cls) {{
    const el = document.getElementById(id);
    if (!el) return;
    if (text != null) el.textContent = text;
    if (cls) {{
      el.classList.remove('good', 'warn', 'bad');
      el.classList.add(cls);
    }}
  }}

  // ---- KPI cards ----
  const O = H.overall || {{}};
  setText('kpiH2HMktWape', fmtPctNum(O.mkt_wape_pct));
  setText('kpiH2HStatsWape', fmtPctNum(O.stats_wape_pct));
  const mktBiasTxt = O.mkt_bias_pct != null
    ? (O.mkt_bias_pct >= 0 ? '+' : '') + Number(O.mkt_bias_pct).toFixed(1) + '% bias'
    : '';
  const statsBiasTxt = O.stats_bias_pct != null
    ? (O.stats_bias_pct >= 0 ? '+' : '') + Number(O.stats_bias_pct).toFixed(1) + '% bias'
    : '';
  setDelta('kpiH2HMktWapeDelta', mktBiasTxt,
           (O.mkt_bias_pct != null && Math.abs(O.mkt_bias_pct) > 5) ? 'warn' : '');
  setDelta('kpiH2HStatsWapeDelta', statsBiasTxt,
           (O.stats_bias_pct != null && Math.abs(O.stats_bias_pct) > 5) ? 'warn' : 'good');

  const BD = H.bias_direction || {{}};
  const biasEl = document.getElementById('kpiH2HBiasDir');
  if (biasEl) {{
    biasEl.innerHTML =
      '<span class="kpi-bias-row">mkt&nbsp;'
        + (BD.mkt_over || 0) + ' / ' + (BD.mkt_under || 0) + '</span>'
      + '<span class="kpi-bias-row kpi-bias-stats">stats&nbsp;'
        + (BD.stats_over || 0) + ' / ' + (BD.stats_under || 0) + '</span>';
    // Skip the count-up animation since we have two stacked rows of compound text.
    biasEl.dataset.animated = 'true';
  }}
  const mktSkew = Math.abs((BD.mkt_over || 0) - (BD.mkt_under || 0));
  const statsSkew = Math.abs((BD.stats_over || 0) - (BD.stats_under || 0));
  setDelta('kpiH2HBiasDirDelta',
           'over / under per SKU (n=' + (BD.n_skus || 14) + ')',
           mktSkew > statsSkew + 2 ? 'bad' : '');

  // h=2 cell from the by-horizon table. The by_horizon payload is filtered
  // to the investigation forecast_month, so this is the "snapshot 2 months
  // before <investigation_month>" cohort, not a cross-month aggregate.
  const horizonMonth = H.investigation_fm_month || 'the investigation month';
  const horizonLabelEl = document.getElementById('kpiH2HHorizonWinLabel');
  if (horizonLabelEl) {{
    horizonLabelEl.textContent = 'Stats win-rate, 2 months ahead of ' + horizonMonth;
  }}
  const h2 = (H.by_horizon || []).find(r => Number(r.horizon) === 2);
  if (h2) {{
    const total = (h2.mkt_wins || 0) + (h2.stats_wins || 0);
    setText('kpiH2HHorizonWin', (h2.stats_wins || 0) + ' / ' + total);
    const pTxt = (h2.binom_p != null) ? 'p = ' + Number(h2.binom_p).toFixed(3) : '';
    setDelta('kpiH2HHorizonWinDelta', pTxt,
             (h2.binom_p != null && h2.binom_p < 0.05) ? 'bad'
               : (h2.binom_p != null && h2.binom_p < 0.10 ? 'warn' : ''));
  }}

  // ---- Headline takeaway sentence ----
  const t = document.getElementById('h2hHeadlineTakeaway');
  if (t) {{
    const gap = (H.wape_gap_pp != null) ? Number(H.wape_gap_pp).toFixed(1) : '—';
    const loserName = H.loser === 'marketing' ? 'marketing'
                       : H.loser === 'stats' ? 'stats'
                       : 'tied';
    const winnerName = loserName === 'marketing' ? 'stats'
                       : loserName === 'stats' ? 'marketing'
                       : 'neither';
    const mktOver = BD.mkt_over || 0;
    const mktUnder = BD.mkt_under || 0;
    const statsOver = BD.stats_over || 0;
    const statsUnder = BD.stats_under || 0;
    const horizonMonthName = H.investigation_fm_month || 'the investigation month';
    t.innerHTML =
      '<strong>Stats wins the aggregate panel by ' + gap + 'pp WAPE</strong>, but the gap is borderline on cell-count alone ' +
      '(stats ' + (O.stats_wins || 0) + ' / marketing ' + (O.mkt_wins || 0) + ' of ' + (O.n_cells || 56) + ' cells, binom p &asymp; ' +
      (O.binom_p != null ? Number(O.binom_p).toFixed(2) : '—') + '). ' +
      'The directional signals are sharper: marketing is <strong>' + mktOver + '-over / ' + mktUnder + '-under</strong> on a per-SKU basis vs stats’ ' +
      '<strong>' + statsOver + '-over / ' + statsUnder + '-under</strong> (stats is essentially unbiased SKU-by-SKU; marketing skews high). ' +
      'Holding the target month at ' + horizonMonthName + ' and varying the snapshot lead time, stats matches or beats marketing at every lead time, with the cleanest gap at the 2-months-ahead bar.';
  }}

  // ---- WAPE by forecast month (grouped bar chart) ----
  (function() {{
    const ctx = document.getElementById('chH2HByMonth');
    if (!ctx) return;
    const rows = (H.by_month || []).slice();
    const labels = rows.map(r => r.label);
    new Chart(ctx, {{
      type: 'bar',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing WAPE', data: rows.map(r => r.mkt_wape_pct),
           backgroundColor: COLOR.orange, borderRadius: 4,
           barPercentage: .75, categoryPercentage: .65 }},
        {{ label: 'Stats WAPE', data: rows.map(r => r.stats_wape_pct),
           backgroundColor: COLOR.lightBlue, borderRadius: 4,
           barPercentage: .75, categoryPercentage: .65 }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{
              label: c => ' ' + c.dataset.label + ': ' + Number(c.parsed.y).toFixed(1) + '%',
              afterBody: items => {{
                const i = items[0].dataIndex;
                const r = rows[i];
                const ln = [];
                if (r.mkt_wins != null && r.stats_wins != null)
                  ln.push('Win-rate: mkt ' + r.mkt_wins + ' / stats ' + r.stats_wins);
                if (r.binom_p != null) ln.push('binom p = ' + Number(r.binom_p).toFixed(3));
                return ln;
              }}
            }}
          }})
        }},
        scales: {{
          y: {{ title: {{ display: true, text: 'WAPE (%)' }},
                grid: {{ color: 'rgba(91,107,128,.10)' }},
                ticks: {{ callback: v => v.toFixed(0) + '%' }} }},
          x: {{ grid: {{ display: false }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }},
        interaction: {{ mode: 'index', intersect: false }}
      }}
    }});
  }})();

  // ---- WAPE by horizon (grouped bar) ----
  (function() {{
    const ctx = document.getElementById('chH2HByHorizon');
    if (!ctx) return;
    const rows = (H.by_horizon || []).slice().sort((a, b) => Number(a.horizon) - Number(b.horizon));
    const labels = rows.map(r => {{
      const h = Number(r.horizon);
      if (h === 0) return 'Same month';
      if (h === 1) return '1 month ahead';
      return h + ' months ahead';
    }});
    new Chart(ctx, {{
      type: 'bar',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing WAPE', data: rows.map(r => r.mkt_wape_pct),
           backgroundColor: COLOR.orange, borderRadius: 4,
           barPercentage: .75, categoryPercentage: .65 }},
        {{ label: 'Stats WAPE', data: rows.map(r => r.stats_wape_pct),
           backgroundColor: COLOR.lightBlue, borderRadius: 4,
           barPercentage: .75, categoryPercentage: .65 }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{
              label: c => ' ' + c.dataset.label + ': ' + Number(c.parsed.y).toFixed(1) + '%',
              afterBody: items => {{
                const i = items[0].dataIndex;
                const r = rows[i];
                const ln = ['n cells: ' + r.n_cells];
                if (r.mkt_wins != null && r.stats_wins != null)
                  ln.push('Win-rate: mkt ' + r.mkt_wins + ' / stats ' + r.stats_wins);
                if (r.binom_p != null) ln.push('binom p = ' + Number(r.binom_p).toFixed(3));
                return ln;
              }}
            }}
          }})
        }},
        scales: {{
          y: {{ title: {{ display: true, text: 'WAPE (%)' }},
                grid: {{ color: 'rgba(91,107,128,.10)' }},
                ticks: {{ callback: v => v.toFixed(0) + '%' }} }},
          x: {{ title: {{ display: true, text: 'Lead time (snapshot vs forecast month)' }}, grid: {{ display: false }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }},
        interaction: {{ mode: 'index', intersect: false }}
      }}
    }});
  }})();

  // ---- Top contributors table ----
  renderTable('tblH2HContrib', H.top_contributors, [
    {{ key: 'product_code', label: 'SKU' }},
    {{ key: 'actual_sum', label: 'Actual (units, 5 mo)', numeric: true,
       fmt: v => Math.round(Number(v)).toLocaleString() }},
    {{ key: 'abs_err_sum', label: 'Abs err sum', numeric: true,
       fmt: v => Math.round(Number(v)).toLocaleString() }},
    {{ key: 'wape_pct', label: 'WAPE', numeric: true,
       fmt: v => Math.round(Number(v)) + '%',
       colorize: v => Number(v) > 40 ? 'bad' : (Number(v) > 20 ? 'warn' : '') }},
    {{ key: 'bias_units', label: 'Net bias (units)', numeric: true,
       fmt: v => (Number(v) >= 0 ? '+' : '') + Math.round(Number(v)).toLocaleString(),
       colorize: v => Math.abs(Number(v)) > 200 ? 'bad' : '' }},
    {{ key: 'share_pct', label: 'Share of mkt abs err', numeric: true,
       fmt: v => Math.round(Number(v)) + '%' }}
  ]);

  // ---- Trajectory charts for the three pattern SKUs ----
  function renderTraj(sku, canvasId, noteId) {{
    const ctx = document.getElementById(canvasId);
    if (!ctx) return;
    const tj = (H.trajectories || {{}})[sku];
    if (!tj) return;
    const note = document.getElementById(noteId);
    if (note) note.textContent = tj.pattern_note || '';
    const snaps = tj.snapshots || [];
    const labels = snaps.map(s => s.snap + ' cycle');
    const mkt = snaps.map(s => s.mkt == null ? null : Number(s.mkt));
    const stats = snaps.map(s => s.stats == null ? null : Number(s.stats));
    const actual = (tj.actual != null && isFinite(Number(tj.actual))) ? Number(tj.actual) : null;
    const actualLine = labels.map(_ => actual);

    const vals = mkt.concat(stats).filter(v => v != null && isFinite(v));
    if (actual != null) vals.push(actual);
    const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 50) / 25) * 25 : 0;
    const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 50) / 25) * 25 : 1000;

    new Chart(ctx, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing May forecast', data: mkt,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
           borderWidth: 3, pointRadius: 6, pointHoverRadius: 9,
           pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
           tension: 0.3, fill: false, spanGaps: false }},
        {{ label: 'Stats May forecast', data: stats,
           borderColor: COLOR.lightBlue, backgroundColor: 'rgba(89,203,232,.10)',
           borderWidth: 3, pointRadius: 6, pointHoverRadius: 9,
           pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0,
           tension: 0.3, fill: false, spanGaps: false }},
        {{ label: actual != null ? 'May actual (' + actual + ')' : 'May actual',
           data: actualLine, borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2,
           pointRadius: 0, pointHoverRadius: 0, fill: false }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: false }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{
              label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : Math.round(c.parsed.y))
            }}
          }})
        }},
        scales: {{
          y: {{ title: {{ display: true, text: 'May-2026 forecast (units)' }},
                min: yMin, max: yMax,
                grid: {{ color: 'rgba(91,107,128,.10)' }},
                ticks: {{ callback: v => Math.round(v) }} }},
          x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 10 }} }} }}
        }},
        interaction: {{ mode: 'index', intersect: false }},
        animation: {{ duration: 900, easing: 'easeOutQuart' }}
      }}
    }});
  }}
  renderTraj('626', 'chH2HTraj626', 'h2hTraj626Note');
  renderTraj('225', 'chH2HTraj225', 'h2hTraj225Note');
  renderTraj('224', 'chH2HTraj224', 'h2hTraj224Note');
}})();


/* -------- EXECUTIVE DASHBOARD ENHANCEMENTS -------- */
function parseNumberParts(text) {{
  const original = (text || '').trim();
  if (original.includes('/')) return {{ animate: false, original }};
  const match = original.match(/^([^\d\-+]*)([\-+]?\d[\d,]*(?:\.\d+)?)(.*)$/);
  if (!match) return {{ animate: false, original }};
  const target = parseFloat(match[2].replace(/,/g, ''));
  if (!isFinite(target)) return {{ animate: false, original }};
  const decimals = (match[2].split('.')[1] || '').length;
  return {{ animate: true, original, prefix: match[1], target, suffix: match[3], decimals }};
}}
function formatKpiValue(v, parts) {{
  const rounded = parts.decimals ? v.toFixed(parts.decimals) : Math.round(v).toLocaleString();
  return (parts.prefix || '') + rounded + (parts.suffix || '');
}}
function animateValue(el) {{
  if (el.dataset.animated === 'true') return;
  const parts = parseNumberParts(el.dataset.finalValue || el.textContent);
  el.dataset.animated = 'true';
  if (!parts.animate) {{ el.textContent = parts.original; return; }}
  const duration = 1350;
  const start = performance.now();
  function tick(now) {{
    const p = Math.min((now - start) / duration, 1);
    const eased = 1 - Math.pow(1 - p, 3);
    el.textContent = formatKpiValue(parts.target * eased, parts);
    if (p < 1) requestAnimationFrame(tick);
    else el.textContent = parts.original;
  }}
  el.textContent = formatKpiValue(0, parts);
  requestAnimationFrame(tick);
}}

const kpiObserver = new IntersectionObserver((entries) => {{
  entries.forEach(e => {{
    if (e.isIntersecting) {{
      animateValue(e.target);
      kpiObserver.unobserve(e.target);
    }}
  }});
}}, {{ threshold: 0.35 }});
document.querySelectorAll('.kpi-value').forEach(el => {{
  el.dataset.finalValue = el.textContent.trim();
  kpiObserver.observe(el);
}});

const revealObserver = new IntersectionObserver((entries) => {{
  entries.forEach(e => {{
    if (e.isIntersecting) {{
      e.target.classList.add('is-visible');
      revealObserver.unobserve(e.target);
    }}
  }});
}}, {{ threshold: 0.12 }});
document.querySelectorAll('.panel, .big-picture').forEach(el => {{
  el.classList.add('reveal');
  revealObserver.observe(el);
}});

// Active-nav scrollspy: walk sections in DOM order and activate the last one
// whose top has crossed the viewport offset. More robust than IntersectionObserver
// when sections have very different heights — guarantees the active link advances
// past the first/tallest section and lands on the final section at page bottom.
(function activeNavScrollspy() {{
  const navLinks = Array.from(document.querySelectorAll('nav a[href^="#"]'));
  const sections = navLinks
    .map(a => document.getElementById(a.getAttribute('href').slice(1)))
    .filter(Boolean);
  const offset = 100;  // px below viewport top — accounts for sticky nav height

  function update() {{
    const scrollY = window.scrollY + offset;
    let activeIdx = 0;
    for (let i = 0; i < sections.length; i++) {{
      if (sections[i].offsetTop <= scrollY) activeIdx = i;
    }}
    navLinks.forEach((a, i) => a.classList.toggle('active', i === activeIdx));
  }}

  window.addEventListener('scroll', update, {{ passive: true }});
  window.addEventListener('resize', update);
  update();
}})();

/* Resize trend-context charts on first open (charts inside a closed <details>
   bind to 0x0 canvas; ResizeObserver mostly handles this but be explicit). */
(function trendContextResize() {{
  const det = document.getElementById('trend-context');
  if (!det) return;
  det.addEventListener('toggle', () => {{
    if (!det.open) return;
    ['chTraj', 'chBookings'].forEach(id => {{
      const c = Chart.getChart(document.getElementById(id));
      if (c) c.resize();
    }});
  }}, {{ once: true }});
}})();

const footer = document.createElement('div');
footer.className = 'footer';
footer.innerHTML = '<div>Source: SKU 626 D100 trailing-3-month (Mar-May 2026) forecast-miss investigation. Units-denominated; dollar figures use dim_product standard price for ranking context.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
