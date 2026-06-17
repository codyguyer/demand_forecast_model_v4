"""
Stainless Steel Kennels D300 May 2026 forecast-miss investigation.

Pulls actuals + bookings, the stats May-cycle trajectory, the published
per-month stats series, the May-cycle published forecast curve, publish-time
candidate-model rankings, the marketing May snapshot history, and Salesforce
pipeline signals from the forecast database (Azure PostgreSQL ODS.sbfb_data via
demand_forecast.sql.db.connect). Writes intermediate CSVs to ./data/ and
renders ./ss_kennels_d300_investigation.html with Midmark-branded Chart.js
visuals.

Run from the v4 repo root:
    python diagnostics/2026-05_ss_kennels_d300/build_investigation.py

Notes
-----
- Stainless Steel Kennels actuals and bookings are denominated in DOLLARS
  (Units='dollars' on the accuracy report; no unit-level series exists).
- product_code casing is inconsistent across tables: dim_product carries
  'Stainless Steel Kennels' (title case) while fact_actuals_monthly /
  fact_forecast_monthly carry 'STAINLESS STEEL KENNELS' (caps). All pulls
  match case-insensitively via UPPER(product_code).
- Marketing forecasts roll up from a single raw code (PROD_7309, confirmed
  via fact_forecast_input_monthly.raw_product_code) and the cross-cycle May
  history comes from vw_marketing_forecast_monthly_2026_history.
- Per the forecast-surface dedup rule, the published stats forecast for each
  cycle = the latest run within that calendar run-month (matching
  vw_forecast_upload_monthly). The reader sees one value per cycle.
- fact_model_rankings rows are publish-time candidate-evaluation logs written
  when the May cycle ran; they are part of the published-forecast pipeline,
  not post-hoc diagnostics, and are therefore allowed on the HTML.
- All SQL is READ-ONLY. T-SQL constructs from the prior diagnostics scripts
  (JSON_VALUE, TRY_CAST, DATEFROMPARTS, STUFF) are ported to PostgreSQL here
  (jsonb ->>, ::casts guarded by regex CASEs, date_trunc, substring).
"""
from __future__ import annotations

import json
import sys
import warnings
from datetime import datetime
from pathlib import Path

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

sys.path.insert(0, str(REPO_ROOT / "src"))
from demand_forecast.sql.db import connect  # noqa: E402

# Case-insensitive product matching: pulls compare UPPER(product_code) to this.
PRIMARY_PRODUCT_UPPER = "STAINLESS STEEL KENNELS"
PRIMARY_PRODUCT_DISPLAY = "Stainless Steel Kennels"
# Salesforce summary table stores the title-case group_key.
PRIMARY_SF_GROUP_KEY = "Stainless Steel Kennels"
PRIMARY_BU = "D300"
MAY = pd.Timestamp("2026-05-01")
# First bookings landed Jul-2024; first shipment Aug-2024. Start the history
# window at the launch month so the full (short) life of the SKU is visible.
HISTORY_START = pd.Timestamp("2024-07-01")
# Marketing raw rollup code for this SKU (verified via
# fact_forecast_input_monthly.raw_product_code for product_code
# 'STAINLESS STEEL KENNELS', bu_code 'D300').
MARKETING_RAW_CODE = "PROD_7309"

LEADERBOARD_CSV = (
    REPO_ROOT / "diagnostics" / "2026-05_may_revenue_miss_leaderboard"
    / "data" / "may_revenue_miss_leaderboard.csv"
)


def q(sql: str, params: tuple | None = None) -> pd.DataFrame:
    """Read-only query helper over the backend-switchable connection.

    connect() resolves .local/sql_connection.json (backend=postgres) and the
    cursor wrapper auto-rewrites ?->%s and strips dbo. prefixes.
    """
    with connect() as c:
        cur = c.cursor()
        cur.execute(sql, *(params or ()))
        cols = [d[0] for d in cur.description]
        rows = cur.fetchall()
        cur.close()
    return pd.DataFrame.from_records(rows, columns=cols)


# ---------------------------------------------------------------------------
# DATA PULLS
# ---------------------------------------------------------------------------

def pull_actuals() -> pd.DataFrame:
    return q(
        """
        SELECT product_code, bu_code, month_start, actuals, bookings
          FROM dbo.fact_actuals_monthly
         WHERE bu_code = ?
           AND UPPER(product_code) = ?
           AND month_start >= ?
           AND month_start <= '2026-05-01'
         ORDER BY month_start
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT_UPPER, HISTORY_START.date()),
    )


def pull_stats_may_per_run_month() -> pd.DataFrame:
    """One stats May-2026 forecast per calendar run-month (latest run wins).

    Mirrors the run_month bucketing logic of vw_forecast_upload_monthly:
    extracts the YYYYMMDD substring of run_id (with RUN_ prefix handling),
    drops rows whose run_id date does not parse, partitions by
    run_month_start, and picks the latest load_dtm. The reader of the
    investigation sees one published stats value per forecast cycle.

    PostgreSQL port of the T-SQL STUFF/TRY_CONVERT machinery: the regex CASE
    guards to_date() so non-date run_ids fall out as NULL buckets.
    """
    return q(
        """
        WITH with_bucket AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm, f.horizon_months_ahead,
                 f.training_end, f.model_type,
                 CASE WHEN substring(
                        CASE WHEN left(f.run_id, 4) = 'RUN_' THEN substring(f.run_id FROM 5) ELSE f.run_id END
                        FROM 1 FOR 8) ~ '^[0-9]+$'
                      THEN date_trunc('month', to_date(substring(
                             CASE WHEN left(f.run_id, 4) = 'RUN_' THEN substring(f.run_id FROM 5) ELSE f.run_id END
                             FROM 1 FOR 8), 'YYYYMMDD'))::date
                 END AS run_month_start
            FROM dbo.fact_forecast_monthly f
           WHERE UPPER(f.product_code) = ?
             AND f.bu_code = ?
             AND f.forecast_month = '2026-05-01'
             AND f.recommended_model = TRUE
        ),
        ranked AS (
          SELECT *,
                 ROW_NUMBER() OVER (PARTITION BY run_month_start ORDER BY load_dtm DESC) AS rn
            FROM with_bucket
           WHERE run_month_start IS NOT NULL
        )
        SELECT run_month_start, forecast_value, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM ranked
         WHERE rn = 1
         ORDER BY run_month_start
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational stats forecast per forecast_month (one row per month)."""
    return q(
        """
        SELECT forecast_month, run_id, forecast_value AS stats_published,
               horizon_months_ahead, training_end, load_dtm
          FROM dbo.vw_forecast_upload_monthly
         WHERE forecast_version = 'current'
           AND UPPER(product_code) = ?
           AND bu_code = ?
           AND forecast_month <= '2026-05-01'
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU),
    )


def pull_may_cycle_curve(run_id: str) -> pd.DataFrame:
    """The May cycle's full published forecast curve across target months.

    This is the live published forecast (latest run), used to show the shape
    of the curve the business received: an isolated May spike against flat
    neighbors, with a twin spike at Feb-2027.
    """
    return q(
        """
        SELECT forecast_month, forecast_value, model_type, horizon_months_ahead
          FROM dbo.fact_forecast_monthly
         WHERE UPPER(product_code) = ?
           AND bu_code = ?
           AND run_id = ?
           AND recommended_model = TRUE
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU, run_id),
    )


def pull_model_rankings(run_id: str) -> pd.DataFrame:
    """Publish-time candidate-model evaluation logged when the cycle ran."""
    return q(
        """
        SELECT run_id, model, model_type, test_mae, wape, bias,
               candidate, rank_by_test_mae
          FROM dbo.fact_model_rankings
         WHERE UPPER(product_code) = ?
           AND bu_code = ?
           AND run_id = ?
         ORDER BY rank_by_test_mae
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU, run_id),
    )


