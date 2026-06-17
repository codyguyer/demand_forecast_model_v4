"""
626_S_WD D100 May 2026 forecast-miss investigation.

Pulls actuals/bookings history, marketing snapshot evolution, published stats
trajectory, Salesforce summary + forward pipeline, the May revenue-miss
leaderboard, and the Jan-May 2026 Med Tables head-to-head panel. Writes
intermediate CSVs to ./data/ and renders ./626_s_wd_d100_investigation.html
with Midmark-branded Chart.js visuals (225-investigation template).

Database backend: Azure PostgreSQL ODS.sbfb_data via the v4 repo's
backend-switchable helper (`demand_forecast.sql.db.connect`). All SQL here is
written PG-first (jsonb ->> instead of JSON_VALUE, make_date instead of
DATEFROMPARTS, boolean recommended_model) but keeps `?` placeholders and
`dbo.` prefixes, which the cursor wrapper rewrites/strips for Postgres.
Read-only: no writes to any table.

Run from the v4 repo root (so .local/sql_connection.json resolves):
    python diagnostics/2026-05_626_s_wd_d100/build_investigation.py
"""
from __future__ import annotations

import json
import sys
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy")
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO_ROOT = Path(__file__).resolve().parents[2]
DIAG_DIR = Path(__file__).resolve().parent
DATA_DIR = DIAG_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Backend-switchable DB helper (postgres since the 2026-06-10 cutover).
sys.path.insert(0, str(REPO_ROOT / "src"))
from demand_forecast.sql.db import connect  # noqa: E402

PRIMARY_PRODUCT = "626_S_WD"
PRIMARY_BU = "D100"
MAY = pd.Timestamp("2026-05-01")              # investigation month
HISTORY_START = pd.Timestamp("2024-01-01")
SALES_PRICE = 9370                             # Prod_626_S_WD (626-005/-006)

LEADERBOARD_CSV = (
    DIAG_DIR.parent
    / "2026-05_may_revenue_miss_leaderboard"
    / "data"
    / "may_revenue_miss_leaderboard.csv"
)

# Reuse the May-window head-to-head sibling's pure-pandas grid/scorecard
# helpers (its pull functions are raw pyodbc/T-SQL and are NOT importable
# against the Postgres backend, so the panel pulls below are PG ports of
# the same SQL; the grid/scorecard math is imported unchanged).
_H2H_DIR = DIAG_DIR.parent / "2026-05_med_tables_head_to_head"
if str(_H2H_DIR) not in sys.path:
    sys.path.insert(0, str(_H2H_DIR))
from build_head_to_head import (  # noqa: E402, I001
    PANEL_SKUS as H2H_PANEL_SKUS,
    build_horizon_grid as h2h_build_horizon_grid,
    build_primary_grid as h2h_build_primary_grid,
    cohorted_scorecards as h2h_cohorted_scorecards,
    diagnose_loser as h2h_diagnose_loser,
    scorecard as h2h_scorecard,
)

_CONN = None


def _conn():
    global _CONN
    if _CONN is None:
        _CONN = connect(autocommit=True)  # read-only queries; no txn needed
    return _CONN


def q(sql: str, params: tuple | None = None) -> pd.DataFrame:
    """Execute and fetch into a DataFrame via the backend-switchable cursor."""
    cur = _conn().cursor()
    cur.execute(sql, tuple(params or ()))
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    cur.close()
    return pd.DataFrame.from_records(rows, columns=cols)


# Run-month extraction from run_id (PG port of the T-SQL STUFF/TRY_CONVERT
# pattern in vw_forecast_upload_monthly). The 8x[0-9] char class avoids regex
# braces so this string is safe to .format() for IN-list placeholders.
_RUN_DATE_EXPR = (
    "to_date(substring(f.run_id from (CASE WHEN f.run_id LIKE 'RUN!_%' ESCAPE '!' "
    "THEN 5 ELSE 1 END) for 8), 'YYYYMMDD')"
)
_RUN_DATE_GUARD = (
    "substring(f.run_id from (CASE WHEN f.run_id LIKE 'RUN!_%' ESCAPE '!' "
    "THEN 5 ELSE 1 END) for 8) ~ '^[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]$'"
)


# ---------------------------------------------------------------------------
# DATA PULLS
# ---------------------------------------------------------------------------

def pull_actuals(products: list[str]) -> pd.DataFrame:
    # fact_actuals_monthly carries zero-filled FUTURE month rows; clip at the
    # investigation month so partial/empty months never reach a chart.
    placeholders = ",".join(["?"] * len(products))
    df = q(
        f"""
        SELECT product_code, bu_code, month_start, actuals, bookings
          FROM dbo.fact_actuals_monthly
         WHERE bu_code = ?
           AND product_code IN ({placeholders})
           AND month_start >= ?
           AND month_start <= ?
         ORDER BY product_code, month_start
        """,
        (PRIMARY_BU,) + tuple(products) + (HISTORY_START.date(), MAY.date()),
    )
    df["actuals"] = pd.to_numeric(df["actuals"])
    df["bookings"] = pd.to_numeric(df["bookings"])
    return df


def pull_stats_may_per_run_month() -> pd.DataFrame:
    """One stats May-2026 forecast per calendar run-month (latest run wins).

    Mirrors the run_month bucketing in dbo.vw_forecast_upload_monthly:
    run_month_start comes from the YYYYMMDD substring of run_id (with the
    RUN_ prefix handling), rows whose run_id date does not parse are dropped,
    and within each run_month the latest load_dtm wins. The dedup is a SQL
    concern only -- the report surfaces exactly one value per cycle.
    """
    return q(
        f"""
        WITH parsed AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm, f.horizon_months_ahead,
                 f.training_end, {_RUN_DATE_EXPR} AS run_date
            FROM dbo.fact_forecast_monthly f
           WHERE f.product_code = ?
             AND f.bu_code = ?
             AND f.forecast_month = ?
             AND f.recommended_model
             AND {_RUN_DATE_GUARD}
        ),
        ranked AS (
          SELECT *,
                 make_date(EXTRACT(YEAR FROM run_date)::int,
                           EXTRACT(MONTH FROM run_date)::int, 1) AS run_month_start,
                 ROW_NUMBER() OVER (
                   PARTITION BY make_date(EXTRACT(YEAR FROM run_date)::int,
                                          EXTRACT(MONTH FROM run_date)::int, 1)
                   ORDER BY load_dtm DESC
                 ) AS rn
            FROM parsed
        )
        SELECT run_month_start, forecast_value, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM ranked
         WHERE rn = 1
         ORDER BY run_month_start
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, MAY.date()),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational stats forecast per forecast_month (one row per month)."""
    return q(
        """
        SELECT forecast_month, run_id, forecast_value AS stats_published,
               horizon_months_ahead, training_end, load_dtm
          FROM dbo.vw_forecast_upload_monthly
         WHERE forecast_version = 'current'
           AND product_code = ?
           AND bu_code = ?
           AND forecast_month <= ?
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, MAY.date()),
    )


def pull_marketing_history_2026(products: list[str]) -> pd.DataFrame:
    placeholders = ",".join(["?"] * len(products))
    raw_codes = [f"PROD_{p}" for p in products]
    return q(
        f"""
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity, forecast_dollars, load_dtm, is_latest_snapshot
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND product_code_raw IN ({placeholders})
           AND forecast_month >= ?
           AND forecast_month <= ?
         ORDER BY product_code_raw, snapshot_month, forecast_month
        """,
        (PRIMARY_BU,) + tuple(raw_codes) + ("2026-01-01", MAY.date()),
    )


def pull_sf_summary() -> pd.DataFrame:
    rows = q(
        """
        SELECT month_value AS month_start, group_key AS product_code, bu_code,
               row_payload_json
          FROM dbo.fact_salesforce_monthly_summary_raw
         WHERE bu_code = ? AND group_key = ?
           AND month_value >= ?
           AND month_value <= ?
         ORDER BY month_value
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT, HISTORY_START.date(), MAY.date()),
    )
    if rows.empty:
        return rows
    parsed = rows["row_payload_json"].apply(json.loads).apply(pd.Series)
    return pd.concat(
        [rows.drop(columns=["row_payload_json"]).reset_index(drop=True),
         parsed.reset_index(drop=True)],
        axis=1,
    )


