"""
Stainless Steel Kennels D300 trailing-3-month (Mar-Apr-May 2026) cumulative
forecast-miss investigation.

Companion to the single-month 2026-05_ss_kennels_d300 report. Where that report
explained one month (May), this one reviews the whole Mar-May 2026 trailing
quarter and the fact that Stainless Steel Kennels carried one of the largest
CUMULATIVE revenue misses in the May trailing-3-month ranking. The spine here is
that the cumulative miss is STATS-MODEL-DRIVEN: stats' cumulative absolute dollar
error (~$1.40M, +119% over) dwarfs marketing's (~$0.23M, +20% over), and the
entire stats overage is the isolated May $1.31M spike riding on top of two
near-on-target months (Mar, Apr).

Pulls actuals + bookings, the per-target-month published stats series, each
target month's per-run-month stats trajectory (latest run per calendar
run-month, matching vw_forecast_upload_monthly), the May-cycle published forecast
curve, publish-time candidate-model rankings, the marketing cross-cycle snapshot
history, and Salesforce pipeline signals from the FROZEN SQL Server LocalDB copy
of Forecast_Database. Writes intermediate CSVs to ./data/ and renders
./ss_kennels_d300_trailing3mo_investigation.html with Midmark-branded Chart.js
visuals.

Run from the v4 repo root:
    python diagnostics/2026-06_ss_kennels_d300_trailing3mo_miss/build_investigation.py

Notes
-----
- Stainless Steel Kennels actuals and bookings are denominated in DOLLARS
  (Units='dollars' on the accuracy report; no unit-level series exists). All
  forecasts, errors, biases and pipeline values on this report are dollars.
- product_code casing is inconsistent across tables: dim_product carries
  'Stainless Steel Kennels' (title case) while fact_actuals_monthly /
  fact_forecast_monthly carry 'STAINLESS STEEL KENNELS' (caps). All pulls
  match case-insensitively via UPPER(product_code).
- Marketing forecasts roll up from a single raw code (PROD_7309, confirmed via
  fact_forecast_input_monthly.raw_product_code) and the cross-cycle snapshot
  history comes from vw_marketing_forecast_monthly_2026_history.
- Per the forecast-surface dedup rule, the published stats forecast for each
  cycle = the latest run within that calendar run-month (matching
  vw_forecast_upload_monthly). The reader sees one value per cycle, per month.
- fact_model_rankings rows are publish-time candidate-evaluation logs written
  when the May cycle ran; they are part of the published-forecast pipeline, not
  post-hoc diagnostics, and are therefore allowed on the HTML.
- DATABASE: this generator reads the FROZEN SQL Server LocalDB rollback copy
  ((localdb)\\MSSQLLocalDB / Forecast_Database), complete through May 2026 at the
  2026-06-10 Postgres cutover — the correct as-of source for this retrospective.
  conn_str() builds a trusted pyodbc connection (ODBC Driver 17). All SQL is
  READ-ONLY T-SQL.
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

# Frozen SQL Server LocalDB rollback copy (complete through May 2026). The
# server/database/driver fields of .local/sql_connection.json point at this
# copy; we read them directly and ignore the 'backend' key so this retrospective
# always hits the frozen SQL Server source regardless of the live cutover.
SQL_CONN_PATH = REPO_ROOT / ".local" / "sql_connection.json"

# Case-insensitive product matching: pulls compare UPPER(product_code) to this.
PRIMARY_PRODUCT_UPPER = "STAINLESS STEEL KENNELS"
PRIMARY_PRODUCT_DISPLAY = "Stainless Steel Kennels"
# Salesforce summary + reference tables store the title-case group_key.
PRIMARY_SF_GROUP_KEY = "Stainless Steel Kennels"
PRIMARY_BU = "D300"

# ---------------------------------------------------------------------------
# INVESTIGATION WINDOW (trailing 3 months, cumulative)
# ---------------------------------------------------------------------------
# The whole report is parameterized off this window instead of a single anchor,
# so the cumulative-quarter view and each month's "last cycle that could set
# this month" treatment fall out of one source of truth.
WINDOW_START = pd.Timestamp("2026-03-01")              # first target month
WINDOW_END = pd.Timestamp("2026-05-01")                # last target month
INVESTIGATION_MONTHS = [pd.Timestamp("2026-03-01"),
                        pd.Timestamp("2026-04-01"),
                        pd.Timestamp("2026-05-01")]
# Cohort-constant month for any horizon / lead-time framing AND the month whose
# published cycle is dissected in the "anatomy of the spike" section. May is the
# freshest target, carries the longest snapshot ladder, and is where the entire
# stats overage lives — so it is the focal month.
FOCAL_MONTH = pd.Timestamp("2026-05-01")
ACTUALS_UPPER_BOUND = pd.Timestamp("2026-05-01")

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


def conn_str() -> str:
    """Trusted pyodbc connection string to the frozen SQL Server LocalDB copy."""
    cfg = json.loads(SQL_CONN_PATH.read_text())
    return (
        f"DRIVER={{{cfg['driver']}}};"
        f"SERVER={cfg['server']};"
        f"DATABASE={cfg['database']};"
        f"Trusted_Connection=yes;"
    )


def q(sql: str, params: tuple | None = None) -> pd.DataFrame:
    """Read-only query helper over the frozen SQL Server copy."""
    with pyodbc.connect(conn_str()) as c:
        return pd.read_sql(sql, c, params=params or ())


# ---------------------------------------------------------------------------
# DATA PULLS  (T-SQL against the frozen SQL Server LocalDB copy)
# ---------------------------------------------------------------------------

def pull_actuals() -> pd.DataFrame:
    return q(
        """
        SELECT product_code, bu_code, month_start, actuals, bookings
          FROM fact_actuals_monthly
         WHERE bu_code = ?
           AND UPPER(product_code) = ?
           AND month_start >= ?
           AND month_start <= ?
         ORDER BY month_start
        """,
        (PRIMARY_BU, PRIMARY_PRODUCT_UPPER, HISTORY_START.date(),
         ACTUALS_UPPER_BOUND.date()),
    )


def pull_stats_per_run_month(forecast_month: pd.Timestamp) -> pd.DataFrame:
    """One stats forecast for `forecast_month` per calendar run-month.

    Mirrors the run_month bucketing of vw_forecast_upload_monthly: extract the
    YYYYMMDD prefix of run_id (with RUN_ prefix handling), drop rows whose run_id
    date does not parse, partition by run_month, and pick the latest load_dtm.
    The reader sees ONE published stats value per forecast cycle for this target
    month -- mid-cycle re-runs are collapsed to their final value.
    """
    return q(
        """
        WITH with_bucket AS (
          SELECT f.forecast_value, f.run_id, f.load_dtm, f.horizon_months_ahead,
                 f.training_end, f.model_type,
                 CASE WHEN TRY_CONVERT(date,
                        SUBSTRING(
                          CASE WHEN LEFT(f.run_id, 4) = 'RUN_'
                               THEN SUBSTRING(f.run_id, 5, LEN(f.run_id))
                               ELSE f.run_id END, 1, 8), 112) IS NOT NULL
                      THEN DATEFROMPARTS(
                             YEAR(TRY_CONVERT(date, SUBSTRING(
                               CASE WHEN LEFT(f.run_id, 4) = 'RUN_'
                                    THEN SUBSTRING(f.run_id, 5, LEN(f.run_id))
                                    ELSE f.run_id END, 1, 8), 112)),
                             MONTH(TRY_CONVERT(date, SUBSTRING(
                               CASE WHEN LEFT(f.run_id, 4) = 'RUN_'
                                    THEN SUBSTRING(f.run_id, 5, LEN(f.run_id))
                                    ELSE f.run_id END, 1, 8), 112)),
                             1)
                 END AS run_month_start
            FROM fact_forecast_monthly f
           WHERE UPPER(f.product_code) = ?
             AND f.bu_code = ?
             AND f.forecast_month = ?
             AND f.recommended_model = 1
        ),
        ranked AS (
          SELECT *,
                 ROW_NUMBER() OVER (PARTITION BY run_month_start
                                    ORDER BY load_dtm DESC) AS rn
            FROM with_bucket
           WHERE run_month_start IS NOT NULL
        )
        SELECT run_month_start, forecast_value, run_id, load_dtm,
               horizon_months_ahead, training_end
          FROM ranked
         WHERE rn = 1
         ORDER BY run_month_start
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU, forecast_month.date()),
    )


