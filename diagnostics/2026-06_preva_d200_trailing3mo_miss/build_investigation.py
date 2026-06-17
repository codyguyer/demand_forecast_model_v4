"""
Preva D200 Mar-May 2026 trailing-three-month cumulative forecast-miss investigation.

Companion to the single-month 2026-04_preva_d200 report. Where that report
explained one month (April), this one reviews the whole Mar-Apr-May 2026
trailing quarter and the fact that Preva carried one of the largest CUMULATIVE
stats-model under-forecasts in the trailing-3-month revenue-miss ranking. The
spine is a MUTUAL UNDER-SHOOT, repeated: across Mar-May 2026 both the stats
model and marketing committed forecasts well below realized Preva demand, each
target month set in its own final cycle, even as the Salesforce opportunity
count flagged the spring acceleration.

Pulls actuals (units) + bookings ($), per-target-month committed stats and
marketing forecasts, the marketing snapshot ladder, and the Salesforce pipeline
signals from the frozen SQL Server copy of Forecast_Database. Writes
intermediate CSVs to ./data/ and renders
./preva_d200_trailing3mo_investigation.html with Midmark-branded Chart.js
visuals.

Run from the v4 repo root:
    python diagnostics/2026-06_preva_d200_trailing3mo_miss/build_investigation.py

Notes
-----
- Preva actuals are denominated in UNITS (the stats model forecasts units and
  the marketing planning sheet quantity is units). Bookings in
  fact_actuals_monthly are dollars; they appear as secondary context on the
  history chart. The forecast-vs-actual comparison throughout is units, with a
  dollar conversion (Standard Price $3,781.51, the same price the trailing-3mo
  revenue workbook uses) reported alongside the cumulative KPI quartet.
- Preva is NOT a Med Table, so there is no portfolio head-to-head panel here.
  The comparison is the Preva stats-vs-marketing-vs-actual story, the same
  structure the single-month Preva report uses, widened to the trailing window.
- Marketing forecasts for Preva live in the standard
  vw_marketing_forecast_monthly_2026_history view chain under raw product code
  'PROD_21200' (same path the single-month Preva report uses). PREVA is distinct
  from PREVA PLUS; the product_code / raw-code / group_key filters keep them
  separate.
- Per the forecast-surface dedup rule, the committed stats forecast shown for
  each target month = the latest published run whose run_month is on or before
  that target month (matching vw_forecast_upload_monthly). The reader sees one
  value per target month.
- Salesforce factored-pipeline QUANTITY covers only a small slice of Preva's
  shipped volume (most units ship transactionally, outside named opps), so the
  per-snapshot factored-volume chart reads near-zero against the actual marker.
  That low coverage is itself a finding: the usable pipeline signal for this SKU
  is opportunity COUNT momentum (chSf), not factored volume.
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
SF_GROUP_KEY = "Preva"         # fact_salesforce_*_raw group_key (distinct from 'Preva Plus')

# Investigation window: the three consecutive target months Mar-Apr-May 2026 (the
# trailing-three-month revenue-miss window). The whole report is parameterized
# off these constants instead of a single APRIL anchor, so the cumulative-quarter
# view and the per-target-month "last cycle that could set this month" treatments
# fall out of one source of truth.
WINDOW_START = pd.Timestamp("2026-03-01")           # first target month
WINDOW_END = pd.Timestamp("2026-05-01")             # last target month (May landed)
INVESTIGATION_MONTHS = [pd.Timestamp("2026-03-01"),
                        pd.Timestamp("2026-04-01"),
                        pd.Timestamp("2026-05-01")]
# Cohort-constant month for any horizon / lead-time chart. May is the freshest
# target and carries the longest snapshot ladder, so holding it constant keeps
# any lead-time read apples-to-apples (see SKILL cohort rule).
FOCAL_MONTH = pd.Timestamp("2026-05-01")
ACTUALS_UPPER_BOUND = pd.Timestamp("2026-05-01")

# Preva is a long-lived imaging SKU; two-plus years of history shows the seasonal
# shape, the winter-2025/26 shipment trough, and the spring-2026 surge.
HISTORY_START = pd.Timestamp("2024-01-01")

# Standard Price used to convert Preva's unit forecasts to revenue, matching the
# trailing-3-month revenue-accuracy workbook (BU + product_code price match).
STANDARD_PRICE = 3781.509808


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
           AND month_start <= ?
         ORDER BY month_start
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT, HISTORY_START.date(), ACTUALS_UPPER_BOUND.date()),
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
           AND forecast_month <= ?
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, WINDOW_END.date()),
    )


def pull_stats_committed_for_month(forecast_month: pd.Timestamp) -> float | None:
    """Stats' committed forecast for one target month.

    The committed value = the latest published run whose run_month is on or
    before the target month (the value standing on the planning sheet by the
    time that month locked), de-duplicated to MAX(load_dtm) within the latest
    eligible run_month. This mirrors vw_forecast_upload_monthly's "latest run
    per run_month" semantics; the reader sees exactly one published stats value
    per target month and never learns mid-month re-runs exist.
    """
    fm = forecast_month.strftime("%Y-%m-%d")
    df = q(
        """
        WITH with_bucket AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm,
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
             AND f.forecast_month = ?
             AND f.recommended_model = 1
             AND TRY_CONVERT(date,
                   STUFF(STUFF(SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8), 5, 0, N'-'), 8, 0, N'-')
                 ) IS NOT NULL
        ),
        eligible AS (
          SELECT * FROM with_bucket WHERE run_month_start <= ?
        ),
        ranked AS (
          SELECT *,
                 ROW_NUMBER() OVER (ORDER BY run_month_start DESC, load_dtm DESC) AS rn
            FROM eligible
        )
        SELECT forecast_value, run_month_start
          FROM ranked
         WHERE rn = 1
        """,
        (PRIMARY_PRODUCT, PRIMARY_BU, fm, fm),
    )
    if df.empty:
        return None
    return float(df.iloc[0]["forecast_value"])


def pull_marketing_history_2026() -> pd.DataFrame:
    """Marketing snapshot history for Preva (PROD_21200).

    Standard view chain. Returns every snapshot's view of every 2026
    forecast_month, so the renderer can build the latest-per-month series, the
    per-target-month committed value, and the cross-cycle snapshot ladders.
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
    # Current OSC Product Name first, then by Product Code. The group_key filter
    # keeps Preva separate from the 'Preva Plus' / 'Preva Sensor' group_keys.
    # Window extended through May 2026 (the trailing-window FOCAL_MONTH).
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
        (PRIMARY_BU, SF_GROUP_KEY),
    )


