"""
224 D100 May 2026 forecast-miss investigation (dual same-direction miss).

SKU 224 (barrier-free exam table, Medical Tables, BU D100) is the #2 combined
revenue miss of May 2026 and the cleanest DUAL miss: published stats (925) and
marketing (929) independently landed within 4 units of each other and both
over-shot the 728-unit actual by ~+27/28%. This generator pulls the history,
forecast trajectories, marketing snapshots, Salesforce pipeline signals, the
May revenue-miss leaderboard, and the Jan-May Med Tables head-to-head panel,
writes intermediate CSVs to ./data/, and renders ./224_d100_investigation.html
with Midmark-branded Chart.js visuals (225-investigation template).

Database access: post-cutover (2026-06-10) this repo runs on Azure PostgreSQL
ODS.sbfb_data via demand_forecast.sql.db.connect() — NOT raw pyodbc. The
cursor wrapper auto-rewrites ?->%s and strips dbo., but T-SQL functions are
ported by hand here (make_date, ::jsonb ->>, regex-guarded casts, boolean
recommended_model). All queries are READ-ONLY.

Run from the v4 repo root:
    python diagnostics/2026-05_224_d100/build_investigation.py
"""
from __future__ import annotations

import json
import sys
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

REPO_ROOT = Path(__file__).resolve().parents[2]
DIAG_DIR = Path(__file__).resolve().parent
DATA_DIR = DIAG_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Backend-switchable DB layer (postgres since the 2026-06-10 cutover).
sys.path.insert(0, str(REPO_ROOT / "src"))
from demand_forecast.sql.db import connect  # noqa: E402

PRIMARY_PRODUCT = "224"
PRIMARY_BU = "D100"
MAY = pd.Timestamp("2026-05-01")            # investigation month
JUNE = pd.Timestamp("2026-06-01")           # watch month (partial actuals only)
HISTORY_START = pd.Timestamp("2023-01-01")

# Sales price for Prod_224 (from the May revenue-miss leaderboard join against
# Price and Cost Data.xlsx). Used only for narrative revenue framing.
SALES_PRICE = 4584.98276339001

LEADERBOARD_CSV = (
    DIAG_DIR.parent
    / "2026-05_may_revenue_miss_leaderboard"
    / "data"
    / "may_revenue_miss_leaderboard.csv"
)

# Reuse the May-window head-to-head sibling's PURE grid/scorecard helpers.
# Its pull_* functions still use raw pyodbc + T-SQL (pre-cutover), so the
# SQL pulls are replicated below against the postgres backend and fed into
# the sibling's pandas-only grid builders.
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


def q(sql: str, params: tuple | None = None) -> pd.DataFrame:
    """Read-only query through the backend-switchable connection."""
    with connect() as conn:
        cur = conn.cursor()
        if params:
            cur.execute(sql, *params)
        else:
            cur.execute(sql)
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
    return pd.DataFrame.from_records(rows, columns=cols)


# ---------------------------------------------------------------------------
# DATA PULLS (all read-only; T-SQL ported to Postgres by hand)
# ---------------------------------------------------------------------------

def pull_actuals() -> pd.DataFrame:
    """224 actuals + bookings, 2023+ through June 2026 (June is partial).

    Note: 224 bookings are DOLLARS (~$4.5K/unit), not units. 224's v4 actuals
    reconcile to ODS GROSS order totals (incl. international) within ~3%.
    """
    return q(
        """
        SELECT product_code, bu_code, month_start, actuals, bookings
          FROM dbo.fact_actuals_monthly
         WHERE bu_code = ?
           AND product_code = ?
           AND month_start >= ?
           AND month_start <= '2026-06-01'
         ORDER BY month_start
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT, HISTORY_START.date()),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational published stats forecast per forecast_month for SKU 224.

    Reads vw_forecast_upload_monthly (forecast_version='current'), the
    production view of the deployed forecast. One row per forecast_month.
    """
    return q(
        """
        SELECT forecast_month, run_id, forecast_value AS stats_published,
               horizon_months_ahead, training_end, load_dtm
          FROM dbo.vw_forecast_upload_monthly
         WHERE forecast_version = 'current'
           AND product_code = ?
           AND bu_code = ?
           AND forecast_month <= '2026-06-01'
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU),
    )


def pull_stats_may_per_run_month() -> pd.DataFrame:
    """One stats May-2026 forecast per calendar run-month (latest run wins).

    Mirrors vw_forecast_upload_monthly's run_month bucketing: run_month is
    parsed from the YYYYMMDD substring of run_id (optional RUN_ prefix);
    within each run_month the row with MAX(load_dtm) wins. The dedup is a
    data-lineage convention, applied here in SQL — it is never surfaced to
    the report reader.

    Postgres port of the 225 T-SQL (TRY_CONVERT/STUFF -> regex-guarded
    substring + make_date; recommended_model is boolean on this backend).
    """
    return q(
        """
        WITH parsed AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm,
                 f.horizon_months_ahead, f.training_end,
                 CASE
                   WHEN f.run_id ~ '^RUN_[0-9]{8}' THEN substring(f.run_id, 5, 8)
                   WHEN f.run_id ~ '^[0-9]{8}'     THEN substring(f.run_id, 1, 8)
                   ELSE NULL
                 END AS run_ymd
            FROM dbo.fact_forecast_monthly f
           WHERE f.product_code = ?
             AND f.bu_code = ?
             AND f.forecast_month = '2026-05-01'
             AND f.recommended_model = true
        ),
        bucketed AS (
          SELECT *,
                 make_date(substring(run_ymd, 1, 4)::int,
                           substring(run_ymd, 5, 2)::int, 1) AS run_month_start
            FROM parsed
           WHERE run_ymd IS NOT NULL
        ),
        ranked AS (
          SELECT *,
                 ROW_NUMBER() OVER (PARTITION BY run_month_start
                                    ORDER BY load_dtm DESC) AS rn
            FROM bucketed
        )
        SELECT run_month_start, forecast_value, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM ranked
         WHERE rn = 1
         ORDER BY run_month_start
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU),
    )


def pull_marketing_history() -> pd.DataFrame:
    """Marketing snapshot history for PROD_224 (per-cycle history view)."""
    return q(
        """
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity, forecast_dollars, load_dtm, is_latest_snapshot
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND product_code_raw = 'PROD_224'
           AND forecast_month >= '2026-01-01'
           AND forecast_month <= '2026-07-01'
         ORDER BY snapshot_month, forecast_month
        """,
        (PRIMARY_BU,),
    )


