"""
Sani-Kennels D300 April 2026 forecast-miss investigation.

Pulls actuals + bookings, the stats April-cycle trajectory, the published
per-month stats series, and the marketing April snapshot from
Forecast_Database. Writes intermediate CSVs to ./data/ and renders
./sanikennels_d300_investigation.html with Midmark-branded Chart.js visuals.

Run from the v4 repo root:
    python diagnostics/2026-04_sanikennels_d300/build_investigation.py

Notes
-----
- Sani-Kennels actuals and bookings are denominated in dollars (the SKU does
  not have a unit-level shipment series in fact_actuals_monthly).
- Marketing forecasts for Sani-Kennels live in
  dbo.fact_marketing_forecast_input_monthly (source_file
  'Forecasts_raw_data.xlsx'), NOT in the standard
  vw_marketing_forecast_monthly_2026* view chain (which pulls only from
  fact_marketing_forecast_raw). The Forecast Accuracy Dashboard sources
  marketing the same way this script does for this SKU.
- Per the forecast-surface dedup rule, the April-cycle stats forecast = the
  latest published run within the Apr run_month (matching
  vw_forecast_upload_monthly). The reader sees one Apr value, not a mid-cycle
  trajectory.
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

PRIMARY_PRODUCT = "Sani-Kennels"
PRIMARY_BU = "D300"
APRIL = pd.Timestamp("2026-04-01")
# First non-zero actual landed Aug-2025 (product launch); bookings began Jul-2025.
# Use Jul-2025 so the launch month appears as the first bookings beat.
HISTORY_START = pd.Timestamp("2025-07-01")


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

    The reader of the investigation sees one published stats value per
    forecast cycle — mid-cycle re-runs collapse to the latest run within the
    month, matching the production-published convention.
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
    """Operational stats forecast per forecast_month for Sani-Kennels.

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