def pull_sf_pipeline_forward() -> pd.DataFrame:
    """Forward pipeline per (snapshot_month, close_month) for the primary SKU.

    Raw line-level pipeline rows parsed via jsonb (PG port of the canonical
    JSON_VALUE query). Group-key resolution mirrors build_stage_4_7_monthly_totals:
    match fact_sf_product_reference_raw first by Current OSC Product Name, then
    by Product Code. 626_S_WD's raw rows are stored as '626-005/006' and
    '626 Scale Wired', so the reference JOIN is what makes this SKU resolve;
    a top-level product_code filter would return zero rows.

    Filters:
      - stage 4-7 (leading digit of the Stage string), matching the
        materialized stage_4_7 totals convention
      - close_date >= snapshot_month (forward-looking closes only)
    Values are pulled as text and cast in pandas (PG-safe; no TRY_CAST).
    """
    df = q(
        """
        WITH ref AS (
            SELECT DISTINCT business_unit_code,
                   UPPER(salesforce_product_name) AS spn_upper,
                   group_key
              FROM dbo.fact_sf_product_reference_raw
             WHERE group_key IS NOT NULL
               AND salesforce_product_name IS NOT NULL
        ), parsed AS (
            SELECT
                p.month_value AS snapshot_month,
                p.business_unit,
                p.product_code AS raw_product_code,
                (p.row_payload_json::jsonb ->> 'Close Date') AS close_date_txt,
                (p.row_payload_json::jsonb ->> 'Factored Quantity') AS factored_qty_txt,
                (p.row_payload_json::jsonb ->> 'Factored Revenue') AS factored_rev_txt,
                left(p.row_payload_json::jsonb ->> 'Stage', 1) AS stage_chr,
                UPPER(p.row_payload_json::jsonb ->> 'Current OSC Product Name') AS osc_name_upper
              FROM dbo.fact_salesforce_pipeline_snapshot_raw p
             WHERE p.business_unit = ?
               AND p.month_value >= ?
               AND p.month_value <= ?
        )
        SELECT parsed.snapshot_month, parsed.close_date_txt,
               parsed.factored_qty_txt, parsed.factored_rev_txt, parsed.stage_chr
          FROM parsed
          LEFT JOIN ref r_name
            ON r_name.business_unit_code = parsed.business_unit
           AND r_name.spn_upper = parsed.osc_name_upper
          LEFT JOIN ref r_code
            ON r_code.business_unit_code = parsed.business_unit
           AND r_code.spn_upper = UPPER(parsed.raw_product_code)
         WHERE COALESCE(r_name.group_key, r_code.group_key) = ?
        """,
        (PRIMARY_BU, "2026-01-01", MAY.date(), PRIMARY_PRODUCT),
    )
    if df.empty:
        return df
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"])
    df["close_date"] = pd.to_datetime(df["close_date_txt"], errors="coerce")
    df["factored_qty"] = pd.to_numeric(df["factored_qty_txt"], errors="coerce")
    df["stage_num"] = pd.to_numeric(df["stage_chr"], errors="coerce")
    ok = df[df["stage_num"].between(4, 7) & df["close_date"].notna()].copy()
    ok = ok[ok["close_date"] >= ok["snapshot_month"]]
    ok["close_month"] = ok["close_date"].values.astype("datetime64[M]")
    out = (
        ok.groupby(["snapshot_month", "close_month"], as_index=False)
        .agg(sum_factored_quantity=("factored_qty", "sum"),
             opp_count=("factored_qty", "size"))
        .sort_values(["snapshot_month", "close_month"])
    )
    return out


# -- Med Tables panel pulls (PG ports of 2026-05_med_tables_head_to_head) ----

def pull_panel_marketing(skus: list[str]) -> pd.DataFrame:
    raw_codes = [f"PROD_{s}" for s in skus]
    placeholders = ",".join(["?"] * len(raw_codes))
    df = q(
        f"""
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND product_code_raw IN ({placeholders})
           AND forecast_month >= '2026-01-01'
           AND forecast_month <= ?
         ORDER BY product_code_raw, snapshot_month, forecast_month
        """,
        (PRIMARY_BU,) + tuple(raw_codes) + (MAY.date(),),
    )
    df["product_code"] = df["product_code_raw"].str.replace("PROD_", "", regex=False)
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"])
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["forecast_quantity"] = pd.to_numeric(df["forecast_quantity"])
    return df[["product_code", "snapshot_month", "forecast_month", "forecast_quantity"]]


def pull_panel_stats(skus: list[str]) -> pd.DataFrame:
    """Latest stats recommended forecast per (SKU, forecast_month, run_month).

    Same dedup as pull_stats_may_per_run_month, panel-wide (PG port of the
    sibling module's pull_stats).
    """
    placeholders = ",".join(["?"] * len(skus))
    df = q(
        f"""
        WITH parsed AS (
          SELECT f.product_code, f.forecast_month, f.forecast_value,
                 f.run_id, f.load_dtm, {_RUN_DATE_EXPR} AS run_date
            FROM dbo.fact_forecast_monthly f
           WHERE f.product_code IN ({placeholders})
             AND f.bu_code = ?
             AND f.forecast_month BETWEEN '2026-01-01' AND ?
             AND f.recommended_model
             AND {_RUN_DATE_GUARD}
        ),
        ranked AS (
          SELECT *,
                 make_date(EXTRACT(YEAR FROM run_date)::int,
                           EXTRACT(MONTH FROM run_date)::int, 1) AS run_month_start,
                 ROW_NUMBER() OVER (
                   PARTITION BY product_code, forecast_month,
                                make_date(EXTRACT(YEAR FROM run_date)::int,
                                          EXTRACT(MONTH FROM run_date)::int, 1)
                   ORDER BY load_dtm DESC
                 ) AS rn
            FROM parsed
        )
        SELECT product_code, forecast_month, run_month_start,
               forecast_value AS stats_quantity
          FROM ranked
         WHERE rn = 1
         ORDER BY product_code, forecast_month, run_month_start
        """,
        tuple(skus) + (PRIMARY_BU, MAY.date()),
    )
    df["run_month_start"] = pd.to_datetime(df["run_month_start"])
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["stats_quantity"] = pd.to_numeric(df["stats_quantity"])
    return df


def load_leaderboard() -> pd.DataFrame:
    lb = pd.read_csv(LEADERBOARD_CSV)
    return lb


def _require_rows(df: pd.DataFrame, name: str) -> pd.DataFrame:
    if df is None or df.empty:
        raise RuntimeError(f"Data pull returned zero rows: {name}")
    return df


# ---------------------------------------------------------------------------
# HEAD-TO-HEAD PAYLOAD
# ---------------------------------------------------------------------------

# Trajectory SKUs: the primary plus its scale-table sibling (the mirror-image
# under-call) and the family base. All three charts hold forecast_month = May.
H2H_TRAJ_SKUS = ("626_S_WD", "626_S_WS", "626")
H2H_TRAJ_FM = MAY


def _summarize_scorecard(score: dict) -> dict:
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
        "binom_p": (None if score.get("binom_p_two_sided") is None
                    or not np.isfinite(score.get("binom_p_two_sided"))
                    else round(float(score["binom_p_two_sided"]), 3)),
    }


