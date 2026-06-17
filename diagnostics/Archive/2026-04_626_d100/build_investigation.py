"""
626 D100 April 2026 forecast-miss investigation.

Pulls history, snapshot reconstruction, marketing trajectory, holdout backtest,
SF features, and August's portfolio comparator from Forecast_Database. Writes
intermediate CSVs to ./data/ and renders ./626_d100_investigation.html with
Midmark-branded Chart.js visuals.

Cloned from diagnostics/2026-04_225_d100/build_investigation.py. Constants block
below is the only thing a future SKU clone needs to edit; everything else flows
from those four values plus the marketing-manager auto-lookup. Narrative blocks
embedded in the HTML template are story-specific and were rewritten for 626's
"both estimators missed, opposite directions" framing.

Run from the v4 repo root:
    python diagnostics/2026-04_626_d100/build_investigation.py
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
APRIL = pd.Timestamp("2026-04-01")
HISTORY_START = pd.Timestamp("2024-01-01")

# Reuse the head-to-head sibling's pulls + grid/scorecard helpers so the
# "Q: would the stats model have done better?" section pulls fresh data
# from the same code path that produced the standalone analysis.
_H2H_DIR = DIAG_DIR.parent / "2026-04_med_tables_head_to_head"
if str(_H2H_DIR) not in sys.path:
    sys.path.insert(0, str(_H2H_DIR))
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
           AND month_start <= '2026-04-01'
         ORDER BY product_code, month_start
        """,
        tuple(products) + (HISTORY_START.date(),),
    )


def pull_stats_apr_trajectory() -> pd.DataFrame:
    return q(
        """
        SELECT product_code, bu_code, run_id, model_type, forecast_value,
               horizon_months_ahead, training_end, recommended_model,
               source_file, load_dtm
          FROM fact_forecast_monthly
         WHERE product_code = ?
           AND bu_code = ?
           AND forecast_month = '2026-04-01'
           AND recommended_model = 1
         ORDER BY load_dtm
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU),
    )


def pull_stats_apr_per_run_month() -> pd.DataFrame:
    """One stats April-2026 forecast per calendar run-month (latest run wins).

    Mirrors the run_month bucketing logic in dbo.vw_forecast_upload_monthly:
    extracts run_month_start from the YYYYMMDD substring of run_id (with the
    same TRY_CONVERT/RUN_ prefix handling), drops rows whose run_id date does
    not parse, partitions by (run_month_start, training_end) and picks the
    latest load_dtm. The (run_month, training_end) partition is intentional:
    within a single calendar run-month, multiple runs can land with the same
    training cutoff (e.g. SKU 626's April 2026 cycle fired on Apr-1 and again
    on Apr-14, both at training_end='2026-03-01'); the latest load_dtm is the
    canonical published value for that month, matching vw_forecast_upload_monthly.
    """
    return q(
        """
        WITH with_bucket AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm, f.horizon_months_ahead, f.training_end,
                 DATEFROMPARTS(
                   YEAR(TRY_CONVERT(date,
                     STUFF(STUFF(SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8), 5, 0, N'-'), 8, 0, N'-'))),
                   MONTH(TRY_CONVERT(date,
                     STUFF(STUFF(SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8), 5, 0, N'-'), 8, 0, N'-'))),
                   1
                 ) AS run_month_start
            FROM fact_forecast_monthly f
           WHERE f.product_code = ?
             AND f.bu_code = ?
             AND f.forecast_month = '2026-04-01'
             AND f.recommended_model = 1
             AND TRY_CONVERT(date,
                   STUFF(STUFF(SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8), 5, 0, N'-'), 8, 0, N'-')
                 ) IS NOT NULL
        ),
        ranked AS (
          SELECT *,
                 ROW_NUMBER() OVER (PARTITION BY run_month_start, training_end ORDER BY load_dtm DESC) AS rn
            FROM with_bucket
        ),
        latest_per_month AS (
          SELECT *,
                 ROW_NUMBER() OVER (PARTITION BY run_month_start ORDER BY load_dtm DESC) AS rn_month
            FROM ranked
           WHERE rn = 1
        )
        SELECT run_month_start, forecast_value, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM latest_per_month
         WHERE rn_month = 1
         ORDER BY run_month_start
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational stats forecast per forecast_month for the primary SKU.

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
           AND forecast_month <= '2026-04-01'
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU),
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
         ORDER BY product_code_raw, snapshot_month, forecast_month
        """,
        tuple(raw_codes),
    )


def pull_holdout_backtest(run_id: str) -> pd.DataFrame:
    return q(
        """
        SELECT run_id, model, forecast_date, months_ahead, snapshot_month,
               actual, forecast, (forecast - actual) AS residual
          FROM fact_holdout_forecast_actuals_detail
         WHERE product_code = ?
           AND bu_code = ?
           AND run_id = ?
           AND forecast_date >= '2025-04-01'
         ORDER BY forecast_date, model
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, run_id),
    )