# ---------------------------------------------------------------------------
# CUMULATIVE (Mar-May) SERIES
# ---------------------------------------------------------------------------

def build_quarterly(actuals: pd.DataFrame, stats_pub: pd.DataFrame,
                    mkt_hist: pd.DataFrame) -> dict:
    """Preva cumulative Mar-May series + per-target-month committed forecasts.

    For each target month:
      actual    = fact_actuals_monthly units for that month
      stats     = committed stats forecast (latest run_month <= month)
      marketing = committed marketing forecast (latest snapshot <= month)

    Returns:
      monthly      one row per target month with both forecasts + signed errors
      cum          cumulative actual / stats / marketing + misses, WAPE, signed
                   bias (units and dollars), and months-under-forecast counts
      trajectories per-target-month marketing snapshot ladder (continuity-correct,
                   snapshot_month <= month) for the small-multiples chart
    """
    act = actuals.copy()
    act["month_start"] = pd.to_datetime(act["month_start"])
    act_by_month = {pd.Timestamp(r["month_start"]): float(r["actuals"])
                    for _, r in act.iterrows()}

    mkt = mkt_hist.copy()
    mkt["forecast_month"] = pd.to_datetime(mkt["forecast_month"])
    mkt["snapshot_month"] = pd.to_datetime(mkt["snapshot_month"])
    mkt["forecast_quantity"] = pd.to_numeric(mkt["forecast_quantity"])

    def _committed_mkt(fm: pd.Timestamp) -> float | None:
        eligible = mkt[(mkt["forecast_month"] == fm) & (mkt["snapshot_month"] <= fm)]
        if eligible.empty:
            return None
        latest = eligible.sort_values("snapshot_month").iloc[-1]
        return float(latest["forecast_quantity"])

    def _dir(v):
        if v is None or pd.isna(v):
            return "none"
        return "over" if v > 0 else ("under" if v < 0 else "flat")

    monthly = []
    for fm in INVESTIGATION_MONTHS:
        actual = act_by_month.get(fm)
        stats = pull_stats_committed_for_month(fm)
        mkt_v = _committed_mkt(fm)
        stats_err = (stats - actual) if (stats is not None and actual is not None) else None
        mkt_err = (mkt_v - actual) if (mkt_v is not None and actual is not None) else None
        monthly.append({
            "month": fm.strftime("%Y-%m-%d"),
            "actual": None if actual is None else int(round(actual)),
            "stats": None if stats is None else int(round(stats)),
            "marketing": None if mkt_v is None else int(round(mkt_v)),
            "stats_raw": stats,
            "mkt_raw": mkt_v,
            "actual_raw": actual,
            "stats_err": None if stats_err is None else int(round(stats_err)),
            "mkt_err": None if mkt_err is None else int(round(mkt_err)),
            "stats_dir": _dir(stats_err),
            "mkt_dir": _dir(mkt_err),
        })

    full = [m for m in monthly
            if m["actual_raw"] is not None and m["stats_raw"] is not None and m["mkt_raw"] is not None]
    sum_actual = sum(m["actual_raw"] for m in full)
    sum_stats = sum(m["stats_raw"] for m in full)
    sum_mkt = sum(m["mkt_raw"] for m in full)
    stats_abs = sum(abs(m["stats_raw"] - m["actual_raw"]) for m in full)
    mkt_abs = sum(abs(m["mkt_raw"] - m["actual_raw"]) for m in full)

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
        # Dollar conversion (units * Standard Price) for the revenue-miss framing.
        "actual_dollars": int(round(sum_actual * STANDARD_PRICE)),
        "stats_dollars": int(round(sum_stats * STANDARD_PRICE)),
        "marketing_dollars": int(round(sum_mkt * STANDARD_PRICE)),
        "stats_miss_dollars": int(round((sum_stats - sum_actual) * STANDARD_PRICE)),
        "mkt_miss_dollars": int(round((sum_mkt - sum_actual) * STANDARD_PRICE)),
        "stats_months_under": int(sum(1 for m in monthly if m["stats_dir"] == "under")),
        "mkt_months_under": int(sum(1 for m in monthly if m["mkt_dir"] == "under")),
        "stats_months_over": int(sum(1 for m in monthly if m["stats_dir"] == "over")),
        "mkt_months_over": int(sum(1 for m in monthly if m["mkt_dir"] == "over")),
        "n_months": int(len(monthly)),
        "standard_price": round(STANDARD_PRICE, 2),
    }

    # Per-target-month marketing snapshot ladder (continuity-correct: keep all
    # snapshots through the target month inclusive). Powers the small-multiples
    # chart. Stats is one committed value per target month (no mid-cycle ladder
    # surfaced to the reader), drawn as the flat reference on each panel.
    trajectories = {}
    for fm in INVESTIGATION_MONTHS:
        sub = mkt[(mkt["forecast_month"] == fm) & (mkt["snapshot_month"] <= fm)].copy()
        sub = sub.sort_values("snapshot_month")
        pts = [{"snap": pd.Timestamp(r["snapshot_month"]).strftime("%b"),
                "mkt": int(round(float(r["forecast_quantity"])))}
               for _, r in sub.iterrows()]
        stats_v = pull_stats_committed_for_month(fm)
        actual_v = act_by_month.get(fm)
        trajectories[fm.strftime("%Y-%m-%d")] = {
            "label": fm.strftime("%b %Y"),
            "actual": None if actual_v is None else int(round(actual_v)),
            "stats": None if stats_v is None else int(round(stats_v)),
            "snapshots": pts,
        }

    pd.DataFrame([{k: v for k, v in m.items() if not k.endswith("_raw")}
                  for m in monthly]).to_csv(DATA_DIR / "preva_quarterly_monthly.csv", index=False)
    print("\nPreva quarterly Mar-May series:")
    for m in monthly:
        print(f"  {m['month']}: actual={m['actual']} stats={m['stats']} ({m['stats_dir']}) "
              f"marketing={m['marketing']} ({m['mkt_dir']})")
    print(f"  cumulative: actual={cum['actual']} stats={cum['stats']} ({cum['stats_signed_pct']}%, "
          f"WAPE {cum['stats_wape_pct']}%) marketing={cum['marketing']} ({cum['mkt_signed_pct']}%, "
          f"WAPE {cum['mkt_wape_pct']}%); stats_miss={cum['stats_miss']}u "
          f"(${cum['stats_miss_dollars']:,}) mkt_miss={cum['mkt_miss']}u (${cum['mkt_miss_dollars']:,})")
    print(f"  months under forecast: stats {cum['stats_months_under']}/{cum['n_months']}, "
          f"marketing {cum['mkt_months_under']}/{cum['n_months']}")

    return {"monthly": [{k: v for k, v in m.items() if not k.endswith("_raw")} for m in monthly],
            "cum": cum, "trajectories": trajectories}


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

    # Latest marketing snapshot per forecast_month (for the canonical history
    # series chart; one published value per target month).
    mkt_latest = (
        mkt_hist.sort_values(["forecast_month", "snapshot_month", "load_dtm"])
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "snapshot_month", "forecast_quantity"]]
        .rename(columns={"forecast_quantity": "marketing_qty",
                         "snapshot_month": "mkt_snapshot_month"})
    )
    mkt_latest.to_csv(DATA_DIR / "preva_marketing_latest.csv", index=False)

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
    print(canonical[canonical["month_start"] >= pd.Timestamp("2025-10-01")]
          [["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].to_string(index=False))

    # ---- Cumulative Mar-May series (single source of truth for the headline) ----
    quarterly = build_quarterly(actuals, stats_pub, mkt_hist)

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, sf, quarterly)
    out_html = DIAG_DIR / "preva_d200_trailing3mo_investigation.html"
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


def build_html(canonical: pd.DataFrame, sf: pd.DataFrame, quarterly: dict) -> str:
    can = canonical.copy().sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].copy()
    can_json = jsonify(can_for_chart)

    # ---- Headline KPI quartet: Preva CUMULATIVE Mar-May. Both estimators ran
    # cold; the consistency (months-under) is the headline, not any single
    # month. ----
    c = quarterly["cum"]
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
        "stats_miss_dollars": c["stats_miss_dollars"],
        "mkt_miss_dollars": c["mkt_miss_dollars"],
        "actual_dollars": c["actual_dollars"],
        "stats_dollars": c["stats_dollars"],
        "marketing_dollars": c["marketing_dollars"],
        "stats_months_under": c["stats_months_under"],
        "mkt_months_under": c["mkt_months_under"],
        "n_months": c["n_months"],
        "standard_price": c["standard_price"],
    }
    kpi_json = json.dumps(kpi)

    quarterly_json = json.dumps(quarterly, default=str)

    # ---- Timeline events: one beat per target month Mar->May. Each month was
    # set in its own final cycle, and each final cycle repeated the under-shoot.
    # No single inflection — the repetition is the point. Cadence rule: name
    # cycles by month, never an intra-month date. ----
    prior_name = {"2026-03-01": "February", "2026-04-01": "March", "2026-05-01": "April"}
    events = []
    for m in quarterly["monthly"]:
        iso = m["month"]
        ts = pd.Timestamp(iso)
        mname = ts.strftime("%B")
        prior = prior_name.get(iso, (ts - pd.DateOffset(months=1)).strftime("%B"))
        actual = m["actual"]; stats = m["stats"]; mkt = m["marketing"]
        se = m["stats_err"]; me = m["mkt_err"]
        if me is not None and se is not None:
            if me < 0 and se < 0:
                summ = "both ran under"
            elif me > 0 and se > 0:
                summ = "both ran over"
            else:
                summ = "split direction"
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
        # Color the beat by the dominant under-shoot (stats node when stats was
        # furthest under; marketing node when marketing was furthest under).
        if se is not None and me is not None:
            kind = "stats" if se < me else "marketing"
        else:
            kind = "actual"
        # The May beat is the inflection: demand cooled to 327 yet marketing
        # actually RAISED its May number to 342 (the lone over-shoot), so the
        # under-shoot story has a tail worth flagging.
        inflection = (iso == FOCAL_MONTH.strftime("%Y-%m-%d"))
        events.append({
            "month": ts.strftime("%Y-%m"),
            "kind": kind,
            "inflection": inflection,
            "label": "; ".join(bits) + ".",
        })
    events_json = json.dumps(events)

    # ---- Salesforce pipeline payload (history-chart window). ----
    sf_window = sf[(sf["month_start"] >= HISTORY_START) & (sf["month_start"] <= WINDOW_END)] if not sf.empty else sf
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
    # uses factored QUANTITY. Factored pipeline quantity covers only a small
    # slice of Preva's shipped volume, so these bars read far below the actual
    # marker — an intentional, honest finding rather than a data error.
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
        quarterly_json=quarterly_json,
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
<title>Midmark Forecast Investigation - Preva D200 - Mar-May 2026 trailing</title>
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

  .cum-grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 22px; margin-top: 8px; }}
  .cum-col h3 {{ color: var(--navy); font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 1.4px; margin: 16px 0 6px; }}
  @media (max-width: 900px) {{ .cum-grid {{ grid-template-columns: 1fr; }} }}

  .traj-grid {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; margin-top: 12px; }}
  .traj-cell {{ background: #FAFCFD; border: 1px solid var(--line); border-radius: 12px; padding: 12px 14px; }}
  .traj-cell h4 {{ margin: 2px 0 4px; color: var(--navy); font-size: 12px; font-weight: 700; text-transform: uppercase; letter-spacing: 1.2px; }}
  @media (max-width: 1100px) {{ .traj-grid {{ grid-template-columns: 1fr; }} }}

  table.data-table {{ width: 100%; border-collapse: collapse; margin: 18px 0 4px; font-size: 13px; }}
  table.data-table th, table.data-table td {{ padding: 9px 12px; text-align: left; border-bottom: 1px solid var(--line); }}
  table.data-table th {{ color: var(--navy); font-weight: 700; text-transform: uppercase; letter-spacing: .8px; font-size: 11px; background: #FAFCFD; }}
  table.data-table td.num, table.data-table th.num {{ text-align: right; font-variant-numeric: tabular-nums; }}
  table.data-table tbody tr:hover {{ background: rgba(79,182,224,.05); }}
  table.data-table td.bad {{ color: var(--coral); font-weight: 700; }}
  table.data-table td.warn {{ color: var(--orange); font-weight: 700; }}
  table.data-table tfoot td {{ border-top: 2px solid var(--line); font-weight: 700; color: var(--navy); }}
  table.data-table tfoot tr.total-row td {{ background: rgba(14,42,71,.04); }}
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
        <h1>Trailing-quarter forecast investigation
          <span class="accent">Preva &middot; D200 Dental &middot; Intraoral Imaging &middot; Mar&ndash;May 2026</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D200 Dental</strong></span>
          <span>Product family <strong>Imaging</strong></span>
          <span>Window <strong>Mar&ndash;May 2026 (trailing 3 months)</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> Trailing 3-month miss &middot; cumulative</div>
    </div>
  </header>

  <nav>
    <a href="#bigpicture">Big picture</a>
    <a href="#headline">Headline</a>
    <a href="#why">Why</a>
    <a href="#cumulative">Cumulative</a>
    <a href="#trajectory">Per-month trajectory</a>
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
        <p>Across the trailing three months &mdash; <strong>March, April, and May 2026</strong> &mdash; Preva shipped <strong>1,319 units</strong>, and <em>both</em> forecasters were under it for the quarter. Stats's committed forecasts summed to <strong>995 units</strong> (&minus;25% of actual, a <strong>&minus;$1.2M</strong> revenue shortfall at the &dollar;3,782 standard price); marketing's committed forecasts summed to <strong>967 units</strong> (&minus;27%, &minus;$1.3M). This is the same shared <em>under</em>-shoot the single-month April report flagged, now shown to be a quarter-long pattern: stats under-forecast all three months, marketing under-forecast two of three. The trailing-3-month revenue-miss ranking surfaced Preva on the strength of this cumulative gap &mdash; the largest stats-model under-forecast on the list. The signal that demand was running hot (March shipments hit a record 513 and Salesforce new opportunities spiked to 36) was visible the whole time; both forecasters stayed parked near the winter-trough level a cycle too long.</p>
      </div>
    </div>
  </section>

  <section id="headline">
    <div class="panel accent">
      <h2>Headline - the trailing quarter (Mar-May 2026)</h2>
      <p class="small">Four numbers for the cumulative window: total actual units shipped, the cumulative committed stats forecast, the cumulative committed marketing forecast, and the consistency count (how many of the three months each forecaster landed under actual). Each KPI shows the cumulative dollar revenue miss in its delta. Unit forecasts are converted at the &dollar;3,782 standard price (the same conversion the trailing-3-month revenue workbook uses).</p>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Actual (Mar-May units)</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" id="kpiActualDelta" style="background:#F1F5F9;color:var(--mm-blue);"></span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats cumulative</div>
          <div class="kpi-value" id="kpiStats"></div>
          <span class="kpi-delta" id="kpiStatsDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Marketing cumulative</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">Months under forecast</div>
          <div class="kpi-value" id="kpiConsistency"></div>
          <span class="kpi-delta warn" id="kpiConsistencyDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>Reframe.</strong> The story is not one bad month &mdash; it is a trailing quarter of under-forecasting on both sides. Stats committed <strong>319</strong> for March, <strong>355</strong> for April, and <strong>321</strong> for May against actuals of <strong>513 / 479 / 327</strong> &mdash; under in all three. Marketing committed <strong>318</strong>, <strong>306</strong>, and <strong>342</strong> &mdash; under in March and April, and the lone over-shoot in May (when demand finally cooled to 327, marketing had just raised May to 342). Summed across the window, both forecasters left roughly <strong>$1.2&ndash;1.3M</strong> of Preva revenue potential unaccounted for. The miss was not a bad signal &mdash; it was a slow, repeated response to a good one.
      </div>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why both estimators under-shot the quarter</h2>
      <p class="small">Three reasons the published forecasts tracked below actual for two-plus months running. Each beat anchors to the chart or section that proves it.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>Anchored to the winter trough</h3>
          <p>Shipped units fell <strong>477 &rarr; 315 &rarr; 74</strong> from November-2025 to January-2026, and the January print of <strong>74 units</strong> was the lowest in the series. That trough sat in the trailing level right as both forecasters set their spring numbers, dragging March, April, and May down into the <strong>306&ndash;355</strong> band. But January bookings stayed strong at <strong>$1.3M</strong> &mdash; the drop was shipment timing, not demand.</p>
          <a href="#history" class="beat-link">See shipments vs bookings &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>The spring surge outran both, twice</h3>
          <p>Orders that built through the winter shipped out: <strong>Feb 346 &rarr; Mar 513 &rarr; Apr 479</strong>. March was the highest single month on record and April held near it, yet neither forecaster's committed number for either month moved above <strong>~355</strong>. The under-shoot repeated month after month &mdash; stats was under in all three, marketing in two of three. The forecasts lagged the turn by at least a cycle each time.</p>
          <a href="#cumulative" class="beat-link">See the cumulative gap &rarr;</a>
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

  <section id="cumulative">
    <div class="panel accent">
      <h2>Q: How big was the cumulative miss, and how did it accumulate?</h2>
      <p class="small">Left: cumulative running total of actual units vs each forecaster's committed forecast, March through May &mdash; the gap between the actual line and each forecaster line is the revenue miss building up. Right: per-month committed forecast vs actual, with signed unit error. All values are units; the cumulative dollar miss is reported in the KPI cards above.</p>
      <div class="cum-grid">
        <div class="cum-col">
          <h3>Cumulative running total (units)</h3>
          <div class="chart-wrap"><canvas id="chCumRun"></canvas></div>
        </div>
        <div class="cum-col">
          <h3>Per-month committed forecast vs actual</h3>
          <div class="chart-wrap"><canvas id="chMonthly"></canvas></div>
        </div>
      </div>
      <table class="data-table" id="monthlyTable">
        <thead>
          <tr><th>Target month</th><th class="num">Actual</th><th class="num">Stats</th><th class="num">Stats err</th><th class="num">Marketing</th><th class="num">Mkt err</th></tr>
        </thead>
        <tbody></tbody>
        <tfoot></tfoot>
      </table>
      <div class="takeaway">
        <strong>What the cumulative view shows.</strong> The actual line pulls away from both forecaster lines at March and never lets them catch up &mdash; by the end of May the cumulative gap is <strong>324 units</strong> for stats and <strong>352 units</strong> for marketing, or roughly <strong>$1.2M</strong> and <strong>$1.3M</strong> of revenue potential at the standard price. Stats's deficit grew every single month; marketing's grew in March and April, then narrowed slightly in May when its lone over-shoot partly offset the earlier under-shoots. The trailing-3-month revenue ranking flagged Preva precisely because this gap is cumulative, not a one-month blip.
      </div>
    </div>
  </section>

  <section id="trajectory">
    <div class="panel accent">
      <h2>Q: How did each forecaster set each month across its planning cycles?</h2>
      <p class="small">One small panel per target month. Each panel walks marketing's snapshot ladder for that month from the earliest cycle through the target-month cycle inclusive (the target-month point is the carryover restatement of the prior cycle's commitment, since the month locks at the close of the prior cycle). Stats's committed value for that month and the realized actual are drawn as horizontal references. Across all three months, both forecaster references sit below the actual anchor &mdash; except May, where demand cooled below marketing's raised number. All values are units.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing snapshot ladder</span>
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats committed</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actual</span>
      </div>
      <div class="traj-grid" id="trajGrid"></div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each month lock, and what could each forecaster see at the time?</h2>
      <p class="small">One beat per target month. Each month was set in its own final cycle, and each final cycle repeated the under-shoot &mdash; there is no single inflection, the repetition is the point. The May beat is flagged because demand finally cooled to 327 while marketing had just raised its May number, the lone over-shoot of the window.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="history">
    <div class="panel">
      <h2>Q: What does the underlying history look like?</h2>
      <p class="small">Monthly shipped units (line, left axis) overlaid with monthly bookings dollars (bars, right axis), Jan-2024 through May-2026. Preva runs a seasonal pattern with a pronounced winter-2025/26 shipment trough (the 74-unit January print) and a sharp spring-2026 recovery to 513 (March) and 479 (April) before easing to 327 (May). Bookings stayed strong through the trough &mdash; the January dip was units shipped, not orders taken.</p>
      <div class="chart-wrap tall"><canvas id="chHistory"></canvas></div>
      <div class="warn">
        <strong>Why the trough was misleading.</strong> January shipped only 74 units but booked <strong>$1.3M</strong> &mdash; among the stronger booking months on record. Demand was not the variable that dipped; shipment timing was. Both forecasters set their spring numbers off the depressed shipment print and missed that the orders behind it would ship out across February, March, and April &mdash; which is exactly what happened (346, 513, 479).
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What was the Salesforce pipeline saying across the quarter?</h2>
      <p class="small">Two pipeline signals from <code>fact_salesforce_monthly_summary_raw</code>: open opportunities (cumulative active deals) and new opportunities (newly opened that month). Stats consumes these as SARIMAX exogenous features and marketing has access to the same data through Salesforce reports. Window: Jan-2024 through May 2026.</p>
      <h3>Open and new opportunities</h3>
      <div class="chart-wrap"><canvas id="chSf"></canvas></div>

      <h3>Open pipeline value</h3>
      <p class="small">Sum_Total_Price across all open opportunities &mdash; a forward-looking demand signal both forecasters can see. It bottomed with the winter trough (~$1.84M in Jan-Feb) and rebounded above $2.2M by April, consistent with the shipment recovery, before easing back toward $2.1M in May.</p>
      <div class="chart-wrap short"><canvas id="chSfPipeline"></canvas></div>

      <h3>Pipeline predictions vs actuals &mdash; can the factored pipeline anchor a Preva forecast?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26 through May-26 &mdash; faded to vivid). Each bar is the probability-weighted <strong>factored quantity (units)</strong> that snapshot was carrying for that close month. The bold dark markers show <strong>actual units shipped</strong>. For Preva the bars sit far below the actual markers at every close month &mdash; the factored pipeline carries only ~10&ndash;15 units for months that ship 300&ndash;500. That is not a data error: most Preva units ship transactionally (reorders, dealer stock, configured systems) and never appear as a named, probability-weighted Salesforce opportunity. <strong>The takeaway is that factored pipeline volume cannot anchor a Preva forecast</strong> &mdash; the usable Salesforce signal for this SKU is the opportunity-count momentum in the chart above, not factored volume.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <div class="warn">
        <strong>Synthesis.</strong> This is a strengthening-pipeline / strengthening-actual case for most of the window &mdash; the cleanest kind for assigning the miss. Open opportunities climbed <strong>78 &rarr; 107 &rarr; 112</strong> from February to April, new opportunities spiked to <strong>36</strong> in March (vs 3&ndash;5 typical), and open pipeline value rebounded from ~$1.84M to ~$2.2M. Every one of those signals pointed up, and March/April actuals confirmed it (513, 479). Both forecasters had access to the same leading data; the March-April miss is one of <em>responsiveness</em>, not signal. By May the pipeline eased (new opps back to 7, value off its peak) and demand cooled to 327 &mdash; the one month the leading signal and the softer actual agreed, and the month marketing's raised number over-shot.
      </div>
      <div class="recommend">
        <strong>What the per-snapshot pipeline chart adds &mdash; and a caution.</strong> Unlike big-ticket SKUs where factored pipeline tracks shipments closely, Preva's factored pipeline quantity is structurally low-coverage (a single-digit-to-low-teens unit count against months that ship 300&ndash;500). A forecaster who leaned on factored pipeline <em>volume</em> for Preva would chronically under-forecast &mdash; which is part of what happened across this quarter. The correct lever for this SKU is the opportunity-count signal: a March new-opportunity count of 36 against a 3&ndash;5 baseline is a 7&times; jump that should pull the near-term forecast up, regardless of how few of those opps carry a factored quantity.
      </div>
    </div>
  </section>

  <section id="recs">
    <div class="panel accent">
      <h2>What this investigation recommends</h2>
      <div class="recommend">
        <strong>1. Add a trend-break / re-acceleration flag.</strong> When two consecutive months print materially above the live forecast (February at 346 and March at 513 both landed well above the 306&ndash;319 numbers on the sheet), the SKU should be flagged for human review before the next cycle locks. Preva's March-April is the canonical case: by the time each cycle closed, fresh actuals had already invalidated the standing forecast, and the number barely moved.
      </div>
      <div class="recommend">
        <strong>2. Use opportunity-count momentum, not factored volume, as the Preva pipeline lever.</strong> The factored pipeline carries only ~10&ndash;15 units for months that ship 300&ndash;500, so it is useless as a volume anchor for this SKU. The new-opportunity count is the usable signal: the March spike to 36 (from a 3&ndash;5 baseline) preceded the strongest two-month shipment run on record. A documented &ldquo;new-opps &gt; 3&times; trailing baseline&rdquo; trigger would have raised a flag in March.
      </div>
      <div class="recommend">
        <strong>3. Encourage marketing in-cycle revision when fresh actuals contradict the commitment.</strong> Marketing set March at 318 and April at 306 in their final cycles even though the immediately preceding actuals had already printed above those numbers. A &ldquo;revise when the latest actual exceeds the committed forecast by &gt;15%&rdquo; guideline would have forced a second look heading into both months. (May shows the mirror risk: marketing raised May to 342 just as demand cooled to 327, so the guideline must read both directions.)
      </div>
      <div class="recommend">
        <strong>4. Investigate the January shipment trough as a calendar/fulfillment artifact.</strong> January shipped 74 units against $1.3M of bookings &mdash; a shipments-to-bookings disconnect that points to install scheduling or quarter-boundary fulfillment, not a demand drop. Tagging that month as an outlier in the trailing level would keep it from dragging the whole spring quarter of forecasts down.
      </div>
      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> A single trailing quarter does not prove either forecaster is structurally biased <em>downward</em> on Preva &mdash; this SKU is genuinely volatile (a 74-unit January sits between a 315 and a 346, and May already over-shot). Treat the recommendations as guardrails for the next 2&ndash;3 cycles, not permanent overrides.
      </div>
    </div>
  </section>

</div>

<script>
const DATA = {{
  canonical: {can_json},
  kpi: {kpi_json},
  quarterly: {quarterly_json},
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
function monthLong(d) {{
  const dt = new Date(d);
  return dt.toLocaleString('en-US', {{ month: 'long', year: 'numeric', timeZone: 'UTC' }});
}}
function fmtInt(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  return Math.round(Number(v)).toLocaleString();
}}
function fmtSignedInt(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  const n = Math.round(Number(v));
  return (n > 0 ? '+' : '') + n.toLocaleString();
}}
function fmtMoney(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  const n = Number(v);
  if (Math.abs(n) >= 1e6) return '$' + (n / 1e6).toFixed(1) + 'M';
  return '$' + Math.round(n / 1000).toLocaleString() + 'K';
}}
function fmtSignedMoney(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  const n = Number(v);
  const sign = n >= 0 ? '+' : '−';
  const a = Math.abs(n);
  if (a >= 1e6) return sign + '$' + (a / 1e6).toFixed(1) + 'M';
  return sign + '$' + Math.round(a / 1000).toLocaleString() + 'K';
}}