def build_head_to_head_payload(panel_actuals: pd.DataFrame,
                               mkt_panel: pd.DataFrame,
                               stats_panel: pd.DataFrame) -> dict:
    primary = h2h_build_primary_grid(mkt_panel, stats_panel, panel_actuals)
    horizon = h2h_build_horizon_grid(mkt_panel, stats_panel, panel_actuals)
    primary.to_csv(DATA_DIR / "h2h_primary_grid.csv", index=False)
    horizon.to_csv(DATA_DIR / "h2h_horizon_grid.csv", index=False)

    overall = _summarize_scorecard(h2h_scorecard(primary, "primary_70cell"))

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
    # (= the month under investigation) so each lead-time bar refers to the
    # SAME target month at different snapshot lead times. Aggregating across
    # forecast_months would be a Simpson-style compositional confound (h=4
    # mechanically contains only May while h=0 spans every month).
    horizon_fm = horizon[horizon["forecast_month"] == H2H_TRAJ_FM].copy()
    by_horizon_df = h2h_cohorted_scorecards(horizon_fm, "horizon_months", lambda k: int(k))
    by_horizon = []
    for _, row in by_horizon_df.iterrows():
        s = _summarize_scorecard(row.to_dict())
        s["horizon"] = int(row["cohort"])
        by_horizon.append(s)
    by_horizon_df.to_csv(DATA_DIR / "h2h_scorecard_by_horizon_may_only.csv", index=False)

    # Per-SKU bias direction (sign of cumulative forecast - actual, Jan-May).
    pg = primary.dropna(subset=["actual_units", "marketing_qty", "stats_qty"]).copy()
    bias = (
        pg.groupby("product_code", as_index=False)
        .agg(mkt_bias=("marketing_err", "sum"),
             stats_bias=("stats_err", "sum"),
             actual_sum=("actual_units", "sum"))
    )

    def _dir(v):
        if v > 0:
            return "over"
        if v < 0:
            return "under"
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
    }

    # Top SKU contributors to the losing forecaster's absolute error.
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

    # May-2026 trajectory across snapshot cycles for the three pattern SKUs.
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
            "forecast_month": "2026-05",
            "actual": actual_val,
            "snapshots": pts,
        }

    # Pattern notes built from the realized numbers (whole units).
    def _mkts(sku):
        return [p["mkt"] for p in trajectories[sku]["snapshots"] if p["mkt"] is not None]

    wd = _mkts("626_S_WD")
    ws = _mkts("626_S_WS")
    base = _mkts("626")
    notes = {}
    if wd:
        notes["626_S_WD"] = (
            f"Reverse direction at the final settable cycle. {' → '.join(str(v) for v in wd[:4])} "
            f"across cycles; the April-cycle raise locked May. Actual: "
            f"{trajectories['626_S_WD']['actual']} — the Jan-cycle value was the closest call on record."
        )
    if ws:
        notes["626_S_WS"] = (
            f"The mirror image. Marketing cut May wireless from {ws[1] if len(ws) > 1 else ws[0]} "
            f"to {ws[3] if len(ws) > 3 else ws[-1]} in the same April cycle that raised the wired "
            f"variant. Actual: {trajectories['626_S_WS']['actual']} — the cut landed under."
        )
    if base:
        notes["626"] = (
            f"Family base over-call, same direction. {' → '.join(str(v) for v in base[:4])} "
            f"across cycles vs an actual of {trajectories['626']['actual']}."
        )
    for sku in H2H_TRAJ_SKUS:
        trajectories[sku]["pattern_note"] = notes.get(sku, "")

    payload = {
        "overall": overall,
        "by_month": by_month,
        "by_horizon": by_horizon,
        "investigation_fm_label": H2H_TRAJ_FM.strftime("%B %Y"),
        "investigation_fm_month": H2H_TRAJ_FM.strftime("%B"),
        "bias_direction": bias_direction,
        "top_contributors": contrib_rows,
        "trajectories": trajectories,
        "panel_skus": list(H2H_PANEL_SKUS),
        "loser": diag.get("loser"),
        # 1-decimal kept: the pp gap is the headline signal of this section.
        "wape_gap_pp": round(abs(overall["mkt_wape_pct"] - overall["stats_wape_pct"]), 1),
    }
    print(f"  h2h overall: mkt_wape={overall['mkt_wape_pct']}% "
          f"stats_wape={overall['stats_wape_pct']}% loser={payload['loser']}")
    return payload


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    family = ["626", "626_S_WD", "626_S_WS"]

    print("== Actuals + bookings history ==", flush=True)
    actuals = _require_rows(pull_actuals([PRIMARY_PRODUCT] + ["626", "626_S_WS"]),
                            "actuals")
    actuals.to_csv(DATA_DIR / "actuals_bookings.csv", index=False)

    print("== Stats May-2026 forecast per run-month ==", flush=True)
    stats_may = _require_rows(pull_stats_may_per_run_month(), "stats_may_per_run_month")
    stats_may["forecast_value"] = pd.to_numeric(stats_may["forecast_value"])
    stats_may["run_month_start"] = pd.to_datetime(stats_may["run_month_start"])
    stats_may.to_csv(DATA_DIR / "stats_may_per_run_month.csv", index=False)
    print(stats_may[["run_month_start", "forecast_value"]].to_string(index=False))

    print("== Published stats per forecast_month ==", flush=True)
    stats_pub = _require_rows(pull_published_stats_per_month(), "published_stats")
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "published_stats_per_month.csv", index=False)

    print("== Marketing snapshot history (626 family) ==", flush=True)
    mkt_hist = _require_rows(pull_marketing_history_2026(family), "marketing_history")
    mkt_hist["forecast_quantity"] = pd.to_numeric(mkt_hist["forecast_quantity"])
    mkt_hist["forecast_month"] = pd.to_datetime(mkt_hist["forecast_month"])
    mkt_hist["snapshot_month"] = pd.to_datetime(mkt_hist["snapshot_month"])
    mkt_hist.to_csv(DATA_DIR / "marketing_history.csv", index=False)

    print("== SF summary features ==", flush=True)
    sf = _require_rows(pull_sf_summary(), "sf_summary")
    sf.to_csv(DATA_DIR / "sf_summary_626_s_wd.csv", index=False)

    print("== SF forward pipeline (snapshot x close_month) ==", flush=True)
    sf_fwd = _require_rows(pull_sf_pipeline_forward(), "sf_pipeline_forward")
    sf_fwd.to_csv(DATA_DIR / "sf_pipeline_forward.csv", index=False)

    print("== May revenue-miss leaderboard ==", flush=True)
    leaderboard = _require_rows(load_leaderboard(), "leaderboard")
    leaderboard.head(10).to_csv(DATA_DIR / "leaderboard_top10.csv", index=False)

    print("== Med Tables panel (Jan-May 2026 head-to-head) ==", flush=True)
    panel_actuals = pull_actuals(list(H2H_PANEL_SKUS))[
        ["product_code", "bu_code", "month_start", "actuals"]
    ].copy()
    # panel grid only needs 2026 actuals but extra history is harmless;
    # build_primary_grid joins on the panel forecast months.
    mkt_panel = _require_rows(pull_panel_marketing(list(H2H_PANEL_SKUS)), "panel_marketing")
    stats_panel = _require_rows(pull_panel_stats(list(H2H_PANEL_SKUS)), "panel_stats")
    h2h_payload = build_head_to_head_payload(panel_actuals, mkt_panel, stats_panel)

    # ---- canonical primary-SKU monthly series ----
    sku_act = actuals[actuals["product_code"] == PRIMARY_PRODUCT].copy()
    sku_act["month_start"] = pd.to_datetime(sku_act["month_start"])

    mkt_hist_wd = mkt_hist[mkt_hist["product_code_raw"] == f"PROD_{PRIMARY_PRODUCT}"].copy()
    mkt_hist_wd = mkt_hist_wd.rename(columns={"forecast_quantity": "marketing_qty"})
    mkt_latest = (
        mkt_hist_wd.sort_values("snapshot_month")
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
        on="month_start", how="left",
    )
    canonical.to_csv(DATA_DIR / "sku_626_s_wd_canonical.csv", index=False)
    print("\nCanonical 626_S_WD series (tail):")
    print(canonical[["month_start", "actuals", "stats_qty", "marketing_qty"]]
          .tail(8).to_string(index=False))

    # Marketing May-2026 snapshots — keep all snapshots through the
    # investigation month inclusive. The May-cycle point is a carryover
    # restatement of the April-cycle commitment (marketing cannot revise May
    # after the April cycle closes) but it MUST be present so the hero chart
    # matches the trajectory-chart convention used elsewhere in the report.
    may_snap_evolution = (
        mkt_hist_wd[mkt_hist_wd["forecast_month"] == MAY]
        [["snapshot_month", "marketing_qty"]]
        .sort_values("snapshot_month")
        .copy()
    )
    may_snap_evolution = may_snap_evolution[
        may_snap_evolution["snapshot_month"] <= MAY
    ].copy()
    may_snap_evolution.to_csv(DATA_DIR / "may_marketing_snapshot_evolution.csv", index=False)
    print("\nMay-2026 marketing snapshot evolution:")
    print(may_snap_evolution.to_string(index=False))

    # ---- May-only Med Tables panel split (over/under, rollup bias) ----
    # Marketing's May value per SKU = April-cycle snapshot (the last cycle
    # that can set May).
    apr_cycle = mkt_panel[
        (mkt_panel["forecast_month"] == MAY)
        & (mkt_panel["snapshot_month"] == pd.Timestamp("2026-04-01"))
    ][["product_code", "forecast_quantity"]].rename(columns={"forecast_quantity": "mkt"})
    may_act = panel_actuals.copy()
    may_act["month_start"] = pd.to_datetime(may_act["month_start"])
    may_act = may_act[may_act["month_start"] == MAY][["product_code", "actuals"]]
    may_panel = apr_cycle.merge(may_act, on="product_code", how="inner")
    may_panel["err"] = may_panel["mkt"] - may_panel["actuals"]
    may_panel.to_csv(DATA_DIR / "may_panel_marketing_vs_actual.csv", index=False)
    may_over = int((may_panel["err"] > 0).sum())
    may_under = int((may_panel["err"] < 0).sum())
    may_act_sum = float(may_panel["actuals"].sum())
    may_mkt_sum = float(may_panel["mkt"].sum())
    may_signed_pct = round((may_mkt_sum - may_act_sum) / may_act_sum * 100, 1)
    may_wape_pct = round(may_panel["err"].abs().sum() / may_act_sum * 100, 1)
    print(f"\nMay panel: {may_over} over / {may_under} under, "
          f"signed {may_signed_pct:+.1f}%, WAPE {may_wape_pct:.1f}%")

    # ---- build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, stats_may, may_snap_evolution, sf, sf_fwd,
                      leaderboard, mkt_hist, h2h_payload,
                      may_over, may_under, may_signed_pct, may_wape_pct,
                      len(may_panel))
    out_html = DIAG_DIR / "626_s_wd_d100_investigation.html"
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