def pull_sf_summary() -> pd.DataFrame:
    """Salesforce pipeline summary features for Sani-Kennels.

    Same shape the 225 investigation uses: monthly rows with parsed JSON
    payload. Surfaces Open_Opportunities, New_Opportunities, Sum_Total_Price,
    Open_Not_Modified_90_Days as the demand-side leading signals both
    forecasters can react to.
    """
    rows = q(
        """
        SELECT month_value AS month_start, group_key AS product_code, bu_code,
               row_payload_json
          FROM fact_salesforce_monthly_summary_raw
         WHERE bu_code = ? AND group_key = ?
           AND month_value >= '2025-01-01'
           AND month_value <= '2026-05-01'
         ORDER BY month_value
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT),
    )
    if rows.empty:
        return rows
    parsed = rows["row_payload_json"].apply(json.loads).apply(pd.Series)
    return pd.concat(
        [rows.drop(columns=["row_payload_json"]).reset_index(drop=True),
         parsed.reset_index(drop=True)], axis=1)


def pull_sf_pipeline_forward() -> pd.DataFrame:
    # Forward-pipeline view per (snapshot, close month). Pulls both factored
    # quantity (units) and factored revenue (dollars) so the renderer can pick
    # whichever matches the SKU's actuals denomination — Sani-Kennels actuals
    # are dollars, so the chart uses factored_revenue.
    #
    # Group-key resolution mirrors build_stage_4_7_monthly_totals: each raw
    # row maps to its group_key via fact_sf_product_reference_raw, matching
    # by Current OSC Product Name first, then by Product Code. For Sani-Kennels
    # the raw Product Code in the source workbook is
    # 'Sani-Kennels - All Models'; the reference table maps that to
    # group_key = 'Sani-Kennels'.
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
                TRY_CAST(JSON_VALUE(p.row_payload_json, '$."Factored Revenue"') AS float) AS factored_rev,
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
            SUM(factored_rev) AS sum_factored_revenue,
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


def pull_marketing_input_monthly() -> pd.DataFrame:
    """Marketing forecast for Sani-Kennels from fact_marketing_forecast_input_monthly.

    Sani-Kennels marketing forecasts arrive via 'Forecasts_raw_data.xlsx'
    (the Forecast Accuracy Dashboard source). product_code in this table is
    uppercase ('SANI-KENNELS'); raw_product_code = 'PROD_7312'. This table
    keeps only the latest snapshot per (product, forecast_month), so it
    surfaces the published per-month grid but does NOT carry the cycle-by-
    cycle history. Use pull_marketing_raw_apr_per_snapshot() for the
    cross-cycle April trajectory.
    """
    return q(
        """
        SELECT snapshot_month, forecast_month, forecast_value, forecast_measure,
               raw_product_code, source_file, load_dtm
          FROM fact_marketing_forecast_input_monthly
         WHERE bu_code = ?
           AND product_code = 'SANI-KENNELS'
         ORDER BY snapshot_month, forecast_month
        """,
        (PRIMARY_BU,),
    )


def pull_marketing_raw_apr_per_snapshot() -> pd.DataFrame:
    """Cross-cycle April-2026 marketing forecast for Sani-Kennels (Prod_7312).

    fact_marketing_forecast_input_monthly retains only the latest snapshot per
    (product, forecast_month), so it cannot show how marketing revised April
    across cycles. fact_marketing_forecast_raw is the per-cycle load history
    of 'Marketing Forecast Data.xlsx' and keeps every snapshot at the SKU
    level.

    Sani-Kennels rolls up from a single SKU (Prod_7312, confirmed via the
    raw_product_code column of fact_marketing_forecast_input_monthly), so its
    cross-cycle April trajectory is the per-snapshot value of Prod_7312 in
    period 'Apr' of fiscal year FY26.

    Coverage note: D300 was not loaded in the 2026-01-01 snapshot, so the
    Jan cycle has no marketing record for this SKU. Feb, Mar, and Apr cycles
    are all present. Where the Mar-cycle value overlaps fact_marketing_-
    forecast_input_monthly, the values match exactly.
    """
    return q(
        """
        SELECT snapshot_month,
               forecast_dollars_fcst_only AS forecast_value,
               load_batch_id, load_dtm, source_file, source_sheet
          FROM fact_marketing_forecast_raw
         WHERE bu_raw = ?
           AND product_raw = 'Prod_7312'
           AND period_raw = 'Apr'
           AND fiscal_year_raw = 'FY26'
         ORDER BY snapshot_month
        """,
        (PRIMARY_BU,),
    )


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    print("== Actuals + bookings history ==", flush=True)
    actuals = pull_actuals()
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    actuals["bookings"] = pd.to_numeric(actuals["bookings"])
    actuals["month_start"] = pd.to_datetime(actuals["month_start"])
    actuals.to_csv(DATA_DIR / "sanikennels_actuals.csv", index=False)
    print(actuals.to_string(index=False))

    print("\n== Stats Apr-2026 forecast per calendar run-month ==", flush=True)
    stats_apr_per_run = pull_stats_apr_per_run_month()
    stats_apr_per_run["forecast_value"] = pd.to_numeric(stats_apr_per_run["forecast_value"])
    stats_apr_per_run["run_month_start"] = pd.to_datetime(stats_apr_per_run["run_month_start"])
    stats_apr_per_run["load_dtm"] = pd.to_datetime(stats_apr_per_run["load_dtm"])
    stats_apr_per_run.to_csv(DATA_DIR / "sanikennels_stats_apr_per_run_month.csv", index=False)
    print(stats_apr_per_run.to_string(index=False))

    print("\n== Published stats forecast per month ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "sanikennels_published_stats.csv", index=False)
    print(stats_pub.to_string(index=False))

    print("\n== Salesforce pipeline summary features ==", flush=True)
    sf = pull_sf_summary()
    if not sf.empty:
        sf["month_start"] = pd.to_datetime(sf["month_start"])
        for c in ["Sum_Total_Price", "Sum_Quantity", "Open_Opportunities",
                  "New_Opportunities", "Open_Not_Modified_90_Days",
                  "Median_Months_Since_Last_Activity"]:
            if c in sf.columns:
                sf[c] = pd.to_numeric(sf[c], errors="coerce")
    sf.to_csv(DATA_DIR / "sanikennels_sf.csv", index=False)
    print(sf.tail(10).to_string(index=False) if not sf.empty else "(no SF rows)")

    print("\n== Marketing forecast snapshots (fact_marketing_forecast_input_monthly) ==", flush=True)
    mkt = pull_marketing_input_monthly()
    mkt["forecast_value"] = pd.to_numeric(mkt["forecast_value"])
    mkt["forecast_month"] = pd.to_datetime(mkt["forecast_month"])
    mkt["snapshot_month"] = pd.to_datetime(mkt["snapshot_month"])
    mkt["load_dtm"] = pd.to_datetime(mkt["load_dtm"])
    mkt.to_csv(DATA_DIR / "sanikennels_marketing_input.csv", index=False)
    print(mkt[mkt["forecast_value"] > 0].to_string(index=False))

    # Latest marketing snapshot per forecast_month (one published value per
    # target month, matching the dashboard's "latest snapshot wins" rule).
    mkt_latest = (
        mkt.sort_values(["forecast_month", "snapshot_month", "load_dtm"])
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "snapshot_month", "forecast_value"]]
        .rename(columns={"forecast_value": "marketing_qty",
                          "snapshot_month": "mkt_snapshot_month"})
    )
    mkt_latest.to_csv(DATA_DIR / "sanikennels_marketing_latest.csv", index=False)

    # Cross-cycle April-2026 marketing snapshots from fact_marketing_forecast_raw.
    # The input_monthly table only carries the latest snapshot, so it cannot
    # show Feb-vs-Mar cycle revisions; the raw load table can. Sani-Kennels
    # rolls up from a single SKU (Prod_7312), so the cross-cycle April series
    # is the per-snapshot Prod_7312 'Apr' / FY26 value.
    print("\n== Marketing April-2026 cross-cycle snapshots (fact_marketing_forecast_raw, Prod_7312) ==", flush=True)
    mkt_apr_raw = pull_marketing_raw_apr_per_snapshot()
    if not mkt_apr_raw.empty:
        mkt_apr_raw["forecast_value"] = pd.to_numeric(mkt_apr_raw["forecast_value"])
        mkt_apr_raw["snapshot_month"] = pd.to_datetime(mkt_apr_raw["snapshot_month"])
        mkt_apr_raw["load_dtm"] = pd.to_datetime(mkt_apr_raw["load_dtm"])
    mkt_apr_raw.to_csv(DATA_DIR / "sanikennels_marketing_apr_raw_snapshots.csv", index=False)
    print(mkt_apr_raw.to_string(index=False))

    # Compose the renderer-facing series (one row per cycle with non-zero
    # April forecast). Replaces the prior single-snapshot view from
    # fact_marketing_forecast_input_monthly.
    mkt_apr_snaps = (
        mkt_apr_raw[mkt_apr_raw["forecast_value"] > 0]
        [["snapshot_month", "forecast_value", "load_dtm"]]
        .sort_values("snapshot_month")
    )
    mkt_apr_snaps.to_csv(DATA_DIR / "sanikennels_marketing_apr_snapshots.csv", index=False)
    print("\nMarketing April-2026 snapshot evolution (cross-cycle):")
    print(mkt_apr_snaps.to_string(index=False))

    # ---- Canonical actual+stats+marketing series for the trajectory chart ----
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
    canonical.to_csv(DATA_DIR / "sanikennels_canonical.csv", index=False)
    print("\nCanonical Sani-Kennels series (actuals + stats + marketing):")
    print(canonical[["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].to_string(index=False))

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, stats_apr_per_run, mkt_apr_snaps, sf)
    out_html = DIAG_DIR / "sanikennels_d300_investigation.html"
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
               mkt_apr_snaps: pd.DataFrame, sf: pd.DataFrame) -> str:
    can = canonical.copy().sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].copy()
    can_json = jsonify(can_for_chart)

    # ---- KPIs ----
    apr_row = can_for_chart[can_for_chart["month_start"] == APRIL]
    kpi_actual = int(round(float(apr_row.iloc[0]["actuals"]))) if not apr_row.empty else 0

    apr_cycle_row = stats_apr_per_run[stats_apr_per_run["run_month_start"] == APRIL]
    kpi_stats_apr = int(round(float(apr_cycle_row.iloc[0]["forecast_value"]))) if not apr_cycle_row.empty else 0

    # The carryover-into-April stats forecast on the planning sheet: the
    # value reported in the Mar-cycle (one calendar month before April).
    mar_cycle_row = stats_apr_per_run[
        stats_apr_per_run["run_month_start"] == pd.Timestamp("2026-03-01")
    ]
    kpi_stats_mar_carry = (
        int(round(float(mar_cycle_row.iloc[0]["forecast_value"]))) if not mar_cycle_row.empty else 0
    )

    # Marketing's published April value (latest snapshot). With three cycle
    # snapshots on record (Feb, Mar, Apr-2026), the latest is the Apr-cycle
    # value — which held flat to the Mar-cycle (no in-cycle revision).
    mkt_apr_row = mkt_apr_snaps.sort_values("snapshot_month").tail(1)
    kpi_marketing = (
        int(round(float(mkt_apr_row.iloc[0]["forecast_value"]))) if not mkt_apr_row.empty else 0
    )
    mkt_snapshot_label = (
        pd.Timestamp(mkt_apr_row.iloc[0]["snapshot_month"]).strftime("%b %Y")
        if not mkt_apr_row.empty else "n/a"
    )
    n_mkt_snapshots = int(len(mkt_apr_snaps))

    # First marketing cycle on record for Sani-Kennels' April number — used
    # to surface the Feb→Mar revision arc on the headline panel.
    mkt_apr_first = mkt_apr_snaps.sort_values("snapshot_month").head(1)
    kpi_marketing_first = (
        int(round(float(mkt_apr_first.iloc[0]["forecast_value"]))) if not mkt_apr_first.empty else 0
    )
    mkt_first_snapshot_label = (
        pd.Timestamp(mkt_apr_first.iloc[0]["snapshot_month"]).strftime("%b %Y")
        if not mkt_apr_first.empty else "n/a"
    )

    apr_bookings = (
        int(round(float(apr_row.iloc[0]["bookings"]))) if not apr_row.empty else 0
    )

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
        "apr_book_ship_ratio": round(apr_bookings / kpi_actual, 2) if kpi_actual else None,
    }
    kpi_json = json.dumps(kpi)

    # ---- Hero chart: April-2026 stats forecast across the planning cycles +
    # marketing's per-cycle April commitments. Marketing has three snapshots
    # for Sani-Kennels (Feb, Mar, Apr 2026 cycles); the Feb-to-Mar revision
    # is a real cycle event; the Apr cycle held the Mar value (no in-cycle
    # revision). The Jan cycle has no marketing value on record (D300 was not
    # loaded in the Jan-2026 snapshot for any SKU) and renders as a gap. ----
    month_order = ["Jan", "Feb", "Mar", "Apr"]
    stats_by_month = {
        pd.Timestamp(r["run_month_start"]).strftime("%b"): int(round(float(r["forecast_value"])))
        for _, r in stats_apr_per_run.iterrows()
    }
    # Build marketing series across the cycle x-axis. Each marketing snapshot
    # appears on its own cycle and carries forward to the investigation month
    # inclusive (per the marketing snapshot continuity rule).
    mkt_snap_lookup = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): int(round(float(r["forecast_value"])))
        for _, r in mkt_apr_snaps.iterrows()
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

    # ---- Timeline events: one beat per planning cycle. ----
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
    apr_bookings_val = _val_for(can_for_chart, "month_start", "bookings", "2026-04-01")

    mkt_feb = mkt_by_month.get("Feb")
    mkt_mar = mkt_by_month.get("Mar")
    mkt_apr = mkt_by_month.get("Apr")

    def _fmt_money(v):
        if v is None:
            return "n/a"
        if abs(v) >= 1_000_000:
            return f"${v/1_000_000:.2f}M"
        return f"${v/1_000:,.0f}K"

    def _pct_change(new, old):
        if new is None or old is None or not old:
            return None
        return round((new - old) / old * 100, 1)

    feb_to_mar_pct = _pct_change(mkt_mar, mkt_feb)
    feb_to_mar_clause = (
        f" (revised {feb_to_mar_pct:+.1f}% from the Feb-cycle's {_fmt_money(mkt_feb)})"
        if feb_to_mar_pct is not None else ""
    )
    apr_vs_mar_note = (
        "held flat to the Mar-cycle (no in-cycle revision)"
        if (mkt_apr is not None and mkt_mar is not None and mkt_apr == mkt_mar)
        else (
            f"revised to {_fmt_money(mkt_apr)} in-cycle"
            if mkt_apr is not None else "no Apr-cycle snapshot on record"
        )
    )

    events = [
        {
            "month": "2026-01",
            "kind": "stats",
            "label": (
                f"Stats Jan-cycle April forecast = {_fmt_money(stats_jan)} (horizon 4 months). "
                f"Series is ~5 months old at this point. "
                f"(No Jan-cycle marketing snapshot on record — D300 was not included in the Jan-2026 marketing load for any SKU.)"
            ),
        },
        {
            "month": "2026-02",
            "kind": "marketing",
            "label": (
                f"Stats Feb-cycle April forecast = {_fmt_money(stats_feb)}. "
                f"Marketing's first 2026 cycle to forecast April lands at {_fmt_money(mkt_feb)} "
                f"(the earliest cycle in which D300 marketing rows are present). "
                f"Jan actuals close at {_fmt_money(jan_actual)}; Feb at {_fmt_money(feb_actual)} — "
                f"both at or below the recent ramp average."
            ),
        },
        {
            "month": "2026-03",
            "kind": "marketing",
            "inflection": True,
            "label": (
                f"Marketing's Mar-cycle April lands at {_fmt_money(mkt_mar)}{feb_to_mar_clause}. "
                f"Stats Mar-cycle April forecast = {_fmt_money(stats_mar)}. "
                f"March actuals close at {_fmt_money(mar_actual)} — the highest single month on record, "
                f"reinforcing the upward narrative both forecasters had heading into April."
            ),
        },
        {
            "month": "2026-04",
            "kind": "actual",
            "label": (
                f"Stats Apr-cycle April forecast = {_fmt_money(stats_apr)} (model steps down sharply). "
                f"Marketing {apr_vs_mar_note} — April-cycle marketing value is {_fmt_money(mkt_apr)}. "
                f"April actuals land at {_fmt_money(apr_actual_val)} "
                f"(bookings remained strong at {_fmt_money(apr_bookings_val)})."
            ),
        },
    ]
    events_json = json.dumps(events)

    # ---- Salesforce pipeline payload (Jul-2025 onward to match the history
    # chart's window). The pipeline is shared by stats (via SARIMAX
    # regressors) and is a signal marketing has access to as well. ----
    sf_window = sf[(sf["month_start"] >= HISTORY_START) & (sf["month_start"] <= APRIL)] if not sf.empty else sf
    sf_cols = ["month_start", "Open_Opportunities", "New_Opportunities",
               "Sum_Total_Price", "Open_Not_Modified_90_Days"]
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

    # Forward-pipeline view per snapshot. Sani-Kennels actuals are dollars
    # (no unit-level series in fact_actuals_monthly), so the chart uses
    # factored REVENUE (dollars) instead of factored quantity.
    sf_fwd = pull_sf_pipeline_forward()
    pipeline_fwd = []
    if not sf_fwd.empty:
        sf_fwd["snapshot_month"] = pd.to_datetime(sf_fwd["snapshot_month"])
        sf_fwd["close_month"]    = pd.to_datetime(sf_fwd["close_month"])
        sf_fwd["sum_factored_revenue"] = pd.to_numeric(
            sf_fwd["sum_factored_revenue"], errors="coerce").round(0)
        FORWARD_WINDOW = 4
        for snap, grp in sf_fwd.groupby("snapshot_month", sort=True):
            window_end = (snap + pd.DateOffset(months=FORWARD_WINDOW)).replace(day=1)
            in_window = grp[(grp["close_month"] > snap) & (grp["close_month"] <= window_end)]
            in_window = in_window.sort_values("close_month").head(FORWARD_WINDOW)
            pipeline_fwd.append({
                "snapshot_month": snap.strftime("%Y-%m-%d"),
                "points": [
                    {"close_month": r["close_month"].strftime("%Y-%m-%d"),
                     "value": float(r["sum_factored_revenue"] or 0.0)}
                    for _, r in in_window.iterrows()
                ],
            })
    pipeline_fwd_json = json.dumps(pipeline_fwd)

    # Actuals overlay — Sani-Kennels actuals are dollar shipments. 2026 only.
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
<title>Midmark Forecast Investigation - Sani-Kennels D300 - April 2026</title>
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
          <span class="accent">Sani-Kennels &middot; D300 Animal Health &middot; Kennel Runs</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D300 Animal Health</strong></span>
          <span>Product family <strong>Kennel Runs</strong></span>
          <span>Marketing manager <strong>Jose Valdez</strong></span>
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
    <a href="#history">Bookings &amp; shipments</a>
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
        <p>Sani-Kennels closed its first year on the books (first shipment Aug 2025). Both estimators overshot April: marketing's published forecast was <strong>$2.43M</strong>, stats's Apr-cycle forecast was <strong>$801K</strong>, and the realized actual landed at <strong>$588K</strong>. The miss is shared but uneven &mdash; marketing was off by <strong>+313%</strong>, stats by <strong>+36%</strong>. The shared signal pulling both estimators upward was a young SKU on a ramp with a March-26 spike; the divergence between them is that stats published a fresh April value in each of four cycles (Jan, Feb, Mar, Apr) and walked it down by &gt;60%, while marketing's three 2026 cycles to forecast April (Feb, Mar, Apr) revised once Feb&rarr;Mar by &ndash;7.6% and then held flat in Apr. (Jan-2026 has no marketing record because D300 was not included in that month's marketing load for any SKU.)</p>
      </div>
    </div>
  </section>

  <section id="headline">
    <div class="panel accent">
      <h2>Headline - what happened in April 2026</h2>
      <p class="small">Four numbers: April actual revenue, the Apr-cycle stats forecast (latest stats value on the planning sheet), the Mar-cycle stats carryover (what the business saw heading into April), and marketing's published April forecast. All figures are dollars of revenue.</p>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Actual (April $)</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">revenue shipped</span>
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
        <strong>Reframe.</strong> Marketing forecasted April-2026 in three 2026 cycles &mdash; Feb at <strong>$2.63M</strong>, Mar revised to <strong>$2.43M</strong> (&minus;7.6%), Apr held at <strong>$2.43M</strong> (no in-cycle revision). The directional move was correct but small: one &minus;7.6% step across the only cycle that revised. Meanwhile stats walked April from <strong>$2.11M</strong> (Jan cycle) down to <strong>$801K</strong> (Apr cycle) &mdash; a &gt;60% directional correction across four published cycles. Both forecasters ended above the realized actual; marketing because the revision was small relative to the miss, stats despite a large revision in the right direction.
      </div>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why both estimators overshot</h2>
      <p class="small">Three reasons the published forecasts tracked well above April actual. Each beat anchors to the chart or section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>Young SKU on a ramp</h3>
          <p>First shipment landed <strong>Aug-2025</strong>. By the March cycle the model and the marketing team had ~<strong>7 months</strong> of post-launch history &mdash; below the typical floor for stable trend / seasonality fit. Statistical and judgmental forecasters alike default to extrapolating the most recent slope when history is thin, and Aug-2025 through Mar-2026 traced a clear upward ramp.</p>
          <a href="#history" class="beat-link">See the history &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>March spike anchored the upward narrative</h3>
          <p>March-26 actuals came in at <strong>$1.91M</strong> &mdash; the highest single month on record. Marketing entered March with a Feb-cycle April of <strong>$2.63M</strong> and revised it down to <strong>$2.43M</strong> in the Mar cycle &mdash; still projecting acceleration above the March high. The stats Mar-cycle forecast was <strong>$1.80M</strong>, in line with the March high; only the Apr-cycle stats refresh stepped down sharply.</p>
          <a href="#trajectory" class="beat-link">See the trajectory &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>Bookings stayed strong, shipments cratered</h3>
          <p>April bookings landed at <strong>$1.41M</strong> &mdash; in line with the prior four months. April shipments collapsed to <strong>$588K</strong>. A ~2.4&times; bookings-to-shipments gap inside one month is a fulfillment / install-timing event neither the demand model nor a quarterly judgmental snapshot has visibility into from monthly shipment totals alone.</p>
          <a href="#history" class="beat-link">See bookings vs shipments &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="trajectory">
    <div class="panel accent">
      <h2>Q: How did each forecaster move April across the planning cycles?</h2>
      <p class="small">Stats: one published value per forecast cycle (latest run per calendar run-month, matching <code>vw_forecast_upload_monthly</code>) &mdash; four cycles from Jan to Apr. Marketing: three cycle snapshots from <code>fact_marketing_forecast_raw</code> &mdash; Feb-cycle $2.63M, Mar-cycle $2.43M (a &minus;7.6% revision), Apr-cycle $2.43M (held flat, no in-cycle revision). Jan cycle has no marketing record (D300 was not included in the Jan-2026 marketing load for any SKU). The horizontal anchor is the realized April actual ($588K). All values are dollars.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats April-2026 forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing April-2026 forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>April actual</span>
      </div>
      <div class="chart-wrap"><canvas id="chHero"></canvas></div>
      <div class="takeaway">
        <strong>What this chart shows.</strong> Stats moved <strong>down</strong> across cycles ($2.11M &rarr; $1.94M &rarr; $1.80M &rarr; $801K) as fresher actuals entered training; the Apr-cycle step is the largest single-cycle revision on this SKU in 2026. Marketing moved <strong>down once</strong> (Feb $2.63M &rarr; Mar $2.43M, &minus;7.6%) and then held in April &mdash; a directionally correct but small revision relative to where the actual landed. Marketing's series sits above every stats cycle and above the March-26 historical peak. Both lines remain above the realized April actual.
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each cycle land, and what could each forecaster see at the time?</h2>
      <p class="small">One beat per planning cycle. The March cycle is the inflection &mdash; marketing's only revision to its April number happened Feb&rarr;Mar (&minus;7.6%), the Mar-26 actuals spike anchored both forecasters' upward narrative, and stats's Apr-cycle refresh (one cycle later) was the cycle that stepped the forecast meaningfully off the ramp.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="history">
    <div class="panel">
      <h2>Q: What does the underlying history look like?</h2>
      <p class="small">Monthly shipments (line) overlaid with monthly bookings (bars), Jul-2025 through Apr-2026. Shipments ramp from zero to roughly $1.9M between Aug-2025 and Mar-2026 before falling to $588K in April. Bookings lead shipments by 1&ndash;2 months in most cells &mdash; except April, where bookings stayed strong while shipments cratered.</p>
      <div class="chart-wrap tall"><canvas id="chHistory"></canvas></div>
      <div class="warn">
        <strong>Why April matters.</strong> Bookings of $1.41M in April were higher than three of the prior six months. Demand was not the variable that broke &mdash; shipment timing was. Stats forecasts dollar shipments, not bookings; marketing's $2.43M Mar-snapshot bet on continued shipment acceleration. The bookings/shipments divergence is exactly the kind of cross-table signal neither the current single-series stats model nor a quarterly marketing snapshot can pick up.
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What was the Salesforce pipeline saying going into April?</h2>
      <p class="small">Two pipeline signals from <code>fact_salesforce_monthly_summary_raw</code>: open opportunities (cumulative active deals) and new opportunities (newly opened that month). Stats already consumes these as SARIMAX exogenous features and marketing has access to the same data through Salesforce reports. Window: Jul-2025 (launch) through April 2026.</p>
      <h3>Open and new opportunities</h3>
      <div class="chart-wrap"><canvas id="chSf"></canvas></div>

      <h3>Pipeline dollar value</h3>
      <p class="small">Sum_Total_Price across all open opportunities &mdash; a forward-looking demand signal both forecasters can see. A rising number means the funnel is widening; a falling number means deals are closing/dropping faster than new ones arrive.</p>
      <div class="chart-wrap short"><canvas id="chSfPipeline"></canvas></div>

      <h3>Pipeline predictions vs actuals &mdash; did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26, Feb-26, Mar-26, Apr-26 &mdash; faded to vivid). Each bar is the probability-weighted <strong>factored revenue ($)</strong> that snapshot was carrying for that close month. The bold dark markers show <strong>actual shipped dollars</strong>. At any close month with an actual, compare the bars to the marker: if successive bars climb toward the actual = pipeline was a useful lead signal. If they sit way above or below the actual = the pipeline outlook was structurally biased and should be discounted in forecast revisions. Sani-Kennels is dollar-denominated, so both the pipeline bars and the actuals overlay are in $.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <div class="warn">
        <strong>Synthesis.</strong> The pipeline strengthened materially between January and April: Open Opportunities rose from <strong>356</strong> (Jan) to <strong>420</strong> (Apr), New Opportunities jumped from <strong>36</strong> to <strong>84</strong>, and total pipeline value climbed from <strong>$19.9M</strong> to <strong>$24.6M</strong>. That is the signal stats saw via its SARIMAX regressors and marketing saw via Salesforce reports &mdash; both consistent with a rising-demand narrative going into April. The April actual ($588K) diverged from this signal because shipments lagged, not because demand softened.
      </div>
      <div class="recommend">
        <strong>What the per-snapshot pipeline chart adds.</strong> Factored pipeline revenue for the April close month was carried at <strong>$527K (Jan snap)</strong> &rarr; <strong>$735K (Feb)</strong> &rarr; <strong>$773K (Mar)</strong> &mdash; within ~30% of the eventual <strong>$588K</strong> actual at every snapshot, and the closest single signal to truth among the three forecasters. Stats's Apr-cycle step-down to $801K was the same scale (~36% over actual). Marketing's $2.43M sat ~4&times; the Mar-snap factored pipeline reading. <em>A March-cycle marketing anchor against factored pipeline (~$773K) would have cut the April over-shoot by roughly $1.6M.</em> This is the strongest specific case in the report for marketing to weight probability-weighted pipeline more heavily than the gross opp/dollar trajectory when revising forecasts.
      </div>
    </div>
  </section>

  <section id="recs">
    <div class="panel accent">
      <h2>What this investigation recommends</h2>
      <div class="recommend">
        <strong>1. Include D300 in the January marketing load.</strong> Marketing's first 2026 cycle for Sani-Kennels was the Feb cycle &mdash; D300 was not in the Jan-2026 marketing load at all (zero D300 rows in <code>fact_marketing_forecast_raw</code> for the 2026-01-01 snapshot). For a SKU under 12 months old with high month-to-month variance, an additional Jan-cycle reading would have given marketing one more revision opportunity before the March anchor formed and would let stats compare against a longer marketing trajectory. The Feb&rarr;Mar revision (&minus;7.6%) was directionally correct but small &mdash; an extra cycle of marketing input is the cheapest way to test whether earlier signals would have moved the number further.
      </div>
      <div class="recommend">
        <strong>1b. Encourage in-cycle revision when fresh actuals contradict the prior commitment.</strong> April-cycle marketing held flat at $2.43M despite no need to lock &mdash; the April cycle could have revised. Apr actuals were not yet visible, but stats's Apr-cycle step-down to $801K was a leading signal that the upside narrative had cracked. A documented "revise when stats moves &gt;25% between cycles" trigger would have at least flagged the divergence.
      </div>
      <div class="recommend">
        <strong>2. Bias-adjust young-SKU stats forecasts.</strong> Series under 12 months should carry a documented bias correction or shrinkage toward a moving-average level. The April-cycle's $801K was a directional step in the right direction; arriving there one or two cycles earlier would have meant a much smaller carryover gap on the planning sheet.
      </div>
      <div class="recommend">
        <strong>3. Add a bookings-vs-shipments divergence flag.</strong> When monthly bookings exceed shipments by more than ~1.5&times; for one or more months running, flag the SKU for human review of fulfillment / install timing rather than treating the gap as a demand signal. April Sani-Kennels is the canonical case &mdash; bookings $1.41M, shipments $588K, ratio 2.4&times;.
      </div>
      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> One target month does not prove either forecaster is structurally biased on Sani-Kennels. The May actual is not yet closed, and the bookings/shipments gap may unwind in May or June. Treat the recommendations as guardrails for the next 2&ndash;3 cycles, not permanent overrides.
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

  setText('kpiActual', fmtMoney(kpi.actual));
  setText('kpiStatsApr', fmtMoney(kpi.stats_apr));
  setText('kpiStatsMar', fmtMoney(kpi.stats_mar_carry));
  setText('kpiMkt', fmtMoney(kpi.marketing));
  applyDelta('kpiStatsAprDelta', fmtPctText(kpi.stats_apr_pct), deltaClass(kpi.stats_apr_pct));
  applyDelta('kpiStatsMarDelta', fmtPctText(kpi.stats_mar_carry_pct), deltaClass(kpi.stats_mar_carry_pct));
  applyDelta('kpiMktDelta', fmtPctText(kpi.marketing_pct), deltaClass(kpi.marketing_pct));
}})();

/* -------- KEY-FINDING BANNER -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  if (!el || !DATA.hero) return;
  const s = (DATA.hero.stats || []).filter(d => d.value != null);
  const m = (DATA.hero.marketing || []).filter(d => d.value != null);
  const statsFirst = s.length ? Number(s[0].value) : null;
  const statsLast  = s.length ? Number(s[s.length - 1].value) : null;
  const mktFirst   = m.length ? Number(m[0].value) : null;
  const mktLast    = m.length ? Number(m[m.length - 1].value) : null;
  const mktDelta   = (mktLast != null && mktFirst != null) ? (mktLast - mktFirst) : null;
  const actual = Number(DATA.hero.actual);
  const parts = [];
  parts.push('<strong>Key finding.</strong> ');
  if (mktLast != null && actual) {{
    const mktPct = Math.round((mktLast - actual) / actual * 100);
    if (mktFirst != null && mktDelta != null && mktFirst !== mktLast) {{
      const mktRevPct = ((mktLast - mktFirst) / mktFirst * 100).toFixed(1);
      parts.push('Marketing revised April from <strong>' + fmtMoney(mktFirst) + '</strong> down to <strong>' + fmtMoney(mktLast) + '</strong> across cycles (' + (mktRevPct >= 0 ? '+' : '') + mktRevPct + '%), landing ' + (mktPct >= 0 ? '+' : '') + mktPct + '% above actual. ');
    }} else {{
      parts.push('Marketing held April at <strong>' + fmtMoney(mktLast) + '</strong> across cycles, ' + (mktPct >= 0 ? '+' : '') + mktPct + '% above actual. ');
    }}
  }}
  if (statsFirst != null && statsLast != null && actual) {{
    const statsPct = Math.round((statsLast - actual) / actual * 100);
    parts.push('Stats walked April from <strong>' + fmtMoney(statsFirst) + '</strong> (Jan cycle) down to <strong>' + fmtMoney(statsLast) + '</strong> (Apr cycle), ' + (statsPct >= 0 ? '+' : '') + statsPct + '% above actual. ');
  }}
  if (isFinite(actual)) {{
    parts.push('April actuals landed at <strong>' + fmtMoney(actual) + '</strong>.');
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
  const yMin = vals.length ? Math.floor((Math.min.apply(null, vals) - 200000) / 100000) * 100000 : 0;
  const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 200000) / 100000) * 100000 : 3000000;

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
      {{ label: 'April actual (' + fmtMoney(actual) + ')', data: actualLine,
         borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2,
         pointRadius: 0, pointHoverRadius: 0, fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{
            label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : fmtMoney(c.parsed.y))
          }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'April 2026 forecast ($)' }},
              min: yMin, max: yMax,
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => '$' + (v / 1e6).toFixed(1) + 'M' }} }},
        x: {{ title: {{ display: true, text: 'Forecast cycle' }},
              grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }} }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1100, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- HISTORY CHART: monthly shipments + bookings, Jul-2025 onward -------- */
(function renderHistory() {{
  const canvas = document.getElementById('chHistory');
  if (!canvas) return;
  const can = DATA.canonical || [];
  const labels = can.map(r => monthLabel(r.month_start));
  const shipments = can.map(r => r.actuals == null ? null : Number(r.actuals));
  const bookings  = can.map(r => r.bookings == null ? null : Number(r.bookings));

  new Chart(canvas, {{
    type: 'bar',
    data: {{ labels: labels, datasets: [
      {{ type: 'bar', label: 'Bookings ($)', data: bookings,
         backgroundColor: 'rgba(89,203,232,.55)', borderColor: COLOR.lightBlue, borderWidth: 0,
         borderRadius: 4, order: 2, barPercentage: .75, categoryPercentage: .8 }},
      {{ type: 'line', label: 'Shipments / actual revenue ($)', data: shipments,
         borderColor: COLOR.blue, backgroundColor: 'rgba(35,97,146,.08)',
         borderWidth: 3, pointRadius: 5, pointHoverRadius: 8,
         tension: 0.35, order: 1,
         pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0,
         fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10 }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + fmtMoney(c.parsed.y) }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: '$ per month' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => '$' + (v / 1e6).toFixed(1) + 'M' }} }},
        x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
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
           borderWidth: 3, pointRadius: 4, pointHoverRadius: 7, tension: 0.35,
           pointBackgroundColor: COLOR.blue, pointBorderColor: 'transparent', pointBorderWidth: 0 }},
        {{ label: 'New Opportunities (per month)', data: newOpps,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.08)',
           borderWidth: 3, pointRadius: 4, pointHoverRadius: 7, tension: 0.35,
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
           borderWidth: 3, pointRadius: 4, pointHoverRadius: 7, tension: 0.35,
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
                ticks: {{ callback: v => '$' + (v / 1e6).toFixed(0) + 'M' }} }},
          x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 14 }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }}
      }}
    }});
  }}
}})();

/* -------- PIPELINE PREDICTIONS vs ACTUALS ($-denominated for Sani-Kennels) --
   X-axis = close month. Per close month, grouped bars colored by snapshot
   date (faded to vivid, oldest -> newest). Bars = factored REVENUE ($) the
   snapshot was carrying for that close month. Actuals overlaid as bold dark
   diamonds connected by a thin line. */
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
      if (j >= 0) data[j] = p.value;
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
    label: 'Actual shipments ($)',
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
            (c.parsed.y == null ? '-' : fmtMoney(c.parsed.y)) }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: '$ (factored pipeline / actual shipped)' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => '$' + (v / 1e6).toFixed(1) + 'M' }},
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
footer.innerHTML = '<div>Sources: fact_actuals_monthly, fact_forecast_monthly (recommended_model=1, dedup latest-per-run_month), vw_forecast_upload_monthly, fact_marketing_forecast_input_monthly (Forecasts_raw_data.xlsx). All amounts in dollars.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