/* -------- KPI POPULATOR (run BEFORE count-up observer attaches) -------- */
(function populateKpis() {{
  const kpi = DATA.kpi;
  if (!kpi) return;
  function setText(id, v) {{
    const el = document.getElementById(id);
    if (el && v != null) el.textContent = v;
  }}
  function applyDelta(id, text, cls) {{
    const el = document.getElementById(id);
    if (!el) return;
    if (text != null) el.textContent = text;
    if (cls) el.classList.add(cls);
  }}
  // signed % is whole-number on the deltas (precision is not the signal here);
  // the dollar miss carries one decimal at $M scale per the numeric rules.
  function pctText(v) {{
    const n = Number(v);
    if (!isFinite(n)) return '';
    const dir = n >= 0 ? 'over' : 'under';
    return (n >= 0 ? '+' : '') + Math.round(n) + '% ' + dir;
  }}
  function deltaClass(v) {{
    const a = Math.abs(Number(v));
    if (!isFinite(a)) return '';
    if (a < 15) return 'good';
    if (a < 40) return 'warn';
    return 'bad';
  }}

  setText('kpiActual', fmtInt(kpi.actual));
  applyDelta('kpiActualDelta', fmtMoney(kpi.actual_dollars) + ' revenue potential', null);
  setText('kpiStats', fmtInt(kpi.stats));
  applyDelta('kpiStatsDelta', pctText(kpi.stats_pct) + ' · ' + fmtSignedMoney(kpi.stats_miss_dollars), deltaClass(kpi.stats_pct));
  setText('kpiMkt', fmtInt(kpi.marketing));
  applyDelta('kpiMktDelta', pctText(kpi.marketing_pct) + ' · ' + fmtSignedMoney(kpi.mkt_miss_dollars), deltaClass(kpi.marketing_pct));
  setText('kpiConsistency', kpi.stats_months_under + ' / ' + kpi.n_months);
  applyDelta('kpiConsistencyDelta', 'stats under; marketing ' + kpi.mkt_months_under + '/' + kpi.n_months + ' under', null);
}})();