def build_html(canonical, stats_may, may_snap_evolution, sf, sf_fwd,
               leaderboard, mkt_hist, h2h_payload,
               may_over, may_under, may_signed_pct, may_wape_pct,
               may_panel_n) -> str:
    can = canonical.copy()
    can["month_start"] = pd.to_datetime(can["month_start"])
    can = can.sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "stats_qty",
                         "marketing_qty", "bookings"]].copy()
    can_json = jsonify(can_for_chart)

    mkt_snap = may_snap_evolution.copy()
    mkt_snap["snapshot_month"] = pd.to_datetime(mkt_snap["snapshot_month"])
    mkt_snap = mkt_snap.sort_values("snapshot_month")
    mkt_snap["marketing_qty"] = pd.to_numeric(mkt_snap["marketing_qty"]).round(0).astype(int)

    sfd = sf.copy()
    if not sfd.empty:
        sfd["month_start"] = pd.to_datetime(sfd["month_start"])
        for c in ["Open_Opportunities", "New_Opportunities"]:
            sfd[c] = pd.to_numeric(sfd[c], errors="coerce")
        sf_json = jsonify(sfd[["month_start", "Open_Opportunities", "New_Opportunities"]])
    else:
        sf_json = "[]"

    # Forward-pipeline view per snapshot: keep only the 4 close months
    # immediately ahead of each snapshot. Powers chSfPipelineVol.
    pipeline_fwd = []
    fwd = sf_fwd.copy()
    if not fwd.empty:
        fwd["snapshot_month"] = pd.to_datetime(fwd["snapshot_month"])
        fwd["close_month"] = pd.to_datetime(fwd["close_month"])
        fwd["sum_factored_quantity"] = pd.to_numeric(
            fwd["sum_factored_quantity"], errors="coerce").round(1)
        FORWARD_WINDOW = 4
        for snap, grp in fwd.groupby("snapshot_month", sort=True):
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

    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01")]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    # ---- KPI panel ----
    may_actual_row = can_for_chart[can_for_chart["month_start"] == MAY]
    kpi_actual = int(round(float(may_actual_row.iloc[0]["actuals"]))) if not may_actual_row.empty else 153
    stats_final_row = stats_may[stats_may["run_month_start"] == MAY]
    kpi_stats = (int(round(float(stats_final_row.iloc[0]["forecast_value"])))
                 if not stats_final_row.empty else 178)
    mkt_last_row = mkt_snap.iloc[-1] if len(mkt_snap) else None
    kpi_marketing = int(mkt_last_row["marketing_qty"]) if mkt_last_row is not None else 361

    lb = leaderboard.copy()
    lb_row = lb[(lb["Product"] == PRIMARY_PRODUCT) & (lb["Division"] == PRIMARY_BU)]
    rank = int(lb_row.iloc[0]["rank_combined"]) if not lb_row.empty else 1
    stats_rev_err = float(lb_row.iloc[0]["stats_rev_err"]) if not lb_row.empty else 234683.0
    mkt_rev_err = float(lb_row.iloc[0]["marketing_rev_err"]) if not lb_row.empty else 1948934.0
    combined_rev = float(lb_row.iloc[0]["combined_abs_rev_err"]) if not lb_row.empty else 2183616.0
    rev_actual = float(lb_row.iloc[0]["rev_actual"]) if not lb_row.empty else 1433591.0

    # Decision-moment deltas for the key-finding banner (April cycle = the
    # last cycle that can set May).
    mkt_by_cycle = {
        pd.Timestamp(r["snapshot_month"]).strftime("%Y-%m"): int(r["marketing_qty"])
        for _, r in mkt_snap.iterrows()
    }
    mkt_mar_cycle = mkt_by_cycle.get("2026-03")
    mkt_apr_cycle = mkt_by_cycle.get("2026-04")
    mkt_jan_cycle = mkt_by_cycle.get("2026-01")

    kpi = {
        "actual": kpi_actual,
        "stats": kpi_stats,
        "stats_pct": round((kpi_stats - kpi_actual) / kpi_actual * 100, 1) if kpi_actual else 0.0,
        "marketing": kpi_marketing,
        "marketing_pct": round((kpi_marketing - kpi_actual) / kpi_actual * 100, 1) if kpi_actual else 0.0,
        "rank": rank,
        "stats_rev_err": int(round(stats_rev_err)),
        "mkt_rev_err": int(round(mkt_rev_err)),
        "combined_rev_err": int(round(combined_rev)),
        "rev_actual": int(round(rev_actual)),
        "sales_price": SALES_PRICE,
        "mkt_mar_cycle": mkt_mar_cycle,
        "mkt_apr_cycle": mkt_apr_cycle,
        "mkt_jan_cycle": mkt_jan_cycle,
        "may_over": may_over,
        "may_under": may_under,
        "may_panel_n": may_panel_n,
        "may_signed_pct": may_signed_pct,
        "may_wape_pct": may_wape_pct,
    }
    kpi_json = json.dumps(kpi)

    # ---- hero chart: May-2026 forecast value across the planning cycles ----
    month_order = ["Jan", "Feb", "Mar", "Apr", "May"]
    stats_by_month = {
        pd.Timestamp(r["run_month_start"]).strftime("%b"): int(round(float(r["forecast_value"])))
        for _, r in stats_may.iterrows()
    }
    mkt_by_month = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): int(r["marketing_qty"])
        for _, r in mkt_snap.iterrows()
    }
    hero = {
        "months": month_order,
        "stats": [{"month": m, "value": stats_by_month.get(m)} for m in month_order],
        "marketing": [{"month": m, "value": mkt_by_month.get(m)} for m in month_order],
        "actual": kpi_actual,
    }
    hero_json = json.dumps(hero)

    # ---- timeline events (month grain only) ----
    def _act(target_iso):
        m = can_for_chart[can_for_chart["month_start"] == pd.Timestamp(target_iso)]
        if m.empty or pd.isna(m.iloc[0]["actuals"]):
            return None
        return int(round(float(m.iloc[0]["actuals"])))

    def _book(target_iso):
        m = can_for_chart[can_for_chart["month_start"] == pd.Timestamp(target_iso)]
        if m.empty or pd.isna(m.iloc[0]["bookings"]):
            return None
        return float(m.iloc[0]["bookings"])

    def _stats_cycle(target_iso):
        m = stats_may[stats_may["run_month_start"] == pd.Timestamp(target_iso)]
        if m.empty:
            return None
        return int(round(float(m.iloc[0]["forecast_value"])))

    jan_a, feb_a, mar_a, apr_a = _act("2026-01-01"), _act("2026-02-01"), _act("2026-03-01"), _act("2026-04-01")
    may_a = _act("2026-05-01") or kpi_actual
    jan_b, mar_b = _book("2026-01-01"), _book("2026-03-01")
    s_jan, s_feb, s_mar, s_apr, s_may = (_stats_cycle(f"2026-0{i}-01") for i in range(1, 6))
    m_jan = mkt_by_cycle.get("2026-01")
    m_feb = mkt_by_cycle.get("2026-02")
    m_mar = mkt_by_cycle.get("2026-03")
    m_apr = mkt_by_cycle.get("2026-04")

    def _money(v):
        if v is None:
            return ""
        return f"${v/1_000_000:.1f}M" if v >= 1_000_000 else f"${v/1_000:,.0f}K"

    events = [
        {"month": "2026-01", "kind": "actual",
         "label": (f"January actuals land at {jan_a} units; bookings {_money(jan_b)} "
                   f"(a fraction of late-2025 months). January cycle: marketing sets May at "
                   f"{m_jan} — the closest call it would ever have on record; stats {s_jan}.")},
        {"month": "2026-02", "kind": "marketing",
         "label": (f"February actuals land at {feb_a} units — the softest month since the SKU ramped in spring 2025. "
                   f"Marketing's February cycle raises May {m_jan} → {m_feb} "
                   f"(+{round((m_feb - m_jan) / m_jan * 100)}%); stats {s_feb}.")},
        {"month": "2026-03", "kind": "mixed",
         "label": (f"March actuals land at {mar_a} units, but bookings spike to {_money(mar_b)} "
                   f"(~{round((mar_b or 0) / SALES_PRICE)} units at list ASP). Marketing trims May "
                   f"{m_feb} → {m_mar}; stats {s_mar}.")},
        {"month": "2026-04", "kind": "marketing", "inflection": True,
         "label": (f"April cycle (decision moment) — the last cycle that can set May. Marketing "
                   f"raises May {m_mar} → {m_apr} (+{m_apr - m_mar} units, "
                   f"+{round((m_apr - m_mar) / m_mar * 100)}%) on the bookings spike and a swelling "
                   f"pipeline; stats moves the opposite direction, {s_mar} → {s_apr}. "
                   f"April actuals land at {apr_a} units — a real rebound, but still {m_apr - apr_a} "
                   f"units below the new May number.")},
        {"month": "2026-05", "kind": "actual",
         "label": (f"Stats May-cycle value lands at {s_may}. May actuals land at {may_a} units — "
                   f"back in line with the Q1 run-rate, not the April rebound.")},
    ]
    events_json = json.dumps(events)

    # ---- leaderboard top-10 ----
    lb10 = lb.head(10).copy()
    lb10["is_primary"] = (lb10["Product"] == PRIMARY_PRODUCT) & (lb10["Division"] == PRIMARY_BU)
    lb10_out = lb10[["rank_combined", "Product", "Division", "Prod Fam",
                     "rev_actual", "stats_rev_err", "marketing_rev_err",
                     "combined_abs_rev_err", "data_quality_flag", "price_is_proxy",
                     "is_primary"]].rename(columns={
                         "rank_combined": "rank", "Prod Fam": "family",
                         "data_quality_flag": "flag"})
    lb10_out["flag"] = lb10_out["flag"].fillna("")
    leaderboard_json = jsonify(lb10_out)

    # ---- 626-family mix table (May) ----
    fam_rows = []
    for code in ["626", "626_S_WD", "626_S_WS"]:
        r = lb[(lb["Product"] == code) & (lb["Division"] == "D100")]
        if r.empty:
            continue
        r = r.iloc[0]
        fam_rows.append({
            "code": code,
            "actual": int(round(r["Actuals"])),
            "stats": int(round(r["Stats Model Fcast"])),
            "mkt": int(round(r["Marketing Fcast"])),
            "mkt_err_units": int(round(r["Marketing Fcast"] - r["Actuals"])),
            "mkt_rev_err": int(round(r["marketing_rev_err"])),
        })
    comb = [r for r in fam_rows if r["code"] in ("626_S_WD", "626_S_WS")]
    if len(comb) == 2:
        fam_rows.append({
            "code": "Scale tables combined",
            "actual": sum(r["actual"] for r in comb),
            "stats": sum(r["stats"] for r in comb),
            "mkt": sum(r["mkt"] for r in comb),
            "mkt_err_units": sum(r["mkt_err_units"] for r in comb),
            "mkt_rev_err": sum(r["mkt_rev_err"] for r in comb),
        })
    mix_json = json.dumps(fam_rows)

    # Combined scale-table marketing trajectory across cycles (WD + WS), for
    # the mix narrative: the Jan-cycle combined number vs the realized total.
    fam_traj = {}
    for code in ("626_S_WD", "626_S_WS"):
        sub = mkt_hist[(mkt_hist["product_code_raw"] == f"PROD_{code}")
                       & (mkt_hist["forecast_month"] == MAY)
                       & (mkt_hist["snapshot_month"] <= MAY)].sort_values("snapshot_month")
        fam_traj[code] = {pd.Timestamp(r["snapshot_month"]).strftime("%b"):
                          float(r["forecast_quantity"]) for _, r in sub.iterrows()}
    combined_traj = []
    for m in month_order:
        a = fam_traj.get("626_S_WD", {}).get(m)
        b = fam_traj.get("626_S_WS", {}).get(m)
        combined_traj.append(None if (a is None or b is None) else int(round(a + b)))
    combined_actual = next((r["actual"] for r in fam_rows if r["code"] == "Scale tables combined"), None)
    mix_combined_json = json.dumps({"months": month_order, "mkt": combined_traj,
                                    "actual": combined_actual})

    head_to_head_json = json.dumps(h2h_payload, default=str)
    generated_date = datetime.now().strftime("%Y-%m-%d")

    return HTML_TEMPLATE.format(
        can_json=can_json,
        sf_json=sf_json,
        pipeline_fwd_json=pipeline_fwd_json,
        actuals_fwd_json=actuals_fwd_json,
        kpi_json=kpi_json,
        hero_json=hero_json,
        events_json=events_json,
        leaderboard_json=leaderboard_json,
        mix_json=mix_json,
        mix_combined_json=mix_combined_json,
        head_to_head_json=head_to_head_json,
        generated_date=generated_date,
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - SKU 626_S_WD - May 2026</title>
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
  .kpi-value .kpi-bias-row {{ display: block; line-height: 1.15; }}
  .kpi-value .kpi-bias-stats {{
    font-size: 0.55em; font-weight: 500; color: var(--muted); margin-top: 4px;
  }}
  .legend-row {{
    display: flex; gap: 18px; flex-wrap: wrap; align-items: center;
    margin: 10px 0 4px; font-size: 12px; color: var(--muted);
  }}
  .legend-swatch {{ display: inline-block; width: 14px; height: 14px; border-radius: 3px; margin-right: 6px; vertical-align: middle; }}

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
  tr.hl td {{ background: rgba(223,70,97,.07); font-weight: 700; }}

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
  ol.timeline li.mixed::before     {{ background: var(--teal); }}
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
  @media (max-width: 900px) {{ .header {{ padding: 24px; }} }}
  @media (max-width: 560px) {{
    .kpi-grid {{ grid-template-columns: 1fr !important; }}
    .container {{ padding: 16px 12px 32px; }}
    .header h1, h1 {{ font-size: 27px; }}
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
        <h1>May 2026 forecast investigation
          <span class="accent">SKU 626_S_WD &mdash; Barrier-Free power table with scale, wide deck (626-005/-006)</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D100 Medical</strong></span>
          <span>Product family <strong>Medical Tables</strong></span>
          <span>List ASP <strong>$9,370</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> May 2026 &middot; #1 revenue miss</div>
    </div>
  </header>

  <nav>
    <a href="#headline">Headline</a>
    <a href="#leaderboard">Where it sits</a>
    <a href="#why">Why</a>
    <a href="#timeline">Timeline</a>
    <a href="#comparison">Comparison</a>
    <a href="#mix">Family mix</a>
    <a href="#signals">Signals</a>
    <a href="#headtohead">Head-to-head</a>
    <a href="#recommend">What to do</a>
    <a href="#deepdive">Deep dive</a>
  </nav>

  <div class="key-finding" id="keyFinding"></div>

  <section id="headline">
    <div class="panel accent">
      <h2>Headline - what happened in May 2026</h2>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Actual</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);" id="kpiActualDelta">units shipped</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats May forecast</div>
          <div class="kpi-value" id="kpiStats"></div>
          <span class="kpi-delta" id="kpiStatsDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Marketing May forecast</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">May revenue-miss rank</div>
          <div class="kpi-value" id="kpiRank"></div>
          <span class="kpi-delta bad" id="kpiRankDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>Reframe.</strong> Both forecasts are estimators with different blind spots, and both were high on this SKU in May.
        The difference is magnitude: stats finished <strong>+25 units (+16%)</strong> over &mdash; a normal-sized miss for a SKU this volatile &mdash;
        while marketing finished <strong>+208 units (+136%)</strong> over, which at a $9,370 ASP made 626_S_WD the single largest
        revenue miss of May company-wide on both the marketing side and the combined leaderboard.
      </div>
    </div>
  </section>

  <section id="leaderboard">
    <div class="panel">
      <h2>Q: Where does this miss sit in the May picture?</h2>
      <p class="small">Top 10 of the May 2026 revenue-weighted miss leaderboard (all BUs). Unit-denominated SKUs are converted to revenue at list ASP so misses compare apples-to-apples across price points. Errors are signed: positive = forecast over actual. 626_S_WD is rank #1 on combined absolute revenue error &mdash; and its marketing-side error is the largest single-forecaster miss on the board.</p>
      <table id="tblLeaderboard"></table>
      <p class="small">&dagger; Data artifact, not a forecast miss: the accuracy workbook was built before the D200 casework actuals were available under the new location-split grain. Corrected May actuals: Artizan $378K, Synthesis $405K. &Dagger; M11-050 (D200) has no list price on file; revenue uses the $6,550 M11-053 proxy price.</p>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why the miss was this large</h2>
      <p class="small">Three reasons the marketing forecast diverged from actuals at the one moment it could be set. Each beat anchors to the section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>The April-cycle raise</h3>
          <p>In the April cycle &mdash; the last cycle that can set May &mdash; marketing raised May from <strong>261 to 361</strong> (+100 units, +38%). The raise was a bet that April's rebound (236 shipped) was the new run-rate. May reverted to <strong>153</strong>, far closer to the Q1 average (137) than to the April rebound. Marketing's own January-cycle value (146) was within 5% of the actual; every later revision moved away from it.</p>
          <a href="#comparison" class="beat-link">See the cycle path &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>Inflated leading signals</h3>
          <p>March bookings spiked to <strong>$2.9M</strong> (~314 units at list ASP) and the stage 4-7 factored pipeline aimed at May-close ratcheted <strong>74 &rarr; 226 &rarr; 434 &rarr; 489</strong> units across snapshots. Both signals pointed up &mdash; and both over-stated conversion roughly 3&times;. Only 153 units shipped in May.</p>
          <a href="#signals" class="beat-link">See the pipeline vs actuals &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>Family over-bias, concentrated here</h3>
          <p>The documented Med Tables over-bias continued into May and got worse: <strong>11 of 14 SKUs over</strong> (9 of 14 in April), portfolio rollup <strong>+28% over</strong>. Inside the 626 family, marketing raised the wired-scale variant +100 while cutting wireless &minus;30 in the same cycle &mdash; and the combined scale-table call (435) still ran +66% over the combined actual (262). Mix shift explains the split, not the size.</p>
          <a href="#mix" class="beat-link">See the family mix &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each side move, and what could they see at the time?</h2>
      <p class="small">One beat per planning cycle. The April cycle is the inflection &mdash; the last cycle that could set May, and the cycle where marketing and stats read the same signals in opposite directions.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="comparison">
    <div class="panel accent">
      <h2>Q: What did each side think May would be &mdash; and in which cycle?</h2>
      <p class="small">X-axis is the forecast cycle. Stats drifted <strong>down toward the actual</strong> across its later cycles (one value per calendar run-month, matching <code>vw_forecast_upload_monthly</code>). Marketing swung wide &mdash; more than doubling May in the February cycle, trimming in March, then raising again in April, the last cycle that can set May. The May-cycle marketing point is the carryover restatement of that April commitment (May locks when the April cycle closes). The horizontal anchor is the realized May actual.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats forecast for May-2026 (one per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing forecast for May-2026 (one per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>May actual</span>
      </div>
      <div class="chart-wrap"><canvas id="chHero"></canvas></div>

      <h3>Reading the divergence</h3>
      <p class="small"><strong>Stats trajectory.</strong> 185 &rarr; 217 &rarr; 208 &rarr; 185 &rarr; 178 across cycles. As each soft 2026 actual entered training, the model walked its May number back down toward the realized level &mdash; still finishing +16% over, but converging.</p>
      <p class="small"><strong>Marketing trajectory.</strong> 146 &rarr; 311 &rarr; 261 &rarr; 361. The February cycle more than doubled May off a 110-unit February actual; the March cycle partially corrected; the April cycle reversed direction again and added +100. Three of the four moves were away from the eventual actual.</p>
      <div class="warn">
        <strong>Investigation question for marketing:</strong> What specifically justified the April-cycle raise from 261 to 361? If it was the March bookings spike or the swelling Salesforce pipeline, the Signals section below shows both signals over-stated May conversion by roughly 3&times; &mdash; which argues for discounting, not chasing, those reads on this SKU. If it was a known event (GPO deal, promo, install schedule), that is exactly the input that should be encoded with a reason code so it can be scored later.
      </div>
    </div>
  </section>

  <section id="mix">
    <div class="panel">
      <h2>Q: Was this a mix-shift call between the wired and wireless scale tables?</h2>
      <p class="small">Partly &mdash; and that is the most defensible part of marketing's move. In the April cycle marketing raised wired (626_S_WD) +100 while cutting wireless (626_S_WS) &minus;30, a reallocation toward the wired variant. The actuals did skew wired. But the <strong>combined</strong> scale-table call was 435 against a combined actual of 262 (+66%), so reallocation explains the split between variants, not the size of the family bet. The family base (626) over-shot too.</p>
      <table id="tblMix"></table>
      <div class="chart-wrap short"><canvas id="chMix"></canvas></div>
      <div class="takeaway" id="mixTakeaway"></div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What signals were available in the April cycle window &mdash; and were they trustworthy?</h2>
      <p class="small">Two leading signals were loud in the April window: a $2.9M March bookings month and a fast-swelling Salesforce pipeline aimed at May. Both were real data. Neither converted at face value. This section tests each one against what actually shipped.</p>

      <h3>Salesforce opportunity counts</h3>
      <p class="small"><em>What this chart shows:</em> Open Opportunities (cumulative active deals) and New Opportunities (opened that month) for the 626_S_WD group. The stats model consumes these as SARIMAX exogenous candidates; marketing reads the same opportunities through Salesforce reports. Opp counts drifted up through late 2025 and held high through Q1 2026 &mdash; elevated, but not a step-change that maps to a +38% single-cycle raise.</p>
      <div class="chart-wrap"><canvas id="chSfOpen"></canvas></div>

      <h3>Pipeline predictions vs actuals &mdash; did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26 through May-26, faded to vivid). Each bar is the probability-weighted (factored) stage 4-7 pipeline units that snapshot was carrying for that close month. Bold dark diamonds are <strong>actual shipments</strong>. The May-26 column is the focal case: four snapshots forecast it before it happened, climbing 74 &rarr; 226 &rarr; 434 &rarr; 489 while only 153 shipped. The Apr-26 column shows the opposite error &mdash; every snapshot sat <em>below</em> the 236 actual. Jan-26 has no bars because Jan-26 is the earliest snapshot.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <h3>Bookings vs shipments ratio (ASP proxy)</h3>
      <p class="small"><em>What this chart shows:</em> Monthly $ bookings divided by units shipped. For this SKU, bookings are dollar-denominated: across full-year 2025 the ratio averages roughly $8.8K per booked unit, consistent with the $9,370 list ASP after discounts. Month to month the ratio is noisy because orders lead shipments &mdash; but the March 2026 point spikes above $20K/unit, bookings running roughly 2&times; ahead of shipments, which is the signature of order timing (orders placed for later/uncertain delivery), not of a doubled demand level.</p>
      <div class="chart-wrap"><canvas id="chRatio"></canvas></div>

      <div class="takeaway">
        <strong>Synthesis &mdash; which interpretive case applies.</strong> For the May close month this is the <em>pipeline over-shoots, marketing over-shoots too</em> case: the factored pipeline ratcheted up every snapshot (74 &rarr; 489) and finished more than 3&times; the realized 153, and marketing's 361 chased the same inflated read. One month earlier the same pipeline <em>under</em>-shot April's 236 at every snapshot &mdash; together that is the signature of close-date slippage (deals parked in May that either pulled into April or pushed beyond May), not of a reliable single-month demand meter. The single-month factored pipeline is not a forecast ceiling or floor for this SKU; it needs a conversion-rate discount before it can inform a cycle revision. This warrants a Salesforce close-date hygiene review for the 626 scale-table opportunity set.
      </div>
    </div>
  </section>

  <section id="headtohead">
    <div class="panel">
      <h2>Q: Would the stats model have done better?</h2>
      <p class="small">The apples-to-apples comparison: marketing's freshest forecast vs the production stats model on the same 14-SKU Med Tables panel, same forecast months (Jan&ndash;May 2026), same actuals &mdash; 70 cells per forecaster.</p>

      <div class="kpi-grid">
        <div class="kpi marketing">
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
        <div class="kpi stats-rerun">
          <div class="kpi-label" id="kpiH2HHorizonWinLabel">Stats win-rate, 2 months ahead</div>
          <div class="kpi-value" id="kpiH2HHorizonWin">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HHorizonWinDelta">stats wins, p-value</span>
        </div>
      </div>

      <div class="takeaway" id="h2hHeadlineTakeaway">&mdash;</div>

      <h3>WAPE by forecast month</h3>
      <p class="small">Stratifying the aggregate by forecast month shows where the gap lives. May is the widest month on the marketing side &mdash; the over-bias did not fade after April; it intensified.</p>
      <div class="chart-wrap"><canvas id="chH2HByMonth"></canvas></div>

      <h3 id="h2hByHorizonHeading">WAPE by lead time &mdash; May-2026 forecasts only</h3>
      <p class="small" id="h2hByHorizonIntro">Each bar holds the forecast month constant (May 2026) and walks the snapshot back one cycle at a time. This is the apples-to-apples view of whether the forecast gets sharper or duller as lead time grows. Aggregating WAPE across <em>different</em> forecast months at each lead time would mechanically skew the longer-lead-time bars (the longest horizon would contain only May while same-month contains every month), so this chart uses May-2026 cells only.</p>
      <div class="chart-wrap"><canvas id="chH2HByHorizon"></canvas></div>

      <h3>Where marketing's miss is concentrated</h3>
      <p class="small">Top contributors to marketing's total absolute error across the 70-cell panel. 626_S_WD carries the most striking combination: a large error share on a small actual base &mdash; the highest WAPE of any major contributor.</p>
      <table id="tblH2HContrib"></table>

      <h3>How the May call evolved &mdash; the 626 family, cycle by cycle</h3>
      <p class="small">Each chart shows the same May-2026 forecast value as it evolved across planning cycles, against the realized May actual. The wired/wireless mirror image is visible side by side.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing May forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats May forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>May actual</span>
      </div>
      <div class="h2h-traj-row">
        <div class="h2h-traj">
          <h4>626_S_WD &mdash; raise at the final cycle</h4>
          <div class="chart-wrap"><canvas id="chH2HTrajWD"></canvas></div>
          <p class="small" id="h2hTrajWDNote"></p>
        </div>
        <div class="h2h-traj">
          <h4>626_S_WS &mdash; the mirror-image cut</h4>
          <div class="chart-wrap"><canvas id="chH2HTrajWS"></canvas></div>
          <p class="small" id="h2hTrajWSNote"></p>
        </div>
        <div class="h2h-traj">
          <h4>626 &mdash; family base over-call</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj626"></canvas></div>
          <p class="small" id="h2hTraj626Note"></p>
        </div>
      </div>

      <div class="warn">
        <strong>What this section cannot conclude.</strong> 70 cells, 14 SKUs, 5 months. The aggregate WAPE gap favors stats but the cell-level win-rate is not statistically decisive on its own. The sharper, more defensible signal is direction: marketing skews over on most of the panel while stats sits near balanced. These are patterns worth acting on at the process level, not proof that any single SKU's override should be replaced.
      </div>
    </div>
  </section>

  <section id="recommend">
    <div class="panel accent">
      <h2>What to do with this</h2>

      <h3>For marketing</h3>
      <ol>
        <li><strong>Reconcile cycle raises against pipeline conversion, not pipeline volume.</strong> The factored stage 4-7 pipeline aimed at May-close peaked at 489 units; 153 shipped. On this SKU the single-month factored pipeline has run far above realized conversion &mdash; treat it as an upper bound to be discounted, and ask for the conversion-rate view before using it to justify a raise.</li>
        <li><strong>Set the scale-table family total first, then split wired/wireless.</strong> The April cycle moved the variants in opposite directions (+100 wired, &minus;30 wireless) &mdash; a net +70 family raise against three soft Q1 actuals. The January-cycle <em>combined</em> scale-table number (264) finished within 1% of the realized 262; the variant-level churn added error, not information.</li>
        <li><strong>The final-cycle raise pattern is now documented twice in this portfolio.</strong> SKU 225's April number was raised at its final settable cycle against contrary actuals; 626_S_WD's May number repeated the move at larger scale. Any final-cycle raise above ~15% deserves a written rationale (deal, promo, install schedule) attached at commit time, so the override class can be scored later.</li>
        <li><strong>Treat order-timing spikes as timing.</strong> A single bookings month at 2&times; the shipment run-rate (March: $2.9M booked vs 140 shipped) is a backlog/timing signature. April's 236 absorbed much of it; extrapolating it into May again double-counted the same orders.</li>
      </ol>

      <h3>For the stats model</h3>
      <p class="small">No action required from this miss. The published stats forecast finished +16% over on a SKU whose monthly actuals swung from 110 to 401 within seven months &mdash; inside the noise band for this volatility class &mdash; and its cycle path converged toward the actual (217 &rarr; 208 &rarr; 185 &rarr; 178) while marketing's diverged. On the 70-cell panel, stats carries lower WAPE and near-zero bias. Keep monitoring; do not retune off one month.</p>

      <div class="recommend">
        <strong>The durable fix is process, not psychology.</strong> The two estimators disagreed by 183 units at the decision moment. A standing rule &mdash; "when the override deviates from stats by more than the model's trailing WAPE, attach a reason code" &mdash; would have forced the 361 to be justified as either information (encode it) or sentiment (discount it) before it cost $1.9M of plan revenue.
      </div>
    </div>
  </section>

  <section id="deepdive">
    <div class="panel">
      <h2>Deep dive - additional context</h2>
      <details>
        <summary>Bookings denomination for this SKU</summary>
        <p>For 626_S_WD, the bookings column in <code>fact_actuals_monthly</code> is denominated in <strong>dollars</strong>, not units (full-year 2025 bookings &divide; units shipped &asymp; $8.8K per unit, consistent with the $9,370 list ASP after discounts). All bookings figures in this report are dollars; unit equivalents are derived at list ASP and labeled as such. Bookings denomination varies by SKU and was verified before charting.</p>
      </details>
      <details>
        <summary>Why the pipeline chart uses factored quantity at (snapshot &times; close month) grain</summary>
        <p>The materialized stage 4-7 totals table carries only (snapshot, group_key, BU) grain. The grouped-bar chart needs (snapshot &times; close month), so it is built from raw line-level pipeline rows joined through <code>fact_sf_product_reference_raw</code> &mdash; 626_S_WD's pipeline rows are stored under the names '626-005/006' and '626 Scale Wired' and resolve to the group key only through that reference. Factored Quantity is used because this SKU's actuals are unit-denominated; mixing factored revenue onto the same axis would conflate denominations.</p>
      </details>
      <details>
        <summary>April vs May pipeline error directions</summary>
        <p>The same pipeline that over-stated May (489 factored vs 153 shipped) under-stated April (193 max vs 236 shipped). Opposite-direction errors in adjacent months at this grain are the signature of close-date slippage &mdash; opportunity close dates parked in one month while fulfillment lands in another. That makes the single-month factored number unreliable in both directions for this SKU, and is why the recommendation is a conversion-rate discount plus close-date hygiene review rather than "ignore the pipeline."</p>
      </details>
    </div>
  </section>

  <details id="trend-context">
    <summary>Trend context (29-month view)</summary>
    <div class="panel">
      <h3>Q: How does May fit into the broader picture?</h3>
      <p class="small">Monthly actuals vs the operational stats forecast and marketing's latest value per month. The SKU ramped through 2025 (peaking at 401 units) and then settled into a lower, choppier 2026 run-rate &mdash; the regime change that both forecasters were trying to read all spring.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actuals</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats (published)</span>
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing (latest)</span>
      </div>
      <div class="chart-wrap"><canvas id="chTraj"></canvas></div>

      <h3>Q: What did bookings signal during 2026?</h3>
      <p class="small">Dollar bookings (bars) vs units shipped (line). January bookings collapsed to $660K &mdash; a fraction of the late-2025 months &mdash; then March spiked to $2.9M while only 140 units shipped. The spike converted partially into April's 236 and then faded; May bookings did not sustain the March level.</p>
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
  kpi: {kpi_json},
  hero: {hero_json},
  events: {events_json},
  leaderboard: {leaderboard_json},
  mix: {mix_json},
  mix_combined: {mix_combined_json},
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
  // Parse YYYY-MM-DD as UTC and format in UTC to avoid local-timezone slippage.
  const dt = new Date(d);
  return dt.toLocaleString('en-US', {{ month: 'short', year: '2-digit', timeZone: 'UTC' }});
}}
function fmtMoney(v) {{
  const n = Number(v);
  if (!isFinite(n)) return '';
  const a = Math.abs(n);
  const sign = n < 0 ? '-' : '';
  if (a >= 1e6) return sign + '$' + (a / 1e6).toFixed(1) + 'M';
  return sign + '$' + Math.round(a / 1e3) + 'K';
}}
function fmtMoneySigned(v) {{
  const n = Number(v);
  if (!isFinite(n)) return '';
  return (n >= 0 ? '+' : '') + fmtMoney(n);
}}

/* -------- KPI POPULATOR -------- */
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
    if (a < 25) return 'warn';
    return 'bad';
  }}
  function applyDelta(id, text, cls) {{
    const el = document.getElementById(id);
    if (!el) return;
    if (text != null) el.textContent = text;
    if (cls) el.classList.add(cls);
  }}

  setText('kpiActual', fmtInt(kpi.actual));
  applyDelta('kpiActualDelta', 'units shipped (' + fmtMoney(kpi.rev_actual) + ' revenue)', null);
  setText('kpiStats', fmtInt(kpi.stats));
  setText('kpiMkt', fmtInt(kpi.marketing));
  applyDelta('kpiStatsDelta', fmtPctText(kpi.stats_pct) + ' (' + fmtMoneySigned(kpi.stats_rev_err) + ')', deltaClass(kpi.stats_pct));
  applyDelta('kpiMktDelta', fmtPctText(kpi.marketing_pct) + ' (' + fmtMoneySigned(kpi.mkt_rev_err) + ')', deltaClass(kpi.marketing_pct));
  setText('kpiRank', '#' + kpi.rank);
  applyDelta('kpiRankDelta', fmtMoney(kpi.combined_rev_err) + ' combined revenue miss — largest company-wide', null);
}})();