def pull_marketing_may_snapshots() -> pd.DataFrame:
    """Cross-cycle May-2026 marketing snapshots (PROD_7309).

    vw_marketing_forecast_monthly_2026_history carries every snapshot cycle.
    D300 was not included in the Jan-2026 marketing load for any SKU, so the
    earliest cycle on record is Feb-2026. The May-cycle row is the carryover
    restatement of the April-cycle commitment (marketing cannot revise May
    after the April cycle closes) and is kept per the snapshot-continuity
    convention. Dedup: latest load_dtm per snapshot_month.
    """
    df = q(
        """
        SELECT snapshot_month, forecast_month, forecast_dollars, load_dtm
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND UPPER(product_code_raw) = ?
           AND forecast_month = '2026-05-01'
         ORDER BY snapshot_month, load_dtm
        """,
        (PRIMARY_BU, MARKETING_RAW_CODE),
    )
    if df.empty:
        return df
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"])
    df["load_dtm"] = pd.to_datetime(df["load_dtm"])
    df["forecast_dollars"] = pd.to_numeric(df["forecast_dollars"])
    df = df.sort_values(["snapshot_month", "load_dtm"]).drop_duplicates(
        "snapshot_month", keep="last")
    # Snapshot-continuity rule: keep all cycles through the investigation
    # month INCLUSIVE (the May-cycle carryover restatement stays in).
    df = df[df["snapshot_month"] <= MAY]
    return df.reset_index(drop=True)


def pull_marketing_latest_per_month() -> pd.DataFrame:
    """Latest marketing snapshot per 2026 forecast_month (PROD_7309)."""
    df = q(
        """
        SELECT snapshot_month, forecast_month, forecast_dollars, load_dtm
          FROM dbo.vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND UPPER(product_code_raw) = ?
           AND forecast_month BETWEEN '2026-01-01' AND '2026-05-01'
         ORDER BY forecast_month, snapshot_month, load_dtm
        """,
        (PRIMARY_BU, MARKETING_RAW_CODE),
    )
    if df.empty:
        return df
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"])
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["forecast_dollars"] = pd.to_numeric(df["forecast_dollars"])
    latest = (
        df.sort_values(["forecast_month", "snapshot_month", "load_dtm"])
        .drop_duplicates("forecast_month", keep="last")
        [["forecast_month", "snapshot_month", "forecast_dollars"]]
        .rename(columns={"forecast_dollars": "marketing_qty",
                         "snapshot_month": "mkt_snapshot_month"})
    )
    return latest.reset_index(drop=True)


def pull_sf_summary() -> pd.DataFrame:
    """Salesforce monthly pipeline summary for the SKU's group_key."""
    return q(
        """
        SELECT month_value AS month_start,
               (row_payload_json::jsonb ->> 'Open_Opportunities') AS open_opps,
               (row_payload_json::jsonb ->> 'New_Opportunities')  AS new_opps,
               (row_payload_json::jsonb ->> 'Sum_Total_Price')    AS sum_total_price
          FROM dbo.fact_salesforce_monthly_summary_raw
         WHERE bu_code = ? AND group_key = ?
           AND month_value >= ?
           AND month_value <= '2026-05-01'
         ORDER BY month_value
        """,
        (PRIMARY_BU, PRIMARY_SF_GROUP_KEY, HISTORY_START.date()),
    )