/* -------- KEY-FINDING BANNER -------- */
(function populateKeyFinding() {{
  const el = document.getElementById('keyFinding');
  if (!el || !DATA.kpi) return;
  const k = DATA.kpi;
  const parts = [];
  parts.push('<strong>Key finding.</strong> ');
  parts.push('Over the trailing quarter (Mar&ndash;May 2026), Preva shipped <strong>' + fmtInt(k.actual) +
    '</strong> units &mdash; and both forecasters were under it. ');
  parts.push('Stats committed <strong>' + fmtInt(k.stats) + '</strong> units cumulatively (' + Math.round(k.stats_pct) +
    '% of actual, ' + fmtSignedMoney(k.stats_miss_dollars) + '), marketing <strong>' + fmtInt(k.marketing) +
    '</strong> (' + Math.round(k.marketing_pct) + '%, ' + fmtSignedMoney(k.mkt_miss_dollars) + '). ');
  parts.push('Stats landed under in all <strong>' + k.stats_months_under + ' of ' + k.n_months +
    '</strong> months; marketing in ' + k.mkt_months_under + ' of ' + k.n_months +
    '. The miss was a slow, repeated response to a leading signal that was up the whole time.');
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

/* -------- CUMULATIVE RUNNING-TOTAL CHART (units) -------- */
(function renderCumRun() {{
  const canvas = document.getElementById('chCumRun');
  if (!canvas || !DATA.quarterly) return;
  const m = DATA.quarterly.monthly || [];
  const labels = m.map(r => monthLong(r.month));
  let a = 0, s = 0, k = 0;
  const cumA = [], cumS = [], cumM = [];
  m.forEach(r => {{
    if (r.actual != null) a += Number(r.actual);
    if (r.stats != null) s += Number(r.stats);
    if (r.marketing != null) k += Number(r.marketing);
    cumA.push(a); cumS.push(s); cumM.push(k);
  }});
  new Chart(canvas, {{
    type: 'line',
    data: {{ labels: labels, datasets: [
      {{ label: 'Cumulative actual', data: cumA,
         borderColor: COLOR.blue, backgroundColor: 'rgba(14,42,71,.06)',
         borderWidth: 3, pointRadius: 5, pointHoverRadius: 9, tension: 0.25,
         pointBackgroundColor: COLOR.blue, fill: false }},
      {{ label: 'Cumulative stats', data: cumS,
         borderColor: COLOR.lightBlue, backgroundColor: 'rgba(79,182,224,.10)',
         borderWidth: 3, pointRadius: 5, pointHoverRadius: 9, tension: 0.25,
         pointBackgroundColor: COLOR.lightBlue, fill: false }},
      {{ label: 'Cumulative marketing', data: cumM,
         borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
         borderWidth: 3, pointRadius: 5, pointHoverRadius: 9, tension: 0.25,
         pointBackgroundColor: COLOR.orange, fill: false }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + fmtInt(c.parsed.y) + ' units' }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'Cumulative units' }}, beginAtZero: true,
              grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v).toLocaleString() }} }},
        x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }} }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1100, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- PER-MONTH FORECAST vs ACTUAL (grouped bars) -------- */
(function renderMonthly() {{
  const canvas = document.getElementById('chMonthly');
  if (!canvas || !DATA.quarterly) return;
  const m = DATA.quarterly.monthly || [];
  const labels = m.map(r => monthLong(r.month));
  const actual = m.map(r => r.actual == null ? null : Number(r.actual));
  const stats  = m.map(r => r.stats == null ? null : Number(r.stats));
  const mkt    = m.map(r => r.marketing == null ? null : Number(r.marketing));
  new Chart(canvas, {{
    type: 'bar',
    data: {{ labels: labels, datasets: [
      {{ label: 'Actual', data: actual, backgroundColor: 'rgba(14,42,71,.85)', borderRadius: 4, categoryPercentage: .7, barPercentage: .9 }},
      {{ label: 'Stats', data: stats, backgroundColor: 'rgba(79,182,224,.85)', borderRadius: 4, categoryPercentage: .7, barPercentage: .9 }},
      {{ label: 'Marketing', data: mkt, backgroundColor: 'rgba(255,130,0,.85)', borderRadius: 4, categoryPercentage: .7, barPercentage: .9 }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: true, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 10, font: {{ size: 11 }} }} }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + fmtInt(c.parsed.y) + ' units' }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'Units' }}, beginAtZero: true,
              grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
        x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }} }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- PER-MONTH TABLE -------- */
(function renderMonthlyTable() {{
  const tbl = document.getElementById('monthlyTable');
  if (!tbl || !DATA.quarterly) return;
  const m = DATA.quarterly.monthly || [];
  const tbody = tbl.querySelector('tbody');
  const tfoot = tbl.querySelector('tfoot');
  function errCell(v) {{
    if (v == null) return '<td class="num">&ndash;</td>';
    const cls = Number(v) < 0 ? 'bad' : (Number(v) > 0 ? 'warn' : '');
    return '<td class="num ' + cls + '">' + fmtSignedInt(v) + '</td>';
  }}
  tbody.innerHTML = m.map(r =>
    '<tr><td>' + monthLong(r.month) + '</td>' +
    '<td class="num">' + fmtInt(r.actual) + '</td>' +
    '<td class="num">' + fmtInt(r.stats) + '</td>' +
    errCell(r.stats_err) +
    '<td class="num">' + fmtInt(r.marketing) + '</td>' +
    errCell(r.mkt_err) + '</tr>'
  ).join('');
  const k = DATA.kpi;
  tfoot.innerHTML = '<tr class="total-row"><td>Mar&ndash;May total</td>' +
    '<td class="num">' + fmtInt(k.actual) + '</td>' +
    '<td class="num">' + fmtInt(k.stats) + '</td>' +
    '<td class="num bad">' + fmtSignedInt(k.stats_miss) + '</td>' +
    '<td class="num">' + fmtInt(k.marketing) + '</td>' +
    '<td class="num bad">' + fmtSignedInt(k.mkt_miss) + '</td></tr>';
}})();

/* -------- PER-MONTH TRAJECTORY SMALL MULTIPLES -------- */
(function renderTrajectories() {{
  const grid = document.getElementById('trajGrid');
  if (!grid || !DATA.quarterly) return;
  const traj = DATA.quarterly.trajectories || {{}};
  const keys = Object.keys(traj).sort();
  keys.forEach((key, idx) => {{
    const t = traj[key];
    const wrap = document.createElement('div');
    wrap.className = 'traj-cell';
    wrap.innerHTML = '<h4>' + t.label + '</h4><div class="chart-wrap" style="height:230px;"><canvas id="chTraj' + idx + '"></canvas></div>';
    grid.appendChild(wrap);
  }});
  keys.forEach((key, idx) => {{
    const t = traj[key];
    const canvas = document.getElementById('chTraj' + idx);
    if (!canvas) return;
    const snaps = t.snapshots || [];
    const labels = snaps.map(p => p.snap + ' cycle');
    const mktData = snaps.map(p => p.mkt == null ? null : Number(p.mkt));
    const statsLine = snaps.map(_ => t.stats == null ? null : Number(t.stats));
    const actualLine = snaps.map(_ => t.actual == null ? null : Number(t.actual));
    new Chart(canvas, {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Marketing', data: mktData,
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
           borderWidth: 3, pointRadius: 5, pointHoverRadius: 8, tension: 0.3,
           pointBackgroundColor: COLOR.orange, fill: false, spanGaps: true }},
        {{ label: 'Stats committed', data: statsLine,
           borderColor: COLOR.lightBlue, borderDash: [5, 3], borderWidth: 2,
           pointRadius: 0, pointHoverRadius: 0, fill: false }},
        {{ label: 'Actual', data: actualLine,
           borderColor: COLOR.blue, borderDash: [6, 4], borderWidth: 2,
           pointRadius: 0, pointHoverRadius: 0, fill: false }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: idx === 0, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 9, font: {{ size: 10 }} }} }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : fmtInt(c.parsed.y)) }}
          }})
        }},
        scales: {{
          y: {{ title: {{ display: true, text: 'Units' }}, grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => Math.round(v) }} }},
          x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 10 }} }} }}
        }},
        interaction: {{ mode: 'index', intersect: false }},
        animation: {{ duration: 900, easing: 'easeOutQuart' }}
      }}
    }});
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
footer.innerHTML = '<div>Sources: fact_actuals_monthly (units + bookings $), fact_forecast_monthly (recommended_model=1, committed = latest run_month &le; target month), vw_forecast_upload_monthly, vw_marketing_forecast_monthly_2026_history (PROD_21200, committed = latest snapshot &le; target month), fact_salesforce_monthly_summary_raw + fact_salesforce_pipeline_snapshot_raw (group_key Preva). Trailing window Mar&ndash;May 2026. Forecast vs actual in units; dollars at $3,782 standard price.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