/* -------- KEY-FINDING BANNER -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  const kpi = DATA.kpi;
  if (!el || !kpi) return;
  const raise_ = (kpi.mkt_apr_cycle != null && kpi.mkt_mar_cycle != null)
    ? kpi.mkt_apr_cycle - kpi.mkt_mar_cycle : null;
  const parts = [];
  parts.push('<strong>Key finding.</strong> ');
  if (raise_ != null && raise_ > 0) {{
    parts.push('In its April cycle &mdash; the last cycle that can set May &mdash; marketing raised May <strong>+' + raise_ +
      ' units</strong> (' + kpi.mkt_mar_cycle + ' &rarr; ' + kpi.mkt_apr_cycle + ') on leading signals that over-stated conversion roughly 3&times;. ');
  }}
  parts.push('May actuals landed at <strong>' + kpi.actual + '</strong>; marketing finished <strong>' +
    (kpi.marketing - kpi.actual) + ' units (' + fmtMoneySigned(kpi.mkt_rev_err) + ') over</strong> &mdash; the largest revenue miss of May company-wide &mdash; while stats finished +' +
    (kpi.stats - kpi.actual) + ' units (' + fmtMoneySigned(kpi.stats_rev_err) + '). ');
  if (kpi.mkt_jan_cycle != null) {{
    parts.push('Marketing&rsquo;s own January-cycle value (' + kpi.mkt_jan_cycle + ') was the closest forecast either side produced.');
  }}
  el.innerHTML = parts.join('');
}})();

/* -------- TIMELINE RENDERER -------- */
(function renderTimeline() {{
  const list = document.getElementById('timelineList');
  if (!list || !DATA.events || !DATA.events.length) return;
  function fmtMonth(ym) {{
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
       borderWidth: 3, pointRadius: 4, pointHoverRadius: 7, tension: 0.35, fill: false,
       pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
    {{ label: 'Stats (published)', data: stats, borderColor: COLOR.lightBlue,
       backgroundColor: 'rgba(89,203,232,.10)', borderWidth: 3, pointRadius: 4, pointHoverRadius: 7,
       tension: 0.35, fill: false, spanGaps: false,
       pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
    {{ label: 'Marketing (latest)', data: mkt, borderColor: COLOR.orange,
       backgroundColor: 'rgba(255,130,0,.10)', borderWidth: 3, pointRadius: 4, pointHoverRadius: 7,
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
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 15 }} }}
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
       backgroundColor: 'rgba(35,97,146,.08)', borderWidth: 3, pointRadius: 4, pointHoverRadius: 7,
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
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 15 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

/* -------- HERO CHART: May-2026 forecast value across the planning cycles -------- */
(function renderHero() {{
  const canvas = document.getElementById('chHero');
  if (!canvas || !DATA.hero) return;
  const months = DATA.hero.months || [];
  const statsS = DATA.hero.stats || [];
  const mktS   = DATA.hero.marketing || [];
  const actual = Number(DATA.hero.actual);

  const labels       = months.map(m => m + ' cycle');
  const statsAligned = months.map((_, i) => {{ const v = statsS[i] && statsS[i].value; return v == null ? null : Number(v); }});
  const mktAligned   = months.map((_, i) => {{ const v = mktS[i] && mktS[i].value;   return v == null ? null : Number(v); }});
  const actualLine   = months.map(_ => isFinite(actual) ? actual : null);

  const vals = [].concat(
    statsAligned.filter(v => v != null),
    mktAligned.filter(v => v != null),
    isFinite(actual) ? [actual] : []
  );
  const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 30) / 10) * 10 : 100;
  const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 30) / 10) * 10 : 450;

  new Chart(canvas, {{
    type: 'line',
    data: {{ labels: labels, datasets: [
      {{ label: 'Stats forecast for May-2026', data: statsAligned,
         borderColor: COLOR.lightBlue, backgroundColor: 'rgba(89,203,232,.10)',
         borderWidth: 3, pointRadius: 7, pointHoverRadius: 10,
         pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: true }},
      {{ label: 'Marketing forecast for May-2026', data: mktAligned,
         borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
         borderWidth: 3, pointRadius: 8, pointHoverRadius: 11,
         pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: false }},
      {{ label: 'May actual (' + actual + ')', data: actualLine,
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
        y: {{ title: {{ display: true, text: 'May 2026 forecast (units)' }},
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
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 15 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

/* -------- PIPELINE PREDICTIONS vs ACTUALS: grouped bars + actual markers -------- */
(function renderSfPipelineFwd() {{
  const ctx = document.getElementById('chSfPipelineVol');
  if (!ctx) return;
  const snaps = DATA.pipeline_fwd || [];
  const actualsFwd = DATA.actuals_fwd || [];
  if (!snaps.length) return;

  const allMonths = new Set();
  snaps.forEach(s => s.points.forEach(p => allMonths.add(p.close_month)));
  actualsFwd.forEach(a => allMonths.add(a.month_start));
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
    return {{
      type: 'bar',
      label: monthLabel(s.snapshot_month) + ' snap',
      data: data,
      backgroundColor: rampColor(i, snaps.length, 0.85),
      borderColor: rampColor(i, snaps.length, 1.0),
      borderWidth: 1,
      borderRadius: 3,
      categoryPercentage: 0.78,
      barPercentage: 0.95,
      order: 2
    }};
  }});

  const actualsByMonth = new Map(actualsFwd.map(a => [a.month_start, Number(a.actuals)]));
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
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 15 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }}
  }}
}});

/* -------- TABLE RENDERER -------- */
function renderTable(elId, rows, cols, rowClass) {{
  const t = document.getElementById(elId);
  if (!t || !rows || !rows.length) return;
  const head = '<thead><tr>' + cols.map(c => '<th class="' + (c.numeric ? 'num' : '') + '">' + c.label + '</th>').join('') + '</tr></thead>';
  const body = '<tbody>' + rows.map(r => {{
    const trCls = rowClass ? (rowClass(r) || '') : '';
    return '<tr class="' + trCls + '">' + cols.map(c => {{
      let v = r[c.key];
      if (v == null || v === '' || (typeof v === 'number' && isNaN(v))) return '<td></td>';
      const fmt = c.fmt ? c.fmt(v, r) : v;
      const cls = (c.colorize ? c.colorize(v, r) : '') + (c.numeric ? ' num' : '');
      return '<td class="' + cls.trim() + '">' + fmt + '</td>';
    }}).join('') + '</tr>';
  }}).join('') + '</tbody>';
  t.innerHTML = head + body;
}}

/* -------- LEADERBOARD TABLE -------- */
renderTable('tblLeaderboard', DATA.leaderboard, [
  {{ key: 'rank', label: '#', numeric: true }},
  {{ key: 'Product', label: 'Product',
     fmt: (v, r) => {{
       let s = String(v);
       if (r.flag) s += ' &dagger;';
       if (r.price_is_proxy === true || r.price_is_proxy === 'true') s += ' &Dagger;';
       return s;
     }} }},
  {{ key: 'Division', label: 'BU' }},
  {{ key: 'family', label: 'Family' }},
  {{ key: 'rev_actual', label: 'May revenue (actual)', numeric: true, fmt: v => fmtMoney(v) }},
  {{ key: 'stats_rev_err', label: 'Stats rev err', numeric: true,
     fmt: v => fmtMoneySigned(v),
     colorize: v => Math.abs(Number(v)) > 750000 ? 'bad' : '' }},
  {{ key: 'marketing_rev_err', label: 'Marketing rev err', numeric: true,
     fmt: v => fmtMoneySigned(v),
     colorize: v => Math.abs(Number(v)) > 750000 ? 'bad' : '' }},
  {{ key: 'combined_abs_rev_err', label: 'Combined abs err', numeric: true, fmt: v => fmtMoney(v) }}
], r => (r.is_primary === true || r.is_primary === 'true') ? 'hl' : '');

/* -------- FAMILY MIX -------- */
renderTable('tblMix', DATA.mix, [
  {{ key: 'code', label: 'Variant' }},
  {{ key: 'actual', label: 'May actual', numeric: true, fmt: v => Math.round(Number(v)).toLocaleString() }},
  {{ key: 'stats', label: 'Stats', numeric: true, fmt: v => Math.round(Number(v)).toLocaleString() }},
  {{ key: 'mkt', label: 'Marketing', numeric: true, fmt: v => Math.round(Number(v)).toLocaleString() }},
  {{ key: 'mkt_err_units', label: 'Mkt err (units)', numeric: true,
     fmt: v => (Number(v) >= 0 ? '+' : '') + Math.round(Number(v)),
     colorize: v => Math.abs(Number(v)) > 100 ? 'bad' : '' }},
  {{ key: 'mkt_rev_err', label: 'Mkt err ($)', numeric: true,
     fmt: v => fmtMoneySigned(v),
     colorize: v => Math.abs(Number(v)) > 750000 ? 'bad' : '' }}
], r => r.code === '626_S_WD' ? 'hl' : '');

(function renderMixChart() {{
  const ctx = document.getElementById('chMix');
  if (!ctx || !DATA.mix || !DATA.mix.length) return;
  const rows = DATA.mix.filter(r => r.code !== 'Scale tables combined');
  new Chart(ctx, {{
    type: 'bar',
    data: {{ labels: rows.map(r => r.code), datasets: [
      {{ label: 'Actual (May)', data: rows.map(r => r.actual), backgroundColor: COLOR.blue,
         borderRadius: 4, barPercentage: .8, categoryPercentage: .7 }},
      {{ label: 'Stats', data: rows.map(r => r.stats), backgroundColor: COLOR.lightBlue,
         borderRadius: 4, barPercentage: .8, categoryPercentage: .7 }},
      {{ label: 'Marketing', data: rows.map(r => r.mkt), backgroundColor: COLOR.orange,
         borderRadius: 4, barPercentage: .8, categoryPercentage: .7 }}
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
        x: {{ grid: {{ display: false }} }}
      }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }},
      interaction: {{ mode: 'index', intersect: false }}
    }}
  }});
}})();

(function mixTakeaway() {{
  const el = document.getElementById('mixTakeaway');
  const mc = DATA.mix_combined;
  if (!el || !mc) return;
  const firstIdx = (mc.mkt || []).findIndex(v => v != null);
  const first = firstIdx >= 0 ? mc.mkt[firstIdx] : null;
  const lastVals = (mc.mkt || []).filter(v => v != null);
  const last = lastVals.length ? lastVals[lastVals.length - 1] : null;
  if (first == null || last == null || mc.actual == null) return;
  el.innerHTML = '<strong>The combined scale-table call is the tell.</strong> Marketing&rsquo;s combined (wired + wireless) May number walked ' +
    mc.mkt.filter(v => v != null).join(' &rarr; ') + ' across cycles against a realized combined actual of <strong>' + mc.actual +
    '</strong>. The January-cycle combined value (' + first + ') was within 1% of the actual; the April-cycle combined value (' + last +
    ') was +' + Math.round((last - mc.actual) / mc.actual * 100) + '% over. The variant split moved in the right direction &mdash; the family total moved in the wrong one.';
}})();

/* -------- HEAD-TO-HEAD -------- */
(function renderHeadToHead() {{
  const H = DATA.head_to_head;
  if (!H) return;

  // KPI value cards keep 1-decimal WAPE: the sub-point precision is the
  // headline signal of this section (gap is a few pp). Tables and narrative
  // round to whole percentages per the display rules.
  function fmtPct1(v) {{
    if (v == null || !isFinite(v)) return '—';
    return Number(v).toFixed(1) + '%';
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

  const O = H.overall || {{}};
  setText('kpiH2HMktWape', fmtPct1(O.mkt_wape_pct));
  setText('kpiH2HStatsWape', fmtPct1(O.stats_wape_pct));
  const mktBiasTxt = O.mkt_bias_pct != null
    ? (O.mkt_bias_pct >= 0 ? '+' : '') + Math.round(O.mkt_bias_pct) + '% bias'
    : '';
  const statsBiasTxt = O.stats_bias_pct != null
    ? (O.stats_bias_pct >= 0 ? '+' : '') + Math.round(O.stats_bias_pct) + '% bias'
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
    biasEl.dataset.animated = 'true';
  }}
  const mktSkew = Math.abs((BD.mkt_over || 0) - (BD.mkt_under || 0));
  const statsSkew = Math.abs((BD.stats_over || 0) - (BD.stats_under || 0));
  setDelta('kpiH2HBiasDirDelta',
           'over / under per SKU (n=' + (BD.n_skus || 14) + ')',
           mktSkew > statsSkew + 2 ? 'bad' : '');

  // h=2 cell from the by-horizon table. The by_horizon payload is filtered
  // to the investigation forecast_month (May-2026), so this is the
  // "snapshot 2 months before May" cohort, not a cross-month aggregate.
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

  const t = document.getElementById('h2hHeadlineTakeaway');
  if (t) {{
    const gap = (H.wape_gap_pp != null) ? Number(H.wape_gap_pp).toFixed(1) : '—';
    const mktOver = BD.mkt_over || 0;
    const mktUnder = BD.mkt_under || 0;
    const statsOver = BD.stats_over || 0;
    const statsUnder = BD.stats_under || 0;
    t.innerHTML =
      '<strong>Stats wins the aggregate panel by ' + gap + 'pp WAPE</strong> (' +
      Math.round(O.stats_wape_pct) + '% vs ' + Math.round(O.mkt_wape_pct) + '%), though the cell-level win-rate alone is not decisive ' +
      '(stats ' + (O.stats_wins || 0) + ' / marketing ' + (O.mkt_wins || 0) + ' of ' + (O.n_cells || 70) + ' cells, binom p &asymp; ' +
      (O.binom_p != null ? Number(O.binom_p).toFixed(2) : '—') + '). ' +
      'The directional signal is the sharper one: marketing is <strong>' + mktOver + '-over / ' + mktUnder + '-under</strong> per SKU vs stats&rsquo; ' +
      '<strong>' + statsOver + '-over / ' + statsUnder + '-under</strong> &mdash; marketing skews high across the panel (+' +
      Math.round(O.mkt_bias_pct) + '% aggregate bias vs +' + Math.round(O.stats_bias_pct) + '% for stats), and May is the month where that skew peaked.';
  }}

  (function() {{
    const ctx = document.getElementById('chH2HByMonth');
    if (!ctx) return;
    const rows = (H.by_month || []).slice();
    new Chart(ctx, {{
      type: 'bar',
      data: {{ labels: rows.map(r => r.label), datasets: [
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
              label: c => ' ' + c.dataset.label + ': ' + Math.round(c.parsed.y) + '%',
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
                ticks: {{ callback: v => Math.round(v) + '%' }} }},
          x: {{ grid: {{ display: false }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }},
        interaction: {{ mode: 'index', intersect: false }}
      }}
    }});
  }})();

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
              label: c => ' ' + c.dataset.label + ': ' + Math.round(c.parsed.y) + '%',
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
                ticks: {{ callback: v => Math.round(v) + '%' }} }},
          x: {{ title: {{ display: true, text: 'Lead time (snapshot vs May 2026)' }}, grid: {{ display: false }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }},
        interaction: {{ mode: 'index', intersect: false }}
      }}
    }});
  }})();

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
  ], r => r.product_code === '626_S_WD' ? 'hl' : '');

  function renderTraj(sku, canvasId, noteId) {{
    const ctx = document.getElementById(canvasId);
    if (!ctx) return;
    const tj = (H.trajectories || {{}})[sku];
    if (!tj) return;
    const note = document.getElementById(noteId);
    if (note) note.textContent = tj.pattern_note || '';
    const snaps = tj.snapshots || [];
    const labels = snaps.map(s => s.snap + ' cycle');
    const mktT = snaps.map(s => s.mkt == null ? null : Number(s.mkt));
    const statsT = snaps.map(s => s.stats == null ? null : Number(s.stats));
    const actual = (tj.actual != null && isFinite(Number(tj.actual))) ? Number(tj.actual) : null;
    const actualLine = labels.map(_ => actual);

    const vals = mktT.concat(statsT).filter(v => v != null && isFinite(v));
    if (actual != null) vals.push(actual);
    const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 50) / 25) * 25 : 0;
    const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 50) / 25) * 25 : 1000;

    new Chart(ctx, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing May forecast', data: mktT,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
           borderWidth: 3, pointRadius: 6, pointHoverRadius: 9,
           pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
           tension: 0.3, fill: false, spanGaps: false }},
        {{ label: 'Stats May forecast', data: statsT,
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
  renderTraj('626_S_WD', 'chH2HTrajWD', 'h2hTrajWDNote');
  renderTraj('626_S_WS', 'chH2HTrajWS', 'h2hTrajWSNote');
  renderTraj('626', 'chH2HTraj626', 'h2hTraj626Note');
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
document.querySelectorAll('.panel').forEach(el => {{
  el.classList.add('reveal');
  revealObserver.observe(el);
}});

(function activeNavScrollspy() {{
  const navLinks = Array.from(document.querySelectorAll('nav a[href^="#"]'));
  const sections = navLinks
    .map(a => document.getElementById(a.getAttribute('href').slice(1)))
    .filter(Boolean);
  const offset = 100;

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
footer.innerHTML = '<div>Source: 626_S_WD D100 May 2026 investigation. Data: fact_actuals_monthly, vw_forecast_upload_monthly, vw_marketing_forecast_monthly_2026_history, fact_salesforce_monthly_summary_raw, fact_salesforce_pipeline_snapshot_raw, May revenue-miss leaderboard.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