def pull_model_rankings(run_id: str) -> pd.DataFrame:
    return q(
        """
        SELECT run_id, model, model_type, regressor_name, regressor_lag,
               test_mae, wape, bias, abs_bias_pct,
               regressor_corr_pearson, regressor_corr_spearman,
               candidate, used_bias_override, rank_by_test_mae
          FROM fact_model_rankings
         WHERE product_code = ?
           AND bu_code = ?
           AND run_id = ?
         ORDER BY rank_by_test_mae
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, run_id),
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
    # Group-key resolution mirrors build_stage_4_7_monthly_totals: each raw
    # row maps to its group_key via fact_sf_product_reference_raw, matching
    # first by Current OSC Product Name, then by Product Code. For 626 this
    # captures all variants (e.g., '626 Non Scale Wired', '626-001/002') that
    # roll up to group_key = '626'; the scale-wired sub-SKUs ('626_S_WD',
    # '626_S_WS') are excluded by the group_key filter.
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
               AND p.month_value <= '2026-04-01'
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

# SKUs whose April trajectory most clearly exemplifies a marketing-override
# failure pattern. These drive the three trajectory charts in the new section.
H2H_TRAJ_SKUS = ("626", "225", "224")
H2H_TRAJ_FM = pd.Timestamp("2026-04-01")
H2H_PATTERN_NOTES = {
    "626": "Over-chase rising trend. Actuals climbed Jan-Mar (171 -> 277 -> 332). "
           "Marketing ramped April from 412 to 702 across cycles while stats held "
           "stable near 350 then trimmed to 305 on the April cycle. Actual: 455.",
    "225": "Reverse direction last-minute. Jan-cycle 465, Feb 415 (right call), "
           "Mar 500 (reversed up against contrary actuals). Actual: 424.",
    "224": "Hold flat while trend rises. Actuals 654 -> 1,051 across Jan-Apr. "
           "Marketing locked April near 837 across all cycles. Actual: 1,051.",
}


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

    # April-2026 trajectory across snapshot cycles for the three pattern SKUs.
    trajectories = {}
    for sku in H2H_TRAJ_SKUS:
        sub = horizon[(horizon["product_code"] == sku)
                      & (horizon["forecast_month"] == H2H_TRAJ_FM)].copy()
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
            "forecast_month": "2026-04",
            "actual": actual_val,
            "snapshots": pts,
            "pattern_note": H2H_PATTERN_NOTES.get(sku, ""),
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
    return payload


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

    print(f"== Stats forecast trajectory for SKU {PRIMARY_PRODUCT} / April 2026 ==", flush=True)
    apr_traj = pull_stats_apr_trajectory()
    apr_traj["forecast_value"] = pd.to_numeric(apr_traj["forecast_value"])
    apr_traj.to_csv(DATA_DIR / "sku626_apr_stats_trajectory.csv", index=False)

    print("== Published stats forecast per month (production runs only) ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "sku626_published_stats.csv", index=False)
    print(stats_pub.to_string(index=False))

    print("== Stats Apr-2026 forecast per calendar run-month ==", flush=True)
    stats_apr_per_run = pull_stats_apr_per_run_month()
    stats_apr_per_run["forecast_value"] = pd.to_numeric(stats_apr_per_run["forecast_value"])
    stats_apr_per_run["run_month_start"] = pd.to_datetime(stats_apr_per_run["run_month_start"])
    stats_apr_per_run["load_dtm"] = pd.to_datetime(stats_apr_per_run["load_dtm"])
    stats_apr_per_run.to_csv(DATA_DIR / "sku626_stats_apr_per_run_month.csv", index=False)
    print(stats_apr_per_run.to_string(index=False))

    print("== Marketing snapshot history ==", flush=True)
    mkt_hist = pull_marketing_history_2026(products)
    mkt_hist["forecast_quantity"] = pd.to_numeric(mkt_hist["forecast_quantity"])
    mkt_hist["forecast_dollars"] = pd.to_numeric(mkt_hist["forecast_dollars"])
    mkt_hist["forecast_month"] = pd.to_datetime(mkt_hist["forecast_month"])
    mkt_hist["snapshot_month"] = pd.to_datetime(mkt_hist["snapshot_month"])
    mkt_hist.to_csv(DATA_DIR / "marketing_history.csv", index=False)

    print("== Holdout backtest (April out-of-sample run) ==", flush=True)
    holdout = pull_holdout_backtest("RUN_20260501_122432Z")
    holdout["actual"] = pd.to_numeric(holdout["actual"])
    holdout["forecast"] = pd.to_numeric(holdout["forecast"])
    holdout["residual"] = pd.to_numeric(holdout["residual"])
    holdout["forecast_date"] = pd.to_datetime(holdout["forecast_date"])
    holdout.to_csv(DATA_DIR / "holdout_apr_models.csv", index=False)

    print("== Model rankings (April out-of-sample run) ==", flush=True)
    rankings = pull_model_rankings("RUN_20260501_122432Z")
    rankings.to_csv(DATA_DIR / "model_rankings_may1.csv", index=False)

    print(f"== SF summary features for SKU {PRIMARY_PRODUCT} ==", flush=True)
    sf = pull_sf_summary()
    sf.to_csv(DATA_DIR / f"sf_summary_{PRIMARY_PRODUCT}.csv", index=False)

    # ---- Canonical primary-SKU monthly table ----
    sku_act = actuals[actuals["product_code"] == PRIMARY_PRODUCT].copy()
    sku_act["month_start"] = pd.to_datetime(sku_act["month_start"])

    mkt_hist_primary = mkt_hist[mkt_hist["product_code_raw"] == f"PROD_{PRIMARY_PRODUCT}"].copy()
    mkt_hist_primary = mkt_hist_primary.rename(columns={"forecast_quantity": "marketing_qty"})
    mkt_latest = (
        mkt_hist_primary.sort_values("snapshot_month")
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "marketing_qty", "snapshot_month"]]
    )

    canonical = sku_act.merge(
        mkt_latest, left_on="month_start", right_on="forecast_month", how="left"
    ).drop(columns=["forecast_month"])
    canonical = canonical.merge(
        stats_pub[["forecast_month", "stats_published"]].rename(
            columns={"forecast_month": "month_start", "stats_published": "stats_qty"}
        ),
        on="month_start", how="left"
    )
    canonical.to_csv(DATA_DIR / "sku626_canonical.csv", index=False)
    print(f"\nCanonical SKU {PRIMARY_PRODUCT} series:")
    print(canonical[["month_start", "actuals", "stats_qty", "marketing_qty"]].to_string(index=False))

    apr_snap_evolution = (
        mkt_hist_primary[mkt_hist_primary["forecast_month"] == APRIL]
        [["snapshot_month", "marketing_qty", "load_dtm"]]
        .sort_values("snapshot_month")
        .copy()
    )
    apr_snap_evolution["load_dtm"] = pd.to_datetime(apr_snap_evolution["load_dtm"])
    apr_snap_evolution.to_csv(DATA_DIR / "sku626_apr_marketing_snapshot_evolution.csv", index=False)

    # Portfolio April comparison
    apr_act = actuals[actuals["month_start"] == APRIL.date()].copy()
    raw_map = {p: f"PROD_{p}" for p in products}
    raw_map["103/203"] = "103/203 TREATMENT TABLES"
    apr_act["raw_code"] = apr_act["product_code"].map(raw_map)

    mkt_apr = mkt_hist[mkt_hist["forecast_month"] == APRIL].copy()
    mkt_apr_latest = (
        mkt_apr.sort_values("snapshot_month")
        .drop_duplicates("product_code_raw", keep="last")
    )
    port_cmp = apr_act.merge(
        mkt_apr_latest[["product_code_raw", "forecast_quantity", "snapshot_month"]],
        left_on="raw_code", right_on="product_code_raw", how="left"
    ).rename(columns={"actuals": "apr_actual", "forecast_quantity": "apr_marketing"})
    port_cmp["apr_actual"] = pd.to_numeric(port_cmp["apr_actual"])
    port_cmp["apr_marketing"] = pd.to_numeric(port_cmp["apr_marketing"])
    port_cmp["err"] = port_cmp["apr_marketing"] - port_cmp["apr_actual"]
    port_cmp["err_pct"] = (port_cmp["err"] / port_cmp["apr_actual"] * 100).where(port_cmp["apr_actual"] > 0)
    port_cmp = port_cmp.sort_values("err", ascending=False)
    port_cmp.to_csv(DATA_DIR / "august_portfolio_apr_marketing_vs_actual.csv", index=False)

    port_total_actual = port_cmp["apr_actual"].sum()
    port_total_mkt = port_cmp["apr_marketing"].sum()
    port_wape = port_cmp["err"].abs().sum() / port_total_actual if port_total_actual else None
    port_signed = (port_total_mkt - port_total_actual) / port_total_actual if port_total_actual else None
    n_over = int((port_cmp["err"] > 0).sum())
    n_under = int((port_cmp["err"] < 0).sum())
    print("\nAugust's Medical Tables portfolio -- April marketing vs actual:")
    print(port_cmp[["product_code", "apr_actual", "apr_marketing", "err", "err_pct", "snapshot_month"]].to_string(index=False))
    print(f"  totals: actual={port_total_actual:.0f} marketing={port_total_mkt:.0f} "
          f"err=+{port_total_mkt - port_total_actual:.0f} signed={port_signed*100:+.1f}% WAPE={port_wape*100:.1f}%")

    # ---- Cross-section x time grid: 14 SKUs x Jan-Apr 2026.
    # For each (SKU, forecast_month) cell, marketing forecast = the latest
    # snapshot whose snapshot_month <= forecast_month. With the Jan-2026
    # backfill loaded this resolves to:
    #   Jan -> 2026-01-01 (backfill)
    #   Feb -> 2026-02-01
    #   Mar -> 2026-03-01
    #   Apr -> 2026-03-01 (no 2026-04 snapshot exists; March cycle was the
    #                     last opportunity to set April)
    grid_months = [pd.Timestamp(s) for s in ["2026-01-01", "2026-02-01", "2026-03-01", "2026-04-01"]]
    # 103/203 is in dim_product but marketing's production spreadsheet has not
    # been forecasting it; the only history on record is the Jan-1 backfill.
    # Excluding it keeps the grid to the 14 SKUs marketing actively forecasts.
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

    print("\nMed Tables portfolio cross-section x time (Jan-Apr 2026):")
    month_summary = (
        portfolio_grid.groupby("forecast_month")["direction"]
        .value_counts().unstack(fill_value=0)
        .reindex(columns=["over", "under", "flat", "none"], fill_value=0)
    )
    print(month_summary.to_string())

    # ---- Head-to-head: marketing vs stats, Med Tables Jan-Apr 2026 ----
    print("\n== Head-to-head: marketing vs stats on the Med Tables panel ==", flush=True)
    head_to_head_payload = build_head_to_head_payload(actuals)

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, apr_traj, holdout, rankings, sf,
                      apr_snap_evolution, port_cmp,
                      port_total_actual, port_total_mkt, port_wape, port_signed,
                      n_over, n_under, stats_apr_per_run, portfolio_grid,
                      head_to_head_payload)
    out_html = DIAG_DIR / "626_d100_investigation.html"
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


def build_html(canonical, apr_traj, holdout, rankings, sf,
               apr_snap_evolution, port_cmp,
               port_total_actual, port_total_mkt, port_wape, port_signed,
               n_over, n_under, stats_apr_per_run, portfolio_grid,
               head_to_head_payload) -> str:
    can = canonical.copy()
    can["month_start"] = pd.to_datetime(can["month_start"])
    can = can.sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "stats_qty", "marketing_qty", "bookings"]].copy()
    can_json = jsonify(can_for_chart)

    # Marketing April-2026 snapshots — keep all snapshots through the
    # investigation month inclusive (Jan/Feb/Mar/Apr for April-2026). The
    # investigation-month marketing snapshot is a carryover restatement of
    # the prior cycle's committed value (marketing cannot revise after the
    # prior cycle closes), so the point matches the prior cycle within
    # rounding — but it must be present so this chart matches the per-SKU
    # trajectory charts further down the page. Used downstream by the hero
    # chart (mkt_by_month) and the headline KPI (mkt_last_row).
    mkt_snap = apr_snap_evolution.copy()
    mkt_snap["snapshot_month"] = pd.to_datetime(mkt_snap["snapshot_month"])
    mkt_snap["load_dtm"] = pd.to_datetime(mkt_snap["load_dtm"])
    mkt_snap = mkt_snap[mkt_snap["snapshot_month"] <= APRIL].copy()
    mkt_snap = mkt_snap.sort_values("snapshot_month")
    mkt_snap["marketing_qty"] = pd.to_numeric(mkt_snap["marketing_qty"]).round(0).astype(int)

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

    # Forward-pipeline view per snapshot: for each Jan-Apr-26 snapshot, sum
    # factored pipeline units by close month over the 4 forward months. The
    # chSfPipelineVol chart turns this into grouped bars per close month with
    # the actual shipments overlaid; reader can eyeball whether pipeline was
    # a useful lead signal for what eventually booked.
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

    # Actuals overlay — units shipped by close month, 2026 only.
    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01")]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    port = port_cmp.copy().dropna(subset=["apr_marketing"])
    for c in ["apr_actual", "apr_marketing", "err"]:
        port[c] = pd.to_numeric(port[c], errors="coerce").round(0)
    port["err_pct"] = pd.to_numeric(port["err_pct"], errors="coerce").round(0)
    port = port.sort_values("apr_actual", ascending=False)
    port_json = jsonify(port[["product_code", "apr_actual", "apr_marketing", "err", "err_pct"]])

    # Headline KPI panel: one canonical stats April value, defined as the
    # latest run published within the April calendar run-month. This matches
    # vw_forecast_upload_monthly's "latest run per run_month" convention; for
    # SKU 626 the April-cycle had two builds (Apr-1 and Apr-14) at the same
    # training cutoff, and 305 (Apr-14) is the canonical April number.
    apr_actual_row = can_for_chart[can_for_chart["month_start"] == APRIL]
    if not apr_actual_row.empty and pd.notna(apr_actual_row.iloc[0]["actuals"]):
        kpi_actual = int(round(float(apr_actual_row.iloc[0]["actuals"])))
    else:
        kpi_actual = 455
    stats_apr_row = stats_apr_per_run[stats_apr_per_run["run_month_start"] == APRIL]
    if not stats_apr_row.empty:
        kpi_stats = int(round(float(stats_apr_row.iloc[0]["forecast_value"])))
    else:
        kpi_stats = 305
    mkt_last_row = mkt_snap.iloc[-1] if len(mkt_snap) else None
    kpi_marketing = int(mkt_last_row["marketing_qty"]) if mkt_last_row is not None else 702
    kpi = {
        "actual": kpi_actual,
        "stats": kpi_stats,
        "stats_pct": round((kpi_stats - kpi_actual) / kpi_actual * 100, 1) if kpi_actual else 0.0,
        "marketing": kpi_marketing,
        "marketing_pct": round((kpi_marketing - kpi_actual) / kpi_actual * 100, 1) if kpi_actual else 0.0,
        "port_actual": int(round(port_total_actual)),
        "port_marketing": int(round(port_total_mkt)),
        "port_signed_pct": round(port_signed * 100, 1),
        "port_wape_pct": round(port_wape * 100, 1),
        "n_over": n_over,
        "n_under": n_under,
    }
    kpi_json = json.dumps(kpi)

    # ---- Hero chart data: shared month buckets (Jan/Feb/Mar/Apr) keyed by
    # calendar run-month for stats and snapshot-month for marketing. Both
    # series align to the same x-axis; missing months render as gaps (no
    # phantom points). Horizontal actual anchor at 424. ----
    month_order = ["Jan", "Feb", "Mar", "Apr"]
    stats_by_month = {
        pd.Timestamp(r["run_month_start"]).strftime("%b"): int(round(float(r["forecast_value"])))
        for _, r in stats_apr_per_run.iterrows()
    }
    mkt_by_month = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): int(round(float(r["marketing_qty"])))
        for _, r in mkt_snap.iterrows()
    }
    stats_series = [
        {"month": m, "value": stats_by_month.get(m)} for m in month_order
    ]
    mkt_series = [
        {"month": m, "value": mkt_by_month.get(m)} for m in month_order
    ]
    hero = {
        "months": month_order,
        "stats": stats_series,
        "marketing": mkt_series,
        "actual": int(kpi["actual"]),
    }
    hero_json = json.dumps(hero)

    # ---- Timeline events: one beat per calendar month in the planning window.
    # Month-only labels (no day-of-month). The March cycle is the inflection —
    # both sides had the same Jan+Feb inputs and made opposite calls. ----
    def _val_for_month(df, month_col, val_col, target_iso):
        m = df[df[month_col] == pd.Timestamp(target_iso)]
        if m.empty or pd.isna(m.iloc[0][val_col]):
            return None
        return int(round(float(m.iloc[0][val_col])))

    jan_actual = _val_for_month(can_for_chart, "month_start", "actuals", "2026-01-01")
    feb_actual = _val_for_month(can_for_chart, "month_start", "actuals", "2026-02-01")
    apr_actual_val = _val_for_month(can_for_chart, "month_start", "actuals", "2026-04-01") or int(kpi["actual"])
    jan_bookings = _val_for_month(can_for_chart, "month_start", "bookings", "2026-01-01")

    def _stats_for_run_month(target_iso):
        m = stats_apr_per_run[stats_apr_per_run["run_month_start"] == pd.Timestamp(target_iso)]
        if m.empty or pd.isna(m.iloc[0]["forecast_value"]):
            return None
        return int(round(float(m.iloc[0]["forecast_value"])))

    stats_feb_cycle = _stats_for_run_month("2026-02-01")
    stats_mar_cycle = _stats_for_run_month("2026-03-01")
    stats_apr_cycle = _stats_for_run_month("2026-04-01")

    mkt_by_month_lookup = {
        pd.Timestamp(r["snapshot_month"]).strftime("%Y-%m"): int(r["marketing_qty"])
        for _, r in mkt_snap.iterrows()
    }
    mkt_feb_cycle = mkt_by_month_lookup.get("2026-02")
    mkt_mar_cycle = mkt_by_month_lookup.get("2026-03")
    raise_delta = (mkt_mar_cycle - mkt_feb_cycle) if (mkt_mar_cycle is not None and mkt_feb_cycle is not None) else None

    if jan_bookings:
        if jan_bookings >= 1_000_000:
            bk = f", January bookings ${jan_bookings/1_000_000:.2f}M (~half typical)"
        else:
            bk = f", January bookings ${jan_bookings/1_000:,.0f}K"
    else:
        bk = ""

    # January: actuals + bookings signal down
    jan_label = (
        f"January actuals land at {jan_actual} units{bk} — signal: down"
        if jan_actual is not None
        else "January actuals not yet available"
    )

    # February: marketing sets first April number; Feb actuals land
    feb_parts = []
    if mkt_feb_cycle is not None:
        feb_parts.append(f"Marketing February cycle sets April at {mkt_feb_cycle}")
    if feb_actual is not None:
        feb_parts.append(f"February actuals land at {feb_actual} units — signal: still down")
    feb_label = "; ".join(feb_parts) if feb_parts else "February cycle"

    # March: the decision moment — same inputs, opposite calls
    mar_bits = []
    if stats_feb_cycle is not None and stats_mar_cycle is not None:
        s_delta = stats_mar_cycle - stats_feb_cycle
        if s_delta <= -2:
            mar_bits.append(f"stats lowers April {stats_feb_cycle} → {stats_mar_cycle} on the same Jan-Feb actuals")
        elif s_delta >= 2:
            mar_bits.append(f"stats raises April {stats_feb_cycle} → {stats_mar_cycle} on the same Jan-Feb actuals")
        else:
            mar_bits.append(f"stats holds April flat at {stats_mar_cycle} on the same Jan-Feb actuals")
    elif stats_mar_cycle is not None:
        mar_bits.append(f"stats March-cycle April forecast = {stats_mar_cycle}")
    if mkt_feb_cycle is not None and mkt_mar_cycle is not None and raise_delta is not None:
        pct_raise = round((raise_delta / mkt_feb_cycle) * 100) if mkt_feb_cycle else None
        pct_str = f", +{pct_raise}%" if pct_raise is not None else ""
        mar_bits.append(f"marketing raises April {mkt_feb_cycle} → {mkt_mar_cycle} ({raise_delta:+d} units{pct_str})")
    mar_label = "March cycle (decision moment): " + "; ".join(mar_bits) if mar_bits else "March cycle"

    # April: stats April-cycle refine; actuals land
    apr_bits = []
    if stats_apr_cycle is not None:
        apr_bits.append(f"stats April-cycle refines April to {stats_apr_cycle}")
    apr_bits.append(f"April actuals land at {apr_actual_val} units")
    apr_label = "; ".join(apr_bits)

    events = [
        {"month": "2026-01", "kind": "actual",    "label": jan_label},
        {"month": "2026-02", "kind": "mixed",     "label": feb_label},
        {"month": "2026-03", "kind": "marketing", "inflection": True, "label": mar_label},
        {"month": "2026-04", "kind": "actual",    "label": apr_label},
    ]
    events_json = json.dumps(events)

    # ---- Portfolio cross-section x time payload: 14 SKUs x Jan-Apr 2026.
    # Powers the new subsection inside #portfolio. ----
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
        hero_json=hero_json, events_json=events_json,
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
<title>Midmark Forecast Investigation - SKU 626 - April 2026</title>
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
        <h1>April 2026 forecast investigation
          <span class="accent">SKU 626 - Medical exam table - Medical Tables portfolio</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D100 Medical</strong></span>
          <span>Product family <strong>Medical Tables</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> April 2026 &middot; SKU deep dive</div>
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
      <h2>Headline - what happened in April 2026</h2>
      <div class="kpi-grid" style="grid-template-columns:repeat(3,1fr);">
        <div class="kpi actual">
          <div class="kpi-label">Actual</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">units shipped</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats April forecast</div>
          <div class="kpi-value" id="kpiStats"></div>
          <span class="kpi-delta" id="kpiStatsDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Marketing April forecast</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>Reframe.</strong> Both estimators missed in opposite directions. Marketing finished +54% over (702 vs 455); the published April stats forecast finished &minus;33% under (305 vs 455). The two estimators reacted to the same Q1 inputs in opposite directions &mdash; marketing raised April by 290 units across three cycles, while stats trimmed April by about 50 units across the same window.
      </div>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why the miss was worse than it had to be</h2>
      <p class="small">Three reasons the marketing forecast diverged from actuals at the one moment it could be set. Each beat anchors to the section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>Direction divergence</h3>
          <p>Stats trimmed April across cycles &mdash; <strong>355 &rarr; 351 &rarr; 350 &rarr; 305</strong> &mdash; while marketing raised April every cycle <strong>412 &rarr; 537 &rarr; 702</strong>. Same data, opposite reactions &mdash; opposite signs.</p>
          <a href="#snapshots" class="beat-link">See the divergence &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>The bookings signal</h3>
          <p>February 2026 bookings hit <strong>$4.72M (+43% YoY)</strong> &mdash; the biggest single-month positive signal in the window. The model uses Bookings(t-2) as a SARIMAX exog regressor, so February bookings feed directly into the April forecast. The published April BLEND did not act on this signal strongly enough; the bookings-feature candidate models were down-weighted at the time of the April publish.</p>
          <a href="#trend-context" class="beat-link">See the signals &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>Stats trimmed at the wrong moment</h3>
          <p>The April cycle trimmed April by 45 units (350 &rarr; 305), driven by the new March 2026 actual (332) landing as the 1-step training point. The cycle that should have read the Q1 bookings rebound as confirming evidence instead read the Q1-actuals dip as down-pressure on the level.</p>
          <a href="#snapshots" class="beat-link">See the decision moment &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each side move, and what could they see at the time?</h2>
      <p class="small">One beat per planning cycle. The March cycle is the inflection &mdash; both sides had the same Jan + Feb inputs and made opposite calls.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="comparison">
    <div class="panel accent">
      <h2>Q: What did each side think April would be &mdash; and in which cycle?</h2>
      <p class="small">X-axis is the forecast cycle. Stats was steady near 350 from January through March, then settled at 305 on the April cycle. Marketing climbed from 412 to 702 across its January, February, and March cycles &mdash; raising April by +290 units (+71%) cumulatively. The April-cycle marketing point is the carryover restatement of that March commitment (marketing cannot revise after the March cycle closes). The horizontal anchor is the realized April actual (455 units).</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats forecast for April-2026 (one per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing forecast for April-2026 (one per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>April actual</span>
      </div>
      <div class="chart-wrap"><canvas id="chHero"></canvas></div>
    </div>
  </section>

  <section id="snapshots">
    <div class="panel">
      <h2>Reading the divergence</h2>
      <p class="small"><strong>Stats trajectory.</strong> Stats was remarkably stable near <strong>350</strong> from January through March cycles (355 / 351 / 350). The April cycle settled at <strong>305</strong> &mdash; a 45-unit trim driven by the new March 2026 actual (=332) landing as the 1-step training point.</p>
      <p class="small"><strong>Marketing trajectory.</strong> Marketing climbed every cycle: <strong>412 (Jan) &rarr; 537 (Feb) &rarr; 702 (Mar)</strong> &mdash; a +71% lift over three snapshots. The +165-unit February&rarr;March raise is the single biggest one-cycle move in the panel.</p>

      <div class="warn">
        <strong>Investigation question for marketing:</strong> The actuals trend was rising (171 &rarr; 277 &rarr; 332 &rarr; 455 = +95% January-to-March, then +37% March-to-April). Marketing read the direction correctly. The error was magnitude: marketing's forecast climbed 71% while the trend climbed ~60-65%. What signal supported ending at <strong>702</strong> specifically vs holding the February number <strong>537</strong> &mdash; which would have come within 82 units of actual?
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What signals were available in the March cycle window &mdash; and which one was loudest?</h2>
      <p class="small"><strong>February 2026 bookings spiked to $4.72M (+43% YoY) for SKU 626</strong> &mdash; the biggest single-month positive signal in the window. The model uses Bookings(t-2) as a SARIMAX exog regressor; that lag means February bookings flow into the April forecast. The published April BLEND did not act on this signal strongly enough &mdash; the bookings-feature candidate models had been down-weighted by the blend at the time of the April publish.</p>

      <h3>Salesforce pipeline trajectory</h3>
      <p class="small"><em>What this chart shows:</em> Open Opportunities and pipeline activity from late 2025 through Q1 2026. For SKU 626 the pipeline grew significantly (open opps 237 &rarr; 339, total price $26.4M &rarr; $45.7M). But the SARIMAX-on-SF-features candidates have weak in-sample correlations with shipments (|r| &lt; 0.31 across all SF features), so the blend correctly down-weights them.</p>
      <div class="chart-wrap"><canvas id="chSfOpen"></canvas></div>

      <h3>Pipeline predictions vs actuals &mdash; did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26, Feb-26, Mar-26, Apr-26 &mdash; faded to vivid). Each bar is the probability-weighted (factored) pipeline units that snapshot was carrying for that close month. The bold dark markers show <strong>actual shipments</strong>. At any close month with an actual, compare the bars to the marker: if successive bars climb toward the actual = pipeline was a useful lead signal. If they sit way above or below the actual = the pipeline outlook was structurally biased and should be discounted in forecast revisions. For 626 specifically, the question is whether the rising $-pipeline ($26M&rarr;$46M) translated into a forward unit outlook that tracked the 455 April actual.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <h3>Bookings vs shipments ratio (ASP proxy)</h3>
      <p class="small"><em>What this chart shows:</em> Monthly $bookings divided by units shipped &mdash; rough ASP proxy. For SKU 626 the ratio hovers in the $5&ndash;6K range. The February 2026 spike represents real signal: a large bookings volume that should propagate forward via the lag-2 SARIMAX path.</p>
      <div class="chart-wrap"><canvas id="chRatio"></canvas></div>

      <div class="takeaway">
        <strong>Synthesis.</strong> The bookings signal was loud and the correct direction. The model is designed to use it via SARIMAX bookings-lag candidates, but at April publish those candidates carried low blend weight. Marketing did not directly use bookings either &mdash; their forecast moved <em>further</em> in the right direction than the actuals (+71% lift on a ~60-65% trend) and overshot.
      </div>
      <div class="warn">
        <strong>What the per-snapshot pipeline chart adds.</strong> Factored pipeline units for the April close month climbed snapshot-by-snapshot &mdash; 147 (Jan snap) &rarr; 244 (Feb) &rarr; 386 (Mar) &mdash; directionally right but still ~15% below the 455 actual at every reading. Marketing's 702 sat ~80% above the highest pipeline reading, so the over-shoot was not a case of marketing tracking pipeline; it was an independent multiplier applied on top of an already-rising signal. A marketing manager anchored to the Mar-snap factored pipeline (386 units) instead of the +71% lift would have cut the over-shoot by ~300 units.
      </div>
    </div>
  </section>

  <section id="portfolio">
    <div class="panel">
      <h2>Q: Was 626 a one-off, or systemic across the portfolio?</h2>
      <div class="takeaway">
        <strong>SKU 626 is the single largest absolute over-shoot in the portfolio (+247 units, +54%).</strong> The April Medical Tables portfolio came in <strong>+7% over</strong> at the rollup with <strong>21% WAPE</strong>, and <strong>9 of 14 SKUs over-shot</strong>. The 626 family (626 + 626_S_WD + 626_S_WS) alone contributes <strong>+325 units</strong> of the +292 net portfolio over-shoot &mdash; without it, August's portfolio would be net under.
      </div>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Portfolio actual</div>
          <div class="kpi-value" id="kpiPortActual"></div>
          <span class="kpi-delta" id="kpiPortActualDelta" style="background:#F1F5F9;color:var(--mm-blue);"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Portfolio marketing</div>
          <div class="kpi-value" id="kpiPortMkt"></div>
          <span class="kpi-delta" id="kpiPortMktDelta"></span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Portfolio WAPE</div>
          <div class="kpi-value" id="kpiPortWape"></div>
          <span class="kpi-delta warn">aggregate error</span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">Over / Under split</div>
          <div class="kpi-value" id="kpiPortSplit"></div>
          <span class="kpi-delta" id="kpiPortSplitDelta"></span>
        </div>
      </div>
      <div class="chart-wrap tall"><canvas id="chPortfolio"></canvas></div>
      <table id="tblPort"></table>
      <p class="small">SKU-level variance ranged from -20% to +153%. Positive and negative SKUs partially offset at the rollup, but the directional bias is portfolio-wide, not specific to 626. The 626 family (626 + 626_S_WD + 626_S_WS) accounts for 20% of marketing's total absolute error across Jan-Apr 2026.</p>

      <hr class="section-rule" style="border:none;border-top:1px solid var(--line);margin:1.75rem 0 1.25rem;" />

      <h3>Q: Was April's miss part of a broader pattern across Q1?</h3>
      <p class="small">Same 14 Med Tables SKUs, now across the four months from January through April 2026. Each cell is one (SKU, month) marketing forecast vs the realized actual; January figures use the January backfill snapshot, February uses the February cycle, March uses the March cycle, and April uses the March-cycle forecast (marketing's last opportunity to set April). The chart counts how many of the 14 SKUs over-shot vs under-shot in each month. The April-626 result sits in the right-most column and is the largest single absolute over-shoot in the panel.</p>

      <div class="kpi-grid" style="grid-template-columns:repeat(3,1fr);">
        <div class="kpi marketing">
          <div class="kpi-label">SKU-month cells over</div>
          <div class="kpi-value" id="kpiGridOver">&mdash;</div>
          <span class="kpi-delta" id="kpiGridOverDelta" style="background:#F1F5F9;color:var(--mm-blue);">of 56 portfolio cells</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Months majority over</div>
          <div class="kpi-value" id="kpiGridMonthsOver">&mdash;</div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">of 4 months</span>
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
      <p class="small">A direction-of-error pattern alone (e.g. &quot;9 of 14 over&quot;) does not show marketing was worse than what we could do internally. This section is the apples-to-apples comparison: marketing's freshest forecast vs the production stats model on the same 14-SKU Med Tables panel, same forecast months (Jan&ndash;Apr 2026), same actuals. The grid is 56 cells per forecaster.</p>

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
      <p class="small">Stratifying the aggregate by forecast_month surfaces where the gap actually lives. Jan/Feb/Mar are essentially tied; April is the month that drives the result.</p>
      <div class="chart-wrap"><canvas id="chH2HByMonth"></canvas></div>

      <h3 id="h2hByHorizonHeading">WAPE by lead time &mdash; April-2026 forecasts only</h3>
      <p class="small" id="h2hByHorizonIntro">Each bar holds the forecast month constant (April 2026) and walks the snapshot back one cycle at a time: same-month, 1 month ahead, 2 months ahead, 3 months ahead. This is the apples-to-apples view of whether the override gets sharper or duller as lead time grows. Aggregating WAPE across <em>different</em> forecast months at each lead time would mechanically advantage the longer-lead-time bars (h=3 ends up being the investigation month alone, while h=0 is a mix), so we don't do that here.</p>
      <div class="chart-wrap"><canvas id="chH2HByHorizon"></canvas></div>

      <h3>Where marketing's miss is concentrated</h3>
      <p class="small">Top contributors to marketing's total absolute error. <strong>SKU 626 is the #2 absolute contributor (20% share, 54% WAPE, +668 units cumulative over)</strong>. SKU 204 is #1 by volume but only 12% WAPE; marketing's 626 miss is qualitatively different &mdash; high-percentage error on a high-volume SKU.</p>
      <table id="tblH2HContrib"></table>

      <h3>How the override failed &mdash; three pattern SKUs</h3>
      <p class="small">Each chart shows the same April-2026 forecast value as it evolved across four planning cycles. The horizontal anchor is the realized April actual. The pattern in each is what marketing's planning process should be calibrated against.</p>

      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing April forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats April forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>April actual</span>
      </div>

      <div class="h2h-traj-row">
        <div class="h2h-traj">
          <h4>SKU 626 &mdash; over-chase a rising trend</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj626"></canvas></div>
          <p class="small" id="h2hTraj626Note"></p>
        </div>
        <div class="h2h-traj">
          <h4>SKU 225 &mdash; reverse direction on weak evidence</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj225"></canvas></div>
          <p class="small" id="h2hTraj225Note"></p>
        </div>
        <div class="h2h-traj">
          <h4>SKU 224 &mdash; hold flat through a real ramp</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj224"></canvas></div>
          <p class="small" id="h2hTraj224Note"></p>
        </div>
      </div>

      <h3>What could improve next cycle</h3>
      <ol>
        <li><strong>Flag cycle-to-cycle revisions of more than &plusmn;15% for documented rationale.</strong> SKU 626's Feb&rarr;Mar revision (+22% on the Apr forecast, 576&rarr;702) and 626_S_WD's Jan-cycle 417 on Mar-2026 are exactly the moves that consistently land on contrary actuals.</li>
        <li><strong>At long lead times for April-2026 specifically, marketing's override did not earn its keep.</strong> Holding April fixed and walking the snapshot back, stats matches or beats marketing at every lead time, and the 2-months-ahead bar (Feb&rarr;Apr snapshot) is where stats wins most decisively. Marketing's value-add at long lead times on this target month is at minimum undefended &mdash; whether that generalizes to other target months is a question worth tracking but isn't proved by April alone.</li>
        <li><strong>The 626 family is a structural over-bias zone.</strong> 626 + 626_S_WD + 626_S_WS together contribute ~31% of marketing's absolute error, all over. Worth a focused conversation on what's driving the assumptions on this product line.</li>
        <li><strong>Track the per-SKU over/under split monthly.</strong> Marketing 11-over / 3-under vs stats 7-over / 7-under is the single most defensible bias signal because it's a SKU-level pattern, not a cell-level one. If the split keeps drifting away from the 50/50 stats baseline, that's evidence of anchor bias rather than information advantage.</li>
        <li><strong>For magnitude-overshoot cases on rising trends (SKU 626 pattern), bound the cycle-over-cycle lift to the recent observed rate of change.</strong> 626's Jan-Mar actuals grew ~95%; marketing's Jan-Apr forecast grew ~71%. A bounded-growth rule would have landed near 600 instead of 702 &mdash; still over, but cutting the error in half.</li>
      </ol>

      <div class="warn">
        <strong>What this section cannot conclude.</strong> 56 cells, 14 SKUs, 4 months. The aggregate 2pp WAPE gap is borderline on cell-count significance (binomial p = 0.23). The directional findings above are <em>patterns worth investigating</em>, not proof that marketing should be replaced by the stats model. A few SKUs (630, 646) are marketing wins where stats is structurally weak; the recommendations should not extend to those.
      </div>
    </div>
  </section>

  <section id="brief">
    <div class="panel">
      <h2>Marketing brief - read this if you only have 2 minutes</h2>
      <div class="recommend">
        <strong>This time, both estimators missed in opposite directions.</strong> Marketing finished +54% over (702 vs 455 actual). The published April stats forecast finished -33% under (305 vs 455). Neither side alone was close. This is a different pattern than SKU 225's April miss (where stats was inside its noise band).
      </div>

      <h3>What the stats model already does well</h3>
      <ul>
        <li>Trend, seasonality, and short-cycle dynamics from monthly history</li>
        <li>Reacts to 24+ Salesforce pipeline features (open opps, staleness, mix, etc.)</li>
        <li>Uses bookings as a 1-2 month leading indicator via SARIMAX lag features</li>
      </ul>

      <h3>What the stats model literally cannot see</h3>
      <ul>
        <li>Promotions and discount calendars</li>
        <li>Capacity and supply constraints (manufacturing, component shortages)</li>
        <li>Competitor activity and market share moves</li>
        <li>Channel intelligence (rep feedback, large-deal timing, regional anomalies)</li>
        <li>Product lifecycle events not yet reflected in Salesforce</li>
      </ul>

      <h3>What marketing did across Jan-Apr cycles that should change</h3>
      <ol>
        <li><strong>Magnitude over-shoot on a correctly-identified rising trend.</strong> Marketing raised April from 412 (January cycle) to 537 (February cycle) to 702 (March cycle) &mdash; a +290 unit / +71% lift. The trend was real (actuals 171 &rarr; 277 &rarr; 332 &rarr; 455), but the forecast climbed faster than the trend.</li>
        <li><strong>The bookings signal was loud in February.</strong> February 2026 bookings spiked to $4.72M (+43% YoY). The model uses bookings as a SARIMAX lag-2 feature, so February bookings feed directly into the April forecast. Marketing has access to bookings too.</li>
        <li><strong>626 is a structural over-bias zone, not a one-month event.</strong> Marketing has been over on 626 in every month of 2026 (+130, +47, +244, +247 in Jan/Feb/Mar/Apr); 54% WAPE; +668 units cumulative over.</li>
      </ol>

      <h3>The stats side also missed &mdash; in the other direction</h3>
      <p>The published April stats forecast was 305, against an actual of 455 &mdash; a &minus;33% miss. The stats team is reviewing why the bookings-feature signal (which was loud in February 2026) did not flow through into the April publish more strongly: the bookings-feature candidate models had been down-weighted by the blend at publish time. Open architectural items to address this include a trailing-bias gate and the weight-derivation cadence.</p>

      <h3>Specific suggestions going forward (process)</h3>
      <ol>
        <li><strong>Reason-code on overrides.</strong> When marketing's number deviates from stats by more than the model's typical WAPE, attach a one-line reason (promo, capacity hold, competitive event, large-deal timing). For SKU 626, the published April stats number was 305 and marketing's was 702 &mdash; a 397-unit divergence with no documented reason.</li>
        <li><strong>Magnitude discipline on rising trends.</strong> Bound the cycle-to-cycle lift in the marketing snapshot by the rate of change observed in actuals, unless a specific event is documented.</li>
      </ol>

      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> A single month does not prove marketing is systematically biased high on 626, but Jan-Apr 2026 is four consecutive months of substantial over-shoot. That is enough to call a pattern. Revisit at 60 and 90 days.
      </div>
    </div>
  </section>

  <section id="deepdive">
    <div class="panel">
      <h2>Deep dive - additional context</h2>

      <details>
        <summary>Bookings as exogenous regressor - note on units</summary>
        <p>For SKU 626, the &quot;Bookings&quot; column in fact_actuals_monthly is denominated in <strong>dollars</strong>, not units (ASP roughly $5-6K). The SARIMAX_Bookings_l1 and l2 candidate models use the dollar-denominated lag-1 and lag-2 regressors. The forecast value remains in units. The lag-2 path means a Bookings spike in month t propagates into the forecast for month t+2 &mdash; which is why February 2026 bookings ($4.72M) was the most relevant signal for the April forecast.</p>
      </details>

      <details>
        <summary>How the SF pipeline features performed for SKU 626 in this run</summary>
        <p>Of 20 candidate models for SKU 626, 14 are SARIMAX variants on individual SF features. SARIMAX_Open_Opportunities_l2 ranks #2 by test_mae (97.4 vs the BLEND's 35.7). But all SF-feature variants have weak in-sample correlation with shipments for 626 (|r| from 0.04 to 0.30 across features). The blend correctly down-weights them; the bookings-lag models (rank 7 and 15 on test_mae but the cleanest April performers) carry the most pertinent signal for this regime.</p>
      </details>

      <details>
        <summary>Why the model selection metric (12-month rolling MAE) does not flag short-term over/under streaks</summary>
        <p>The bias-override gate compares <strong>full-12-mo</strong> abs_bias_pct to a 30% improvement threshold. A 4-month over/under streak gets averaged out in a 12-month window and never triggers the gate. This is a structural finding to route to forecast-architecture-review.</p>
      </details>
    </div>
  </section>

  <details id="trend-context">
    <summary>Trend context (12-month view)</summary>
    <div class="panel">
      <h3>Q: How does April fit into the broader 12-month picture?</h3>
      <p class="small">Same data shown above, broader window.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actuals</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats (published)</span>
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing (latest)</span>
      </div>
      <div class="chart-wrap"><canvas id="chTraj"></canvas></div>

      <h3>Q: What did bookings signal during Q1?</h3>
      <p class="small">For SKU 626, bookings: January 2026 $2.10M (&minus;15% YoY), <strong>February $4.72M (+43% YoY &mdash; the biggest single-month positive signal in the window)</strong>, March $2.55M (&minus;8%), April $2.59M (&minus;31%). The model uses Bookings(t-2) as a SARIMAX regressor, so February's spike was the most relevant bookings signal for the April forecast. The published April BLEND did not act on it strongly enough.</p>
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
  hero: {hero_json},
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

  // Headline
  setText('kpiActual', fmtInt(kpi.actual));
  setText('kpiStats', fmtInt(kpi.stats));
  setText('kpiMkt', fmtInt(kpi.marketing));
  applyDelta('kpiStatsDelta', fmtPctText(kpi.stats_pct), deltaClass(kpi.stats_pct));
  applyDelta('kpiMktDelta', fmtPctText(kpi.marketing_pct), deltaClass(kpi.marketing_pct));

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

/* -------- KEY-FINDING BANNER (populates from DATA.hero) -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  if (!el || !DATA.hero) return;
  const m = (DATA.hero.marketing || []).filter(d => d.value != null);
  const s = (DATA.hero.stats || []).filter(d => d.value != null);
  const actual = Number(DATA.hero.actual);
  const mktFirst = m.length ? Number(m[0].value) : null;
  const mktLast  = m.length ? Number(m[m.length - 1].value) : null;
  const statsFirst = s.length ? Number(s[0].value) : null;
  const statsLast  = s.length ? Number(s[s.length - 1].value) : null;
  const mktDelta   = (mktLast != null && mktFirst != null) ? (mktLast - mktFirst) : null;
  const statsDelta = (statsLast != null && statsFirst != null) ? (statsLast - statsFirst) : null;
  const parts = [];
  parts.push('<strong>Key finding.</strong> ');
  if (mktDelta != null && mktDelta > 0) {{
    parts.push('In its March cycle &mdash; the last cycle that could set April &mdash; marketing raised April <strong>+' + mktDelta + ' units</strong>');
    if (mktFirst != null && mktLast != null) {{
      parts.push(' (' + mktFirst + ' &rarr; ' + mktLast + ')');
    }}
    parts.push(' against contrary actuals already on the books. ');
  }}
  if (statsDelta != null) {{
    const dir = statsDelta < 0 ? 'opposite direction' : 'same direction';
    parts.push('Stats moved the <strong>' + dir + '</strong> across cycles');
    if (statsFirst != null && statsLast != null) {{
      parts.push(' (' + statsFirst + ' &rarr; ' + statsLast + ', ' + (statsDelta >= 0 ? '+' : '') + statsDelta + ' units)');
    }}
    parts.push('. ');
  }}
  if (isFinite(actual)) {{
    parts.push('April actuals landed at <strong>' + actual + '</strong>.');
  }}
  el.innerHTML = parts.join('');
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

/* -------- HERO CHART: April-2026 forecast value across the planning cycles -------- */
(function renderHero() {{
  const canvas = document.getElementById('chHero');
  if (!canvas || !DATA.hero) return;
  const months = DATA.hero.months || [];
  const stats  = DATA.hero.stats || [];
  const mkt    = DATA.hero.marketing || [];
  const actual = Number(DATA.hero.actual);

  // Series are already aligned to the shared month axis (null for gaps).
  const labels       = months.map(m => m + ' cycle');
  const statsAligned = months.map((_, i) => {{ const v = stats[i] && stats[i].value; return v == null ? null : Number(v); }});
  const mktAligned   = months.map((_, i) => {{ const v = mkt[i] && mkt[i].value;   return v == null ? null : Number(v); }});
  const actualLine   = months.map(_ => isFinite(actual) ? actual : null);

  // Compute y-axis bounds with breathing room.
  const vals = [].concat(
    statsAligned.filter(v => v != null),
    mktAligned.filter(v => v != null),
    isFinite(actual) ? [actual] : []
  );
  const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 30) / 10) * 10 : 350;
  const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 30) / 10) * 10 : 550;

  new Chart(canvas, {{
    type: 'line',
    data: {{ labels: labels, datasets: [
      {{ label: 'Stats forecast for April-2026', data: statsAligned,
         borderColor: COLOR.lightBlue, backgroundColor: 'rgba(89,203,232,.10)',
         borderWidth: 3, pointRadius: 7, pointHoverRadius: 10,
         pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: true }},
      {{ label: 'Marketing forecast for April-2026', data: mktAligned,
         borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
         borderWidth: 3, pointRadius: 8, pointHoverRadius: 11,
         pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: false }},
      {{ label: 'April actual (' + actual + ')', data: actualLine,
         borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2,
         pointRadius: 0, pointHoverRadius: 0, fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{
            label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : Math.round(c.parsed.y))
          }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'April 2026 forecast (units)' }},
              min: yMin, max: yMax,
              grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
        x: {{ title: {{ display: true, text: 'Forecast cycle' }},
              grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }} }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1100, easing: 'easeOutQuart' }}
    }}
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

  const allMonths = new Set();
  snaps.forEach(s => s.points.forEach(p => allMonths.add(p.close_month)));
  actuals.forEach(a => allMonths.add(a.month_start));
  const xMonths = Array.from(allMonths).sort();
  const xLabels = xMonths.map(m => monthLabel(m));
  const idxFor  = m => xMonths.indexOf(m);

  function rampColor(i, n, alpha) {{
    if (n <= 1) return `hsla(180, 70%, 42%, ${{alpha}})`;
    const t = i / (n - 1);
    const sat   = 18 + 68 * t;
    const light = 70 - 30 * t;
    return `hsla(180, ${{sat}}%, ${{light}}%, ${{alpha}})`;
  }}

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
    pointStyle: 'rectRot',
    pointBackgroundColor: COLOR.ink,
    pointBorderColor: '#fff',
    pointBorderWidth: 2,
    spanGaps: true,
    fill: false,
    order: 1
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
    {{ label: 'Actual (April)', data: port.map(r => Number(r.apr_actual)),
       backgroundColor: COLOR.blue, borderRadius: 4, barPercentage: .85, categoryPercentage: .75 }},
    {{ label: 'Marketing (latest snap)', data: port.map(r => r.apr_marketing == null ? null : Number(r.apr_marketing)),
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
    // Year is irrelevant in this KPI — all four months belong to 2026.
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
    t.innerHTML = '<strong>April-626 is one cell in a portfolio-wide pattern.</strong> Across the ' +
      (k.portfolio_size || 14) + ' Med Tables SKUs &times; ' + k.n_months + ' months (Jan&ndash;Apr 2026), ' +
      'marketing over-shot in <strong>' + k.n_over_total + ' of ' + k.n_cells_total + ' cells (' + overPct + '%)</strong>, ' +
      'with <strong>' + k.months_majority_over + ' of ' + k.n_months + ' months</strong> showing majority over-shoot direction. ' +
      'The narrow n=4 caveat does not apply when read across the full grid.';
  }} else {{
    t.innerHTML = '<strong>April-626 stands out against the broader portfolio.</strong> Across the ' +
      (k.portfolio_size || 14) + ' Med Tables SKUs &times; ' + k.n_months + ' months, marketing over-shot in only <strong>' +
      k.n_over_total + ' of ' + k.n_cells_total + ' cells (' + overPct + '%)</strong>. ' +
      'April-626 may be a one-off rather than a portfolio-wide direction.';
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
  {{ key: 'apr_actual', label: 'Actual', numeric: true, fmt: v => Math.round(Number(v)) }},
  {{ key: 'apr_marketing', label: 'Marketing', numeric: true, fmt: v => Math.round(Number(v)) }},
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
    {{ key: 'actual_sum', label: 'Actual (units, 4 mo)', numeric: true,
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
        {{ label: 'Marketing April forecast', data: mkt,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
           borderWidth: 3, pointRadius: 6, pointHoverRadius: 9,
           pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
           tension: 0.3, fill: false, spanGaps: false }},
        {{ label: 'Stats April forecast', data: stats,
           borderColor: COLOR.lightBlue, backgroundColor: 'rgba(89,203,232,.10)',
           borderWidth: 3, pointRadius: 6, pointHoverRadius: 9,
           pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0,
           tension: 0.3, fill: false, spanGaps: false }},
        {{ label: actual != null ? 'April actual (' + actual + ')' : 'April actual',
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
          y: {{ title: {{ display: true, text: 'Apr-2026 forecast (units)' }},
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
footer.innerHTML = '<div>Source: SKU 626 D100 April 2026 forecast-miss investigation. Cloned from the SKU 225 investigation template; narrative adapted for the both-estimators-missed pattern.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
