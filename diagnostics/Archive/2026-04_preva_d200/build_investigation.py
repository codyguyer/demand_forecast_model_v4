"""
Preva D200 April 2026 forecast-miss investigation.

Pulls actuals (units) + bookings ($), the stats April-cycle trajectory, the
published per-month stats series, the marketing April snapshot history, and the
Salesforce pipeline signal from Forecast_Database. Writes intermediate CSVs to
./data/ and renders ./preva_d200_investigation.html with Midmark-branded
Chart.js visuals.

Run from the v4 repo root:
    python diagnostics/2026-04_preva_d200/build_investigation.py

Notes
-----
- Preva actuals are denominated in UNITS (the stats model forecasts units and
  the marketing planning sheet quantity is units). Bookings in
  fact_actuals_monthly are dollars; they appear only as secondary context on
  the history chart. The forecast-vs-actual comparison throughout is units.
- Marketing forecasts for Preva live in the standard
  vw_marketing_forecast_monthly_2026_history view chain under raw product code
  'PROD_21200' (same path the 225 and 626 investigations use).
- Per the forecast-surface dedup rule, the stats forecast shown for each cycle
  = the latest published run within that calendar run_month (matching
  vw_forecast_upload_monthly). The reader sees one value per cycle, not a
  mid-cycle re-run trajectory.
- The story is a MUTUAL UNDER-SHOOT: April actual (479 units) beat both the
  stats forecast (355, -26%) and the marketing forecast (306, -36%). Both
  forecasters anchored to a winter shipment trough and missed the spring
  re-acceleration that the Salesforce opportunity-count signal had flagged.
- Salesforce factored-pipeline QUANTITY covers only a small slice of Preva's
  shipped volume (most units ship transactionally, outside named opps), so the
  per-snapshot factored-volume chart reads near-zero against the actual marker.
  That low coverage is itself a finding: the usable pipeline signal for this
  SKU is opportunity COUNT momentum (chSf), not factored volume.
"""
from __future__ import annotations

import json
import sys
import warnings
from datetime import datetime
from pathlib import Path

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

PRIMARY_PRODUCT = "Preva"
PRIMARY_BU = "D200"
MARKETING_RAW = "PROD_21200"   # vw_marketing_forecast_monthly_2026_history product_code_raw
SF_GROUP_KEY = "Preva"         # fact_salesforce_*_raw group_key
APRIL = pd.Timestamp("2026-04-01")
# Preva is a long-lived imaging SKU; two years of history shows the seasonal
# shape, the winter-2025 shipment trough, and the spring-2026 surge.
HISTORY_START = pd.Timestamp("2024-01-01")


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

def pull_actuals() -> pd.DataFrame:
    return q(
        """
        SELECT product_code, bu_code, month_start, actuals, bookings
          FROM fact_actuals_monthly
         WHERE bu_code = ?
           AND product_code = ?
           AND month_start >= ?
           AND month_start <= '2026-04-01'
         ORDER BY month_start
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT, HISTORY_START.date()),
    )


def pull_stats_apr_per_run_month() -> pd.DataFrame:
    """One stats April-2026 forecast per calendar run-month (latest run wins).

    Mirrors the run_month bucketing logic in dbo.vw_forecast_upload_monthly:
    extracts run_month_start from the YYYYMMDD substring of run_id (with the
    same TRY_CONVERT/RUN_ prefix handling), drops rows whose run_id date does
    not parse, partitions by run_month_start, and picks the latest load_dtm.

    The reader of the investigation sees one published stats value per forecast
    cycle — mid-cycle re-runs collapse to the latest run within the month,
    matching the production-published convention.
    """
    return q(
        """
        WITH with_bucket AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm, f.horizon_months_ahead, f.training_end, f.model_type,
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
                 ROW_NUMBER() OVER (PARTITION BY run_month_start ORDER BY load_dtm DESC) AS rn
            FROM with_bucket
        )
        SELECT run_month_start, forecast_value, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM ranked
         WHERE rn = 1
         ORDER BY run_month_start
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational stats forecast per forecast_month for Preva.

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


def pull_marketing_history_2026() -> pd.DataFrame:
    """Marketing snapshot history for Preva (PROD_21200).

    Standard view chain (same as 225/626). Returns every snapshot's view of
    every 2026 forecast_month, so the renderer can build both the latest-per-
    month series and the cross-cycle April trajectory.
    """
    return q(
        """
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity, forecast_dollars, source_file, load_dtm,
               is_latest_snapshot
          FROM vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND product_code_raw = ?
           AND forecast_month >= '2026-01-01'
         ORDER BY snapshot_month, forecast_month
        """,
        (PRIMARY_BU, MARKETING_RAW),
    )


def pull_sf_summary() -> pd.DataFrame:
    """Salesforce pipeline summary features for Preva.

    Monthly rows with parsed JSON payload. Surfaces Open_Opportunities,
    New_Opportunities, Sum_Total_Price, Open_Not_Modified_90_Days as the
    demand-side leading signals both forecasters can react to (stats via
    SARIMAX exogenous regressors, marketing via Salesforce reports).
    """
    rows = q(
        """
        SELECT month_value AS month_start, group_key AS product_code, bu_code,
               row_payload_json
          FROM fact_salesforce_monthly_summary_raw
         WHERE bu_code = ? AND group_key = ?
           AND month_value >= '2024-01-01'
           AND month_value <= '2026-05-01'
         ORDER BY month_value
        """,
        (PRIMARY_BU, SF_GROUP_KEY),
    )
    if rows.empty:
        return rows
    parsed = rows["row_payload_json"].apply(json.loads).apply(pd.Series)
    return pd.concat(
        [rows.drop(columns=["row_payload_json"]).reset_index(drop=True),
         parsed.reset_index(drop=True)], axis=1)