def pull_published_stats_per_month() -> pd.DataFrame:
    """Operational stats forecast per forecast_month (one row per month)."""
    return q(
        """
        SELECT forecast_month, run_id, forecast_value AS stats_published,
               horizon_months_ahead, training_end, load_dtm
          FROM vw_forecast_upload_monthly
         WHERE forecast_version = 'current'
           AND UPPER(product_code) = ?
           AND bu_code = ?
           AND forecast_month <= ?
         ORDER BY forecast_month
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU, WINDOW_END.date()),
    )


def pull_focal_cycle_curve(run_id: str) -> pd.DataFrame:
    """The focal (May) cycle's full published forecast curve across months.

    This is the live published forecast (latest run), used to show the shape of
    the curve the business received: an isolated May spike against flat
    neighbors, with a twin spike at Feb-2027.
    """
    return q(
        """
        SELECT forecast_month, forecast_value, model_type, horizon_months_ahead
          FROM fact_forecast_monthly
         WHERE UPPER(product_code) = ?
           AND bu_code = ?
           AND run_id = ?
           AND recommended_model = 1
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
          FROM fact_model_rankings
         WHERE UPPER(product_code) = ?
           AND bu_code = ?
           AND run_id = ?
         ORDER BY rank_by_test_mae
        """,
        (PRIMARY_PRODUCT_UPPER, PRIMARY_BU, run_id),
    )


def pull_marketing_snapshots(forecast_month: pd.Timestamp) -> pd.DataFrame:
    """Cross-cycle marketing snapshots for one forecast_month (PROD_7309).

    vw_marketing_forecast_monthly_2026_history carries every snapshot cycle.
    D300 was not in the Jan-2026 marketing load for any SKU, so the earliest
    cycle on record is Feb-2026. Per the snapshot-continuity rule we keep every
    cycle through the forecast_month inclusive (the same-month snapshot is the
    carryover restatement of the prior cycle's commitment). Dedup: latest
    load_dtm per snapshot_month.
    """
    df = q(
        """
        SELECT snapshot_month, forecast_month, forecast_dollars, load_dtm
          FROM vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = ?
           AND UPPER(product_code_raw) = ?
           AND forecast_month = ?
         ORDER BY snapshot_month, load_dtm
        """,
        (PRIMARY_BU, MARKETING_RAW_CODE, forecast_month.date()),
    )
    if df.empty:
        return df
    df["snapshot_month"] = pd.to_datetime(df["snapshot_month"])
    df["forecast_month"] = pd.to_datetime(df["forecast_month"])
    df["load_dtm"] = pd.to_datetime(df["load_dtm"])
    df["forecast_dollars"] = pd.to_numeric(df["forecast_dollars"])
    df = df.sort_values(["snapshot_month", "load_dtm"]).drop_duplicates(
        "snapshot_month", keep="last")
    # Snapshot-continuity: keep all cycles through the forecast_month INCLUSIVE.
    df = df[df["snapshot_month"] <= forecast_month]
    return df.reset_index(drop=True)


def pull_marketing_latest_per_month() -> pd.DataFrame:
    """Latest marketing snapshot per 2026 forecast_month (PROD_7309)."""
    df = q(
        """
        SELECT snapshot_month, forecast_month, forecast_dollars, load_dtm
          FROM vw_marketing_forecast_monthly_2026_history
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
               JSON_VALUE(row_payload_json, '$.Open_Opportunities') AS open_opps,
               JSON_VALUE(row_payload_json, '$.New_Opportunities')  AS new_opps,
               JSON_VALUE(row_payload_json, '$.Sum_Total_Price')    AS sum_total_price
          FROM fact_salesforce_monthly_summary_raw
         WHERE bu_code = ? AND group_key = ?
           AND month_value >= ?
           AND month_value <= ?
         ORDER BY month_value
        """,
        (PRIMARY_BU, PRIMARY_SF_GROUP_KEY, HISTORY_START.date(),
         ACTUALS_UPPER_BOUND.date()),
    )


def pull_sf_pipeline_forward() -> pd.DataFrame:
    # Forward-pipeline view per (snapshot, close month). Pulls factored revenue;
    # Stainless Steel Kennels actuals are dollars, so the chart uses factored
    # REVENUE.
    #
    # Group-key resolution mirrors build_stage_4_7_monthly_totals: each raw row
    # maps to its group_key via fact_sf_product_reference_raw, matching by
    # Current OSC Product Name first, then by Product Code. SS Kennels' pipeline
    # rows are stored under 'Stainless Steel Kennels - All Models' (and many rows
    # carry a NULL top-level product_code with only the OSC name populated), so
    # the JOIN-based resolution is required -- a direct product_code filter would
    # silently drop rows.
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
        (PRIMARY_BU, PRIMARY_SF_GROUP_KEY),
    )


def load_leaderboard() -> pd.DataFrame | None:
    if not LEADERBOARD_CSV.exists():
        return None
    lb = pd.read_csv(LEADERBOARD_CSV)
    for c in ["rev_actual", "rev_stats", "rev_marketing",
              "stats_rev_err", "marketing_rev_err",
              "stats_abs_rev_err", "marketing_abs_rev_err",
              "combined_abs_rev_err"]:
        if c in lb.columns:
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


def fmt_pct(n, d) -> str:
    """Whole-number signed percent with over/under direction."""
    if not d:
        return "n/a"
    p = round((n - d) / d * 100)
    sign = "+" if p >= 0 else ""
    direction = "over" if p >= 0 else "under"
    return f"{sign}{p}% {direction}"


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main():
    print("== Actuals + bookings history ==", flush=True)
    actuals = pull_actuals()
    if actuals.empty:
        raise SystemExit("pull_actuals returned 0 rows -- check product_code/bu filters")
    actuals["actuals"] = pd.to_numeric(actuals["actuals"])
    actuals["bookings"] = pd.to_numeric(actuals["bookings"])
    actuals["month_start"] = pd.to_datetime(actuals["month_start"])
    actuals.to_csv(DATA_DIR / "ss_kennels_actuals.csv", index=False)
    print(actuals.to_string(index=False))

    print("\n== Per-target-month stats trajectory (per run-month) ==", flush=True)
    stats_traj = {}
    for fm in INVESTIGATION_MONTHS:
        d = pull_stats_per_run_month(fm)
        if d.empty:
            raise SystemExit(f"pull_stats_per_run_month({fm.date()}) returned 0 rows")
        d["forecast_value"] = pd.to_numeric(d["forecast_value"])
        d["run_month_start"] = pd.to_datetime(d["run_month_start"])
        d["load_dtm"] = pd.to_datetime(d["load_dtm"])
        d["forecast_month"] = fm
        stats_traj[fm] = d
        d.to_csv(DATA_DIR / f"ss_kennels_stats_per_run_{fm.strftime('%Y%m')}.csv", index=False)
        print(f"  {fm.strftime('%Y-%m')}: " +
              ", ".join(f"{pd.Timestamp(r['run_month_start']).strftime('%b')}={fmt_money(r['forecast_value'])}"
                        for _, r in d.iterrows()))

    print("\n== Published stats forecast per month ==", flush=True)
    stats_pub = pull_published_stats_per_month()
    if stats_pub.empty:
        raise SystemExit("pull_published_stats_per_month returned 0 rows")
    stats_pub["stats_published"] = pd.to_numeric(stats_pub["stats_published"])
    stats_pub["forecast_month"] = pd.to_datetime(stats_pub["forecast_month"])
    stats_pub.to_csv(DATA_DIR / "ss_kennels_published_stats.csv", index=False)
    print(stats_pub[["forecast_month", "stats_published"]].to_string(index=False))

    # The focal (May) cycle run = the latest run in the May calendar run-month
    # that targets the focal month.
    focal_traj = stats_traj[FOCAL_MONTH]
    focal_cycle_row = focal_traj[focal_traj["run_month_start"] == FOCAL_MONTH]
    if focal_cycle_row.empty:
        raise SystemExit("no focal-cycle run found in focal-month trajectory")
    focal_run_id = str(focal_cycle_row.iloc[0]["run_id"])

    print(f"\n== Focal-cycle published curve ({focal_run_id}) ==", flush=True)
    focal_curve = pull_focal_cycle_curve(focal_run_id)
    if focal_curve.empty:
        raise SystemExit("pull_focal_cycle_curve returned 0 rows")
    focal_curve["forecast_value"] = pd.to_numeric(focal_curve["forecast_value"])
    focal_curve["forecast_month"] = pd.to_datetime(focal_curve["forecast_month"])
    focal_curve.to_csv(DATA_DIR / "ss_kennels_focal_cycle_curve.csv", index=False)
    print(focal_curve[["forecast_month", "forecast_value"]].to_string(index=False))

    print("\n== Publish-time candidate-model rankings (focal cycle) ==", flush=True)
    rankings = pull_model_rankings(focal_run_id)
    if rankings.empty:
        raise SystemExit("pull_model_rankings returned 0 rows")
    for c in ["test_mae", "wape", "bias"]:
        rankings[c] = pd.to_numeric(rankings[c])
    rankings.to_csv(DATA_DIR / "ss_kennels_model_rankings_focal.csv", index=False)
    print(rankings.to_string(index=False))

    print("\n== Marketing cross-cycle snapshots per target month ==", flush=True)
    mkt_snaps = {}
    for fm in INVESTIGATION_MONTHS:
        d = pull_marketing_snapshots(fm)
        if d.empty:
            raise SystemExit(f"pull_marketing_snapshots({fm.date()}) returned 0 rows")
        mkt_snaps[fm] = d
        d.to_csv(DATA_DIR / f"ss_kennels_marketing_snaps_{fm.strftime('%Y%m')}.csv", index=False)
        print(f"  {fm.strftime('%Y-%m')}: " +
              ", ".join(f"{pd.Timestamp(r['snapshot_month']).strftime('%b')}={fmt_money(r['forecast_dollars'])}"
                        for _, r in d.iterrows()))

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
    print(sf.tail(6).to_string(index=False))

    print("\n== Salesforce forward pipeline (snapshot x close month) ==", flush=True)
    sf_fwd = pull_sf_pipeline_forward()
    if sf_fwd.empty:
        raise SystemExit("pull_sf_pipeline_forward returned 0 rows -- JOIN failed?")
    sf_fwd["snapshot_month"] = pd.to_datetime(sf_fwd["snapshot_month"])
    sf_fwd["close_month"] = pd.to_datetime(sf_fwd["close_month"])
    sf_fwd["sum_factored_revenue"] = pd.to_numeric(sf_fwd["sum_factored_revenue"], errors="coerce")
    sf_fwd.to_csv(DATA_DIR / "ss_kennels_sf_pipeline_forward.csv", index=False)
    print(f"  {len(sf_fwd)} (snapshot x close_month) rows")

    # ---- Canonical actual + stats + marketing series ----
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

    lb = load_leaderboard()

    # ---- Build HTML ----
    print("\n== Building HTML ==", flush=True)
    html = build_html(canonical, stats_traj, focal_curve, rankings,
                      mkt_snaps, sf, sf_fwd, lb)
    out_html = DIAG_DIR / "ss_kennels_d300_trailing3mo_investigation.html"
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


def build_html(canonical: pd.DataFrame, stats_traj: dict,
               focal_curve: pd.DataFrame, rankings: pd.DataFrame,
               mkt_snaps: dict, sf: pd.DataFrame, sf_fwd: pd.DataFrame,
               lb: pd.DataFrame | None) -> str:
    can = canonical.copy().sort_values("month_start")
    can_for_chart = can[["month_start", "actuals", "bookings",
                         "stats_qty", "marketing_qty"]].copy()
    can_json = jsonify(can_for_chart)

    def _val(df, month_col, val_col, target):
        m = df[df[month_col] == pd.Timestamp(target)]
        if m.empty or pd.isna(m.iloc[0][val_col]):
            return None
        return float(m.iloc[0][val_col])

    # ---- Per-target-month committed values (the cumulative-quarter spine) ----
    # For each investigation month: the CANONICAL published stats value (from
    # vw_forecast_upload_monthly via canonical.stats_qty), marketing's committed
    # value (latest snapshot for the month), and the realized actual. We use the
    # upload-view value -- not the raw per-run-month dedup -- because the view is
    # the single canonical published number the business received per target
    # month, and it is what the trailing-quarter revenue-miss workbook sums.
    monthly = []
    cum_actual = cum_stats = cum_mkt = 0.0
    for fm in INVESTIGATION_MONTHS:
        actual = _val(can_for_chart, "month_start", "actuals", fm) or 0.0
        stats_v = _val(can_for_chart, "month_start", "stats_qty", fm) or 0.0
        snaps = mkt_snaps[fm].sort_values("snapshot_month")
        mkt_v = float(snaps.iloc[-1]["forecast_dollars"]) if not snaps.empty else None
        cum_actual += actual
        cum_stats += stats_v
        cum_mkt += (mkt_v or 0.0)
        monthly.append({
            "month": fm.strftime("%Y-%m-%d"),
            "actual": actual,
            "stats": stats_v,
            "marketing": mkt_v,
            "stats_err": stats_v - actual,
            "mkt_err": (mkt_v - actual) if mkt_v is not None else None,
        })
    monthly_json = json.dumps(monthly)

    cum_stats_err = cum_stats - cum_actual
    cum_mkt_err = cum_mkt - cum_actual
    cum = {
        "actual": cum_actual,
        "stats": cum_stats,
        "marketing": cum_mkt,
        "stats_err": cum_stats_err,
        "mkt_err": cum_mkt_err,
        "stats_abs_err": abs(cum_stats_err),
        "mkt_abs_err": abs(cum_mkt_err),
        "combined_abs_err": abs(cum_stats_err) + abs(cum_mkt_err),
        "stats_pct": round(cum_stats_err / cum_actual * 100, 1) if cum_actual else 0.0,
        "mkt_pct": round(cum_mkt_err / cum_actual * 100, 1) if cum_actual else 0.0,
        # share of combined miss carried by stats (the "driven by" number)
        "stats_share_pct": round(abs(cum_stats_err) /
                                 (abs(cum_stats_err) + abs(cum_mkt_err)) * 100)
        if (abs(cum_stats_err) + abs(cum_mkt_err)) else 0,
    }
    cum_json = json.dumps(cum)

    # ---- KPI block (cumulative trailing-quarter) ----
    kpi = {
        "actual": cum_actual,
        "stats": cum_stats,
        "stats_pct": cum["stats_pct"],
        "marketing": cum_mkt,
        "marketing_pct": cum["mkt_pct"],
        "stats_abs_err": abs(cum_stats_err),
        "mkt_abs_err": abs(cum_mkt_err),
    }
    kpi_json = json.dumps(kpi)

    # ---- Focal-month KPIs for narrative (May drives the stats overage) ----
    # focal_stats = the canonical published value for the focal month (upload
    # view), matching the by-month table and the cumulative scorecard.
    focal_actual = _val(can_for_chart, "month_start", "actuals", FOCAL_MONTH) or 0.0
    focal_stats = _val(can_for_chart, "month_start", "stats_qty", FOCAL_MONTH) or 0.0
    focal_snaps = mkt_snaps[FOCAL_MONTH].sort_values("snapshot_month")
    focal_mkt = float(focal_snaps.iloc[-1]["forecast_dollars"]) if not focal_snaps.empty else 0.0

    # ---- Hero: each month's published stats vs marketing vs actual (3 mo) ----
    hero_months = [fm.strftime("%b") for fm in INVESTIGATION_MONTHS]
    hero = {
        "months": hero_months,
        "actual": [m["actual"] for m in monthly],
        "stats": [m["stats"] for m in monthly],
        "marketing": [m["marketing"] for m in monthly],
    }
    hero_json = json.dumps(hero)

    # ---- Per-target-month stats trajectory across cycles (small multiples) ----
    traj_payload = []
    for fm in INVESTIGATION_MONTHS:
        d = stats_traj[fm].sort_values("run_month_start")
        snaps = mkt_snaps[fm].sort_values("snapshot_month")
        stats_by = {pd.Timestamp(r["run_month_start"]).strftime("%b"): float(r["forecast_value"])
                    for _, r in d.iterrows()}
        mkt_by = {pd.Timestamp(r["snapshot_month"]).strftime("%b"): float(r["forecast_dollars"])
                  for _, r in snaps.iterrows()}
        cycles = ["Jan", "Feb", "Mar", "Apr", "May"]
        # only cycles up to and including the target month
        cap = fm.strftime("%b")
        cap_idx = cycles.index(cap)
        cycles = cycles[:cap_idx + 1]
        stats_series = [stats_by.get(c) for c in cycles]
        # The terminal (own-cycle) point is the month's published value -- align
        # it to the canonical upload-view number so the small multiple lands on
        # the same value the by-month table and scorecard report (the raw
        # per-run-month dedup can differ from the published view for a month).
        published = _val(can_for_chart, "month_start", "stats_qty", fm)
        if published is not None and stats_series:
            stats_series[-1] = published
        traj_payload.append({
            "forecast_month": fm.strftime("%Y-%m-%d"),
            "label": fm.strftime("%b %Y"),
            "cycles": cycles,
            "stats": stats_series,
            "marketing": [mkt_by.get(c) for c in cycles],
            "actual": _val(can_for_chart, "month_start", "actuals", fm),
        })
    traj_json = json.dumps(traj_payload)

    # ---- Focal-cycle published curve payload ----
    curve = focal_curve.copy().sort_values("forecast_month")
    curve_payload = [
        {"forecast_month": pd.Timestamp(r["forecast_month"]).strftime("%Y-%m-%d"),
         "value": float(r["forecast_value"])}
        for _, r in curve.iterrows()
    ]
    curve_json = json.dumps(curve_payload)
    june_in_focal = None
    jc = curve[curve["forecast_month"] == pd.Timestamp("2026-06-01")]
    if not jc.empty:
        june_in_focal = float(jc.iloc[0]["forecast_value"])
    feb27_in_focal = None
    fc = curve[curve["forecast_month"] == pd.Timestamp("2027-02-01")]
    if not fc.empty:
        feb27_in_focal = float(fc.iloc[0]["forecast_value"])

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
    # the explosive constituent (highest WAPE / largest positive bias)
    explosive = max(rank_payload, key=lambda r: r["wape_pct"])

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
    sf_open_first = next((p["open_opps"] for p in sf_payload
                          if p["month_start"] >= "2026-01-01"), None)
    sf_open_last = sf_payload[-1]["open_opps"] if sf_payload else None
    sf_price_first = next((p["pipeline_dollars"] for p in sf_payload
                           if p["month_start"] >= "2026-01-01"), None)
    sf_price_last = sf_payload[-1]["pipeline_dollars"] if sf_payload else None

    # ---- Forward-pipeline payload: next 4 close months per snapshot ----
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

    # Actuals overlay -- closed 2026 months only (Jan through May).
    actuals_for_fwd = can_for_chart[["month_start", "actuals"]].dropna(subset=["actuals"]).copy()
    actuals_for_fwd = actuals_for_fwd[
        (actuals_for_fwd["month_start"] >= pd.Timestamp("2026-01-01"))
        & (actuals_for_fwd["month_start"] <= ACTUALS_UPPER_BOUND)]
    actuals_fwd_json = jsonify(actuals_for_fwd)

    # Factored pipeline carried for the FOCAL (May) close month, per snapshot.
    focal_close = sf_fwd[sf_fwd["close_month"] == FOCAL_MONTH].sort_values("snapshot_month")
    focal_close_by_snap = {
        pd.Timestamp(r["snapshot_month"]).strftime("%b"): float(r["sum_factored_revenue"])
        for _, r in focal_close.iterrows()
    }
    pipe_focal_feb = focal_close_by_snap.get("Feb")
    pipe_focal_mar = focal_close_by_snap.get("Mar")
    pipe_focal_apr = focal_close_by_snap.get("Apr")

    # ---- Leaderboard payload (optional sibling data) ----
    lb_rows = []
    if lb is not None and not lb.empty:
        rankcol = "rank_combined" if "rank_combined" in lb.columns else None
        top = lb.sort_values(rankcol).head(10) if rankcol else lb.head(10)
        for _, r in top.iterrows():
            lb_rows.append({
                "rank": int(r[rankcol]) if rankcol else 0,
                "product": str(r.get("Product", "")),
                "bu": str(r.get("Division", "")),
                "family": str(r.get("Prod Fam", "")),
                "rev_actual": float(r.get("rev_actual", 0) or 0),
                "rev_stats": float(r.get("rev_stats", 0) or 0),
                "rev_marketing": float(r.get("rev_marketing", 0) or 0),
                "stats_err": float(r.get("stats_rev_err", 0) or 0),
                "mkt_err": float(r.get("marketing_rev_err", 0) or 0),
                "combined": float(r.get("combined_abs_rev_err", 0) or 0),
                "is_primary": str(r.get("Product", "")).upper() == PRIMARY_PRODUCT_UPPER,
            })
    leaderboard_json = json.dumps(lb_rows)

    # ---- Narrative blocks built in Python (values flow from the pulls) ----
    stats_x = round(focal_stats / focal_actual, 1) if focal_actual else None

    key_finding_html = (
        "<strong>Key finding</strong> "
        f"Across the Mar-May 2026 trailing quarter, {PRIMARY_PRODUCT_DISPLAY} actualized at "
        f"<strong>{fmt_money(cum_actual)}</strong> but the published stats forecast summed to "
        f"<strong>{fmt_money(cum_stats)}</strong> -- a cumulative overage of "
        f"<strong>{fmt_money(cum['stats_abs_err'])}</strong> ({fmt_pct(cum_stats, cum_actual)}). "
        f"Marketing summed to <strong>{fmt_money(cum_mkt)}</strong>, a far smaller "
        f"<strong>{fmt_money(cum['mkt_abs_err'])}</strong> overage ({fmt_pct(cum_mkt, cum_actual)}). "
        f"Stats carries <strong>{cum['stats_share_pct']}%</strong> of the combined dollar miss -- this is a "
        f"stats-model-driven quarter, and almost the entire stats overage is a single isolated month: "
        f"the May-cycle forecast published <strong>{fmt_money(focal_stats)}</strong> for a May that "
        f"landed at <strong>{fmt_money(focal_actual)}</strong> ({stats_x}x actual), with the same cycle "
        f"publishing only {fmt_money(june_in_focal)} for June and a twin {fmt_money(feb27_in_focal)} spike "
        f"at Feb-2027 -- the explosive-constituent blend artifact, not a demand readout."
    )

    big_picture_html = (
        f"Over the trailing three months (Mar-Apr-May 2026), {PRIMARY_PRODUCT_DISPLAY} shipped "
        f"<strong>{fmt_money(cum_actual)}</strong> while the published stats forecast called "
        f"<strong>{fmt_money(cum_stats)}</strong> ({fmt_pct(cum_stats, cum_actual)}) and marketing called "
        f"<strong>{fmt_money(cum_mkt)}</strong> ({fmt_pct(cum_mkt, cum_actual)}). The miss is lopsided: "
        f"March and April stats were close to actual, so the entire stats overage is the May spike -- a "
        f"single-cycle jump to {fmt_money(focal_stats)} that no demand signal supports (April bookings were "
        f"{fmt_money(_val(can_for_chart, 'month_start', 'bookings', pd.Timestamp('2026-04-01')))}, the "
        f"close-month pipeline for May was falling, and the same cycle published {fmt_money(june_in_focal)} "
        f"for June). Marketing's smaller overage is a steadier, judgment-driven drift rather than a model "
        f"artifact."
    )

    generated_date = datetime.now().strftime("%Y-%m-%d")

    return HTML_TEMPLATE.format(
        can_json=can_json,
        kpi_json=kpi_json,
        cum_json=cum_json,
        monthly_json=monthly_json,
        hero_json=hero_json,
        traj_json=traj_json,
        curve_json=curve_json,
        rankings_json=rankings_json,
        sf_json=sf_json,
        pipeline_fwd_json=pipeline_fwd_json,
        actuals_fwd_json=actuals_fwd_json,
        leaderboard_json=leaderboard_json,
        key_finding_html=key_finding_html,
        big_picture_html=big_picture_html,
        has_leaderboard=("true" if lb_rows else "false"),
        cum_actual_fmt=fmt_money(cum_actual),
        cum_stats_fmt=fmt_money(cum_stats),
        cum_mkt_fmt=fmt_money(cum_mkt),
        cum_stats_abs_fmt=fmt_money(cum["stats_abs_err"]),
        cum_mkt_abs_fmt=fmt_money(cum["mkt_abs_err"]),
        stats_share_pct=cum["stats_share_pct"],
        focal_stats_fmt=fmt_money(focal_stats),
        focal_actual_fmt=fmt_money(focal_actual),
        focal_mkt_fmt=fmt_money(focal_mkt),
        june_fmt=fmt_money(june_in_focal),
        feb27_fmt=fmt_money(feb27_in_focal),
        explosive_model=explosive["model"],
        explosive_mae_fmt=fmt_money(explosive["mae"]),
        explosive_bias_fmt=fmt_money(explosive["bias"]),
        explosive_wape=round(explosive["wape_pct"]),
        pipe_focal_feb=fmt_money(pipe_focal_feb),
        pipe_focal_mar=fmt_money(pipe_focal_mar),
        pipe_focal_apr=fmt_money(pipe_focal_apr),
        sf_open_first=sf_open_first,
        sf_open_last=sf_open_last,
        sf_price_first_fmt=fmt_money(sf_price_first),
        sf_price_last_fmt=fmt_money(sf_price_last),
        generated_date=generated_date,
    )


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Midmark Forecast Investigation - Stainless Steel Kennels D300 - Mar-May 2026 cumulative</title>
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

  .traj-row {{ display: grid; grid-template-columns: repeat(3, 1fr); gap: 18px; margin-top: 12px; }}
  .traj-card {{ background: #fff; border: 1px solid rgba(227,232,239,.85); border-radius: 12px; padding: 14px 14px 6px; box-shadow: var(--shadow-sm); }}
  .traj-card h4 {{ margin: 0 0 2px; color: var(--navy); font-size: 12px; letter-spacing: 1px; text-transform: uppercase; }}
  .traj-card .note {{ font-size: 11.5px; color: var(--muted); margin: 0 0 6px; line-height: 1.4; min-height: 30px; }}
  .traj-card .chart-wrap {{ height: 200px; margin: 4px 0; }}
  @media (max-width: 1000px) {{ .traj-row {{ grid-template-columns: 1fr; }} }}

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
  tbody tr.total td {{ border-top: 2px solid var(--navy); font-weight: 700; color: var(--navy); }}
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
        <h1>Trailing-quarter forecast investigation
          <span class="accent">Stainless Steel Kennels &middot; D300 Animal Health &middot; Mar&ndash;May 2026 cumulative</span>
        </h1>
        <div class="meta">
          <span>BU <strong>D300 Animal Health</strong></span>
          <span>Product family <strong>Kennel Runs</strong></span>
          <span>Window <strong>Mar&ndash;Apr&ndash;May 2026</strong></span>
          <span>Generated <strong>{generated_date}</strong></span>
        </div>
      </div>
      <div class="pill"><span class="icon">&#128202;</span> Trailing 3 months &middot; SKU deep dive</div>
    </div>
  </header>

  <nav>
    <a href="#bigpicture">Big picture</a>
    <a href="#headline">Cumulative scorecard</a>
    <a href="#leaderboard">Where this sits</a>
    <a href="#why">Why</a>
    <a href="#bymonth">Month by month</a>
    <a href="#trajectory">Per-month trajectory</a>
    <a href="#anatomy">Anatomy of the spike</a>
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
      <h2>Cumulative scorecard - Mar through May 2026</h2>
      <p class="small">Four numbers for the trailing quarter: cumulative actual revenue, the published stats forecast summed across the three months, marketing's published forecast summed across the three months, and the share of the combined dollar miss carried by stats. All figures are dollars of revenue; each month's committed value is taken in its own final planning cycle.</p>
      <div class="kpi-grid">
        <div class="kpi actual">
          <div class="kpi-label">Actual (Mar-May $)</div>
          <div class="kpi-value" id="kpiActual"></div>
          <span class="kpi-delta" style="background:#F1F5F9;color:var(--mm-blue);">revenue shipped</span>
        </div>
        <div class="kpi stats">
          <div class="kpi-label">Stats forecast (cum)</div>
          <div class="kpi-value" id="kpiStats"></div>
          <span class="kpi-delta" id="kpiStatsDelta"></span>
        </div>
        <div class="kpi marketing">
          <div class="kpi-label">Marketing forecast (cum)</div>
          <div class="kpi-value" id="kpiMkt"></div>
          <span class="kpi-delta" id="kpiMktDelta"></span>
        </div>
        <div class="kpi stats-rerun">
          <div class="kpi-label">Stats share of $ miss</div>
          <div class="kpi-value" id="kpiShare"></div>
          <span class="kpi-delta" id="kpiShareDelta"></span>
        </div>
      </div>
      <div class="takeaway">
        <strong>Reframe.</strong> The trailing-3-month revenue-miss ranking flags this SKU because the cumulative forecast ran far above what shipped. But the two forecasters are not equally responsible: stats over-called the quarter by <strong>{cum_stats_abs_fmt}</strong> while marketing over-called it by only <strong>{cum_mkt_abs_fmt}</strong>. Stats carries <strong>{stats_share_pct}%</strong> of the combined dollar miss, and nearly all of that is one isolated month &mdash; the May-cycle stats forecast of <strong>{focal_stats_fmt}</strong> against a <strong>{focal_actual_fmt}</strong> May actual. March and April stats were close to actual. This is a stats-model artifact concentrated in a single month, not a quarter-long demand misread.
      </div>
    </div>
  </section>

  <section id="leaderboard" style="display:none;">
    <div class="panel">
      <h2>Where this sits - May revenue-miss leaderboard</h2>
      <p class="small">Companion context from the May revenue-miss ranking (combined absolute revenue error = |stats error| + |marketing error|, both vs actual). Dollar values over $1M shown as $X.XM.</p>
      <table id="tblLeaderboard">
        <thead>
          <tr>
            <th class="num">#</th><th>Product</th><th>BU</th><th>Family</th>
            <th class="num">Actual</th><th class="num">Stats fcst</th><th class="num">Marketing fcst</th>
            <th class="num">Stats err</th><th class="num">Mkt err</th><th class="num">Combined |err|</th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </section>

  <section id="why">
    <div class="panel accent">
      <h2>Why the quarter missed</h2>
      <p class="small">Three reasons the cumulative forecast ran above the Mar-May actual. The stats and marketing misses have different mechanics and different sizes &mdash; beats 1 and 2 explain the (dominant) stats overage, beat 3 explains marketing's smaller drift.</p>
      <div class="beat-grid">
        <div class="beat">
          <div class="beat-num">1</div>
          <h3>One explosive month carries the whole stats overage</h3>
          <p>March and April stats tracked close to actual; the entire <strong>{cum_stats_abs_fmt}</strong> cumulative stats overage is the May spike. The May-cycle stats value (<strong>{focal_stats_fmt}</strong>) is an isolated single-month spike in the published curve &mdash; the same cycle published only {june_fmt} for June and carries a twin spike at Feb-2027. That shape is the fingerprint of a forward-explosive constituent winning the blend at one horizon, not a demand level-shift.</p>
          <a href="#anatomy" class="beat-link">See the anatomy &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">2</div>
          <h3>A lumpy project series gave it fuel</h3>
          <p>First shipment <strong>Aug-2024</strong>; the series is project-driven dollars with violent swings. A large November-2025 booking shipped through as a <strong>$1.1M February-2026</strong> spike, and April-2026 shipped $639,605 against thinner bookings. A model trained through April saw two big up-months in its recent observations of a young history &mdash; exactly the conditions where over-differenced SARIMA paths explode forward.</p>
          <a href="#history" class="beat-link">See the history &rarr;</a>
        </div>
        <div class="beat">
          <div class="beat-num">3</div>
          <h3>Marketing drifted up against a softening pipeline</h3>
          <p>Marketing's cumulative overage was a far smaller <strong>{cum_mkt_abs_fmt}</strong>, and it came mostly from raising the May commitment to <strong>{focal_mkt_fmt}</strong> in its final cycle for May. But the probability-weighted pipeline carried for the <em>May close month</em> was falling across snapshots ({pipe_focal_feb} &rarr; {pipe_focal_mar} &rarr; {pipe_focal_apr}), and the latest pipeline reading ended up closer to the {focal_actual_fmt} actual than either forecaster's headline number.</p>
          <a href="#signals" class="beat-link">See the pipeline &rarr;</a>
        </div>
      </div>
    </div>
  </section>

  <section id="bymonth">
    <div class="panel accent">
      <h2>Q: How does the miss break down month by month?</h2>
      <p class="small">Each month's published stats value (its own final cycle), marketing's committed value, and the realized actual, plus signed dollar errors. The chart shows where the cumulative overage concentrates; the table totals to the cumulative scorecard above. Error percentages are whole numbers.</p>
      <div class="legend-row">
        <span><span class="legend-swatch" style="background:var(--mm-blue);"></span>Actual revenue</span>
        <span><span class="legend-swatch" style="background:var(--sky);"></span>Stats forecast</span>
        <span><span class="legend-swatch" style="background:var(--orange);"></span>Marketing forecast</span>
      </div>
      <div class="chart-wrap"><canvas id="chByMonth"></canvas></div>
      <table id="tblByMonth">
        <thead>
          <tr><th>Month</th><th class="num">Actual ($)</th><th class="num">Stats ($)</th><th class="num">Stats err</th><th class="num">Marketing ($)</th><th class="num">Mkt err</th></tr>
        </thead>
        <tbody></tbody>
      </table>
      <div class="warn">
        <strong>The overage is not spread evenly.</strong> Strip May out and the stats forecast for Mar+Apr is within range of those two months' actuals; it is the May spike alone that turns a near-on-target quarter into a {cum_stats_abs_fmt} stats overage. Marketing's smaller miss is steadier across the three months. A trailing-3-month ranking sums these, which is why this SKU surfaces &mdash; but the diagnosis is a single-month stats artifact, not a quarter-long bias.
      </div>
    </div>
  </section>

  <section id="trajectory">
    <div class="panel accent">
      <h2>Q: How did each target month's forecast move across the planning cycles?</h2>
      <p class="small">One small-multiple per target month. Each shows the published stats value per forecast cycle and marketing's snapshot per cycle, walking from the earliest cycle to the month's own cycle inclusive. The same-month marketing point is the carryover restatement of the prior cycle's commitment. The dashed line is the realized actual. No Jan-cycle marketing snapshot exists because D300 was not included in the Jan-2026 marketing load. All values are dollars.</p>
      <div class="traj-row" id="trajRow"></div>
      <div class="takeaway">
        <strong>What the small multiples show.</strong> March and April stayed in a moderate band across every cycle and ended near their actuals. May is the outlier: stats sat in a several-hundred-thousand-dollar band for four cycles, then the final cycle jumped it to {focal_stats_fmt} &mdash; the largest single-cycle move on this SKU in 2026, in the wrong direction, at the shortest horizon where forecasts are normally most accurate. Marketing's lines are flatter; its only material move was the May raise.
      </div>
    </div>
  </section>

  <section id="anatomy">
    <div class="panel accent">
      <h2>Q: Is the May spike a demand readout or a model artifact?</h2>
      <p class="small">Two pieces of published evidence about the focal month. First, the shape: the full curve the May cycle published, by target month. A genuine demand-driven level shift lifts neighboring months together; an explosive constituent that wins one horizon's blend weight produces an isolated spike. Second, the publish-time candidate evaluation logged when the May cycle ran.</p>
      <h3>The May-cycle published curve - isolated spike, twin echo</h3>
      <div class="chart-wrap"><canvas id="chCurve"></canvas></div>
      <div class="warn">
        <strong>The shape is the tell.</strong> May-2026 (<strong>{focal_stats_fmt}</strong>) sits far above the {june_fmt} the same cycle published for June, and every month from June through January-2027 lands in a tight band &mdash; then Feb-2027 spikes to {feb27_fmt} again. An isolated spike with a 9-months-later twin is not a demand pattern; it is the signature of a forward-explosive constituent model winning the blend weight at specific horizons.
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
        <strong>Reading the table.</strong> The {explosive_model} candidate's validation error ({explosive_mae_fmt} MAE, {explosive_wape}% WAPE, {explosive_bias_fmt} bias) marks it as forward-explosive on this series &mdash; its forecasts run far above what actually ships. The blend that was published carries a much better aggregate score, which is exactly why this failure mode is dangerous: the blend looks healthy on average while a single horizon (May, and the Feb-2027 echo) inherits the explosive constituent's value. This matches the published-curve shape above and the artifact class already fixed on other SKUs via SARIMA order overrides.
      </div>
    </div>
  </section>

  <section id="history">
    <div class="panel">
      <h2>Q: What does the underlying history look like?</h2>
      <p class="small">Monthly dollar shipments (line) overlaid with monthly dollar bookings (bars), Jul-2024 (launch) through May-2026. This is a young, lumpy, project-driven series: the Feb-2026 ~$1.1M shipment spike traces back to a large Nov-2025 booking, and months swing several-fold peak-to-trough routinely. Across the Mar-May window, May's {focal_actual_fmt} is the lowest of the three &mdash; soft shipment timing on a thinning order book rather than a demand collapse.</p>
      <div class="chart-wrap tall"><canvas id="chHistory"></canvas></div>
      <h3>2026 scoreboard - published forecasts vs actuals</h3>
      <p class="small">One published stats value per month (the operational forecast) and marketing's latest cycle value per month, against realized actuals. The Mar-May investigation window is highlighted. Error percentages are whole numbers.</p>
      <table id="tbl2026">
        <thead>
          <tr><th>Month</th><th class="num">Actual ($)</th><th class="num">Stats ($)</th><th class="num">Stats err</th><th class="num">Marketing ($)</th><th class="num">Mkt err</th></tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
  </section>

  <section id="signals">
    <div class="panel">
      <h2>Q: What was the Salesforce pipeline saying across the quarter?</h2>
      <p class="small">Pipeline signals from <code>fact_salesforce_monthly_summary_raw</code>: open opportunities (cumulative active deals), new opportunities (newly opened that month), and total open pipeline value. Stats consumes these as SARIMAX exogenous features; marketing reads the same opportunities through Salesforce reports. Window: Jul-2024 through May-2026.</p>
      <h3>Open and new opportunities</h3>
      <div class="chart-wrap"><canvas id="chSf"></canvas></div>

      <h3>Pipeline dollar value</h3>
      <p class="small">Sum of Total Price across open opportunities. The aggregate funnel widened steadily through the spring &mdash; the bullish backdrop both forecasters were looking at.</p>
      <div class="chart-wrap short"><canvas id="chSfPipeline"></canvas></div>

      <h3>Pipeline predictions vs actuals - did each snapshot get close?</h3>
      <p class="small"><em>What this chart shows:</em> Grouped bars per close month, one bar per <strong>pipeline snapshot</strong> (Jan-26 through May-26, faded to vivid). Each bar is the probability-weighted <strong>factored revenue ($)</strong> that snapshot was carrying for that close month (stage 4-7 opportunities, next 4 close months per snapshot). The bold dark markers show <strong>actual shipped dollars</strong>. Stainless Steel Kennels is dollar-denominated, so bars and markers share one $ axis.</p>
      <div class="chart-wrap" style="height:380px;"><canvas id="chSfPipelineVol"></canvas></div>

      <div class="takeaway">
        <strong>Synthesis - which pipeline case is this?</strong> The aggregate funnel strengthened (open opportunities {sf_open_first} &rarr; {sf_open_last}, total value {sf_price_first_fmt} &rarr; {sf_price_last_fmt}, Jan &rarr; May), but the close-month-specific signal told the opposite story: factored revenue carried for the <em>May close month</em> fell across snapshots &mdash; {pipe_focal_feb} (Feb snap) &rarr; {pipe_focal_mar} (Mar) &rarr; {pipe_focal_apr} (Apr) &mdash; as deals pushed out of May, and the actuals weakened with it. This is the <em>weakening-pipeline / weakening-actuals</em> case at the grain that matters: the demand softening for the focal month was visible in the shared leading signal before the month opened, so the marketing miss is one of responsiveness, not signal availability. The stats spike is separate &mdash; it was a model artifact, not a pipeline readout (the pipeline never supported {focal_stats_fmt} for May at any snapshot).
      </div>
      <div class="recommend">
        <strong>What the per-snapshot pipeline chart adds.</strong> The factored-pipeline reading for the May close month was closer to the {focal_actual_fmt} actual than either headline forecast: the Apr-snapshot carried {pipe_focal_apr} against a {focal_actual_fmt} actual, while marketing committed {focal_mkt_fmt} and stats published {focal_stats_fmt}. Marketing's final-cycle raise moved <em>away</em> from the pipeline signal it had access to. This is the cleanest case in the report for weighting probability-weighted factored pipeline more heavily than the aggregate funnel trajectory when setting near-month forecasts on this SKU.
      </div>
    </div>
  </section>

  <section id="recs">
    <div class="panel accent">
      <h2>What this investigation recommends</h2>
      <div class="recommend">
        <strong>1. Apply the SARIMA order-override remedy to Stainless Steel Kennels.</strong> The May-cycle published value carries the isolated-spike artifact signature: a single-horizon spike against flat neighbors, a twin spike at Feb-2027, and a publish-time candidate evaluation showing the {explosive_model} constituent with a {explosive_bias_fmt} bias. Other SKUs with this exact pattern were fixed by overriding the over-differenced SARIMA order (reducing the differencing) so the constituent can no longer explode forward; review this SKU's order the same way before the next cycle, and correct the published curve via a scoped single-SKU reload rather than a full re-run.
      </div>
      <div class="recommend">
        <strong>2. Add a pre-publish isolated-spike guard.</strong> Any published month that exceeds roughly 2x the median of its adjacent months within the same cycle should be flagged for human review before upload. This SKU's May and Feb-2027 would both have tripped it, and the same guard would have caught the earlier isolated-spike incidents on other SKUs &mdash; a far cheaper control than a quarter-end review.
      </div>
      <div class="recommend">
        <strong>3. Anchor near-month marketing revisions to close-month factored pipeline.</strong> Marketing's only material 2026 revision on this SKU (the May raise) moved against a falling factored-pipeline reading for the May close month &mdash; and the pipeline reading beat both headline forecasts. For project-driven dollar SKUs like the kennel lines, the probability-weighted close-month pipeline is a better near-month anchor than the aggregate funnel value, which can widen while specific close months thin out.
      </div>
      <div class="warn">
        <strong>What this investigation does NOT conclude.</strong> The trailing-quarter ranking sums three months, but the diagnosis is narrow: the cumulative stats overage is one isolated month (May), and March and April stats were close to actual. {focal_actual_fmt} is within this SKU's historical range of quiet months, and bookings stayed mid-range. The stats fix here is surgical (one constituent's order on one SKU), not a rebuild &mdash; and marketing's overage was modest. Treat the recommendations as guardrails for the next 2-3 cycles, not a blanket downward correction.
      </div>
    </div>
  </section>

</div>

<script>
const DATA = {{
  canonical: {can_json},
  kpi: {kpi_json},
  cum: {cum_json},
  monthly: {monthly_json},
  hero: {hero_json},
  trajectories: {traj_json},
  curve: {curve_json},
  rankings: {rankings_json},
  sf: {sf_json},
  pipeline_fwd: {pipeline_fwd_json},
  actuals_fwd: {actuals_fwd_json},
  leaderboard: {leaderboard_json},
  hasLeaderboard: {has_leaderboard}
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
  const cum = DATA.cum;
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
  setText('kpiStats', fmtMoney(kpi.stats));
  setText('kpiMkt', fmtMoney(kpi.marketing));
  setText('kpiShare', Math.round(cum.stats_share_pct) + '%');
  applyDelta('kpiStatsDelta', fmtPctText(kpi.stats_pct), deltaClass(kpi.stats_pct));
  applyDelta('kpiMktDelta', fmtPctText(kpi.marketing_pct), deltaClass(kpi.marketing_pct));
  applyDelta('kpiShareDelta', 'stats-driven miss', 'bad');
}})();

/* -------- LEADERBOARD TABLE (optional sibling context) -------- */
(function renderLeaderboard() {{
  const sec = document.getElementById('leaderboard');
  const tbody = document.querySelector('#tblLeaderboard tbody');
  if (!tbody || !DATA.hasLeaderboard || !DATA.leaderboard || !DATA.leaderboard.length) return;
  if (sec) sec.style.display = '';
  function errCell(v) {{
    const cls = v >= 0 ? 'bad' : 'good';
    const sign = v >= 0 ? '+' : '';
    return '<td class="num ' + cls + '">' + sign + fmtMoney(v) + '</td>';
  }}
  tbody.innerHTML = DATA.leaderboard.map(r => {{
    return '<tr' + (r.is_primary ? ' class="hl"' : '') + '>' +
      '<td class="num">' + r.rank + '</td>' +
      '<td>' + r.product + '</td>' +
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

/* -------- BY-MONTH GROUPED BAR + TABLE -------- */
(function renderByMonth() {{
  const rows = DATA.monthly || [];
  const canvas = document.getElementById('chByMonth');
  if (canvas && rows.length) {{
    const labels = rows.map(r => monthLabel(r.month));
    new Chart(canvas, {{
      type: 'bar',
      data: {{ labels: labels, datasets: [
        {{ label: 'Actual', data: rows.map(r => r.actual),
           backgroundColor: 'rgba(35,97,146,.85)', borderColor: COLOR.blue,
           borderWidth: 1, borderRadius: 4, categoryPercentage: .7, barPercentage: .85 }},
        {{ label: 'Stats forecast', data: rows.map(r => r.stats),
           backgroundColor: 'rgba(79,182,224,.85)', borderColor: COLOR.lightBlue,
           borderWidth: 1, borderRadius: 4, categoryPercentage: .7, barPercentage: .85 }},
        {{ label: 'Marketing forecast', data: rows.map(r => r.marketing),
           backgroundColor: 'rgba(255,130,0,.85)', borderColor: COLOR.orange,
           borderWidth: 1, borderRadius: 4, categoryPercentage: .7, barPercentage: .85 }}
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
          y: {{ title: {{ display: true, text: '$ per month' }}, beginAtZero: true,
                grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => fmtAxisMoney(v) }} }},
          x: {{ grid: {{ display: false }} }}
        }},
        animation: {{ duration: 1000, easing: 'easeOutQuart' }}
      }}
    }});
  }}
  const tbody = document.querySelector('#tblByMonth tbody');
  if (tbody && rows.length) {{
    function pctCell(fcst, act) {{
      if (fcst == null || act == null || !Number(act)) return '<td class="num">n/a</td>';
      const p = Math.round((Number(fcst) - Number(act)) / Number(act) * 100);
      const cls = Math.abs(p) < 15 ? 'good' : (p > 0 ? 'bad' : '');
      const sign = p >= 0 ? '+' : '';
      return '<td class="num ' + cls + '">' + sign + p + '%</td>';
    }}
    let html = rows.map(r =>
      '<tr>' +
      '<td>' + monthLabel(r.month) + '</td>' +
      '<td class="num">' + fmtMoney(r.actual) + '</td>' +
      '<td class="num">' + fmtMoney(r.stats) + '</td>' +
      pctCell(r.stats, r.actual) +
      '<td class="num">' + fmtMoney(r.marketing) + '</td>' +
      pctCell(r.marketing, r.actual) +
      '</tr>'
    ).join('');
    const cum = DATA.cum;
    html += '<tr class="total">' +
      '<td>Mar-May total</td>' +
      '<td class="num">' + fmtMoney(cum.actual) + '</td>' +
      '<td class="num">' + fmtMoney(cum.stats) + '</td>' +
      pctCell(cum.stats, cum.actual) +
      '<td class="num">' + fmtMoney(cum.marketing) + '</td>' +
      pctCell(cum.marketing, cum.actual) +
      '</tr>';
    tbody.innerHTML = html;
  }}
}})();

/* -------- PER-MONTH TRAJECTORY SMALL MULTIPLES -------- */
(function renderTrajectories() {{
  const row = document.getElementById('trajRow');
  const trajs = DATA.trajectories || [];
  if (!row || !trajs.length) return;
  trajs.forEach((t, i) => {{
    const card = document.createElement('div');
    card.className = 'traj-card';
    const cid = 'chTraj' + i;
    card.innerHTML = '<h4>' + t.label + '</h4>' +
      '<div class="chart-wrap"><canvas id="' + cid + '"></canvas></div>';
    row.appendChild(card);
    const labels = t.cycles.map(c => c + ' cyc');
    const actualLine = t.cycles.map(_ => (t.actual == null ? null : Number(t.actual)));
    new Chart(document.getElementById(cid), {{
      type: 'line',
      data: {{ labels: labels, datasets: [
        {{ label: 'Stats', data: t.stats.map(v => v == null ? null : Number(v)),
           borderColor: COLOR.lightBlue, backgroundColor: 'rgba(79,182,224,.10)',
           borderWidth: 2.5, pointRadius: 4, pointHoverRadius: 7, tension: .3,
           pointBackgroundColor: COLOR.lightBlue, spanGaps: true }},
        {{ label: 'Marketing', data: t.marketing.map(v => v == null ? null : Number(v)),
           borderColor: COLOR.orange, backgroundColor: 'rgba(255,130,0,.10)',
           borderWidth: 2.5, pointRadius: 4, pointHoverRadius: 7, tension: .3,
           pointBackgroundColor: COLOR.orange, spanGaps: true }},
        {{ label: 'Actual', data: actualLine,
           borderColor: COLOR.blue, borderDash: [5, 4], borderWidth: 2,
           pointRadius: 0, pointHoverRadius: 0, fill: false }}
      ] }},
      options: {{
        responsive: true, maintainAspectRatio: false,
        plugins: {{
          legend: {{ display: i === 0, position: 'bottom', labels: {{ usePointStyle: true, boxWidth: 8, font: {{ size: 10 }} }} }},
          tooltip: Object.assign({{}}, tooltipBase, {{
            callbacks: {{ label: c => ' ' + c.dataset.label + ': ' + (c.parsed.y == null ? 'n/a' : fmtMoney(c.parsed.y)) }}
          }})
        }},
        scales: {{
          y: {{ grid: {{ color: 'rgba(91,107,128,.10)' }}, ticks: {{ callback: v => fmtAxisMoney(v), font: {{ size: 10 }} }} }},
          x: {{ grid: {{ display: false }}, ticks: {{ font: {{ size: 10 }} }} }}
        }},
        interaction: {{ mode: 'index', intersect: false }},
        animation: {{ duration: 900, easing: 'easeOutQuart' }}
      }}
    }});
  }});
}})();

/* -------- FOCAL-CYCLE PUBLISHED CURVE: isolated spike + twin echo -------- */
(function renderCurve() {{
  const canvas = document.getElementById('chCurve');
  if (!canvas || !DATA.curve || !DATA.curve.length) return;
  const labels = DATA.curve.map(r => monthLabel(r.forecast_month));
  const vals   = DATA.curve.map(r => Number(r.value));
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

/* -------- 2026 SCOREBOARD TABLE (window highlighted) -------- */
(function render2026Table() {{
  const tbody = document.querySelector('#tbl2026 tbody');
  if (!tbody) return;
  const rows = (DATA.canonical || []).filter(r => r.month_start >= '2026-01-01' && r.month_start <= '2026-05-01');
  if (!rows.length) return;
  const windowSet = new Set(['2026-03-01', '2026-04-01', '2026-05-01']);
  function pctCell(fcst, act) {{
    if (fcst == null || act == null || !Number(act)) return '<td class="num">n/a</td>';
    const p = Math.round((Number(fcst) - Number(act)) / Number(act) * 100);
    const cls = Math.abs(p) < 15 ? 'good' : (p > 0 ? 'bad' : '');
    const sign = p >= 0 ? '+' : '';
    return '<td class="num ' + cls + '">' + sign + p + '%</td>';
  }}
  tbody.innerHTML = rows.map(r => {{
    const hl = windowSet.has(r.month_start) ? ' class="hl"' : '';
    return '<tr' + hl + '>' +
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
footer.innerHTML = '<div>Sources: fact_actuals_monthly, fact_forecast_monthly (recommended_model, dedup latest-per-run_month), vw_forecast_upload_monthly, vw_marketing_forecast_monthly_2026_history (PROD_7309), fact_model_rankings (publish-time candidate evaluation), fact_salesforce_monthly_summary_raw, fact_salesforce_pipeline_snapshot_raw + fact_sf_product_reference_raw. All amounts in dollars. Backend: frozen SQL Server LocalDB copy of Forecast_Database (complete through May 2026).</div><div class="footer-logo"><span class="footer-logo-mark">M</span> midmark</div>';
document.querySelector('.container').appendChild(footer);

</script>
</body>
</html>
"""


if __name__ == "__main__":
    main()