def pull_sf_summary() -> pd.DataFrame:
    """SF monthly summary features for 224 (JSON payload parsed in pandas)."""
    rows = q(
        """
        SELECT month_value AS month_start, group_key AS product_code,
               bu_code, row_payload_json
          FROM dbo.fact_salesforce_monthly_summary_raw
         WHERE bu_code = ? AND group_key = ?
           AND month_value >= '2024-01-01'
           AND month_value <= '2026-06-01'
         ORDER BY month_value
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT),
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
    """Forward pipeline: factored units by (snapshot_month, close_month).

    Postgres port of the skill's canonical T-SQL: JSON extraction happens in
    SQL via ::jsonb ->> (replacing JSON_VALUE); the lossy casts (TRY_CAST on
    Close Date / Factored Quantity / Stage) are done in pandas because the
    raw payload date format is M/D/YYYY and Postgres casts raise on bad rows.
    Group-key resolution mirrors build_stage_4_7_monthly_totals: match the
    reference table first on Current OSC Product Name, then on Product Code
    (224's pipeline rows carry product_code = '224', which the reference
    table maps straight to group_key '224' — but the dual-path join is kept
    so the pull cannot silently return zero rows if the mapping changes).
    Filters: stage 4-7 (leading digit of Stage), close_date >= snapshot.
    """
    raw = q(
        """
        SELECT p.month_value AS snapshot_month,
               p.business_unit,
               p.product_code AS raw_product_code,
               (p.row_payload_json::jsonb ->> 'Close Date') AS close_date_raw,
               (p.row_payload_json::jsonb ->> 'Factored Quantity') AS factored_qty_raw,
               (p.row_payload_json::jsonb ->> 'Stage') AS stage_raw,
               UPPER(p.row_payload_json::jsonb ->> 'Current OSC Product Name') AS osc_name_upper
          FROM dbo.fact_salesforce_pipeline_snapshot_raw p
         WHERE p.business_unit = ?
           AND p.month_value >= '2026-01-01'
           AND p.month_value <= '2026-05-01'
        """,
        (PRIMARY_BU,),
    )
    if raw.empty:
        return raw
    ref = q(
        """
        SELECT DISTINCT business_unit_code,
               UPPER(salesforce_product_name) AS spn_upper,
               group_key
          FROM dbo.fact_sf_product_reference_raw
         WHERE group_key IS NOT NULL
           AND salesforce_product_name IS NOT NULL
        """
    )
    ref_bu = ref[ref["business_unit_code"] == PRIMARY_BU]
    name_map = dict(zip(ref_bu["spn_upper"], ref_bu["group_key"], strict=True))

    raw = raw.copy()
    raw["snapshot_month"] = pd.to_datetime(raw["snapshot_month"])
    raw["close_date"] = pd.to_datetime(raw["close_date_raw"], errors="coerce",
                                       format="mixed")
    raw["factored_qty"] = pd.to_numeric(raw["factored_qty_raw"], errors="coerce")
    raw["stage_num"] = pd.to_numeric(raw["stage_raw"].str[:1], errors="coerce")
    raw["code_upper"] = raw["raw_product_code"].astype(str).str.upper()
    # COALESCE(name-match, code-match) — same precedence as the canonical SQL.
    raw["group_key"] = raw["osc_name_upper"].map(name_map).fillna(
        raw["code_upper"].map(name_map)
    )

    keyed = raw[
        (raw["group_key"] == PRIMARY_PRODUCT)
        & raw["close_date"].notna()
        & raw["stage_num"].between(4, 7)
        & (raw["close_date"] >= raw["snapshot_month"])
    ].copy()
    if keyed.empty:
        return pd.DataFrame(columns=["snapshot_month", "close_month",
                                     "sum_factored_quantity", "opp_count"])
    keyed["close_month"] = keyed["close_date"].values.astype("datetime64[M]")
    agg = (
        keyed.groupby(["snapshot_month", "close_month"], as_index=False)
        .agg(sum_factored_quantity=("factored_qty", "sum"),
             opp_count=("factored_qty", "size"))
        .sort_values(["snapshot_month", "close_month"])
    )
    return agg


# --- Head-to-head pulls (postgres ports of the sibling's pyodbc pulls) -----

def h2h_pull_actuals_pg(skus: list[str]) -> pd.DataFrame:
    placeholders = ",".join(["?"] * len(skus))
    return q(
        f"""
        SELECT product_code, bu_code, month_start, actuals
          FROM dbo.fact_actuals_monthly
         WHERE bu_code = 'D100'
           AND product_code IN ({placeholders})
           AND month_start BETWEEN '2026-01-01' AND '2026-05-01'
         ORDER BY product_code, month_start
        """,
        tuple(skus),
    )


def h2h_pull_marketing_pg(skus: list[str]) -> pd.DataFrame:
    """Replicates 2026-05_med_tables_head_to_head.pull_marketing (pyodbc)
    against the postgres backend. Same output schema."""
    raw_codes = [f"PROD_{s}" for s in skus]
    placeholders = ",".join(["?"] * len(raw_codes))
    df = q(
        f"""
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = 'D100'
           AND product_code_raw IN ({placeholders})
           AND forecast_month >= '2026-01-01'
           AND forecast_month <= '2026-05-01'
         ORDER BY product_code_raw, snapshot_month, forecast_month
        """,
        tuple(raw_codes),
    )
    df["product_code"] = df["product_code_raw"].str.replace("PROD_", "", regex=False)
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"])
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["forecast_quantity"] = pd.to_numeric(df["forecast_quantity"])
    return df[["product_code", "snapshot_month", "forecast_month", "forecast_quantity"]]


def h2h_pull_stats_pg(skus: list[str]) -> pd.DataFrame:
    """Replicates 2026-05_med_tables_head_to_head.pull_stats (pyodbc) against
    the postgres backend: latest recommended forecast per
    (SKU, forecast_month, run_month), run_month parsed from run_id."""
    placeholders = ",".join(["?"] * len(skus))
    df = q(
        f"""
        WITH parsed AS (
          SELECT f.product_code, f.bu_code, f.forecast_month, f.forecast_value,
                 f.run_id, f.load_dtm, f.horizon_months_ahead, f.training_end,
                 CASE
                   WHEN f.run_id ~ '^RUN_[0-9]{{8}}' THEN substring(f.run_id, 5, 8)
                   WHEN f.run_id ~ '^[0-9]{{8}}'     THEN substring(f.run_id, 1, 8)
                   ELSE NULL
                 END AS run_ymd
            FROM dbo.fact_forecast_monthly f
           WHERE f.product_code IN ({placeholders})
             AND f.bu_code = 'D100'
             AND f.forecast_month BETWEEN '2026-01-01' AND '2026-05-01'
             AND f.recommended_model = true
        ),
        bucketed AS (
          SELECT *,
                 make_date(substring(run_ymd, 1, 4)::int,
                           substring(run_ymd, 5, 2)::int, 1) AS run_month_start
            FROM parsed
           WHERE run_ymd IS NOT NULL
        ),
        ranked AS (
          SELECT *,
                 ROW_NUMBER() OVER (
                   PARTITION BY product_code, forecast_month, run_month_start
                   ORDER BY load_dtm DESC
                 ) AS rn
            FROM bucketed
        )
        SELECT product_code, forecast_month, run_month_start,
               forecast_value AS stats_quantity, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM ranked
         WHERE rn = 1
         ORDER BY product_code, forecast_month, run_month_start
        """,
        tuple(skus),
    )
    df["run_month_start"] = pd.to_datetime(df["run_month_start"])
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["stats_quantity"] = pd.to_numeric(df["stats_quantity"])
    return df


# ---------------------------------------------------------------------------
# HEAD-TO-HEAD PAYLOAD (Jan-May 2026 Med Tables panel, 14 SKUs x 5 months)
# ---------------------------------------------------------------------------

H2H_TRAJ_SKUS = ("224", "626_S_WD", "626_S_WS")
H2H_TRAJ_FM = MAY
H2H_PATTERN_NOTES = {
    "224": "Dual chase. Stats walked May 847 - 890 - 941 - 925 and marketing "
           "854 - 879 - 929 as the March-April shipment surge (1,011 / 1,051) "
           "entered their inputs. May landed at 728.",
    "626_S_WD": "Override far above both. Marketing held May near 361 while "
                "stats sat near 178; actual 153. The #1 combined miss of May, "
                "dominated by the marketing override.",
    "626_S_WS": "The mirror image: both UNDER. Stats 60 and marketing 74 "
                "against an actual of 109 - the only family SKU where both "
                "estimators under-shot in May.",
}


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


def build_head_to_head_payload() -> tuple[dict, pd.DataFrame]:
    print("  pulling marketing + stats + actuals for the 14-SKU Jan-May panel", flush=True)
    actuals = h2h_pull_actuals_pg(list(H2H_PANEL_SKUS))
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    mkt = h2h_pull_marketing_pg(list(H2H_PANEL_SKUS))
    stats_df = h2h_pull_stats_pg(list(H2H_PANEL_SKUS))
    h2h_actuals = actuals[["product_code", "bu_code", "month_start", "actuals"]].copy()

    primary = h2h_build_primary_grid(mkt, stats_df, h2h_actuals)
    horizon = h2h_build_horizon_grid(mkt, stats_df, h2h_actuals)
    primary.to_csv(DATA_DIR / "h2h_primary_grid.csv", index=False)
    horizon.to_csv(DATA_DIR / "h2h_horizon_grid.csv", index=False)

    overall = _summarize_scorecard(h2h_scorecard(primary, "primary_70cell"))

    by_month_df = h2h_cohorted_scorecards(
        primary, "forecast_month", lambda k: pd.Timestamp(k).strftime("%Y-%m"))
    by_month = []
    for _, row in by_month_df.iterrows():
        s = _summarize_scorecard(row.to_dict())
        s["label"] = row["cohort"]
        by_month.append(s)
    by_month_df.to_csv(DATA_DIR / "h2h_scorecard_by_forecast_month.csv", index=False)

    # WAPE-by-lead-time must be apples-to-apples: hold forecast_month constant
    # (= May 2026, the month under investigation) so each lead-time bar refers
    # to the SAME target month at different snapshot lead times. Aggregating
    # across forecast_months would be a Simpson-style compositional confound.
    horizon_fm = horizon[horizon["forecast_month"] == H2H_TRAJ_FM].copy()
    by_horizon_df = h2h_cohorted_scorecards(horizon_fm, "horizon_months", lambda k: int(k))
    by_horizon = []
    for _, row in by_horizon_df.iterrows():
        s = _summarize_scorecard(row.to_dict())
        s["horizon"] = int(row["cohort"])
        by_horizon.append(s)
    by_horizon_df.to_csv(DATA_DIR / "h2h_scorecard_by_horizon_may_only.csv", index=False)

    # Per-SKU bias direction.
    pg = primary.dropna(subset=["actual_units", "marketing_qty", "stats_qty"]).copy()
    bias = (
        pg.groupby("product_code", as_index=False)
        .agg(mkt_bias=("marketing_err", "sum"),
             stats_bias=("stats_err", "sum"))
    )
    def _dir(v):
        return "over" if v > 0 else ("under" if v < 0 else "flat")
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

    # Top contributors to the losing forecaster's absolute error.
    diag = h2h_diagnose_loser(primary)
    loser = diag.get("loser")
    contrib_rows = []
    contrib_models = ["marketing", "stats"] if loser == "tie" else [loser]
    contrib_df = diag.get(f"{contrib_models[0]}_sku_contribution")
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
        contrib_df.to_csv(DATA_DIR / "h2h_top_contributors.csv", index=False)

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
            "pattern_note": H2H_PATTERN_NOTES.get(sku, ""),
        }

    # Family May table: all panel SKUs, May-2026 row of the primary grid.
    fam = primary[primary["forecast_month"] == MAY].dropna(
        subset=["actual_units"]).copy()
    fam["stats_err"] = fam["stats_qty"] - fam["actual_units"]
    fam["mkt_err"] = fam["marketing_qty"] - fam["actual_units"]
    fam = fam.sort_values("actual_units", ascending=False)
    family_may = [
        {
            "product_code": str(r["product_code"]),
            "actual": int(round(float(r["actual_units"]))),
            "stats": (None if pd.isna(r["stats_qty"]) else int(round(float(r["stats_qty"])))),
            "mkt": (None if pd.isna(r["marketing_qty"]) else int(round(float(r["marketing_qty"])))),
            "stats_err": (None if pd.isna(r["stats_err"]) else int(round(float(r["stats_err"])))),
            "mkt_err": (None if pd.isna(r["mkt_err"]) else int(round(float(r["mkt_err"])))),
        }
        for _, r in fam.iterrows()
    ]
    pd.DataFrame(family_may).to_csv(DATA_DIR / "family_may_table.csv", index=False)

    payload = {
        "overall": overall,
        "by_month": by_month,
        "by_horizon": by_horizon,
        "investigation_fm_label": H2H_TRAJ_FM.strftime("%B %Y"),
        "investigation_fm_month": H2H_TRAJ_FM.strftime("%B"),
        "bias_direction": bias_direction,
        "top_contributors": contrib_rows,
        "contrib_model": contrib_models[0] if contrib_models else None,
        "trajectories": trajectories,
        "panel_skus": list(H2H_PANEL_SKUS),
        "loser": loser,
        "wape_gap_pp": round(abs((overall["mkt_wape_pct"] or 0)
                                 - (overall["stats_wape_pct"] or 0)), 1),
        "family_may": family_may,
    }
    print(f"  overall: mkt_wape={overall['mkt_wape_pct']}% "
          f"stats_wape={overall['stats_wape_pct']}% loser={loser}")
    return payload, primary


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    print("== Actuals + bookings history (224 / D100, 2023+) ==", flush=True)
    actuals = pull_actuals()
    actuals["month_start"] = pd.to_datetime(actuals["month_start"])
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    actuals["bookings"] = pd.to_numeric(actuals["bookings"])
    assert len(actuals) > 0, "no actuals rows"
    actuals.to_csv(DATA_DIR / "actuals_bookings_224.csv", index=False)
    # Bookings denomination check: $/unit ratio should sit near the ~$4.6K ASP
    # if bookings are dollars (they are for 224 — verified at build time).
    chk = actuals[(actuals["actuals"] > 0) & (actuals["month_start"] <= MAY)]
    ratio_med = float((chk["bookings"] / chk["actuals"]).median())
    print(f"  bookings/actuals median ratio = {ratio_med:,.0f} "
          f"(dollars-denominated bookings confirmed)" )
    assert ratio_med > 1000, "224 bookings do not look dollar-denominated"

    print("== Published stats forecast per month ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    assert len(stats_pub) > 0, "no published stats rows"
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "sku224_published_stats.csv", index=False)
    print(stats_pub[["forecast_month", "stats_published"]].to_string(index=False))

    print("== Stats May-2026 forecast per calendar run-month ==", flush=True)
    stats_may_per_run = pull_stats_may_per_run_month()
    assert len(stats_may_per_run) > 0, "no stats May trajectory rows"
    stats_may_per_run["forecast_value"] = pd.to_numeric(stats_may_per_run["forecast_value"])
    stats_may_per_run["run_month_start"] = pd.to_datetime(stats_may_per_run["run_month_start"])
    stats_may_per_run.to_csv(DATA_DIR / "sku224_stats_may_per_run_month.csv", index=False)
    print(stats_may_per_run[["run_month_start", "forecast_value"]].to_string(index=False))

    print("== Marketing snapshot history (PROD_224) ==", flush=True)
    mkt_hist = pull_marketing_history()
    assert len(mkt_hist) > 0, "no marketing history rows"
    mkt_hist["forecast_quantity"] = pd.to_numeric(mkt_hist["forecast_quantity"])
    mkt_hist["forecast_month"] = pd.to_datetime(mkt_hist["forecast_month"])
    mkt_hist["snapshot_month"] = pd.to_datetime(mkt_hist["snapshot_month"])
    mkt_hist.to_csv(DATA_DIR / "marketing_history_224.csv", index=False)

    print("== SF monthly summary (224) ==", flush=True)
    sf = pull_sf_summary()
    assert len(sf) > 0, "no SF summary rows"
    sf.to_csv(DATA_DIR / "sf_summary_224.csv", index=False)

    print("== SF forward pipeline (snapshot x close month) ==", flush=True)
    sf_fwd = pull_sf_pipeline_forward()
    assert len(sf_fwd) > 0, "no SF pipeline forward rows — JOIN failed?"
    sf_fwd.to_csv(DATA_DIR / "sf_pipeline_forward_224.csv", index=False)
    print(f"  {len(sf_fwd)} (snapshot, close_month) cells across "
          f"{sf_fwd['snapshot_month'].nunique()} snapshots")

    print("== May revenue-miss leaderboard (shared CSV) ==", flush=True)
    lb = pd.read_csv(LEADERBOARD_CSV)
    assert len(lb) > 0, "leaderboard CSV empty"
    lb_top = lb.head(10).copy()
    lb_top.to_csv(DATA_DIR / "leaderboard_top10.csv", index=False)
    lb_224 = lb[(lb["Product"] == "224") & (lb["Division"] == "D100")].iloc[0]

    print("== Head-to-head: Med Tables panel, Jan-May 2026 ==", flush=True)
    h2h_payload, h2h_primary = build_head_to_head_payload()

    # ---- Canonical SKU-224 monthly table (complete months only) ----
    can = actuals[actuals["month_start"] <= MAY].copy()
    mkt_latest = (
        mkt_hist.sort_values("snapshot_month")
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "forecast_quantity"]]
        .rename(columns={"forecast_quantity": "marketing_qty"})
    )
    can = can.merge(mkt_latest, left_on="month_start", right_on="forecast_month",
                    how="left").drop(columns=["forecast_month"])
    can = can.merge(
        stats_pub[["forecast_month", "stats_published"]].rename(
            columns={"forecast_month": "month_start", "stats_published": "stats_qty"}),
        on="month_start", how="left")
    can.to_csv(DATA_DIR / "sku224_canonical.csv", index=False)

    # May snapshot evolution (marketing)
    may_snap_evolution = (
        mkt_hist[mkt_hist["forecast_month"] == MAY]
        [["snapshot_month", "forecast_quantity"]]
        .rename(columns={"forecast_quantity": "marketing_qty"})
        .sort_values("snapshot_month")
        .copy()
    )
    may_snap_evolution.to_csv(DATA_DIR / "sku224_may_marketing_snapshot_evolution.csv",
                              index=False)

    # June watch inputs
    june_partial = actuals[actuals["month_start"] == JUNE]
    june_actual_partial = (None if june_partial.empty
                           else float(june_partial.iloc[0]["actuals"]))
    june_bookings_partial = (None if june_partial.empty
                             else float(june_partial.iloc[0]["bookings"]))
    june_stats_row = stats_pub[stats_pub["forecast_month"] == JUNE]
    june_stats = (None if june_stats_row.empty
                  else float(june_stats_row.iloc[0]["stats_published"]))
    june_mkt_rows = mkt_hist[(mkt_hist["forecast_month"] == JUNE)
                             & (mkt_hist["snapshot_month"] <= JUNE)]
    june_mkt = (None if june_mkt_rows.empty
                else float(june_mkt_rows.sort_values("snapshot_month")
                           .iloc[-1]["forecast_quantity"]))

    print("== Building HTML ==", flush=True)
    html = build_html(can, stats_may_per_run, may_snap_evolution, sf, sf_fwd,
                      lb_top, lb_224, h2h_payload,
                      june_actual_partial, june_bookings_partial,
                      june_stats, june_mkt)
    out_html = DIAG_DIR / "224_d100_investigation.html"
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


def build_html(can, stats_may_per_run, may_snap_evolution, sf, sf_fwd,
               lb_top, lb_224, h2h_payload,
               june_actual_partial, june_bookings_partial,
               june_stats, june_mkt) -> str:
    can = can.sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "stats_qty", "marketing_qty",
                         "bookings"]].copy()
    can_json = jsonify(can_for_chart)

    # Marketing May-2026 snapshots — keep all snapshots through the
    # investigation month INCLUSIVE (Jan..May). The May-cycle snapshot is a
    # carryover restatement of the April-cycle committed value (marketing
    # cannot revise after the prior cycle closes), but it must be present so
    # this chart matches the trajectory-chart convention used elsewhere.
    mkt_snap = may_snap_evolution.copy()
    mkt_snap["snapshot_month"] = pd.to_datetime(mkt_snap["snapshot_month"])
    mkt_snap = mkt_snap[mkt_snap["snapshot_month"] <= MAY].copy()
    mkt_snap = mkt_snap.sort_values("snapshot_month")
    mkt_snap["marketing_qty"] = pd.to_numeric(mkt_snap["marketing_qty"]).round(0).astype(int)

    # SF summary chart payload
    sfd = sf.copy()
    sfd["month_start"] = pd.to_datetime(sfd["month_start"])
    for c in ["Open_Opportunities", "New_Opportunities"]:
        sfd[c] = pd.to_numeric(sfd[c], errors="coerce")
    sf_json = jsonify(sfd[["month_start", "Open_Opportunities", "New_Opportunities"]])

    # Forward-pipeline payload: per snapshot, keep the 4 close months strictly
    # after the snapshot. Powers the chSfPipelineVol grouped-bar chart.
    pipeline_fwd = []
    fwd = sf_fwd.copy()
    fwd["snapshot_month"] = pd.to_datetime(fwd["snapshot_month"])
    fwd["close_month"] = pd.to_datetime(fwd["close_month"])
    fwd["sum_factored_quantity"] = pd.to_numeric(fwd["sum_factored_quantity"]).round(1)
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

    # Actuals overlay for the pipeline chart — complete 2026 months only
    # (June is a partial month and would mislead as a "miss" marker).
    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(
        subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[
        (actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01"))
        & (actuals_for_fwd["month_start"] <= MAY)]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    # ---- Headline KPIs (reconcile to the May leaderboard) ----
    may_row = can_for_chart[can_for_chart["month_start"] == MAY]
    kpi_actual = int(round(float(may_row.iloc[0]["actuals"])))
    may_stats_row = stats_may_per_run[stats_may_per_run["run_month_start"] == MAY]
    kpi_stats = int(round(float(may_stats_row.iloc[0]["forecast_value"])))
    kpi_marketing = int(mkt_snap.iloc[-1]["marketing_qty"])
    stats_rev_err = float(lb_224["stats_rev_err"])
    mkt_rev_err = float(lb_224["marketing_rev_err"])
    combined_err = float(lb_224["combined_abs_rev_err"])
    kpi = {
        "actual": kpi_actual,
        "stats": kpi_stats,
        "stats_pct": round((kpi_stats - kpi_actual) / kpi_actual * 100, 1),
        "marketing": kpi_marketing,
        "marketing_pct": round((kpi_marketing - kpi_actual) / kpi_actual * 100, 1),
        "stats_rev_err_k": int(round(stats_rev_err / 1000)),
        "mkt_rev_err_k": int(round(mkt_rev_err / 1000)),
        "combined_m": round(combined_err / 1e6, 2),
        "rank": int(lb_224["rank_combined"]),
        "rev_actual_m": round(float(lb_224["rev_actual"]) / 1e6, 2),
    }
    kpi_json = json.dumps(kpi)

    # ---- Hero chart: May-2026 forecast across planning cycles ----
    month_order = ["Jan", "Feb", "Mar", "Apr", "May"]
    stats_by_month = {
        pd.Timestamp(r["run_month_start"]).strftime("%b"): int(round(float(r["forecast_value"])))
        for _, r in stats_may_per_run.iterrows()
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

    # ---- Timeline events (month-grain labels only) ----
    def _act(iso):
        m = can_for_chart[can_for_chart["month_start"] == pd.Timestamp(iso)]
        return None if m.empty or pd.isna(m.iloc[0]["actuals"]) else int(round(float(m.iloc[0]["actuals"])))

    def _bkM(iso):
        m = can_for_chart[can_for_chart["month_start"] == pd.Timestamp(iso)]
        if m.empty or pd.isna(m.iloc[0]["bookings"]):
            return None
        return float(m.iloc[0]["bookings"]) / 1e6

    def _stats_cycle(iso):
        m = stats_may_per_run[stats_may_per_run["run_month_start"] == pd.Timestamp(iso)]
        return None if m.empty else int(round(float(m.iloc[0]["forecast_value"])))

    def _mkt_cycle(iso):
        m = mkt_snap[mkt_snap["snapshot_month"] == pd.Timestamp(iso)]
        return None if m.empty else int(m.iloc[0]["marketing_qty"])

    jan_a, feb_a, mar_a, apr_a, may_a = (_act(f"2026-0{i}-01") for i in range(1, 6))
    events = [
        {"month": "2026-01", "kind": "actual",
         "label": (f"January actuals land at {jan_a} units, bookings ${_bkM('2026-01-01'):.1f}M "
                   f"— a seasonally soft start (Januaries run low: 660 in 2024, 574 in 2025). Both sides carry May in "
                   f"the mid-800s (stats {_stats_cycle('2026-01-01')}, marketing {_mkt_cycle('2026-01-01')}).")},
        {"month": "2026-02", "kind": "mixed",
         "label": (f"February actuals land at {feb_a} units. Stats holds May at "
                   f"{_stats_cycle('2026-02-01')}; marketing holds {_mkt_cycle('2026-02-01')}. "
                   f"No surge visible yet.")},
        {"month": "2026-03", "kind": "actual",
         "label": (f"March actuals surge to {mar_a} units (+{round((mar_a-feb_a)/feb_a*100)}% vs February), "
                   f"bookings ${_bkM('2026-03-01'):.1f}M. Stats raises May to {_stats_cycle('2026-03-01')}; "
                   f"marketing raises to {_mkt_cycle('2026-03-01')}.")},
        {"month": "2026-04", "kind": "marketing", "inflection": True,
         "label": (f"April cycle (decision moment): April actuals hit {apr_a} units, bookings "
                   f"${_bkM('2026-04-01'):.1f}M. The April cycle is marketing's last opportunity to set May "
                   f"— it commits {_mkt_cycle('2026-04-01')}. Stats' April-cycle May forecast is "
                   f"{_stats_cycle('2026-04-01')}. Both numbers price the surge as the new level.")},
        {"month": "2026-05", "kind": "actual",
         "label": (f"Stats May-cycle refines May to {_stats_cycle('2026-05-01')}. May actuals land at "
                   f"{may_a} units and bookings fall to ${_bkM('2026-05-01'):.2f}M — roughly half the "
                   f"March-April pace.")},
    ]
    events_json = json.dumps(events)

    # ---- Leaderboard payload ----
    lbp = lb_top.copy()
    lb_rows = []
    for _, r in lbp.iterrows():
        flag = str(r.get("data_quality_flag") or "")
        note = ""
        if flag == "casework_actuals_stale_at_report_build":
            note = "*"
        if bool(r.get("price_is_proxy")):
            note = (note + " †").strip()
        lb_rows.append({
            "rank": int(r["rank_combined"]),
            "product": str(r["Product"]),
            "bu": str(r["Division"]),
            "family": str(r["Prod Fam"]),
            "rev_actual": float(r["rev_actual"]),
            "stats_err": float(r["stats_rev_err"]),
            "mkt_err": float(r["marketing_rev_err"]),
            "combined": float(r["combined_abs_rev_err"]),
            "note": note,
            "is_focus": (str(r["Product"]) == PRIMARY_PRODUCT and str(r["Division"]) == PRIMARY_BU),
        })
    leaderboard_json = json.dumps(lb_rows)

    # ---- Watch-June payload ----
    watch = {
        "june_stats": None if june_stats is None else int(round(june_stats)),
        "june_mkt": None if june_mkt is None else int(round(june_mkt)),
        "june_actual_partial": (None if june_actual_partial is None
                                else int(round(june_actual_partial))),
        "june_bookings_partial_m": (None if june_bookings_partial is None
                                    else round(june_bookings_partial / 1e6, 2)),
    }
    watch_json = json.dumps(watch)

    head_to_head_json = json.dumps(h2h_payload, default=str)
    generated_date = datetime.now().strftime("%Y-%m-%d")

    return HTML_TEMPLATE.format(
        can_json=can_json,
        sf_json=sf_json,
        pipeline_fwd_json=pipeline_fwd_json,
        actuals_fwd_json=actuals_fwd_json,
        leaderboard_json=leaderboard_json,
        kpi_json=kpi_json,
        hero_json=hero_json,
        events_json=events_json,
        watch_json=watch_json,
        head_to_head_json=head_to_head_json,
        generated_date=generated_date,
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - SKU 224 - May 2026</title>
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
  tbody tr.focus-row {{ background: rgba(255,130,0,.10); }}
  tbody tr.focus-row td {{ font-weight: 700; }}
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
          <span class="accent">SKU 224 - Barrier-free exam table - Medical Tables portfolio</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D100 Medical</strong></span>
          <span>Product family <strong>Medical Tables</strong></span>
          <span>Sales price <strong>$4,585</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> May 2026 &middot; dual-miss deep dive</div>
    </div>
  </header>

  <nav>
    <a href="#headline">Headline</a>
    <a href="#why">Why</a>
    <a href="#timeline">Timeline</a>
    <a href="#comparison">Comparison</a>
    <a href="#leaderboard">Leaderboard</a>
    <a href="#signals">Signals</a>
    <a href="#family">Family</a>
    <a href="#headtohead">Head-to-head</a>
    <a href="#watch">Watch June</a>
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
          <span class="kpi-delta" id="kpiActualDelta" style="background:#F1F5F9;color:var(--mm-blue);"></span>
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
          <div class="kpi-label">May combined-miss rank</div>
          <div class="kpi-value" id="kpiRank"></div>
          <span class="kpi-delta warn" id="kpiRankDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>This is not an override story.</strong> Stats and marketing arrived at their May numbers independently
        and landed within 4 units of each other - then both over-shot by roughly 200 units. When two estimators with
        different machinery miss by the same amount in the same direction, the cause is a shared signal (or a shared
        blind spot), not one side's process. The sections below trace that shared signal to the March-April shipment surge.
      </div>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why both forecasts missed</h2>
      <p class="small">Three reasons the dual miss happened. Each beat anchors to the section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>Both chased the same surge</h3>
          <p>March and April actuals printed <strong>1,011 and 1,051</strong> - the only back-to-back months above 1,000 since 2023.
          As those months entered their inputs, stats walked May up <strong>847 &rarr; 890 &rarr; 941 &rarr; 925</strong>
          and marketing walked it up <strong>854 &rarr; 879 &rarr; 929</strong>. Same data, same reaction, same miss.</p>
          <a href="#comparison" class="beat-link">See the lock-step climb &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>The surge was the exception, not the level</h3>
          <p>The trailing-12-month average through February was <strong>~840 units</strong>, and no May in the past three
          years cleared 990 (988, 810, 909). A 925-929 May required the surge to hold as the new baseline. A
          mean-reverting anchor would have priced May in the mid-800s - still over, but roughly half the miss.</p>
          <a href="#trend-context" class="beat-link">See the 3-year context &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>The visible signals stayed healthy</h3>
          <p>Factored pipeline for May held near <strong>230 units</strong> at both the March and April snapshots, open
          opportunities kept climbing, and March-April bookings ran $5.2-5.6M. Nothing in the leading signals said May
          would fall to 728 - which is why this reads as <strong>order-timing give-back</strong> after the surge, not a
          demand break. March-May volume is still +18% vs the same window last year.</p>
          <a href="#signals" class="beat-link">See the pipeline evidence &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each side move, and what could they see at the time?</h2>
      <p class="small">One beat per planning cycle. The April cycle is the inflection - the surge was two months old,
      and it was also the last cycle in which marketing could set May.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="comparison">
    <div class="panel accent">
      <h2>Q: What did each side think May would be - and in which cycle?</h2>
      <p class="small">X-axis is the forecast cycle. Both series climb together as the March-April actuals land:
      stats from the mid-800s to 925, marketing from the mid-800s to 929. The April cycle was marketing's last
      opportunity to set May; the May-cycle x-tick for marketing is the carryover restatement of that April commitment,
      because May locks when the April cycle closes. The horizontal anchor is the realized May actual (728 units).</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats forecast for May-2026 (one per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing forecast for May-2026 (one per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>May actual</span>
      </div>
      <div class="chart-wrap"><canvas id="chHero"></canvas></div>
      <div class="takeaway">
        <strong>Reading the chart.</strong> In January both estimators already sat within one unit of each other
        (853 vs 854) - and they stayed within ~15 units of each other in every cycle after. The dual miss was baked in
        the moment both treated the March-April surge as the new level rather than a spike to fade.
      </div>
    </div>
  </section>

  <section id="leaderboard">
    <div class="panel">
      <h2>Q: Where does 224 sit in May's company-wide misses?</h2>
      <p class="small">Top 10 SKUs by combined absolute revenue error (stats + marketing) across all BUs in May 2026.
      Unit-denominated SKUs are converted to revenue at list price so misses compare apples-to-apples across price points.
      SKU 224 is the highlighted row.</p>
      <table id="tblLeaderboard"></table>
      <p class="small">* Casework rows are a data artifact, not a forecast miss: the accuracy workbook was built before
      the D200 casework actuals had landed under the new location-split grain, so the report joined to $0. Corrected May
      actuals: Artizan $378K, Synthesis $405K.<br>
      &dagger; M11-050 has no list price on file; revenue uses the M11-053 proxy price ($6,550).</p>
      <div class="takeaway">
        <strong>224 is the #2 combined miss of May - and the cleanest dual miss on the board.</strong> Every other
        top-5 row is dominated by one side (626_S_WD and 626 by marketing, Stainless Steel Kennels and D300 Casework by
        stats). 224 is the only large miss where both estimators erred by nearly identical amounts in the same
        direction (+$905K stats, +$922K marketing).
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: Did the Salesforce pipeline foreshadow 728 - or support ~925?</h2>
      <p class="small">Pipeline data is the leading signal both estimators can see: stats consumes it through SARIMAX
      exogenous features, marketing reads the same opportunities in Salesforce reports. The question for the dual miss:
      was there a softening signal both sides ignored, or did the signal itself point high?</p>

      <h3>Salesforce opportunity counts</h3>
      <p class="small"><em>What this chart shows:</em> Open Opportunities (cumulative active deals) and New Opportunities
      (opened that month). Both climbed steadily through spring - open opps rose from 139 in January to 154 by the May
      snapshot. No softening here.</p>
      <div class="chart-wrap"><canvas id="chSfOpen"></canvas></div>

      <h3>Pipeline predictions vs actuals - did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline
      snapshot</strong> (Jan-26 through May-26, faded to vivid). Each bar is the probability-weighted (factored) pipeline
      units that snapshot carried for that close month, stages 4-7. The bold dark markers are <strong>actual
      shipments</strong>. For the May-26 close month: the early snapshots carried only 22-30 factored units, then the
      March and April snapshots jumped to ~224-237 as deals matured into the window. Even at its peak the factored
      pipeline covered barely a third of the 728-unit actual - 224 ships mostly transactionally, so the pipeline is a
      <em>direction</em> signal here, not a <em>level</em> anchor.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <h3>Bookings vs shipments ($ bookings per unit shipped)</h3>
      <p class="small"><em>What this chart shows:</em> 224 bookings are dollar-denominated (~$4.6K/unit typical, near the
      $4,585 list price). The ratio stayed in its normal band through the spring - the May story is volume, not mix or
      price. Note bookings themselves: $5.25M in March and $5.64M in April, then $2.83M in May. The bookings collapse
      arrived <em>with</em> the shipment miss, not before it.</p>
      <div class="chart-wrap"><canvas id="chRatio"></canvas></div>

      <div class="takeaway">
        <strong>Synthesis - the signal supported ~925; it did not foreshadow 728.</strong> Of the four interpretive
        cases for pipeline-vs-actuals, this is the <em>strengthening pipeline, weakening actuals</em> case: factored May
        pipeline rose snapshot-over-snapshot (22 &rarr; 30 &rarr; 224 &rarr; 237) and opportunity counts climbed while May
        shipments fell. Both forecasters were responding to a leading signal that stayed healthy - the miss sits on the
        order-timing / fulfillment side, not on signal-reading. The companion read: marketing's 929 was ~4x the factored
        pipeline ceiling, which is normal for this transactional SKU but means the pipeline could never have arbitrated
        between 925 and 728 on level alone.
      </div>
    </div>
  </section>

  <section id="family">
    <div class="panel">
      <h2>Q: Was 224 alone, or did the family miss with it?</h2>
      <p class="small">May-2026 actual vs both forecasts for the Med Tables panel. The family broadly over-shot in May -
      but 224 is the only SKU where stats and marketing missed by nearly the same amount. 626_S_WD's miss is an override
      story (marketing 361 vs stats 178); 626_S_WS is the lone dual under-shoot.</p>
      <table id="tblFamilyMay"></table>
      <div class="warn">
        <strong>Why 224 is distinctive within the documented Med Tables over-bias thread.</strong> The April and
        Q2-cumulative 225 investigations established a marketing-side over-bias pattern across this portfolio. 224 does
        not fit that template: stats missed just as badly. Treating 224 as another override data point would mis-assign
        the root cause - the fix here is how <em>both</em> estimators react to a two-month surge, not override governance.
      </div>
    </div>
  </section>

  <section id="headtohead">
    <div class="panel">
      <h2>Q: Across the Jan-May panel, is the May-224 miss part of a run?</h2>
      <p class="small">Marketing's freshest forecast vs the production stats model on the same 14-SKU Med Tables panel,
      forecast months January through May 2026, same actuals - 70 cells per forecaster. For 224 specifically the
      pattern flips in May: marketing <em>under</em>-called the March-April ramp (March 765 vs actual 1,011; April 837
      vs 1,051); in May both sides over-shot. That reversal is the signature of a surge that pulled volume forward.</p>

      <div class="kpi-grid">
        <div class="kpi stats">
          <div class="kpi-label">Marketing WAPE</div>
          <div class="kpi-value" id="kpiH2HMktWape">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HMktWapeDelta">aggregate, 70 cells</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats WAPE</div>
          <div class="kpi-value" id="kpiH2HStatsWape">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HStatsWapeDelta">aggregate, 70 cells</span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Bias direction (per SKU)</div>
          <div class="kpi-value" id="kpiH2HBiasDir">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HBiasDirDelta">over / under</span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label" id="kpiH2HHorizonWinLabel">Stats win-rate, 2 months ahead</div>
          <div class="kpi-value" id="kpiH2HHorizonWin">&mdash;</div>
          <span class="kpi-delta" id="kpiH2HHorizonWinDelta">stats wins, p-value</span>
        </div>
      </div>

      <div class="takeaway" id="h2hHeadlineTakeaway">&mdash;</div>

      <h3>WAPE by forecast month</h3>
      <p class="small">Stratifying the aggregate by forecast month shows where each side's error lives across the
      five-month window.</p>
      <div class="chart-wrap"><canvas id="chH2HByMonth"></canvas></div>

      <h3 id="h2hByHorizonHeading">WAPE by lead time &mdash; May-2026 forecasts only</h3>
      <p class="small" id="h2hByHorizonIntro">Each bar holds the forecast month constant (May 2026) and walks the
      snapshot back one cycle at a time: same-month, 1 month ahead, up to 4 months ahead. This is the apples-to-apples
      view of forecast sharpness vs lead time for the month under investigation. Aggregating WAPE across
      <em>different</em> forecast months at each lead time would mechanically bias the longer-lead-time bars (the
      4-months-ahead cohort can only ever contain May cells while same-month spans every month), so we hold May fixed.</p>
      <div class="chart-wrap"><canvas id="chH2HByHorizon"></canvas></div>

      <h3>Where the panel's miss concentrates</h3>
      <p class="small" id="h2hContribIntro">Top contributors to the losing forecaster's total absolute error across the
      70-cell panel.</p>
      <table id="tblH2HContrib"></table>

      <h3>Three May patterns - dual chase, override blowout, dual under</h3>
      <p class="small">Each chart shows the May-2026 forecast value as it evolved across planning cycles, for three SKUs
      that demonstrate three different failure modes. The horizontal anchor is the realized May actual.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing May forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats May forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>May actual</span>
      </div>
      <div class="h2h-traj-row">
        <div class="h2h-traj">
          <h4>SKU 224 &mdash; dual chase of a surge</h4>
          <div class="chart-wrap"><canvas id="chH2HTraj224"></canvas></div>
          <p class="small" id="h2hTraj224Note"></p>
        </div>
        <div class="h2h-traj">
          <h4>SKU 626_S_WD &mdash; override blowout</h4>
          <div class="chart-wrap"><canvas id="chH2HTrajSWD"></canvas></div>
          <p class="small" id="h2hTrajSWDNote"></p>
        </div>
        <div class="h2h-traj">
          <h4>SKU 626_S_WS &mdash; dual under-shoot</h4>
          <div class="chart-wrap"><canvas id="chH2HTrajSWS"></canvas></div>
          <p class="small" id="h2hTrajSWSNote"></p>
        </div>
      </div>
    </div>
  </section>

  <section id="watch">
    <div class="panel">
      <h2>What would have caught this - and what to watch next</h2>

      <h3>What would have caught it</h3>
      <ol>
        <li><strong>A surge-vs-level test before extrapolating.</strong> Two consecutive months printing ~20%+ above the
        trailing-12 baseline should trigger an explicit question for both estimators: level shift, or timing pull-forward?
        Until bookings/backlog confirm a level shift, blend the surge with the trailing baseline. For 224 that blend
        priced May in the mid-800s - cutting the miss roughly in half without any new information.</li>
        <li><strong>Weight the pipeline as direction, not level - and notice when it can't arbitrate.</strong> 224's
        factored pipeline covers roughly a quarter to a third of shipments. It said "healthy," which was true (May-July
        pipeline kept building), but it could never distinguish a 925 May from a 728 May. When the pipeline can't
        resolve the question, fall back to the trailing baseline rather than the most recent months.</li>
        <li><strong>Read the family reversal.</strong> Through April, marketing under-called 224 while actuals ramped;
        in May everyone over-called as actuals fell back. A SKU that flips both forecasters' error sign in one month is
        showing timing noise around a stable level, not two genuine regime changes back-to-back.</li>
      </ol>

      <h3>Timing give-back vs level shift - the June test</h3>
      <p class="small" id="watchJuneText"></p>
      <div class="recommend">
        <strong>Recommendation.</strong> Hold the June and July published forecasts as the give-back test: if the
        March-April surge pulled orders forward and May was the air pocket, June-July shipments should run at or above
        the published numbers and the trailing baseline reasserts near ~840-870. If June also under-runs materially,
        the May read changes from timing to a genuine step-down - and both estimators should re-anchor 224 down for H2.
        Revisit this report at June close.
      </div>
      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> One month does not prove a regime. The dual miss is
        strong evidence the error was in the shared signal (surge-chasing), but the timing-give-back hypothesis is
        unconfirmed until June/July actuals land. Treat the mid-800s re-anchor as the test, not the verdict.
      </div>
    </div>
  </section>

  <section id="deepdive">
    <div class="panel">
      <h2>Deep dive - data notes</h2>
      <details>
        <summary>Bookings denomination for SKU 224</summary>
        <p>For SKU 224, the bookings column in fact_actuals_monthly is denominated in <strong>dollars</strong>, not
        units - the bookings-to-shipments ratio runs ~$4-5K per unit, consistent with the $4,585 list price. Verified at
        build time before charting (the ratio chart in Signals). Bookings denomination varies by SKU in this table, so
        no cross-SKU bookings comparisons are made in this report.</p>
      </details>
      <details>
        <summary>224 actuals scope (gross / all-geography)</summary>
        <p>224's v4 actuals reconcile to ODS GROSS order totals (including international) within ~3% - i.e., the actuals
        series in this report is effectively gross/all-geography. Small discrepancies vs other actuals surfaces are
        expected and not investigated here.</p>
      </details>
      <details>
        <summary>Leaderboard construction</summary>
        <p>The May leaderboard converts unit-denominated SKUs to revenue at list price (Price and Cost Data workbook)
        and ranks by combined absolute revenue error (stats + marketing). Two D200 casework rows are data artifacts of
        report-build timing (see footnote in the Leaderboard section) and M11-050 uses a documented proxy price.</p>
      </details>
    </div>
  </section>

  <details id="trend-context">
    <summary>Trend context (2023+ view)</summary>
    <div class="panel">
      <h3>Q: How does May fit the 3-year picture?</h3>
      <p class="small">Monthly actuals from 2023 with the published stats forecast and latest marketing forecast
      overlaid for 2026. The March-April 2026 prints (1,011 / 1,051) are the only back-to-back months above 1,000 in
      the window (single months above 1,000: Mar-2023, Aug-2023, Nov-2025). May 2026 (728) is the lowest May in the
      window - but January-May 2026 volume is
      still +11% vs the same five months of 2025.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actuals</span>
        <span><span class="legend-swatch" style="background:var(--mm-light-blue);"></span>Stats (published)</span>
        <span><span class="legend-swatch" style="background:var(--mm-orange);"></span>Marketing (latest)</span>
      </div>
      <div class="chart-wrap"><canvas id="chTraj"></canvas></div>

      <h3>Q: What did bookings do?</h3>
      <p class="small">Dollar bookings ran $5.25M in March and $5.64M in April - the strongest two-month stretch in the
      window - then fell to $2.83M in May. The bookings signal was pro-surge through the April cycle; the collapse was
      concurrent with the May shipment miss, not ahead of it.</p>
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
  leaderboard: {leaderboard_json},
  kpi: {kpi_json},
  hero: {hero_json},
  events: {events_json},
  watch: {watch_json},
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
  return sign + '$' + Math.round(a / 1000) + 'K';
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
    if (a < 15) return 'warn';
    return 'bad';
  }}
  function applyDelta(id, text, cls) {{
    const el = document.getElementById(id);
    if (!el) return;
    if (text != null) el.textContent = text;
    if (cls) el.classList.add(cls);
  }}
  setText('kpiActual', fmtInt(kpi.actual));
  applyDelta('kpiActualDelta', 'units shipped · $' + Number(kpi.rev_actual_m).toFixed(2) + 'M', null);
  setText('kpiStats', fmtInt(kpi.stats));
  setText('kpiMkt', fmtInt(kpi.marketing));
  applyDelta('kpiStatsDelta',
             fmtPctText(kpi.stats_pct) + ' · +$' + kpi.stats_rev_err_k + 'K',
             deltaClass(kpi.stats_pct));
  applyDelta('kpiMktDelta',
             fmtPctText(kpi.marketing_pct) + ' · +$' + kpi.mkt_rev_err_k + 'K',
             deltaClass(kpi.marketing_pct));
  setText('kpiRank', '#' + kpi.rank);
  applyDelta('kpiRankDelta', '$' + Number(kpi.combined_m).toFixed(2) + 'M combined miss', null);
}})();

/* -------- KEY-FINDING BANNER -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  if (!el || !DATA.kpi) return;
  const k = DATA.kpi;
  el.innerHTML =
    '<strong>Key finding.</strong> Stats (<strong>' + k.stats + '</strong>) and marketing (<strong>' + k.marketing +
    '</strong>) arrived at May within 4 units of each other and both over-shot the <strong>' + k.actual +
    '</strong>-unit actual by ~+' + Math.round(k.stats_pct) + '% / +' + Math.round(k.marketing_pct) +
    '% (+$' + k.stats_rev_err_k + 'K / +$' + k.mkt_rev_err_k + 'K) &mdash; the #' + k.rank +
    ' combined miss of May company-wide and the cleanest <strong>dual miss</strong> on the board. ' +
    'Both walked May up in lock-step as the March-April shipment surge (1,011 / 1,051 units) entered their inputs. ' +
    'The shared signal drove the miss; neither side overrode the other.';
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
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }},
    interaction: {{ mode: 'index', intersect: false }}
  }}
}});

/* -------- HERO CHART: May-2026 forecast across the planning cycles -------- */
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
  const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 40) / 10) * 10 : 650;
  const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 40) / 10) * 10 : 1000;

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

/* -------- LEADERBOARD TABLE -------- */
(function renderLeaderboard() {{
  const rows = DATA.leaderboard || [];
  const t = document.getElementById('tblLeaderboard');
  if (!t || !rows.length) return;
  const head = '<thead><tr>' +
    '<th class="num">#</th><th>SKU</th><th>BU</th><th>Family</th>' +
    '<th class="num">May actual rev</th><th class="num">Stats rev err</th>' +
    '<th class="num">Mkt rev err</th><th class="num">Combined</th><th></th>' +
    '</tr></thead>';
  const body = '<tbody>' + rows.map(r => {{
    const cls = r.is_focus ? ' class="focus-row"' : '';
    return '<tr' + cls + '>' +
      '<td class="num">' + r.rank + '</td>' +
      '<td>' + r.product + '</td>' +
      '<td>' + r.bu + '</td>' +
      '<td>' + r.family + '</td>' +
      '<td class="num">' + fmtMoney(r.rev_actual) + '</td>' +
      '<td class="num ' + (Math.abs(r.stats_err) > 500000 ? 'bad' : '') + '">' + fmtMoneySigned(r.stats_err) + '</td>' +
      '<td class="num ' + (Math.abs(r.mkt_err) > 500000 ? 'bad' : '') + '">' + fmtMoneySigned(r.mkt_err) + '</td>' +
      '<td class="num">' + fmtMoney(r.combined) + '</td>' +
      '<td>' + (r.note || '') + '</td>' +
      '</tr>';
  }}).join('') + '</tbody>';
  t.innerHTML = head + body;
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
      x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
    }},
    animation: {{ duration: 1000, easing: 'easeOutQuart' }}
  }}
}});

function renderTable(elId, rows, cols, rowClass) {{
  const t = document.getElementById(elId);
  if (!t || !rows || !rows.length) return;
  const head = '<thead><tr>' + cols.map(c => '<th class="' + (c.numeric ? 'num' : '') + '">' + c.label + '</th>').join('') + '</tr></thead>';
  const body = '<tbody>' + rows.map(r => {{
    const rc = rowClass ? (rowClass(r) || '') : '';
    return '<tr' + (rc ? ' class="' + rc + '"' : '') + '>' + cols.map(c => {{
      let v = r[c.key];
      if (v == null || v === '' || (typeof v === 'number' && isNaN(v))) return '<td></td>';
      const fmt = c.fmt ? c.fmt(v, r) : v;
      const cls = (c.colorize ? c.colorize(v, r) : '') + (c.numeric ? ' num' : '');
      return '<td class="' + cls.trim() + '">' + fmt + '</td>';
    }}).join('') + '</tr>';
  }}).join('') + '</tbody>';
  t.innerHTML = head + body;
}}

/* -------- FAMILY MAY TABLE -------- */
(function renderFamilyMay() {{
  const H = DATA.head_to_head;
  if (!H || !H.family_may) return;
  renderTable('tblFamilyMay', H.family_may, [
    {{ key: 'product_code', label: 'SKU' }},
    {{ key: 'actual', label: 'May actual', numeric: true, fmt: v => Math.round(Number(v)).toLocaleString() }},
    {{ key: 'stats', label: 'Stats', numeric: true, fmt: v => Math.round(Number(v)).toLocaleString() }},
    {{ key: 'mkt', label: 'Marketing', numeric: true, fmt: v => Math.round(Number(v)).toLocaleString() }},
    {{ key: 'stats_err', label: 'Stats err', numeric: true,
       fmt: (v, r) => (Number(v) >= 0 ? '+' : '') + Math.round(Number(v)).toLocaleString(),
       colorize: (v, r) => (r.actual > 0 && Math.abs(Number(v)) / r.actual > 0.25) ? 'bad' : '' }},
    {{ key: 'mkt_err', label: 'Mkt err', numeric: true,
       fmt: (v, r) => (Number(v) >= 0 ? '+' : '') + Math.round(Number(v)).toLocaleString(),
       colorize: (v, r) => (r.actual > 0 && Math.abs(Number(v)) / r.actual > 0.25) ? 'bad' : '' }}
  ], r => r.product_code === '224' ? 'focus-row' : '');
}})();

/* -------- HEAD-TO-HEAD -------- */
(function renderHeadToHead() {{
  const H = DATA.head_to_head;
  if (!H) return;

  // Whole-number percent for KPI cards and tables (numeric display rules).
  function fmtPctWhole(v) {{
    if (v == null || !isFinite(v)) return '—';
    return Math.round(Number(v)) + '%';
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
  setText('kpiH2HMktWape', fmtPctWhole(O.mkt_wape_pct));
  setText('kpiH2HStatsWape', fmtPctWhole(O.stats_wape_pct));
  const mktBiasTxt = O.mkt_bias_pct != null
    ? (O.mkt_bias_pct >= 0 ? '+' : '') + Math.round(O.mkt_bias_pct) + '% bias · ' + (O.n_cells || 70) + ' cells'
    : '';
  const statsBiasTxt = O.stats_bias_pct != null
    ? (O.stats_bias_pct >= 0 ? '+' : '') + Math.round(O.stats_bias_pct) + '% bias · ' + (O.n_cells || 70) + ' cells'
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
  setDelta('kpiH2HBiasDirDelta', 'over / under per SKU (n=' + (BD.n_skus || 14) + ')', '');

  const horizonMonth = H.investigation_fm_month || 'the investigation month';
  const horizonLabelEl = document.getElementById('kpiH2HHorizonWinLabel');
  if (horizonLabelEl) {{
    horizonLabelEl.textContent = 'Stats win-rate, 2 months ahead of ' + horizonMonth;
  }}
  // by_horizon is filtered to May-2026 forecast cells only (cohort rule).
  const h2 = (H.by_horizon || []).find(r => Number(r.horizon) === 2);
  if (h2) {{
    const total = (h2.mkt_wins || 0) + (h2.stats_wins || 0);
    setText('kpiH2HHorizonWin', (h2.stats_wins || 0) + ' / ' + total);
    const pTxt = (h2.binom_p != null) ? 'p = ' + Number(h2.binom_p).toFixed(2) : '';
    setDelta('kpiH2HHorizonWinDelta', pTxt,
             (h2.binom_p != null && h2.binom_p < 0.05) ? 'bad'
               : (h2.binom_p != null && h2.binom_p < 0.10 ? 'warn' : ''));
  }}

  const t = document.getElementById('h2hHeadlineTakeaway');
  if (t) {{
    const loserName = H.loser === 'marketing' ? 'marketing'
                       : H.loser === 'stats' ? 'stats' : 'neither (tie)';
    t.innerHTML =
      '<strong>Panel context.</strong> Across the 70-cell Jan-May panel, marketing WAPE is ' +
      fmtPctWhole(O.mkt_wape_pct) + ' vs stats ' + fmtPctWhole(O.stats_wape_pct) +
      ' (higher-error side: ' + loserName + '; win count stats ' + (O.stats_wins || 0) +
      ' / marketing ' + (O.mkt_wins || 0) + ', binom p &asymp; ' +
      (O.binom_p != null ? Number(O.binom_p).toFixed(2) : '—') + '). ' +
      'For 224 the panel shows a sign flip: marketing under-called the March-April ramp, then ' +
      'both sides over-called May. May is the only month in this window where both estimators ' +
      'over-called 224 by roughly 200 units - a reversal, not the continuation of a run.';
  }}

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
              label: c => ' ' + c.dataset.label + ': ' + Math.round(Number(c.parsed.y)) + '%',
              afterBody: items => {{
                const i = items[0].dataIndex;
                const r = rows[i];
                const ln = [];
                if (r.mkt_wins != null && r.stats_wins != null)
                  ln.push('Win-rate: mkt ' + r.mkt_wins + ' / stats ' + r.stats_wins);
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
              label: c => ' ' + c.dataset.label + ': ' + Math.round(Number(c.parsed.y)) + '%',
              afterBody: items => {{
                const i = items[0].dataIndex;
                const r = rows[i];
                const ln = ['n cells: ' + r.n_cells];
                if (r.mkt_wins != null && r.stats_wins != null)
                  ln.push('Win-rate: mkt ' + r.mkt_wins + ' / stats ' + r.stats_wins);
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

  const contribIntro = document.getElementById('h2hContribIntro');
  if (contribIntro && H.contrib_model) {{
    contribIntro.textContent = 'Top contributors to ' + H.contrib_model +
      "'s total absolute error across the 70-cell panel (the higher-WAPE side).";
  }}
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
    {{ key: 'share_pct', label: 'Share of abs err', numeric: true,
       fmt: v => Math.round(Number(v)) + '%' }}
  ], r => r.product_code === '224' ? 'focus-row' : '');

  function renderTraj(sku, canvasId, noteId) {{
    const ctx = document.getElementById(canvasId);
    if (!ctx) return;
    const tj = (H.trajectories || {{}})[sku];
    if (!tj) return;
    const note = document.getElementById(noteId);
    if (note) note.textContent = tj.pattern_note || '';
    const snaps = tj.snapshots || [];
    const labels = snaps.map(s => s.snap + ' cycle');
    const mktD = snaps.map(s => s.mkt == null ? null : Number(s.mkt));
    const statsD = snaps.map(s => s.stats == null ? null : Number(s.stats));
    const actual = (tj.actual != null && isFinite(Number(tj.actual))) ? Number(tj.actual) : null;
    const actualLine = labels.map(_ => actual);

    const vals = mktD.concat(statsD).filter(v => v != null && isFinite(v));
    if (actual != null) vals.push(actual);
    const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 50) / 25) * 25 : 0;
    const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 50) / 25) * 25 : 1000;

    new Chart(ctx, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing May forecast', data: mktD,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
           borderWidth: 3, pointRadius: 6, pointHoverRadius: 9,
           pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
           tension: 0.3, fill: false, spanGaps: false }},
        {{ label: 'Stats May forecast', data: statsD,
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
  renderTraj('224', 'chH2HTraj224', 'h2hTraj224Note');
  renderTraj('626_S_WD', 'chH2HTrajSWD', 'h2hTrajSWDNote');
  renderTraj('626_S_WS', 'chH2HTrajSWS', 'h2hTrajSWSNote');
}})();

/* -------- WATCH-JUNE TEXT -------- */
(function renderWatch() {{
  const W = DATA.watch || {{}};
  const el = document.getElementById('watchJuneText');
  if (!el) return;
  const bits = [];
  if (W.june_stats != null && W.june_mkt != null) {{
    bits.push('The published June forecasts are <strong>' + W.june_stats + '</strong> (stats) and <strong>' +
              W.june_mkt + '</strong> (marketing) - both back below the May numbers, partially fading the surge.');
  }}
  if (W.june_actual_partial != null) {{
    bits.push('Early June reads (clearly partial - the month is in progress as of this build): <strong>' +
              W.june_actual_partial + ' units</strong> shipped and <strong>$' +
              (W.june_bookings_partial_m != null ? W.june_bookings_partial_m.toFixed(2) : '0') +
              'M</strong> booked so far. Far too thin to score; noted only as context for the give-back watch.');
  }}
  el.innerHTML = bits.join(' ');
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
footer.innerHTML = '<div>Source: SKU 224 D100 May-2026 dual-miss investigation. Data: fact_actuals_monthly, vw_forecast_upload_monthly, vw_marketing_forecast_monthly_2026_history, fact_salesforce_monthly_summary_raw, fact_salesforce_pipeline_snapshot_raw, May revenue-miss leaderboard. Generated {generated_date}.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