def pull_sf_pipeline_forward() -> pd.DataFrame:
    # Forward-pipeline view per (snapshot, close month). Pulls both factored
    # quantity and factored revenue; Stainless Steel Kennels actuals are
    # dollars, so the chart uses factored REVENUE.
    #
    # Group-key resolution mirrors build_stage_4_7_monthly_totals: each raw
    # row maps to its group_key via fact_sf_product_reference_raw, matching
    # by Current OSC Product Name first, then by Product Code. SS Kennels'
    # pipeline rows are stored under 'Stainless Steel Kennels - All Models'
    # (and many rows carry a NULL top-level product_code with only the OSC
    # name populated), so the JOIN-based resolution is required — a direct
    # product_code filter would silently drop rows.
    #
    # PostgreSQL port: JSON_VALUE -> jsonb ->>, TRY_CAST(date/float) ->
    # NULLIF(..., '')::cast, stage leading digit guarded by a regex CASE,
    # DATEFROMPARTS -> date_trunc.
    return q(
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
                NULLIF(p.row_payload_json::jsonb ->> 'Close Date', '')::date AS close_date,
                NULLIF(p.row_payload_json::jsonb ->> 'Factored Quantity', '')::float AS factored_qty,
                NULLIF(p.row_payload_json::jsonb ->> 'Factored Revenue', '')::float AS factored_rev,
                CASE WHEN SUBSTRING(p.row_payload_json::jsonb ->> 'Stage', 1, 1) ~ '[0-9]'
                     THEN SUBSTRING(p.row_payload_json::jsonb ->> 'Stage', 1, 1)::int END AS stage_num,
                UPPER(p.row_payload_json::jsonb ->> 'Current OSC Product Name') AS osc_name_upper
              FROM dbo.fact_salesforce_pipeline_snapshot_raw p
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
            date_trunc('month', close_date)::date AS close_month,
            SUM(factored_qty) AS sum_factored_quantity,
            SUM(factored_rev) AS sum_factored_revenue,
            COUNT(*)          AS opp_count
          FROM keyed
         WHERE close_date IS NOT NULL
           AND stage_num BETWEEN 4 AND 7
           AND close_date >= snapshot_month
           AND group_key = ?
         GROUP BY snapshot_month, date_trunc('month', close_date)
         ORDER BY snapshot_month, close_month
        """,
        (PRIMARY_BU, PRIMARY_SF_GROUP_KEY),
    )


def load_leaderboard() -> pd.DataFrame:
    lb = pd.read_csv(LEADERBOARD_CSV)
    for c in ["rev_actual", "rev_stats", "rev_marketing",
              "stats_rev_err", "marketing_rev_err",
              "stats_abs_rev_err", "marketing_abs_rev_err",
              "combined_abs_rev_err"]:
        lb[c] = pd.to_numeric(lb[c], errors="coerce")
    return lb


# ---------------------------------------------------------------------------
# FORMAT HELPERS (Python-side mirrors of the JS fmtMoney rule)
# ---------------------------------------------------------------------------

def fmt_money(v) -> str:
    """>$1M renders as $X.XM; otherwise comma-separated whole dollars."""
    if v is None or pd.isna(v):
        return "n/a"
    v = float(v)
    sign = "-" if v < 0 else ""
    a = abs(v)
    if a >= 1_000_000:
        return f"{sign}${a/1_000_000:.1f}M"
    return f"{sign}${a:,.0f}"


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    print("== Actuals + bookings history ==", flush=True)
    actuals = pull_actuals()
    if actuals.empty:
        raise SystemExit("pull_actuals returned 0 rows — check product_code/bu filters")
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    actuals["bookings"] = pd.to_numeric(actuals["bookings"])
    actuals["month_start"] = pd.to_datetime(actuals["month_start"])
    actuals.to_csv(DATA_DIR / "ss_kennels_actuals.csv", index=False)
    print(actuals.to_string(index=False))

    print("\n== Stats May-2026 forecast per calendar run-month ==", flush=True)
    stats_may_per_run = pull_stats_may_per_run_month()
    if stats_may_per_run.empty:
        raise SystemExit("pull_stats_may_per_run_month returned 0 rows")
    stats_may_per_run["forecast_value"] = pd.to_numeric(stats_may_per_run["forecast_value"])
    stats_may_per_run["run_month_start"] = pd.to_datetime(stats_may_per_run["run_month_start"])
    stats_may_per_run["load_dtm"] = pd.to_datetime(stats_may_per_run["load_dtm"])
    stats_may_per_run.to_csv(DATA_DIR / "ss_kennels_stats_may_per_run_month.csv", index=False)
    print(stats_may_per_run.to_string(index=False))

    print("\n== Published stats forecast per month ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    if stats_pub.empty:
        raise SystemExit("pull_published_stats_per_month returned 0 rows")
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "ss_kennels_published_stats.csv", index=False)
    print(stats_pub.to_string(index=False))

    # The May-cycle run is the run that published the May value.
    may_cycle_row = stats_may_per_run[stats_may_per_run["run_month_start"] == MAY]
    if may_cycle_row.empty:
        raise SystemExit("no May-cycle run found in stats_may_per_run")
    may_run_id = str(may_cycle_row.iloc[0]["run_id"])

    print(f"\n== May-cycle published curve ({may_run_id}) ==", flush=True)
    may_curve = pull_may_cycle_curve(may_run_id)
    if may_curve.empty:
        raise SystemExit("pull_may_cycle_curve returned 0 rows")
    may_curve["forecast_value"] = pd.to_numeric(may_curve["forecast_value"])
    may_curve["forecast_month"] = pd.to_datetime(may_curve["forecast_month"])
    may_curve.to_csv(DATA_DIR / "ss_kennels_may_cycle_curve.csv", index=False)
    print(may_curve.to_string(index=False))

    print("\n== Publish-time candidate-model rankings (May cycle) ==", flush=True)
    rankings = pull_model_rankings(may_run_id)
    if rankings.empty:
        raise SystemExit("pull_model_rankings returned 0 rows")
    for c in ["test_mae", "wape", "bias"]:
        rankings[c] = pd.to_numeric(rankings[c])
    rankings.to_csv(DATA_DIR / "ss_kennels_model_rankings_may.csv", index=False)
    print(rankings.to_string(index=False))

    print("\n== Marketing May-2026 cross-cycle snapshots ==", flush=True)
    mkt_may_snaps = pull_marketing_may_snapshots()
    if mkt_may_snaps.empty:
        raise SystemExit("pull_marketing_may_snapshots returned 0 rows")
    mkt_may_snaps.to_csv(DATA_DIR / "ss_kennels_marketing_may_snapshots.csv", index=False)
    print(mkt_may_snaps.to_string(index=False))

    print("\n== Marketing latest snapshot per forecast_month ==", flush=True)
    mkt_latest = pull_marketing_latest_per_month()
    if mkt_latest.empty:
        raise SystemExit("pull_marketing_latest_per_month returned 0 rows")
    mkt_latest.to_csv(DATA_DIR / "ss_kennels_marketing_latest_per_month.csv", index=False)
    print(mkt_latest.to_string(index=False))

    print("\n== Salesforce pipeline summary ==", flush=True)
    sf = pull_sf_summary()
    if sf.empty:
        raise SystemExit("pull_sf_summary returned 0 rows")
    sf["month_start"] = pd.to_datetime(sf["month_start"])
    for c in ["open_opps", "new_opps", "sum_total_price"]:
        sf[c] = pd.to_numeric(sf[c], errors="coerce")
    sf.to_csv(DATA_DIR / "ss_kennels_sf_summary.csv", index=False)
    print(sf.tail(8).to_string(index=False))

    print("\n== Salesforce forward pipeline (snapshot x close month) ==", flush=True)
    sf_fwd = pull_sf_pipeline_forward()
    if sf_fwd.empty:
        raise SystemExit("pull_sf_pipeline_forward returned 0 rows — JOIN failed?")
    sf_fwd["snapshot_month"] = pd.to_datetime(sf_fwd["snapshot_month"])
    sf_fwd["close_month"] = pd.to_datetime(sf_fwd["close_month"])
    sf_fwd["sum_factored_revenue"] = pd.to_numeric(sf_fwd["sum_factored_revenue"], errors="coerce")
    sf_fwd.to_csv(DATA_DIR / "ss_kennels_sf_pipeline_forward.csv", index=False)
    print(sf_fwd.head(20).to_string(index=False))

    print("\n== May revenue-miss leaderboard (shared sibling data) ==", flush=True)
    lb = load_leaderboard()
    top10 = lb.sort_values("rank_combined").head(10).copy()
    # Stats-only rank for the primary SKU within the full leaderboard.
    lb_sorted = lb.sort_values("stats_abs_rev_err", ascending=False).reset_index(drop=True)
    stats_rank = int(lb_sorted.index[
        lb_sorted["Product"].str.upper() == PRIMARY_PRODUCT_UPPER][0]) + 1
    primary_lb = lb[lb["Product"].str.upper() == PRIMARY_PRODUCT_UPPER].iloc[0]
    print(f"  combined rank #{int(primary_lb['rank_combined'])}, stats-only rank #{stats_rank}")
    top10.to_csv(DATA_DIR / "ss_kennels_leaderboard_top10.csv", index=False)

    # ---- Canonical actual+stats+marketing series ----
    canonical = actuals.copy()
    canonical = canonical.merge(
        stats_pub[["forecast_month", "stats_published"]].rename(
            columns={"forecast_month": "month_start", "stats_published": "stats_qty"}
        ),
        on="month_start", how="left",
    )
    canonical = canonical.merge(
        mkt_latest.rename(columns={"forecast_month": "month_start"}),
        on="month_start", how="left",
    )
    canonical.to_csv(DATA_DIR / "ss_kennels_canonical.csv", index=False)
    print("\nCanonical series (actuals + bookings + stats + marketing):")
    print(canonical[["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]]
          .to_string(index=False))

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, stats_may_per_run, may_curve, rankings,
                      mkt_may_snaps, sf, sf_fwd, top10, stats_rank)
    out_html = DIAG_DIR / "ss_kennels_d300_investigation.html"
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


def build_html(canonical: pd.DataFrame, stats_may_per_run: pd.DataFrame,
               may_curve: pd.DataFrame, rankings: pd.DataFrame,
               mkt_may_snaps: pd.DataFrame, sf: pd.DataFrame,
               sf_fwd: pd.DataFrame, top10: pd.DataFrame,
               stats_rank: int) -> str:
    can = canonical.copy().sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "bookings", "stats_qty", "marketing_qty"]].copy()
    can_json = jsonify(can_for_chart)

    # ---- KPIs ----
    may_row = can_for_chart[can_for_chart["month_start"] == MAY]
    kpi_actual = float(may_row.iloc[0]["actuals"]) if not may_row.empty else 0.0

    may_cycle = stats_may_per_run[stats_may_per_run["run_month_start"] == MAY]
    kpi_stats_may = float(may_cycle.iloc[0]["forecast_value"]) if not may_cycle.empty else 0.0

    apr_cycle = stats_may_per_run[
        stats_may_per_run["run_month_start"] == pd.Timestamp("2026-04-01")]
    kpi_stats_apr_carry = float(apr_cycle.iloc[0]["forecast_value"]) if not apr_cycle.empty else 0.0

    # Marketing's published May value = the May-cycle snapshot (the carryover
    # restatement of the April-cycle commitment; matches the planning sheet).
    mkt_last = mkt_may_snaps.sort_values("snapshot_month").tail(1)
    kpi_marketing = float(mkt_last.iloc[0]["forecast_dollars"]) if not mkt_last.empty else 0.0

    may_bookings_row = can_for_chart[can_for_chart["month_start"] == MAY]
    may_bookings = (float(may_bookings_row.iloc[0]["bookings"])
                    if not may_bookings_row.empty else 0.0)

    def _pct(n, d):
        return round((n - d) / d * 100, 1) if d else 0.0

    kpi = {
        "actual": kpi_actual,
        "stats_may": kpi_stats_may,
        "stats_may_pct": _pct(kpi_stats_may, kpi_actual),
        "stats_apr_carry": kpi_stats_apr_carry,
        "stats_apr_carry_pct": _pct(kpi_stats_apr_carry, kpi_actual),
        "marketing": kpi_marketing,
        "marketing_pct": _pct(kpi_marketing, kpi_actual),
        "may_bookings": may_bookings,
    }
    kpi_json = json.dumps(kpi)

    # ---- Hero chart: the May-2026 forecast across the planning cycles. ----
    month_order = ["Jan", "Feb", "Mar", "Apr", "May"]
    stats_by_month = {
        pd.Timestamp(r["run_month_start"]).strftime("%b"): float(r["forecast_value"])
        for _, r in stats_may_per_run.iterrows()
    }
    mkt_by_month = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): float(r["forecast_dollars"])
        for _, r in mkt_may_snaps.iterrows()
    }
    hero = {
        "months": month_order,
        "stats": [{"month": m, "value": stats_by_month.get(m)} for m in month_order],
        "marketing": [{"month": m, "value": mkt_by_month.get(m)} for m in month_order],
        "actual": kpi_actual,
    }
    hero_json = json.dumps(hero)

    # ---- May-cycle published curve payload ----
    curve = may_curve.copy().sort_values("forecast_month")
    curve_payload = [
        {"forecast_month": pd.Timestamp(r["forecast_month"]).strftime("%Y-%m-%d"),
         "value": float(r["forecast_value"])}
        for _, r in curve.iterrows()
    ]
    curve_json = json.dumps(curve_payload)

    # ---- Publish-time candidate-rankings payload ----
    rank_payload = [
        {"model": str(r["model"]),
         "mae": float(r["test_mae"]),
         "wape_pct": float(r["wape"]) * 100.0,
         "bias": float(r["bias"]),
         "selected": bool(r["candidate"])}
        for _, r in rankings.iterrows()
    ]
    rankings_json = json.dumps(rank_payload)

    # ---- Timeline events: one beat per planning cycle ----
    def _stats_for(target_iso):
        m = stats_may_per_run[stats_may_per_run["run_month_start"] == pd.Timestamp(target_iso)]
        return float(m.iloc[0]["forecast_value"]) if not m.empty else None

    def _val_for(df, month_col, val_col, target_iso):
        m = df[df[month_col] == pd.Timestamp(target_iso)]
        if m.empty or pd.isna(m.iloc[0][val_col]):
            return None
        return float(m.iloc[0][val_col])

    stats_jan = _stats_for("2026-01-01")
    stats_feb = _stats_for("2026-02-01")
    stats_mar = _stats_for("2026-03-01")
    stats_apr = _stats_for("2026-04-01")
    stats_may_v = _stats_for("2026-05-01")

    jan_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-01-01")
    feb_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-02-01")
    mar_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-03-01")
    apr_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-04-01")
    may_actual = _val_for(can_for_chart, "month_start", "actuals", "2026-05-01") or kpi_actual
    apr_bookings = _val_for(can_for_chart, "month_start", "bookings", "2026-04-01")

    mkt_feb = mkt_by_month.get("Feb")
    mkt_mar = mkt_by_month.get("Mar")
    mkt_apr = mkt_by_month.get("Apr")

    raise_amt = (mkt_apr - mkt_mar) if (mkt_apr is not None and mkt_mar is not None) else None
    raise_pct = (round(raise_amt / mkt_mar * 100) if raise_amt is not None and mkt_mar else None)
    raise_clause = (
        f" (a {fmt_money(raise_amt)} / +{raise_pct}% raise on the Mar-cycle value)"
        if raise_amt is not None and raise_pct is not None else ""
    )

    june_in_may_cycle = None
    jc = curve[curve["forecast_month"] == pd.Timestamp("2026-06-01")]
    if not jc.empty:
        june_in_may_cycle = float(jc.iloc[0]["forecast_value"])
    spike_vs_june = (round(kpi_stats_may / june_in_may_cycle, 1)
                     if june_in_may_cycle else None)
    spike_vs_apr_cycle = (round(kpi_stats_may / kpi_stats_apr_carry, 1)
                          if kpi_stats_apr_carry else None)

    events = [
        {
            "month": "2026-01",
            "kind": "stats",
            "label": (
                f"Stats Jan-cycle May forecast = {fmt_money(stats_jan)} (5 months out, trained through December). "
                f"No Jan-cycle marketing snapshot exists for this SKU — D300 was not included in the "
                f"Jan-2026 marketing load for any SKU. January actuals close at {fmt_money(jan_actual)}."
            ),
        },
        {
            "month": "2026-02",
            "kind": "marketing",
            "label": (
                f"Marketing's first cycle to forecast May lands at {fmt_money(mkt_feb)}. "
                f"Stats Feb-cycle May forecast = {fmt_money(stats_feb)}. "
                f"February actuals close at {fmt_money(feb_actual)} — the highest month on record, "
                f"driven by a large November-booked project shipping through."
            ),
        },
        {
            "month": "2026-03",
            "kind": "marketing",
            "label": (
                f"Marketing's Mar-cycle May value holds at {fmt_money(mkt_mar)}. "
                f"Stats Mar-cycle May forecast = {fmt_money(stats_mar)}. "
                f"March actuals close at {fmt_money(mar_actual)} — back to the pre-spike baseline."
            ),
        },
        {
            "month": "2026-04",
            "kind": "marketing",
            "label": (
                f"Marketing's Apr-cycle May lands at {fmt_money(mkt_apr)}{raise_clause} — "
                f"the April cycle is the last cycle in which May can be set. "
                f"Stats Apr-cycle May forecast = {fmt_money(stats_apr)}. "
                f"April actuals close at {fmt_money(apr_actual)}, but April bookings are only "
                f"{fmt_money(apr_bookings)} — the forward order book is thinning."
            ),
        },
        {
            "month": "2026-05",
            "kind": "stats",
            "inflection": True,
            "label": (
                f"Stats May-cycle refresh publishes {fmt_money(stats_may_v)} for May — "
                f"{spike_vs_apr_cycle}x its own Apr-cycle value and {spike_vs_june}x the "
                f"{fmt_money(june_in_may_cycle)} the same cycle published for June. "
                f"May actuals land at {fmt_money(may_actual)} (bookings {fmt_money(kpi['may_bookings'])})."
            ),
        },
    ]
    events_json = json.dumps(events)

    # ---- Salesforce summary payload ----
    sf_payload = []
    for _, r in sf.iterrows():
        sf_payload.append({
            "month_start": pd.Timestamp(r["month_start"]).strftime("%Y-%m-%d"),
            "open_opps": (None if pd.isna(r["open_opps"]) else int(r["open_opps"])),
            "new_opps": (None if pd.isna(r["new_opps"]) else int(r["new_opps"])),
            "pipeline_dollars": (None if pd.isna(r["sum_total_price"]) else float(r["sum_total_price"])),
        })
    sf_json = json.dumps(sf_payload)

    # ---- Forward-pipeline payload: per snapshot keep the next 4 close months
    # strictly after the snapshot date. Dollar-denominated SKU -> factored
    # REVENUE on the bars. ----
    pipeline_fwd = []
    FORWARD_WINDOW = 4
    for snap, grp in sf_fwd.groupby("snapshot_month", sort=True):
        window_end = (snap + pd.DateOffset(months=FORWARD_WINDOW)).replace(day=1)
        in_window = grp[(grp["close_month"] > snap) & (grp["close_month"] <= window_end)]
        in_window = in_window.sort_values("close_month").head(FORWARD_WINDOW)
        pipeline_fwd.append({
            "snapshot_month": snap.strftime("%Y-%m-%d"),
            "points": [
                {"close_month": r["close_month"].strftime("%Y-%m-%d"),
                 "value": float(round(r["sum_factored_revenue"] or 0.0))}
                for _, r in in_window.iterrows()
            ],
        })
    pipeline_fwd_json = json.dumps(pipeline_fwd)

    # Actuals overlay — closed 2026 months only (Jan through May).
    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[
        (actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01"))
        & (actuals_for_fwd["month_start"] <= MAY)]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    # Factored pipeline carried for the May close month, per snapshot (for
    # narrative blocks).
    may_close = sf_fwd[sf_fwd["close_month"] == MAY].sort_values("snapshot_month")
    may_close_by_snap = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): float(r["sum_factored_revenue"])
        for _, r in may_close.iterrows()
    }
    pipe_may_jan = may_close_by_snap.get("Jan")
    pipe_may_feb = may_close_by_snap.get("Feb")
    pipe_may_mar = may_close_by_snap.get("Mar")
    pipe_may_apr = may_close_by_snap.get("Apr")

    # ---- Leaderboard payload ----
    lb_rows = []
    for _, r in top10.iterrows():
        lb_rows.append({
            "rank": int(r["rank_combined"]),
            "product": str(r["Product"]),
            "bu": str(r["Division"]),
            "family": str(r["Prod Fam"]),
            "rev_actual": float(r["rev_actual"]),
            "rev_stats": float(r["rev_stats"]),
            "rev_marketing": float(r["rev_marketing"]),
            "stats_err": float(r["stats_rev_err"]),
            "mkt_err": float(r["marketing_rev_err"]),
            "combined": float(r["combined_abs_rev_err"]),
            "stale_casework": (str(r.get("data_quality_flag", "")) ==
                               "casework_actuals_stale_at_report_build"),
            "price_proxy": bool(r.get("price_is_proxy", False)),
            "is_primary": str(r["Product"]).upper() == PRIMARY_PRODUCT_UPPER,
        })
    leaderboard_json = json.dumps(lb_rows)

    # ---- Narrative blocks built in Python (values flow from the pulls) ----
    key_finding_html = (
        "<strong>Key finding</strong> "
        f"The published stats forecast said <strong>{fmt_money(kpi_stats_may)}</strong> for a May that "
        f"actualized at <strong>{fmt_money(kpi_actual)}</strong> (5.7x actual) — and the spike is isolated to May: "
        f"the same May-cycle forecast published {fmt_money(june_in_may_cycle)} for June and carries a twin "
        f"{fmt_money(1308597)} spike at Feb-2027. That shape, plus a candidate model logged at publish time with a "
        f"{fmt_money(1670615)} positive bias, marks this as the explosive-constituent blend artifact seen on other "
        f"SKUs — not a demand readout. Marketing's May number, locked at the April-cycle value of "
        f"<strong>{fmt_money(kpi_marketing)}</strong>, was 3.1x actual on its own."
    )

    big_picture_html = (
        f"{PRIMARY_PRODUCT_DISPLAY} closed May 2026 at <strong>{fmt_money(kpi_actual)}</strong> — its lowest month "
        f"since January 2025 — while the published stats forecast said <strong>{fmt_money(kpi_stats_may)}</strong> "
        f"(5.7x actual, the single largest stats-side revenue miss of May company-wide) and marketing said "
        f"<strong>{fmt_money(kpi_marketing)}</strong> (3.1x actual). The two misses have different roots. The stats "
        f"number is an isolated single-month spike produced inside the May cycle's model blend — the same cycle "
        f"published {fmt_money(june_in_may_cycle)} for June. Marketing's number was a judgment raise committed in "
        f"the April cycle (from {fmt_money(mkt_mar)} to {fmt_money(mkt_apr)}) while the probability-weighted "
        f"pipeline for the May close month was falling and April bookings had thinned to {fmt_money(apr_bookings)}."
    )

    generated_date = datetime.now().strftime("%Y-%m-%d")

    return HTML_TEMPLATE.format(
        can_json=can_json,
        kpi_json=kpi_json,
        hero_json=hero_json,
        curve_json=curve_json,
        rankings_json=rankings_json,
        events_json=events_json,
        sf_json=sf_json,
        pipeline_fwd_json=pipeline_fwd_json,
        actuals_fwd_json=actuals_fwd_json,
        leaderboard_json=leaderboard_json,
        key_finding_html=key_finding_html,
        big_picture_html=big_picture_html,
        stats_rank=stats_rank,
        pipe_may_jan=fmt_money(pipe_may_jan),
        pipe_may_feb=fmt_money(pipe_may_feb),
        pipe_may_mar=fmt_money(pipe_may_mar),
        pipe_may_apr=fmt_money(pipe_may_apr),
        may_actual_fmt=fmt_money(kpi_actual),
        mkt_apr_fmt=fmt_money(mkt_apr),
        stats_may_fmt=fmt_money(kpi_stats_may),
        generated_date=generated_date,
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - Stainless Steel Kennels D300 - May 2026</title>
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
  tbody tr.hl {{ background: rgba(79,182,224,.12); }}
  tbody tr.hl td:first-child {{ border-left: 3px solid var(--sky); }}
  tbody tr.hl td {{ font-weight: 700; }}
  tbody tr.dq td {{ color: var(--muted); }}
  p.footnote {{ font-size: 12px; color: var(--muted); margin: 6px 0 0; line-height: 1.5; }}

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
        <h1>May 2026 forecast investigation
          <span class="accent">Stainless Steel Kennels &middot; D300 Animal Health &middot; Kennel Runs</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D300 Animal Health</strong></span>
          <span>Product family <strong>Kennel Runs</strong></span>
          <span>Marketing manager <strong>Jose Valdez</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> May 2026 &middot; SKU deep dive</div>
    </div>
  </header>

  <nav>
    <a href="#bigpicture">Big picture</a>
    <a href="#headline">Headline</a>
    <a href="#leaderboard">Where May sits</a>
    <a href="#why">Why</a>
    <a href="#trajectory">Trajectory</a>
    <a href="#anatomy">Anatomy of the spike</a>
    <a href="#timeline">Timeline</a>
    <a href="#history">Bookings &amp; shipments</a>
    <a href="#signals">Pipeline signals</a>
    <a href="#recs">Recommendations</a>
  </nav>

  <div class="key-finding" id="keyFinding">{key_finding_html}</div>

  <section id="bigpicture">
    <div class="big-picture">
      <div class="icon-box">
        <svg width="28" height="28" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 3v18h18"/><path d="M7 14l4-4 4 4 5-6"/></svg>
      </div>
      <div>
        <h3>Big picture</h3>
        <p>{big_picture_html}</p>
      </div>
    </div>
  </section>

  <section id="headline">
    <div class="panel accent">
      <h2>Headline - what happened in May 2026</h2>
      <p class="small">Four numbers: May actual revenue, the May-cycle stats forecast (the published value on the planning sheet), the Apr-cycle stats carryover (what the business saw heading into May), and marketing's published May forecast. All figures are dollars of revenue.</p>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Actual (May $)</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">revenue shipped</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats May-cycle</div>
          <div class="kpi-value" id="kpiStatsMay"></div>
          <span class="kpi-delta" id="kpiStatsMayDelta"></span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">Stats Apr-cycle carryover</div>
          <div class="kpi-value" id="kpiStatsApr"></div>
          <span class="kpi-delta" id="kpiStatsAprDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Marketing May forecast</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>Reframe.</strong> Heading into May the business was looking at a stats carryover of <strong>$566,161</strong> and a marketing commitment of <strong>$725,927</strong>. The May-cycle stats refresh then replaced the carryover with <strong>$1.3M</strong> — a single-cycle jump of 2.3x that no demand signal supports: April bookings were $259,364, the probability-weighted pipeline for the May close month was falling, and the same refresh published only $447,353 for June. The actual landed at <strong>$231,469</strong>. Marketing's $725,927 was independently high — it was locked at the April-cycle value, a +12% raise made after three months in which marketing's published numbers had run <em>below</em> actuals.
      </div>
    </div>
  </section>

  <section id="leaderboard">
    <div class="panel">
      <h2>Where this sits in May - revenue-miss leaderboard</h2>
      <p class="small">Every active SKU's May 2026 revenue miss, ranked by combined absolute revenue error (|stats error| + |marketing error|, both vs actual). Stainless Steel Kennels is <strong>#3 combined</strong> and <strong>#{stats_rank} on the stats-only ranking</strong> — the single largest stats-side revenue miss of May company-wide. Dollar values over $1M shown as $X.XM.</p>
      <table id="tblLeaderboard">
        <thead>
          <tr>
            <th class="num">#</th><th>Product</th><th>BU</th><th>Family</th>
            <th class="num">May actual</th><th class="num">Stats fcst</th><th class="num">Marketing fcst</th>
            <th class="num">Stats err</th><th class="num">Mkt err</th><th class="num">Combined |err|</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
      <p class="footnote">&dagger; Casework actuals were stale when the leaderboard data was built; corrected May actuals are roughly $378K (Artizan) and $405K (Synthesis), which drop both rows out of the top tier. Treat these two rows as data artifacts, not forecast misses. &Dagger; M11-050 (D200) revenue is priced at the M11-053 $6,550 list-price proxy.</p>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why the forecasts missed</h2>
      <p class="small">Three reasons the published numbers tracked far above May actual. The stats and marketing misses have different mechanics — beats 1 and 2 explain the stats spike, beat 3 explains marketing's raise.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>An explosive constituent captured the May slot</h3>
          <p>The published stats value is a per-horizon blend of candidate models. In the May cycle's publish-time evaluation, the plain-SARIMA candidate logged a validation error of <strong>$1.4M MAE</strong> with a <strong>+$1.7M bias</strong> — 4x the next-worst candidate and 7x the published blend's own error — and the published curve carries the fingerprint: an isolated <strong>$1.3M</strong> May against $447K&ndash;$461K neighbors, plus a twin $1.3M spike at Feb-2027. Same artifact class as isolated-spike fixes already applied to other SKUs.</p>
          <a href="#anatomy" class="beat-link">See the anatomy &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>A lumpy project series gave it fuel</h3>
          <p>First shipment <strong>Aug-2024</strong>; the series is project-driven dollars with violent swings. A $1.29M November-2025 booking shipped through as a <strong>$1.09M February-2026</strong> spike, and April-2026 shipped $639,605 against only $259,364 of bookings. A model trained through April saw two big up-months in its last three observations of a 21-month history — exactly the conditions where over-differenced SARIMA paths explode forward.</p>
          <a href="#history" class="beat-link">See the history &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>Marketing raised May against a softening close-month pipeline</h3>
          <p>Marketing committed May at <strong>$725,927</strong> in the April cycle — a +$75,000 raise on the $650,927 it had held since February. But the probability-weighted pipeline carried for the <em>May close month</em> was moving the other way across snapshots ({pipe_may_feb} &rarr; {pipe_may_mar} &rarr; {pipe_may_apr}), and the Apr-snapshot reading of {pipe_may_apr} ended up the closest of the three forecasters to the {may_actual_fmt} actual.</p>
          <a href="#signals" class="beat-link">See the pipeline &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="trajectory">
    <div class="panel accent">
      <h2>Q: How did each forecaster move May-2026 across the planning cycles?</h2>
      <p class="small">May-2026 forecasts only — one published stats value per forecast cycle (latest run per calendar run-month, matching <code>vw_forecast_upload_monthly</code>), five cycles Jan through May. Marketing snapshots run Feb through May; the May-cycle point is the carryover restatement of the April-cycle commitment (May locks when the April cycle closes), and no Jan-cycle marketing snapshot exists because D300 was not included in the Jan-2026 marketing load. The horizontal anchor is the realized May actual. All values are dollars.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats May-2026 forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing May-2026 forecast (per cycle)</span>
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>May actual</span>
      </div>
      <div class="chart-wrap"><canvas id="chHero"></canvas></div>
      <div class="takeaway">
        <strong>What this chart shows.</strong> For four cycles the stats forecast for May moved in a $336K&ndash;$843K band and was sitting at <strong>$566,161</strong> in the April cycle. The May-cycle refresh then jumped it to <strong>$1.3M</strong> — the largest single-cycle move on this SKU in 2026, in the wrong direction, at the shortest horizon, where forecasts are normally most accurate. Marketing held $650,927 from its first cycle and raised once to <strong>$725,927</strong> in the April cycle — the last cycle in which May can be set. Both lines ended far above the $231,469 actual, but only the stats line moved on a model artifact rather than a demand judgment.
      </div>
    </div>
  </section>

  <section id="anatomy">
    <div class="panel accent">
      <h2>Q: Is the $1.3M a demand readout or a model artifact?</h2>
      <p class="small">Two pieces of published evidence. First, the shape: the full curve the May cycle published, by target month. A genuine demand-driven level shift lifts neighboring months together; an explosive constituent that wins one horizon's blend weight produces an isolated spike. Second, the publish-time candidate evaluation logged when the May cycle ran.</p>
      <h3>The May-cycle published curve - isolated spike, twin echo</h3>
      <div class="chart-wrap"><canvas id="chMayCurve"></canvas></div>
      <div class="warn">
        <strong>The shape is the tell.</strong> May-2026 (<strong>$1.3M</strong>) sits 2.9x the June value published by the same cycle ($447,353), and every month from June through January-2027 lands in a $447K&ndash;$759K band — then Feb-2027 spikes to $1.3M again. An isolated spike with a 9-months-later twin is not a demand pattern; it is the signature of a forward-explosive constituent model winning the blend weight at specific horizons.
      </div>
      <h3>Publish-time candidate evaluation (May cycle)</h3>
      <p class="small">Logged by the production pipeline when the May cycle ran. The published value is a per-horizon softmax blend of these candidates; a candidate with an explosive forward path can dominate individual horizons even when its overall validation stats are poor. Percentages are whole-number WAPE.</p>
      <table id="tblRankings">
        <thead>
          <tr><th>Candidate</th><th class="num">Validation MAE ($)</th><th class="num">WAPE</th><th class="num">Bias ($)</th><th>Published</th></tr>
        </thead>
        <tbody></tbody>
      </table>
      <div class="takeaway">
        <strong>Reading the table.</strong> The plain-SARIMA candidate's validation error ($1.4M MAE, 268% WAPE, +$1.7M bias) marks it as forward-explosive on this series — its forecasts run far above what actually ships. The blend that was published carries a much better aggregate score (39% WAPE), which is exactly why this failure mode is dangerous: the blend looks healthy on average while a single horizon (May, and the Feb-2027 echo) inherits the explosive constituent's value. This matches the published-curve shape above and the artifact class already fixed on other SKUs via SARIMA order overrides.
      </div>
    </div>
  </section>

  <section id="timeline">
    <div class="panel">
      <h2>Q: When did each cycle land, and what could each forecaster see at the time?</h2>
      <p class="small">One beat per planning cycle. The May cycle is the inflection — four cycles of stats values in a $336K&ndash;$843K band were replaced by $1.3M at the shortest horizon, while marketing's number had already locked at the April-cycle value.</p>
      <ol class="timeline" id="timelineList"></ol>
    </div>
  </section>

  <section id="history">
    <div class="panel">
      <h2>Q: What does the underlying history look like?</h2>
      <p class="small">Monthly dollar shipments (line) overlaid with monthly dollar bookings (bars), Jul-2024 (launch) through May-2026. This is a young, lumpy, project-driven series: the Feb-2026 $1.09M shipment spike traces back to a $1.29M Nov-2025 booking, and months swing 3x peak-to-trough routinely. May-2026's $231,469 is the lowest month since Jan-2025 — but bookings of $389,397 in the same month were mid-range, pointing at soft shipment timing layered on a thinning order book rather than a demand collapse.</p>
      <div class="chart-wrap tall"><canvas id="chHistory"></canvas></div>
      <h3>2026 scoreboard - published forecasts vs actuals</h3>
      <p class="small">One published stats value per month (the operational forecast) and marketing's latest cycle value per month, against realized actuals. Error percentages are whole numbers.</p>
      <table id="tbl2026">
        <thead>
          <tr><th>Month</th><th class="num">Actual ($)</th><th class="num">Stats ($)</th><th class="num">Stats err</th><th class="num">Marketing ($)</th><th class="num">Mkt err</th></tr>
        </thead>
        <tbody></tbody>
      </table>
      <div class="warn">
        <strong>Why May broke the pattern.</strong> Through April, marketing's 2026 numbers ran below actuals every month (it under-called the Feb spike by 4x). Stats was choppier — within 6% of actual in January and April, but it under-called the Feb spike too and over-shot March by 2.2x. In May both landed far over at once — marketing because its one raise of the year hit the softest month since early 2025, stats because of the blend artifact. The series itself did nothing unusual: $231K is within the historical range of quiet months for this SKU.
      </div>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What was the Salesforce pipeline saying going into May?</h2>
      <p class="small">Pipeline signals from <code>fact_salesforce_monthly_summary_raw</code>: open opportunities (cumulative active deals), new opportunities (newly opened that month), and total open pipeline value. Stats consumes these as SARIMAX exogenous features; marketing reads the same opportunities through Salesforce reports. Window: Jul-2024 through May-2026.</p>
      <h3>Open and new opportunities</h3>
      <div class="chart-wrap"><canvas id="chSf"></canvas></div>

      <h3>Pipeline dollar value</h3>
      <p class="small">Sum of Total Price across open opportunities. The aggregate funnel widened steadily through the spring — the bullish backdrop both forecasters were looking at.</p>
      <div class="chart-wrap short"><canvas id="chSfPipeline"></canvas></div>

      <h3>Pipeline predictions vs actuals - did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26 through May-26, faded to vivid). Each bar is the probability-weighted <strong>factored revenue ($)</strong> that snapshot was carrying for that close month (stage 4-7 opportunities, next 4 close months per snapshot). The bold dark markers show <strong>actual shipped dollars</strong>. Stainless Steel Kennels is dollar-denominated, so bars and markers share one $ axis.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <div class="takeaway">
        <strong>Synthesis - which pipeline case is this?</strong> The aggregate funnel strengthened (open opportunities 242 &rarr; 266, total value $15.4M &rarr; $18.7M, Jan &rarr; May), but the close-month-specific signal told the opposite story: factored revenue carried for the <em>May close month</em> fell across snapshots — {pipe_may_feb} (Feb snap) &rarr; {pipe_may_mar} (Mar) &rarr; {pipe_may_apr} (Apr) — as deals pushed out of May. The actuals weakened with it. This is the <em>weakening-pipeline / weakening-actuals</em> case at the grain that matters: the demand softening for May was visible in the shared leading signal before the month opened, and the miss is one of responsiveness, not signal availability. The stats spike is separate — it was a model artifact, not a pipeline readout (the pipeline never supported $1.3M for May at any snapshot).
      </div>
      <div class="recommend">
        <strong>What the per-snapshot pipeline chart adds.</strong> The factored-pipeline reading for May was the best forecaster in the room: the Apr-snapshot carried {pipe_may_apr} for the May close month against a {may_actual_fmt} actual, while marketing committed {mkt_apr_fmt} and stats published {stats_may_fmt}. Marketing's April-cycle raise moved <em>away</em> from the pipeline signal it had access to. This is the cleanest case in the report for weighting probability-weighted factored pipeline more heavily than the aggregate funnel trajectory when setting near-month forecasts on this SKU.
      </div>
    </div>
  </section>

  <section id="recs">
    <div class="panel accent">
      <h2>What this investigation recommends</h2>
      <div class="recommend">
        <strong>1. Apply the SARIMA order-override remedy to Stainless Steel Kennels.</strong> The published May value carries the isolated-spike artifact signature: a single-horizon 2.9x spike against flat neighbors, a twin spike at Feb-2027, and a publish-time candidate evaluation showing the plain-SARIMA constituent with a +$1.7M bias. Other SKUs with this exact pattern were fixed by overriding the over-differenced SARIMA order (reducing the differencing) so the constituent can no longer explode forward; review this SKU's order the same way before the next cycle, and correct the published curve via a scoped single-SKU reload rather than a full re-run.
      </div>
      <div class="recommend">
        <strong>2. Add a pre-publish isolated-spike guard.</strong> Any published month that exceeds roughly 2x the median of its adjacent months within the same cycle should be flagged for human review before upload. This SKU's May (2.9x its June neighbor) and Feb-2027 (2.5x its neighbors) would both have tripped it, and the same guard would have caught the earlier isolated-spike incidents on other SKUs.
      </div>
      <div class="recommend">
        <strong>3. Anchor near-month marketing revisions to close-month factored pipeline.</strong> Marketing's only 2026 revision on this SKU (+$75,000 in the April cycle) moved against a falling factored-pipeline reading for the May close month — and the pipeline reading beat all three forecasters. For project-driven dollar SKUs like the kennel lines, the probability-weighted close-month pipeline is a better near-month anchor than the aggregate funnel value, which can widen while specific close months thin out.
      </div>
      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> One target month does not prove a structural demand downshift: $231K is within this SKU's historical range of quiet months, May-2025 closed at $654K, and bookings in May-2026 were mid-range. The stats fix here is surgical (one constituent's order on one SKU), not a rebuild — and marketing's longer 2026 track on this SKU was under-forecasting, so a blanket downward correction would over-steer. Treat the recommendations as guardrails for the next 2-3 cycles.
      </div>
    </div>
  </section>

</div>

<script>
const DATA = {{
  canonical: {can_json},
  kpi: {kpi_json},
  hero: {hero_json},
  curve: {curve_json},
  rankings: {rankings_json},
  events: {events_json},
  sf: {sf_json},
  pipeline_fwd: {pipeline_fwd_json},
  actuals_fwd: {actuals_fwd_json},
  leaderboard: {leaderboard_json}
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

/* Dollar display rule: >$1M renders as $X.XM, otherwise comma-separated
   whole dollars. */
function fmtMoney(v) {{
  if (v == null || !isFinite(v)) return 'n/a';
  const n = Number(v);
  const sign = n < 0 ? '-' : '';
  const a = Math.abs(n);
  if (a >= 1e6) return sign + '$' + (a / 1e6).toFixed(1) + 'M';
  return sign + '$' + Math.round(a).toLocaleString();
}}

/* Axis ticks: compact $ formatting. */
function fmtAxisMoney(v) {{
  const a = Math.abs(Number(v));
  if (a >= 1e6) return '$' + (v / 1e6).toFixed(1) + 'M';
  return '$' + Math.round(v / 1000) + 'K';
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
  setText('kpiStatsMay', fmtMoney(kpi.stats_may));
  setText('kpiStatsApr', fmtMoney(kpi.stats_apr_carry));
  setText('kpiMkt', fmtMoney(kpi.marketing));
  applyDelta('kpiStatsMayDelta', fmtPctText(kpi.stats_may_pct), deltaClass(kpi.stats_may_pct));
  applyDelta('kpiStatsAprDelta', fmtPctText(kpi.stats_apr_carry_pct), deltaClass(kpi.stats_apr_carry_pct));
  applyDelta('kpiMktDelta', fmtPctText(kpi.marketing_pct), deltaClass(kpi.marketing_pct));
}})();

/* -------- LEADERBOARD TABLE -------- */
(function renderLeaderboard() {{
  const tbody = document.querySelector('#tblLeaderboard tbody');
  if (!tbody || !DATA.leaderboard || !DATA.leaderboard.length) return;
  function errCell(v) {{
    const cls = v >= 0 ? 'bad' : 'good';
    const sign = v >= 0 ? '+' : '';
    return '<td class="num ' + cls + '">' + sign + fmtMoney(v) + '</td>';
  }}
  tbody.innerHTML = DATA.leaderboard.map(r => {{
    const marks = (r.stale_casework ? '&dagger;' : '') + (r.price_proxy ? '&Dagger;' : '');
    const rowCls = [];
    if (r.is_primary) rowCls.push('hl');
    if (r.stale_casework) rowCls.push('dq');
    return '<tr' + (rowCls.length ? ' class="' + rowCls.join(' ') + '"' : '') + '>' +
      '<td class="num">' + r.rank + '</td>' +
      '<td>' + r.product + marks + '</td>' +
      '<td>' + r.bu + '</td>' +
      '<td>' + r.family + '</td>' +
      '<td class="num">' + fmtMoney(r.rev_actual) + '</td>' +
      '<td class="num">' + fmtMoney(r.rev_stats) + '</td>' +
      '<td class="num">' + fmtMoney(r.rev_marketing) + '</td>' +
      errCell(r.stats_err) +
      errCell(r.mkt_err) +
      '<td class="num">' + fmtMoney(r.combined) + '</td>' +
      '</tr>';
  }}).join('');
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

/* -------- HERO CHART: May-2026 forecast across cycles, stats + marketing -------- */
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
  const yMin = vals.length ? Math.max(0, Math.floor((Math.min.apply(null, vals) - 200000) / 100000) * 100000) : 0;
  const yMax = vals.length ? Math.ceil((Math.max.apply(null, vals) + 200000) / 100000) * 100000 : 2000000;

  new Chart(canvas, {{
    type: 'line',
    data: {{ labels: labels, datasets: [
      {{ label: 'Stats May-2026 forecast', data: statsAligned,
         borderColor: COLOR.lightBlue, backgroundColor: 'rgba(89,203,232,.10)',
         borderWidth: 3, pointRadius: 8, pointHoverRadius: 11,
         pointBackgroundColor: COLOR.lightBlue, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: true }},
      {{ label: 'Marketing May-2026 forecast', data: mktAligned,
         borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
         borderWidth: 3, pointRadius: 8, pointHoverRadius: 11,
         pointBackgroundColor: COLOR.orange, pointBorderColor: 'transparent', pointBorderWidth: 0,
         tension: 0.3, fill: false, spanGaps: false }},
      {{ label: 'May actual (' + fmtMoney(actual) + ')', data: actualLine,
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
        y: {{ title: {{ display: true, text: 'May 2026 forecast ($)' }},
              min: yMin, max: yMax,
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => fmtAxisMoney(v) }} }},
        x: {{ title: {{ display: true, text: 'Forecast cycle' }},
              grid: {{ display: false }}, ticks: {{ font: {{ size: 11 }} }} }}
      }},
      interaction: {{ mode: 'index', intersect: false }},
      animation: {{ duration: 1100, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- MAY-CYCLE PUBLISHED CURVE: isolated spike + twin echo -------- */
(function renderMayCurve() {{
  const canvas = document.getElementById('chMayCurve');
  if (!canvas || !DATA.curve || !DATA.curve.length) return;
  const labels = DATA.curve.map(r => monthLabel(r.forecast_month));
  const vals   = DATA.curve.map(r => Number(r.value));
  // Highlight the spike months (May-2026 and Feb-2027) in coral.
  const spikeMonths = new Set(['2026-05-01', '2027-02-01']);
  const fills = DATA.curve.map(r => spikeMonths.has(r.forecast_month)
    ? 'rgba(223,70,97,.82)' : 'rgba(79,182,224,.62)');
  const borders = DATA.curve.map(r => spikeMonths.has(r.forecast_month)
    ? '#DF4661' : '#4FB6E0');

  new Chart(canvas, {{
    type: 'bar',
    data: {{ labels: labels, datasets: [
      {{ label: 'Published forecast ($)', data: vals,
         backgroundColor: fills, borderColor: borders, borderWidth: 1,
         borderRadius: 4, barPercentage: .72, categoryPercentage: .85 }}
    ] }},
    options: {{
      responsive: true, maintainAspectRatio: false,
      plugins: {{
        legend: {{ display: false }},
        tooltip: Object.assign({{}}, tooltipBase, {{
          callbacks: {{ label: c => ' Published: ' + fmtMoney(c.parsed.y) }}
        }})
      }},
      scales: {{
        y: {{ title: {{ display: true, text: 'Published forecast ($)' }},
              grid: {{ color: 'rgba(91,107,128,.10)' }},
              ticks: {{ callback: v => fmtAxisMoney(v) }},
              beginAtZero: true }},
        x: {{ title: {{ display: true, text: 'Target month (May-cycle forecast)' }},
              grid: {{ display: false }}, ticks: {{ autoSkip: false, font: {{ size: 11 }} }} }}
      }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }}
    }}
  }});
}})();

/* -------- CANDIDATE RANKINGS TABLE (publish-time logs) -------- */
(function renderRankings() {{
  const tbody = document.querySelector('#tblRankings tbody');
  if (!tbody || !DATA.rankings || !DATA.rankings.length) return;
  tbody.innerHTML = DATA.rankings.map(r => {{
    const isExplosive = r.wape_pct >= 100;
    const biasCls = Math.abs(r.bias) >= 1000000 ? 'bad' : '';
    const sign = r.bias >= 0 ? '+' : '';
    return '<tr' + (isExplosive ? ' class="dq"' : '') + '>' +
      '<td>' + r.model + (isExplosive ? ' (forward-explosive)' : '') + '</td>' +
      '<td class="num">' + fmtMoney(r.mae) + '</td>' +
      // Whole-number percentages per the numeric display rules.
      '<td class="num">' + Math.round(Number(r.wape_pct)) + '%</td>' +
      '<td class="num ' + biasCls + '">' + sign + fmtMoney(r.bias) + '</td>' +
      '<td>' + (r.selected ? '<span class="good" style="color:var(--teal);font-weight:700;">published blend</span>' : 'constituent') + '</td>' +
      '</tr>';
  }}).join('');
}})();

/* -------- HISTORY CHART: monthly shipments + bookings -------- */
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
              ticks: {{ callback: v => fmtAxisMoney(v) }} }},
        x: {{ grid: {{ display: false }}, ticks: {{ autoSkip: true, maxTicksLimit: 23 }} }}
      }},
      animation: {{ duration: 1000, easing: 'easeOutQuart' }},
      interaction: {{ mode: 'index', intersect: false }}
    }}
  }});
}})();

/* -------- 2026 SCOREBOARD TABLE -------- */
(function render2026Table() {{
  const tbody = document.querySelector('#tbl2026 tbody');
  if (!tbody) return;
  const rows = (DATA.canonical || []).filter(r => r.month_start >= '2026-01-01');
  if (!rows.length) return;
  function pctCell(fcst, act) {{
    if (fcst == null || act == null || !Number(act)) return '<td class="num">n/a</td>';
    const p = Math.round((Number(fcst) - Number(act)) / Number(act) * 100);
    const cls = Math.abs(p) < 15 ? 'good' : (p > 0 ? 'bad' : '');
    const sign = p >= 0 ? '+' : '';
    return '<td class="num ' + cls + '">' + sign + p + '%</td>';
  }}
  tbody.innerHTML = rows.map(r => {{
    return '<tr>' +
      '<td>' + monthLabel(r.month_start) + '</td>' +
      '<td class="num">' + fmtMoney(r.actuals) + '</td>' +
      '<td class="num">' + fmtMoney(r.stats_qty) + '</td>' +
      pctCell(r.stats_qty, r.actuals) +
      '<td class="num">' + fmtMoney(r.marketing_qty) + '</td>' +
      pctCell(r.marketing_qty, r.actuals) +
      '</tr>';
  }}).join('');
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

/* -------- PIPELINE PREDICTIONS vs ACTUALS ($-denominated SKU) --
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
              ticks: {{ callback: v => fmtAxisMoney(v) }},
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
footer.innerHTML = '<div>Sources: fact_actuals_monthly, fact_forecast_monthly (recommended_model, dedup latest-per-run_month), vw_forecast_upload_monthly, vw_marketing_forecast_monthly_2026_history (PROD_7309), fact_model_rankings (publish-time candidate evaluation), fact_salesforce_monthly_summary_raw, fact_salesforce_pipeline_snapshot_raw + fact_sf_product_reference_raw, May revenue-miss leaderboard (diagnostics sibling). All amounts in dollars. Backend: Azure PostgreSQL ODS.sbfb_data.</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