def pull_sf_pipeline_forward() -> pd.DataFrame:
    # Forward-pipeline view per (snapshot, close month). Preva actuals are
    # UNITS, so the renderer uses factored QUANTITY (not revenue).
    #
    # Group-key resolution mirrors build_stage_4_7_monthly_totals: each raw row
    # maps to its group_key via fact_sf_product_reference_raw, matching by
    # Current OSC Product Name first, then by Product Code. For Preva the
    # reference table maps both 'Preva' and 'Imaging - Preva' to
    # group_key = 'Preva' (the 'Preva Plus' and 'Preva Sensor' group_keys are
    # distinct and correctly excluded by the group_key filter).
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
        (PRIMARY_BU, SF_GROUP_KEY),
    )


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    print("== Actuals (units) + bookings ($) history ==", flush=True)
    actuals = pull_actuals()
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    actuals["bookings"] = pd.to_numeric(actuals["bookings"])
    actuals["month_start"] = pd.to_datetime(actuals["month_start"])
    actuals.to_csv(DATA_DIR / "preva_actuals.csv", index=False)
    print(actuals.tail(16).to_string(index=False))

    print("\n== Stats Apr-2026 forecast per calendar run-month ==", flush=True)
    stats_apr_per_run = pull_stats_apr_per_run_month()
    stats_apr_per_run["forecast_value"] = pd.to_numeric(stats_apr_per_run["forecast_value"])
    stats_apr_per_run["run_month_start"] = pd.to_datetime(stats_apr_per_run["run_month_start"])
    stats_apr_per_run["load_dtm"] = pd.to_datetime(stats_apr_per_run["load_dtm"])
    stats_apr_per_run.to_csv(DATA_DIR / "preva_stats_apr_per_run_month.csv", index=False)
    print(stats_apr_per_run.to_string(index=False))

    print("\n== Published stats forecast per month ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "preva_published_stats.csv", index=False)
    print(stats_pub.to_string(index=False))

    print("\n== Marketing snapshot history (vw_marketing_forecast_monthly_2026_history) ==", flush=True)
    mkt_hist = pull_marketing_history_2026()
    mkt_hist["forecast_quantity"] = pd.to_numeric(mkt_hist["forecast_quantity"])
    mkt_hist["forecast_dollars"] = pd.to_numeric(mkt_hist["forecast_dollars"])
    mkt_hist["forecast_month"] = pd.to_datetime(mkt_hist["forecast_month"])
    mkt_hist["snapshot_month"] = pd.to_datetime(mkt_hist["snapshot_month"])
    mkt_hist["load_dtm"] = pd.to_datetime(mkt_hist["load_dtm"])
    mkt_hist.to_csv(DATA_DIR / "preva_marketing_history.csv", index=False)

    # Latest marketing snapshot per forecast_month (one published value per
    # target month, matching the dashboard's "latest snapshot wins" rule).
    mkt_latest = (
        mkt_hist.sort_values(["forecast_month", "snapshot_month", "load_dtm"])
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "snapshot_month", "forecast_quantity"]]
        .rename(columns={"forecast_quantity": "marketing_qty",
                         "snapshot_month": "mkt_snapshot_month"})
    )
    mkt_latest.to_csv(DATA_DIR / "preva_marketing_latest.csv", index=False)

    # Cross-cycle April-2026 marketing trajectory: marketing's April number as
    # seen in each snapshot cycle. Keep ALL snapshots through the investigation
    # month inclusive (per the marketing snapshot continuity rule). For Preva
    # the earliest snapshot is the Feb cycle (no Jan-2026 snapshot on record).
    apr_snap_evolution = (
        mkt_hist[mkt_hist["forecast_month"] == APRIL]
        [["snapshot_month", "forecast_quantity", "load_dtm"]]
        .rename(columns={"forecast_quantity": "marketing_qty"})
        .sort_values("snapshot_month")
        .copy()
    )
    apr_snap_evolution = apr_snap_evolution[apr_snap_evolution["snapshot_month"] <= APRIL]
    apr_snap_evolution.to_csv(DATA_DIR / "preva_marketing_apr_snapshot_evolution.csv", index=False)
    print("\nMarketing April-2026 snapshot evolution (cross-cycle):")
    print(apr_snap_evolution.to_string(index=False))

    print("\n== Salesforce pipeline summary features ==", flush=True)
    sf = pull_sf_summary()
    if not sf.empty:
        sf["month_start"] = pd.to_datetime(sf["month_start"])
        for c in ["Sum_Total_Price", "Sum_Quantity", "Open_Opportunities",
                  "New_Opportunities", "Open_Not_Modified_90_Days",
                  "Median_Months_Since_Last_Activity"]:
            if c in sf.columns:
                sf[c] = pd.to_numeric(sf[c], errors="coerce")
    sf.to_csv(DATA_DIR / "preva_sf.csv", index=False)
    print(sf.tail(10).to_string(index=False) if not sf.empty else "(no SF rows)")

    # ---- Canonical actual + stats + marketing series (latest-per-month) ----
    canonical = actuals.copy()
    canonical = canonical.merge(
        stats_pub[["forecast_month", "stats_published"]].rename(
            columns={"forecast_month": "month_start", "stats_published": "stats_qty"}
        ),
        on="month_start", how="left"
    )
    canonical = canonical.merge(
        mkt_latest.rename(columns={"forecast_month": "month_start"}),
        on="month_start", how="left"
    )
    canonical.to_csv(DATA_DIR / "preva_canonical.csv", index=False)
    print("\nCanonical Preva series (actuals + bookings + stats + marketing):")
    print(canonical[canonical["month_start"] >= pd.Timestamp("2025-09-01")]
          [["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].to_string(index=False))

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, stats_apr_per_run, apr_snap_evolution, sf)
    out_html = DIAG_DIR / "preva_d200_investigation.html"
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
    return out.to_json(orient="records", default_handler=str)


def build_html(canonical: pd.DataFrame, stats_apr_per_run: pd.DataFrame,
               apr_snap_evolution: pd.DataFrame, sf: pd.DataFrame) -> str:
    can = canonical.copy().sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].copy()
    can_json = jsonify(can_for_chart)

    # Marketing April-2026 snapshots — keep all cycles through the investigation
    # month inclusive (Feb/Mar/Apr for Preva; no Jan-2026 snapshot on record).
    # The April-cycle snapshot is the carryover restatement of marketing's
    # committed April number (April locks at the close of the March cycle), but
    # it must be present so the hero chart matches the snapshot-continuity rule.
    mkt_snap = apr_snap_evolution.copy()
    mkt_snap["snapshot_month"] = pd.to_datetime(mkt_snap["snapshot_month"])
    mkt_snap = mkt_snap[mkt_snap["snapshot_month"] <= APRIL].sort_values("snapshot_month")
    mkt_snap["marketing_qty"] = pd.to_numeric(mkt_snap["marketing_qty"]).round(0).astype(int)

    # ---- KPIs (all units) ----
    apr_row = can_for_chart[can_for_chart["month_start"] == APRIL]
    kpi_actual = int(round(float(apr_row.iloc[0]["actuals"]))) if not apr_row.empty else 0

    apr_cycle_row = stats_apr_per_run[stats_apr_per_run["run_month_start"] == APRIL]
    kpi_stats_apr = int(round(float(apr_cycle_row.iloc[0]["forecast_value"]))) if not apr_cycle_row.empty else 0

    # What the business saw on the planning sheet heading into April: the
    # Mar-cycle stats forecast (one calendar month before April).
    mar_cycle_row = stats_apr_per_run[
        stats_apr_per_run["run_month_start"] == pd.Timestamp("2026-03-01")
    ]
    kpi_stats_mar_carry = (
        int(round(float(mar_cycle_row.iloc[0]["forecast_value"]))) if not mar_cycle_row.empty else 0
    )

    # Marketing's committed April value (latest snapshot = Apr-cycle carryover).
    mkt_apr_row = mkt_snap.tail(1)
    kpi_marketing = int(mkt_apr_row.iloc[0]["marketing_qty"]) if not mkt_apr_row.empty else 0
    mkt_snapshot_label = (
        pd.Timestamp(mkt_apr_row.iloc[0]["snapshot_month"]).strftime("%b %Y")
        if not mkt_apr_row.empty else "n/a"
    )
    # Marketing's first 2026 read of April (Feb cycle).
    mkt_apr_first = mkt_snap.head(1)
    kpi_marketing_first = int(mkt_apr_first.iloc[0]["marketing_qty"]) if not mkt_apr_first.empty else 0
    mkt_first_snapshot_label = (
        pd.Timestamp(mkt_apr_first.iloc[0]["snapshot_month"]).strftime("%b %Y")
        if not mkt_apr_first.empty else "n/a"
    )
    n_mkt_snapshots = int(len(mkt_snap))

    apr_bookings = int(round(float(apr_row.iloc[0]["bookings"]))) if not apr_row.empty else 0

    def _pct(n, d):
        return round((n - d) / d * 100, 1) if d else 0.0

    kpi = {
        "actual": kpi_actual,
        "stats_apr": kpi_stats_apr,
        "stats_apr_pct": _pct(kpi_stats_apr, kpi_actual),
        "stats_mar_carry": kpi_stats_mar_carry,
        "stats_mar_carry_pct": _pct(kpi_stats_mar_carry, kpi_actual),
        "marketing": kpi_marketing,
        "marketing_pct": _pct(kpi_marketing, kpi_actual),
        "mkt_snapshot_label": mkt_snapshot_label,
        "marketing_first": kpi_marketing_first,
        "marketing_first_pct": _pct(kpi_marketing_first, kpi_actual),
        "mkt_first_snapshot_label": mkt_first_snapshot_label,
        "n_mkt_snapshots": n_mkt_snapshots,
        "apr_bookings": apr_bookings,
    }
    kpi_json = json.dumps(kpi)

    # ---- Hero chart: April-2026 forecast across the planning cycles, stats +
    # marketing, against the realized April actual. Stats has four cycles
    # (Jan-Apr); marketing has three (Feb-Apr); the Jan cycle has no marketing
    # value on record (Preva's first 2026 marketing read is the Feb cycle) and
    # renders as a gap. Both forecaster lines sit BELOW the actual anchor. ----
    month_order = ["Jan", "Feb", "Mar", "Apr"]
    stats_by_month = {
        pd.Timestamp(r["run_month_start"]).strftime("%b"): int(round(float(r["forecast_value"])))
        for _, r in stats_apr_per_run.iterrows()
    }
    # Marketing snapshot value per cycle; carry forward to the investigation
    # month inclusive (per the marketing snapshot continuity rule).
    mkt_snap_lookup = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): int(r["marketing_qty"])
        for _, r in mkt_snap.iterrows()
    }
    mkt_by_month: dict[str, int] = {}
    last_val: int | None = None
    for m in month_order:
        if m in mkt_snap_lookup:
            last_val = mkt_snap_lookup[m]
        if last_val is not None:
            mkt_by_month[m] = last_val

    stats_series = [{"month": m, "value": stats_by_month.get(m)} for m in month_order]
    mkt_series = [{"month": m, "value": mkt_by_month.get(m)} for m in month_order]
    hero = {
        "months": month_order,
        "stats": stats_series,
        "marketing": mkt_series,
        "actual": int(kpi["actual"]),
    }
    hero_json = json.dumps(hero)

    # ---- Timeline events: one beat per planning cycle. The March cycle is the
    # inflection — it was marketing's last cycle to set April, March shipments
    # printed the highest month on record, and New Opportunities spiked — yet
    # neither forecaster lifted its April number off the winter-trough level. --
    def _stats_for(target_iso):
        m = stats_apr_per_run[stats_apr_per_run["run_month_start"] == pd.Timestamp(target_iso)]
        if m.empty:
            return None
        return int(round(float(m.iloc[0]["forecast_value"])))

    def _val_for(df, month_col, val_col, target_iso):
        m = df[df[month_col] == pd.Timestamp(target_iso)]
        if m.empty or pd.isna(m.iloc[0][val_col]):
            return None
        return int(round(float(m.iloc[0][val_col])))

    stats_jan = _stats_for("2026-01-01")
    stats_feb = _stats_for("2026-02-01")
    stats_mar = _stats_for("2026-03-01")
    stats_apr = _stats_for("2026-04-01")

    jan_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-01-01")
    feb_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-02-01")
    mar_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-03-01")
    apr_actual_val = _val_for(can_for_chart, "month_start", "actuals", "2026-04-01") or kpi_actual
    jan_bookings = _val_for(can_for_chart, "month_start", "bookings", "2026-01-01")
    apr_bookings_val = _val_for(can_for_chart, "month_start", "bookings", "2026-04-01")

    mkt_feb = mkt_by_month.get("Feb")
    mkt_mar = mkt_by_month.get("Mar")
    mkt_apr = mkt_by_month.get("Apr")

    def _u(v):
        return "n/a" if v is None else f"{int(round(v))}"

    def _money(v):
        if v is None:
            return "n/a"
        if abs(v) >= 1_000_000:
            return f"${v/1_000_000:.2f}M"
        return f"${v/1_000:,.0f}K"

    # Marketing held its February commitment through the March cycle (Feb=Mar);
    # the March cycle is the last one that can set April.
    mkt_held_flat = (mkt_feb is not None and mkt_mar is not None and mkt_feb == mkt_mar)
    mar_mkt_note = (
        f"still reads {_u(mkt_mar)} units, holding its Feb-cycle commitment"
        if mkt_held_flat else f"sits at {_u(mkt_mar)} units"
    )

    events = [
        {
            "month": "2026-01",
            "kind": "stats",
            "label": (
                f"Stats Jan-cycle April forecast = {_u(stats_jan)} units (horizon 4 months). "
                f"January shipments crater to {_u(jan_actual)} units — the lowest month in the series — "
                f"even as January bookings stay strong at {_money(jan_bookings)}. The collapse is shipment "
                f"timing, not demand: orders kept arriving while units slipped to later months. "
                f"(No Jan-cycle marketing snapshot on record — Preva's first 2026 marketing read is the Feb cycle.)"
            ),
        },
        {
            "month": "2026-02",
            "kind": "marketing",
            "label": (
                f"Stats Feb-cycle April forecast = {_u(stats_feb)} units. Marketing's first 2026 cycle to "
                f"forecast April lands at {_u(mkt_feb)} units. February shipments rebound to {_u(feb_actual)} "
                f"units — already above both forecasters' April numbers, the first sign the winter trough was over."
            ),
        },
        {
            "month": "2026-03",
            "kind": "marketing",
            "inflection": True,
            "label": (
                f"Marketing's Mar-cycle April {mar_mkt_note} — and this is its last cycle to set April. "
                f"Stats Mar-cycle April forecast = {_u(stats_mar)} units. March shipments hit {_u(mar_actual)} "
                f"units (the highest month on record) and New Opportunities spike to 36 (vs 3-5 typical) — "
                f"two independent signals pointing up, yet neither forecaster's April moved above ~{_u(stats_mar)}."
            ),
        },
        {
            "month": "2026-04",
            "kind": "actual",
            "label": (
                f"Stats Apr-cycle April forecast nudges up to {_u(stats_apr)} units — still well short. "
                f"Marketing's April-cycle value is the {_u(mkt_apr)}-unit carryover. April shipments land at "
                f"{_u(apr_actual_val)} units (bookings {_money(apr_bookings_val)}). Both forecasters end "
                f"26-36% under the realized actual."
            ),
        },
    ]
    events_json = json.dumps(events)

    # ---- Salesforce pipeline payload (history-chart window). The pipeline is
    # shared by stats (SARIMAX regressors) and visible to marketing (Salesforce
    # reports). ----
    sf_window = sf[(sf["month_start"] >= HISTORY_START) & (sf["month_start"] <= APRIL)] if not sf.empty else sf
    sf_payload = []
    for _, r in sf_window.iterrows():
        sf_payload.append({
            "month_start": pd.Timestamp(r["month_start"]).strftime("%Y-%m-%d"),
            "open_opps": (None if pd.isna(r.get("Open_Opportunities")) else int(r["Open_Opportunities"])),
            "new_opps":  (None if pd.isna(r.get("New_Opportunities")) else int(r["New_Opportunities"])),
            "pipeline_dollars": (None if pd.isna(r.get("Sum_Total_Price")) else float(r["Sum_Total_Price"])),
            "open_stale_90d": (None if pd.isna(r.get("Open_Not_Modified_90_Days")) else int(r["Open_Not_Modified_90_Days"])),
        })
    sf_json = json.dumps(sf_payload)

    # Forward-pipeline view per snapshot. Preva actuals are UNITS, so the chart
    # uses factored QUANTITY. NOTE: factored pipeline quantity covers only a
    # small slice of Preva's shipped volume (most units ship transactionally,
    # outside named opps), so these bars read far below the actual marker — an
    # intentional, honest finding rather than a data error.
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
                     "factored_qty": float(r["sum_factored_quantity"] or 0.0)}
                    for _, r in in_window.iterrows()
                ],
            })
    pipeline_fwd_json = json.dumps(pipeline_fwd)

    # Actuals overlay — units shipped by close month, 2026 only.
    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01")]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    generated_date = datetime.now().strftime("%Y-%m-%d")

    return HTML_TEMPLATE.format(
        can_json=can_json,
        kpi_json=kpi_json,
        hero_json=hero_json,
        events_json=events_json,
        sf_json=sf_json,
        pipeline_fwd_json=pipeline_fwd_json,
        actuals_fwd_json=actuals_fwd_json,
        generated_date=generated_date,
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - Preva D200 - April 2026</title>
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
  .meta strong {{ color: #fff; font-weight: 600; }}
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
  .kpi.stats-rerun {{ --kpi-icon: '\25C6'; }}
  .kpi.marketing {{ --kpi-icon: '\2197'; }}
  .kpi-value {{
    font-size: 30px; font-weight: 700; letter-spacing: -1px;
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

  .legend-row {{
    display: flex; gap: 18px; flex-wrap: wrap; align-items: center;
    margin: 10px 0 4px; font-size: 12px; color: var(--muted);
  }}
  .legend-swatch {{ display: inline-block; width: 14px; height: 14px; border-radius: 3px; margin-right: 6px; vertical-align: middle; }}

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
          <span class="accent">Preva &middot; D200 Dental &middot; Intraoral Imaging</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D200 Dental</strong></span>
          <span>Product family <strong>Imaging</strong></span>
          <span>Marketing manager <strong>Moriah Kendrick</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> April 2026 &middot; SKU deep dive</div>
    </div>
  </header>

  <nav>
    <a href="#bigpicture">Big picture</a>
    <a href="#headline">Headline</a>
    <a href="#why">Why</a>
    <a href="#trajectory">Trajectory</a>
    <a href="#timeline">Timeline</a>
    <a href="#history">Shipments &amp; bookings</a>
    <a href="#signals">Pipeline signals</a>
    <a href="#recs">Recommendations</a>
  </nav>

  <div class="key-finding" id="keyFinding"></div>

  <section id="bigpicture">
    <div class="big-picture">
      <div class="icon-box">
        <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="M7 14l4-4 4 4 5-6"/></svg>
      </div>
      <div>
        <h3>Big picture</h3>
        <p>April Preva demand came in at <strong>479 units</strong> &mdash; and both forecasters were under it. Stats's Apr-cycle forecast was <strong>355 units</strong> (&minus;26%), marketing's committed April number was <strong>306 units</strong> (&minus;36%). This is a shared <em>under</em>-shoot, the mirror image of the over-bias miss seen on other SKUs. Both anchored to a winter shipment trough &mdash; November-2025 through January-2026 shipped units fell <strong>477 &rarr; 315 &rarr; 74</strong> &mdash; and neither lifted its April number out of the low 300s even as demand re-accelerated hard (Feb 346 &rarr; Mar 513 &rarr; Apr 479). The kicker: the January collapse was shipment timing, not demand &mdash; January bookings stayed strong at <strong>$1.3M</strong>, and the Salesforce opportunity count spiked into March. The signal that the trough was over was visible; both forecasters were slow to act on it.</p>
      </div>
    </div>
  </section>

  <section id="headline">
    <div class="panel accent">
      <h2>Headline - what happened in April 2026</h2>
      <p class="small">Four numbers: April actual units shipped, the Apr-cycle stats forecast (latest stats value on the planning sheet), the Mar-cycle stats carryover (what the business saw heading into April), and marketing's committed April forecast. All figures are units.</p>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Actual (April units)</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">units shipped</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats Apr-cycle</div>
          <div class="kpi-value" id="kpiStatsApr"></div>
          <span class="kpi-delta" id="kpiStatsAprDelta"></span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">Stats Mar-cycle carryover</div>
          <div class="kpi-value" id="kpiStatsMar"></div>
          <span class="kpi-delta" id="kpiStatsMarDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Marketing April forecast</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>Reframe.</strong> Marketing committed April at <strong>306 units</strong> in its February cycle &mdash; its first 2026 read of the month &mdash; and held it flat through the March cycle, its last opportunity to set April. Stats was directionally closer but still short: it walked April from <strong>342</strong> (Jan cycle) to <strong>316</strong> (Feb) to <strong>319</strong> (Mar) and finally nudged up to <strong>355</strong> (Apr cycle). Every published number on both sides sat <em>below</em> the 479 that actually shipped. The miss was not a bad signal &mdash; it was a slow response to a good one.
      </div>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why both estimators under-shot</h2>
      <p class="small">Three reasons the published forecasts tracked well below April actual. Each beat anchors to the chart or section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>Anchored to the winter trough</h3>
          <p>Shipped units fell <strong>477 &rarr; 315 &rarr; 74</strong> from November-2025 to January-2026, and the January print of <strong>74 units</strong> was the lowest in the series. That trough landed right as both forecasters set their spring numbers, dragging the trailing level down. Stats walked April into the <strong>316&ndash;355</strong> band; marketing committed <strong>306</strong>. But January bookings stayed strong at <strong>$1.3M</strong> &mdash; the drop was shipment timing, not demand.</p>
          <a href="#history" class="beat-link">See shipments vs bookings &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>The spring surge outran both</h3>
          <p>Orders that built through the winter shipped out: <strong>Feb 346 &rarr; Mar 513 &rarr; Apr 479</strong>. March was the highest single month on record. Yet neither forecaster's April number moved above <strong>~355</strong>, and marketing held its February commitment of <strong>306</strong> through the March cycle &mdash; its last chance to set April &mdash; even after February and March actuals had both printed far above it. The forecasts lagged the turn by at least a cycle.</p>
          <a href="#trajectory" class="beat-link">See the trajectory &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>The opportunity count flagged the turn</h3>
          <p>New Opportunities spiked to <strong>36</strong> in March (vs 3&ndash;5 in a typical month) and open opportunities climbed <strong>78 &rarr; 107 &rarr; 112</strong> into April &mdash; a leading signal stats sees via its regressors and marketing sees in Salesforce. (Factored pipeline <em>quantity</em> covers only a small slice of Preva's shipped units, so the volume read was unusable &mdash; but the opportunity-count surge was not.)</p>
          <a href="#signals" class="beat-link">See the pipeline signals &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="trajectory">
    <div class="panel accent">
      <h2>Q: How did each forecaster move April across the planning cycles?</h2>
      <p class="small">Stats: one published value per forecast cycle (latest run per calendar run-month, matching <code>vw_forecast_upload_monthly</code>) &mdash; four cycles from Jan to Apr. Marketing: three cycle snapshots from the marketing history view &mdash; Feb, Mar, and Apr 2026, all at 306 units. The Apr-cycle marketing point is the carryover restatement of the committed April number (April locks at the close of the March cycle). The Jan cycle has no marketing value on record (Preva's first 2026 marketing read is the Feb cycle). The horizontal anchor is the realized April actual (479 units); both forecaster lines sit below it. All values are units.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats April-2026 forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing April-2026 forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>April actual</span>
      </div>
      <div class="chart-wrap"><canvas id="chHero"></canvas></div>
      <div class="takeaway">
        <strong>What this chart shows.</strong> Both lines run <em>below</em> the actual the entire way. Stats drifts in a narrow band (<strong>342 &rarr; 316 &rarr; 319 &rarr; 355</strong>) &mdash; the Apr-cycle uptick is real but far too small to reach 479. Marketing is a flat line at <strong>306</strong> &mdash; its February commitment, carried through the March cycle, which was its last chance to set April. It held there even though February and March actuals had already printed well above it. (The April-cycle point is the carryover restatement of that committed number.) The gap between either line and the dashed actual anchor is the miss.
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each cycle land, and what could each forecaster see at the time?</h2>
      <p class="small">One beat per planning cycle. The March cycle is the inflection &mdash; it was marketing's last cycle to set April, March shipments printed the highest month on record, and the Salesforce new-opportunity count spiked &mdash; yet neither forecaster lifted its April number off the winter-trough level.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="history">
    <div class="panel">
      <h2>Q: What does the underlying history look like?</h2>
      <p class="small">Monthly shipped units (line, left axis) overlaid with monthly bookings dollars (bars, right axis), Jan-2024 through Apr-2026. Preva runs a seasonal pattern with a pronounced winter-2025 shipment trough (the 74-unit January print) and a sharp spring-2026 recovery to 513 (March) and 479 (April). Bookings stayed strong through the trough &mdash; the January dip was units shipped, not orders taken.</p>
      <div class="chart-wrap tall"><canvas id="chHistory"></canvas></div>
      <div class="warn">
        <strong>Why the trough was misleading.</strong> January shipped only 74 units but booked <strong>$1.3M</strong> &mdash; among the stronger booking months on record. Demand was not the variable that dipped; shipment timing was. Both forecasters set their spring numbers off the depressed shipment print and missed that the orders behind it would ship out across February, March, and April &mdash; which is exactly what happened (346, 513, 479).
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What was the Salesforce pipeline saying going into April?</h2>
      <p class="small">Two pipeline signals from <code>fact_salesforce_monthly_summary_raw</code>: open opportunities (cumulative active deals) and new opportunities (newly opened that month). Stats consumes these as SARIMAX exogenous features and marketing has access to the same data through Salesforce reports. Window: Jan-2024 through April 2026.</p>
      <h3>Open and new opportunities</h3>
      <div class="chart-wrap"><canvas id="chSf"></canvas></div>

      <h3>Open pipeline value</h3>
      <p class="small">Sum_Total_Price across all open opportunities &mdash; a forward-looking demand signal both forecasters can see. It bottomed with the winter trough (~$1.84M in Jan-Feb) and rebounded above $2.2M by April, consistent with the shipment recovery.</p>
      <div class="chart-wrap short"><canvas id="chSfPipeline"></canvas></div>

      <h3>Pipeline predictions vs actuals &mdash; can the factored pipeline anchor a Preva forecast?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26, Feb-26, Mar-26, Apr-26 &mdash; faded to vivid). Each bar is the probability-weighted <strong>factored quantity (units)</strong> that snapshot was carrying for that close month. The bold dark markers show <strong>actual units shipped</strong>. For Preva the bars sit far below the actual markers at every close month &mdash; the factored pipeline carries only ~10&ndash;15 units for a month that ships ~480. That is not a data error: most Preva units ship transactionally (reorders, dealer stock, configured systems) and never appear as a named, probability-weighted Salesforce opportunity. <strong>The takeaway is that factored pipeline volume cannot anchor a Preva forecast</strong> &mdash; the usable Salesforce signal for this SKU is the opportunity-count momentum in the chart above, not factored volume.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <div class="warn">
        <strong>Synthesis.</strong> This is a strengthening-pipeline / strengthening-actual case &mdash; the cleanest kind for assigning the miss. Open opportunities climbed <strong>78 &rarr; 107 &rarr; 112</strong> from February to April, new opportunities spiked to <strong>36</strong> in March (vs 3&ndash;5 typical), and open pipeline value rebounded from ~$1.84M to ~$2.2M. Every one of those signals pointed up, and the actuals confirmed it (Mar 513, Apr 479). Both forecasters had access to the same leading data; the miss is one of <em>responsiveness</em>, not signal. The forecasts stayed parked at the winter-trough level for a cycle too long.
      </div>
      <div class="recommend">
        <strong>What the per-snapshot pipeline chart adds &mdash; and a caution.</strong> Unlike big-ticket SKUs where factored pipeline tracks shipments closely, Preva's factored pipeline quantity is structurally low-coverage (~3% of shipped units). A forecaster who leaned on factored pipeline <em>volume</em> for Preva would chronically under-forecast &mdash; which is part of what happened here. The correct lever for this SKU is the opportunity-count signal: a March new-opportunity count of 36 against a 3&ndash;5 baseline is a 7&times; jump that should pull the near-term forecast up, regardless of how few of those opps carry a factored quantity.
      </div>
    </div>
  </section>

  <section id="recs">
    <div class="panel accent">
      <h2>What this investigation recommends</h2>
      <div class="recommend">
        <strong>1. Add a trend-break / re-acceleration flag.</strong> When two consecutive months print materially above the live forecast (February at 346 and March at 513 both landed well above the 306&ndash;319 numbers on the sheet), the SKU should be flagged for human review before the next cycle locks. Preva's April is the canonical case: by the time the March cycle closed, two fresh actuals had already invalidated the standing forecast, and nothing moved.
      </div>
      <div class="recommend">
        <strong>2. Use opportunity-count momentum, not factored volume, as the Preva pipeline lever.</strong> The factored pipeline carries only ~10&ndash;15 units for a 480-unit month, so it is useless as a volume anchor for this SKU. The new-opportunity count is the usable signal: the March spike to 36 (from a 3&ndash;5 baseline) preceded the strongest two-month shipment run on record. A documented &ldquo;new-opps &gt; 3&times; trailing baseline&rdquo; trigger would have raised a flag in March.
      </div>
      <div class="recommend">
        <strong>3. Encourage marketing in-cycle revision when fresh actuals contradict the commitment.</strong> Marketing set April at 306 in the February cycle and held it through the March cycle &mdash; the last cycle that could set April &mdash; even though February and March actuals both printed above 306. A &ldquo;revise when the latest actual exceeds the committed forecast by &gt;15%&rdquo; guideline would have forced a second look in the March cycle.
      </div>
      <div class="recommend">
        <strong>4. Investigate the January shipment trough as a calendar/fulfillment artifact.</strong> January shipped 74 units against $1.3M of bookings &mdash; a shipments-to-bookings disconnect that points to install scheduling or quarter-boundary fulfillment, not a demand drop. Tagging that month as an outlier in the trailing level would keep it from dragging the spring forecasts down.
      </div>
      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> One target month does not prove either forecaster is structurally biased <em>downward</em> on Preva &mdash; this SKU has over-shot in other months and is genuinely volatile (a 74-unit January sits between a 315 and a 346). The May actual is not yet closed. Treat the recommendations as guardrails for the next 2&ndash;3 cycles, not permanent overrides.
      </div>
    </div>
  </section>

</div>

<script>
const DATA = {{
  canonical: {can_json},
  kpi: {kpi_json},
  hero: {hero_json},
  events: {events_json},
  sf: {sf_json},
  pipeline_fwd: {pipeline_fwd_json},
  actuals_fwd: {actuals_fwd_json}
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
  const dt = new Date(d);
  return dt.toLocaleString('en-US', {{ month: 'short', year: '2-digit', timeZone: 'UTC' }});
}}

function fmtInt(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  return Math.round(Number(v)).toLocaleString();
}}

function fmtMoney(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  const n = Number(v);
  if (Math.abs(n) >= 1e6) return '$' + (n / 1e6).toFixed(2) + 'M';
  return '$' + Math.round(n / 1000).toLocaleString() + 'K';
}}

/* -------- KPI POPULATOR (run BEFORE count-up observer attaches) -------- */
(function populateKpis() {{
  const kpi = DATA.kpi;
  if (!kpi) return;
  function setText(id, v) {{
    const el = document.getElementById(id);
    if (el && v != null) el.textContent = v;
  }}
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
    if (a < 15) return 'good';
    if (a < 40) return 'warn';
    return 'bad';
  }}
  function applyDelta(id, text, cls) {{
    const el = document.getElementById(id);
    if (!el) return;
    if (text != null) el.textContent = text;
    if (cls) el.classList.add(cls);
  }}

  setText('kpiActual', fmtInt(kpi.actual));
  setText('kpiStatsApr', fmtInt(kpi.stats_apr));
  setText('kpiStatsMar', fmtInt(kpi.stats_mar_carry));
  setText('kpiMkt', fmtInt(kpi.marketing));
  applyDelta('kpiStatsAprDelta', fmtPctText(kpi.stats_apr_pct), deltaClass(kpi.stats_apr_pct));
  applyDelta('kpiStatsMarDelta', fmtPctText(kpi.stats_mar_carry_pct), deltaClass(kpi.stats_mar_carry_pct));
  applyDelta('kpiMktDelta', fmtPctText(kpi.marketing_pct), deltaClass(kpi.marketing_pct));
}})();

/* -------- KEY-FINDING BANNER (direction-aware: above/below actual) -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  if (!el || !DATA.hero) return;
  const s = (DATA.hero.stats || []).filter(d => d.value != null);
  const m = (DATA.hero.marketing || []).filter(d => d.value != null);
  const statsFirst = s.length ? Number(s[0].value) : null;
  const statsLast  = s.length ? Number(s[s.length - 1].value) : null;
  const mktFirst   = m.length ? Number(m[0].value) : null;
  const mktLast    = m.length ? Number(m[m.length - 1].value) : null;
  const actual = Number(DATA.hero.actual);
  function side(v) {{ return (v - actual) >= 0 ? 'above' : 'below'; }}
  const parts = [];
  parts.push('<strong>Key finding.</strong> ');
  if (mktLast != null && actual) {{
    const mktPct = Math.round((mktLast - actual) / actual * 100);
    if (mktFirst != null && mktFirst !== mktLast) {{
      const mktRevPct = Math.round((mktLast - mktFirst) / mktFirst * 100);
      parts.push('Marketing moved April from <strong>' + fmtInt(mktFirst) + '</strong> to <strong>' + fmtInt(mktLast) + '</strong> units across cycles (' + (mktRevPct >= 0 ? '+' : '') + mktRevPct + '%), landing ' + Math.abs(mktPct) + '% ' + side(mktLast) + ' the actual. ');
    }} else {{
      parts.push('Marketing held April flat at <strong>' + fmtInt(mktLast) + '</strong> units across every cycle, ' + Math.abs(mktPct) + '% ' + side(mktLast) + ' the actual. ');
    }}
  }}
  if (statsFirst != null && statsLast != null && actual) {{
    const statsPct = Math.round((statsLast - actual) / actual * 100);
    parts.push('Stats walked April from <strong>' + fmtInt(statsFirst) + '</strong> (Jan cycle) to <strong>' + fmtInt(statsLast) + '</strong> units (Apr cycle), still ' + Math.abs(statsPct) + '% ' + side(statsLast) + ' the actual. ');
  }}
  if (isFinite(actual)) {{
    parts.push('April shipped <strong>' + fmtInt(actual) + '</strong> units &mdash; both forecasters were under it.');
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

/* -------- HERO CHART: April-2026 forecast across cycles, stats + marketing -------- */
(function renderHero() {{
  const canvas = document.getElementById('chHero');
  if (!canvas || !DATA.hero) return;
  const months = DATA.hero.months || [];
  const stats  = DATA.hero.stats || [];
  const mkt    = DATA.hero.marketing || [];
  const actual = Number(DATA.hero.actual);

  const labels       = months.map(m => m + ' cycle');
  const statsAligned = months.map((_, i) => {{ const v = stats[i] && stats[i].value; return v == null ? null : Number(v); }});
  const mktAligned   = months.map((_, i) => {{ const v = mkt[i] && mkt[i].value;   return v == null ? null : Number(v); }});
  const actualLine   = months.map(_ => isFinite(actual) ? actual : null);

  const vals = [].concat(
    statsAligned.filter(v => v != null),
    mktAligned.filter(v => v != null),
    isFinite(actual) ? [actual] : []
  );
  const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 40) / 20) * 20 : 280;
  const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 40) / 20) * 20 : 520;

  new Chart(canvas, {{
    type: 'line',
    data: {{ labels: labels, datasets: [
      {{ label: 'Stats April-2026 forecast', data: statsAligned,
         borderColor: COLOR.lightBlue, backgroundColor: 'rgba(89,203,232,.10)',
         borderWidth: 3, pointRadius: 8, pointHoverRadius: 11,
         pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: true }},
      {{ label: 'Marketing April-2026 forecast', data: mktAligned,
         borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
         borderWidth: 3, pointRadius: 8, pointHoverRadius: 11,
         pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: false }},
      {{ label: 'April actual (' + fmtInt(actual) + ' units)', data: actualLine,
         borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2,
         pointRadius: 0, pointHoverRadius: 0, fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{
            label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : fmtInt(c.parsed.y))
          }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'April 2026 forecast (units)' }},
              min: yMin, max: yMax,
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => Math.round(v) }} }},
        x: {{ title: {{ display: true, text: 'Forecast cycle' }},
              grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }} }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1100, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- HISTORY CHART: monthly shipped units (line) + bookings $ (bars) ----- */
(function renderHistory() {{
  const canvas = document.getElementById('chHistory');
  if (!canvas) return;
  const can = DATA.canonical || [];
  const labels    = can.map(r => monthLabel(r.month_start));
  const shipments = can.map(r => r.actuals == null ? null : Number(r.actuals));
  const bookings  = can.map(r => r.bookings == null ? null : Number(r.bookings));

  new Chart(canvas, {{
    type: 'bar',
    data: {{ labels: labels, datasets: [
      {{ type: 'bar', label: 'Bookings ($)', data: bookings,
         backgroundColor: 'rgba(89,203,232,.45)', borderColor: COLOR.lightBlue, borderWidth: 0,
         borderRadius: 4, yAxisID: 'y2', order: 2, barPercentage: .8, categoryPercentage: .82 }},
      {{ type: 'line', label: 'Shipped units', data: shipments,
         borderColor: COLOR.blue, backgroundColor: 'rgba(35,97,146,.08)',
         borderWidth: 3, pointRadius: 4, pointHoverRadius: 8,
         tension: 0.35, yAxisID: 'y', order: 1,
         pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0,
         fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => {{
            const v = c.parsed.y;
            return ' ' + c.dataset.label + ': ' +
              (c.dataset.label.indexOf('$') >= 0 ? fmtMoney(v) : fmtInt(v) + ' units');
          }} }}
        }})
      }},
      scales: {{
        y:  {{ position: 'left', title: {{ display: true, text: 'Units shipped' }},
               grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
        y2: {{ position: 'right', title: {{ display: true, text: 'Bookings ($)' }}, grid: {{ display: false }},
               ticks: {{ callback: v => '$' + (v / 1e6).toFixed(1) + 'M' }} }},
        x:  {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
      }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }},
      interaction: {{ mode: 'index', intersect: false }}
    }}
  }});
}})();

/* -------- SF PIPELINE CHARTS -------- */
(function renderSfCharts() {{
  const sf = DATA.sf || [];
  if (!sf.length) return;
  const labels = sf.map(r => monthLabel(r.month_start));
  const openOpps = sf.map(r => r.open_opps == null ? null : Number(r.open_opps));
  const newOpps  = sf.map(r => r.new_opps  == null ? null : Number(r.new_opps));
  const pipe     = sf.map(r => r.pipeline_dollars == null ? null : Number(r.pipeline_dollars));

  const canvas1 = document.getElementById('chSf');
  if (canvas1) {{
    new Chart(canvas1, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Open Opportunities', data: openOpps,
           borderColor: COLOR.blue, backgroundColor: 'rgba(35,97,146,.08)',
           borderWidth: 3, pointRadius: 3, pointHoverRadius: 7, tension: 0.35,
           pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
        {{ label: 'New Opportunities (per month)', data: newOpps,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.08)',
           borderWidth: 3, pointRadius: 3, pointHoverRadius: 7, tension: 0.35,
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
          y:  {{ position: 'left',  title: {{ display: true, text: 'Open Opportunities' }},
                  grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
          y2: {{ position: 'right', title: {{ display: true, text: 'New Opportunities' }},
                  grid: {{ display: false }}, ticks: {{ callback: v => Math.round(v) }} }},
          x:  {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }},
        interaction: {{ mode: 'index', intersect: false }}
      }}
    }});
  }}

  const canvas2 = document.getElementById('chSfPipeline');
  if (canvas2) {{
    new Chart(canvas2, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Pipeline value ($)', data: pipe,
           borderColor: COLOR.teal, backgroundColor: 'rgba(0,164,153,.10)',
           borderWidth: 3, pointRadius: 3, pointHoverRadius: 7, tension: 0.35,
           pointBackgroundColor: COLOR.teal, pointBorderColor: 'transparent', pointBorderWidth: 0, fill: true }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: false }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{ label: c => ' Pipeline value: ' + fmtMoney(c.parsed.y) }}
          }})
        }},
        scales: {{
          y: {{ title: {{ display: true, text: '$ in open pipeline' }},
                grid: {{ color: 'rgba(91,107,128,.10)' }},
                ticks: {{ callback: v => '$' + (v / 1e6).toFixed(1) + 'M' }} }},
          x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }}
      }}
    }});
  }}
}})();

/* -------- PIPELINE PREDICTIONS vs ACTUALS (units, factored quantity) ---------
   X-axis = close month. Per close month, grouped bars colored by snapshot date
   (faded to vivid, oldest -> newest). Bars = factored QUANTITY (units) the
   snapshot was carrying for that close month. Actuals overlaid as bold dark
   diamonds. For Preva the bars sit far below the actuals -- factored pipeline
   covers only a small slice of shipped volume, which is the point of the
   chart. */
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
    label: 'Actual shipped units',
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

/* -------- KPI count-up animation -------- */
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

/* -------- Active-nav scrollspy -------- */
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

const footer = document.createElement('div');
footer.className = 'footer';
footer.innerHTML = '<div>Sources: fact_actuals_monthly (units + bookings $), fact_forecast_monthly (recommended_model=1, dedup latest-per-run_month), vw_forecast_upload_monthly, vw_marketing_forecast_monthly_2026_history (PROD_21200), fact_salesforce_monthly_summary_raw + fact_salesforce_pipeline_snapshot_raw (group_key Preva). Forecast vs actual in units.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
