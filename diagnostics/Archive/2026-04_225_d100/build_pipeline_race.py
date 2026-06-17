"""
225 D100 -- animated "pipeline race" side-test.

Builds a single self-contained HTML (225_d100_pipeline_race.html) that animates
factored pipeline units by close month as snapshots roll from Jan-26 -> May-26.
Marketing forecast (orange line) and realized actuals (black diamonds) overlay
each frame. Does NOT modify build_investigation.py or 225_d100_investigation.html.

Run from this folder:
    python build_pipeline_race.py
"""
from __future__ import annotations

import json
import sys
import warnings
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

PRIMARY_PRODUCT = "225"
PRIMARY_BU = "D100"

SNAPSHOT_MIN = "2026-01-01"
SNAPSHOT_MAX = "2026-05-01"
CLOSE_MONTH_MIN = pd.Timestamp("2026-01-01")
CLOSE_MONTH_MAX = pd.Timestamp("2026-09-01")
TODAY = pd.Timestamp.today().normalize()

DEFAULT_FRAME_MS = 1500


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


def pull_pipeline() -> pd.DataFrame:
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
                TRY_CAST(SUBSTRING(JSON_VALUE(p.row_payload_json, '$.Stage'), 1, 1) AS int) AS stage_num,
                UPPER(JSON_VALUE(p.row_payload_json, '$."Current OSC Product Name"')) AS osc_name_upper
              FROM fact_salesforce_pipeline_snapshot_raw p
             WHERE p.business_unit = ?
               AND p.month_value >= ?
               AND p.month_value <= ?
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
            SUM(factored_qty) AS sum_factored_quantity
          FROM keyed
         WHERE close_date IS NOT NULL
           AND stage_num BETWEEN 4 AND 7
           AND close_date >= snapshot_month
           AND group_key = ?
         GROUP BY snapshot_month, YEAR(close_date), MONTH(close_date)
         ORDER BY snapshot_month, close_month
        """,
        (PRIMARY_BU, SNAPSHOT_MIN, SNAPSHOT_MAX, PRIMARY_PRODUCT),
    )


def pull_marketing() -> pd.DataFrame:
    return q(
        """
        SELECT snapshot_month, forecast_month, forecast_quantity
          FROM vw_marketing_forecast_monthly_2026_history
         WHERE bu_code = 'D100'
           AND product_code_raw = 'PROD_225'
           AND forecast_month >= ?
           AND forecast_month <= ?
           AND snapshot_month >= ?
           AND snapshot_month <= ?
         ORDER BY snapshot_month, forecast_month
        """,
        (
            CLOSE_MONTH_MIN.date(),
            CLOSE_MONTH_MAX.date(),
            SNAPSHOT_MIN,
            SNAPSHOT_MAX,
        ),
    )


def pull_actuals() -> pd.DataFrame:
    # `actuals` is the unit-denominated column for SKU 225; `bookings` is
    # dollars per reference_bookings_denomination_varies_by_sku. The main
    # investigation script also uses `actuals` for the canonical units series.
    return q(
        """
        SELECT month_start, actuals
          FROM fact_actuals_monthly
         WHERE bu_code = 'D100'
           AND product_code = '225'
           AND month_start >= ?
           AND month_start <= ?
         ORDER BY month_start
        """,
        (CLOSE_MONTH_MIN.date(), CLOSE_MONTH_MAX.date()),
    )


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>225 D100 -- Pipeline Race</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  body { font-family: 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
         background: #f5f7fa; color: #1f2937; margin: 0; padding: 32px; }
  .container { max-width: 1100px; margin: 0 auto; }
  .card { background: #ffffff; padding: 24px 28px; border-radius: 12px;
          box-shadow: 0 2px 8px rgba(0,0,0,0.08); margin-bottom: 24px; }
  h1 { font-size: 22px; margin: 0 0 8px; color: #003366; }
  h3#raceCaption { font-size: 20px; margin: 0 0 14px; color: #1f2937;
                  font-weight: 500; letter-spacing: 0.2px; }
  .sub { color: #6b7280; font-size: 13px; margin: 0 0 18px; line-height: 1.5; }
  .small { font-size: 13px; color: #4b5563; line-height: 1.6; margin: 18px 0 0; }
  .chart-wrap { position: relative; height: 440px; }
  canvas { display: block; }
  .controls { display: flex; align-items: center; gap: 14px;
              margin-top: 18px; flex-wrap: wrap; }
  .controls button { font-size: 14px; padding: 9px 18px; border: none;
                     background: #003366; color: #ffffff; border-radius: 6px;
                     cursor: pointer; min-width: 120px; font-weight: 500; }
  .controls button:hover { background: #0a4a82; }
  .controls input[type="range"] { flex: 1; min-width: 220px;
                                  accent-color: #003366; }
  .controls select { font-size: 13px; padding: 7px 10px; border-radius: 6px;
                    border: 1px solid #d1d5db; background: #ffffff;
                    color: #1f2937; }
  .label { font-size: 12px; color: #6b7280; text-transform: uppercase;
           letter-spacing: 0.8px; }
  code { background: #eef1f5; padding: 1px 5px; border-radius: 4px;
         font-size: 12px; }
</style>
</head>
<body>
<div class="container">
  <div class="card">
    <h1>225 D100 -- Pipeline race (Jan-26 -> May-26 snapshots)</h1>
    <p class="sub">Hit Play. Watch how factored (probability-weighted) pipeline units at each forward close month evolve as snapshots roll forward. Marketing's forecast (orange dashed line) and realized actuals (black diamonds) overlay each frame so you can see whether marketing's revisions tracked pipeline -- and whether either signal called the actual.</p>
    <h3 id="raceCaption">Snapshot: --</h3>
    <div class="chart-wrap"><canvas id="chRace"></canvas></div>
    <div class="controls">
      <button id="raceToggle">&#9654; Play</button>
      <span class="label">Snapshot</span>
      <input type="range" id="raceScrub" min="0" max="0" step="1" value="0">
      <span class="label">Speed</span>
      <select id="raceSpeed">
        <option value="2">0.5x</option>
        <option value="1" selected>1x</option>
        <option value="0.5">2x</option>
      </select>
    </div>
    <p class="small">
      <strong>How to read it.</strong> Each bar is the factored pipeline units for that close month, as of the snapshot in the caption. Bars are absent for close months already in the past at the active snapshot (the underlying SQL applies <code>close_date &ge; snapshot_month</code>). The orange line is marketing's forecast at that snapshot for each close month. Black diamonds are realized bookings actuals -- fixed across all frames because they don't change once booked.
    </p>
  </div>
</div>
<script>
const DATA = __DATA_JSON__;
const DEFAULT_FRAME_MS = __DEFAULT_FRAME_MS__;
const ctx = document.getElementById('chRace').getContext('2d');

const fmtSnap = (iso) => {
  const d = new Date(iso + 'T00:00:00');
  return d.toLocaleString('en-US', {month: 'short', year: 'numeric'});
};
const fmtClose = (iso) => {
  const d = new Date(iso + 'T00:00:00');
  return d.toLocaleString('en-US', {month: 'short'}) + '-' + String(d.getFullYear()).slice(2);
};
const labels = DATA.close_months.map(fmtClose);

const actualsData = DATA.close_months.map((cm) =>
  DATA.actuals[cm] === undefined ? null : DATA.actuals[cm]
);

function frameData(snapISO) {
  const pipe = DATA.pipeline[snapISO] || {};
  const mkt  = DATA.marketing[snapISO] || {};
  return {
    pipeline: DATA.close_months.map((cm) => pipe[cm] === undefined ? null : pipe[cm]),
    marketing: DATA.close_months.map((cm) => mkt[cm] === undefined ? null : mkt[cm]),
  };
}

const allPipelineVals = Object.values(DATA.pipeline).flatMap(o => Object.values(o));
const allMarketingVals = Object.values(DATA.marketing).flatMap(o => Object.values(o));
const allActualsVals = Object.values(DATA.actuals);
const allVals = [...allPipelineVals, ...allMarketingVals, ...allActualsVals].filter(v => v != null);
const yMax = allVals.length ? Math.max(...allVals) * 1.18 : 100;

const initial = frameData(DATA.snapshots[0]);

const chart = new Chart(ctx, {
  type: 'bar',
  data: {
    labels: labels,
    datasets: [
      {
        type: 'bar',
        label: 'Factored pipeline (units)',
        data: initial.pipeline,
        backgroundColor: 'hsla(195, 75%, 50%, 0.85)',
        borderColor: 'hsla(195, 75%, 35%, 1)',
        borderWidth: 1,
        order: 2,
      },
      {
        type: 'line',
        label: 'Marketing forecast',
        data: initial.marketing,
        borderColor: 'hsla(20, 80%, 50%, 0.95)',
        backgroundColor: 'hsla(20, 80%, 50%, 0.2)',
        borderWidth: 2.5,
        borderDash: [7, 4],
        pointRadius: 5,
        pointHoverRadius: 7,
        pointBackgroundColor: 'hsla(20, 80%, 50%, 1)',
        tension: 0.25,
        order: 1,
      },
      {
        type: 'scatter',
        label: 'Actual (booked)',
        data: actualsData,
        pointStyle: 'rectRot',
        pointRadius: 10,
        pointHoverRadius: 12,
        backgroundColor: 'hsla(0, 0%, 12%, 1)',
        borderColor: 'hsla(0, 0%, 12%, 1)',
        showLine: false,
        order: 0,
      },
    ],
  },
  options: {
    responsive: true,
    maintainAspectRatio: false,
    animation: { duration: 1100, easing: 'easeInOutCubic' },
    plugins: {
      legend: { position: 'top', labels: { usePointStyle: true } },
      tooltip: { mode: 'index', intersect: false },
    },
    scales: {
      x: { title: { display: true, text: 'Close month' },
           grid: { display: false } },
      y: { beginAtZero: true,
           title: { display: true, text: 'Units' },
           suggestedMax: yMax,
           ticks: { precision: 0 } },
    },
  },
});

const captionEl = document.getElementById('raceCaption');
const scrubEl = document.getElementById('raceScrub');
const toggleEl = document.getElementById('raceToggle');
const speedEl = document.getElementById('raceSpeed');

scrubEl.max = DATA.snapshots.length - 1;

let frameIdx = 0;
let playing = false;
let timer = null;

function applyFrame(idx) {
  const snap = DATA.snapshots[idx];
  const f = frameData(snap);
  chart.data.datasets[0].data = f.pipeline;
  chart.data.datasets[1].data = f.marketing;
  chart.update();
  captionEl.textContent = 'Snapshot: ' + fmtSnap(snap);
  scrubEl.value = idx;
}

function step() {
  frameIdx += 1;
  if (frameIdx >= DATA.snapshots.length) {
    frameIdx = DATA.snapshots.length - 1;
    pause();
    toggleEl.innerHTML = '&#8635; Replay';
    return;
  }
  applyFrame(frameIdx);
}

function play() {
  if (playing) return;
  if (frameIdx >= DATA.snapshots.length - 1) {
    frameIdx = 0;
    applyFrame(frameIdx);
  }
  playing = true;
  toggleEl.innerHTML = '&#10074;&#10074; Pause';
  const mult = parseFloat(speedEl.value);
  timer = setInterval(step, DEFAULT_FRAME_MS * mult);
}

function pause() {
  playing = false;
  if (timer) { clearInterval(timer); timer = null; }
  toggleEl.innerHTML = '&#9654; Play';
}

toggleEl.addEventListener('click', () => { playing ? pause() : play(); });
scrubEl.addEventListener('input', (e) => {
  pause();
  frameIdx = parseInt(e.target.value, 10);
  applyFrame(frameIdx);
  toggleEl.innerHTML = (frameIdx >= DATA.snapshots.length - 1)
    ? '&#8635; Replay'
    : '&#9654; Play';
});
speedEl.addEventListener('change', () => {
  if (playing) { pause(); play(); }
});

applyFrame(0);
</script>
</body>
</html>
"""


def build_html() -> None:
    print(f"Pulling 225 D100 pipeline {SNAPSHOT_MIN}..{SNAPSHOT_MAX}...", flush=True)
    pipeline_df = pull_pipeline()
    print(f"  pipeline rows: {len(pipeline_df)}", flush=True)

    print("Pulling 225 marketing forecast snapshots...", flush=True)
    marketing_df = pull_marketing()
    print(f"  marketing rows: {len(marketing_df)}", flush=True)

    print("Pulling 225 actuals...", flush=True)
    actuals_df = pull_actuals()
    print(f"  actuals rows: {len(actuals_df)}", flush=True)

    pipeline_df["snapshot_month"] = pd.to_datetime(pipeline_df["snapshot_month"])
    pipeline_df["close_month"] = pd.to_datetime(pipeline_df["close_month"])
    pipeline_df["sum_factored_quantity"] = (
        pd.to_numeric(pipeline_df["sum_factored_quantity"]).round(0)
    )

    marketing_df["snapshot_month"] = pd.to_datetime(marketing_df["snapshot_month"])
    marketing_df["forecast_month"] = pd.to_datetime(marketing_df["forecast_month"])
    marketing_df["forecast_quantity"] = (
        pd.to_numeric(marketing_df["forecast_quantity"]).round(0)
    )

    actuals_df["month_start"] = pd.to_datetime(actuals_df["month_start"])
    actuals_df["actuals"] = pd.to_numeric(actuals_df["actuals"]).round(0)

    snapshots = pd.date_range(SNAPSHOT_MIN, SNAPSHOT_MAX, freq="MS")
    close_months = pd.date_range(CLOSE_MONTH_MIN, CLOSE_MONTH_MAX, freq="MS")

    pipeline: dict[str, dict[str, int]] = {}
    for snap in snapshots:
        per_cm: dict[str, int] = {}
        rows = pipeline_df[pipeline_df["snapshot_month"] == snap]
        for _, r in rows.iterrows():
            cm = r["close_month"]
            if CLOSE_MONTH_MIN <= cm <= CLOSE_MONTH_MAX:
                per_cm[cm.strftime("%Y-%m-%d")] = int(r["sum_factored_quantity"])
        pipeline[snap.strftime("%Y-%m-%d")] = per_cm

    marketing: dict[str, dict[str, int]] = {}
    for snap in snapshots:
        per_cm = {}
        rows = marketing_df[marketing_df["snapshot_month"] == snap]
        for _, r in rows.iterrows():
            cm = r["forecast_month"]
            if CLOSE_MONTH_MIN <= cm <= CLOSE_MONTH_MAX:
                per_cm[cm.strftime("%Y-%m-%d")] = int(r["forecast_quantity"])
        marketing[snap.strftime("%Y-%m-%d")] = per_cm

    # Only show actuals for fully-closed months (strictly before current month).
    # The pull returns 0 for future close months and a partial figure for the
    # current month; both would mislead the chart.
    last_closed_month_start = pd.Timestamp(TODAY.year, TODAY.month, 1)
    actuals: dict[str, int] = {}
    for _, r in actuals_df.iterrows():
        ms = r["month_start"]
        if (CLOSE_MONTH_MIN <= ms <= CLOSE_MONTH_MAX
                and ms < last_closed_month_start
                and pd.notna(r["actuals"])
                and float(r["actuals"]) > 0):
            actuals[ms.strftime("%Y-%m-%d")] = int(r["actuals"])

    print("\nFrame-by-frame summary:", flush=True)
    for snap in snapshots:
        snap_iso = snap.strftime("%Y-%m-%d")
        pcount = len(pipeline.get(snap_iso, {}))
        mcount = len(marketing.get(snap_iso, {}))
        print(f"  {snap.strftime('%b-%Y')}: pipeline cms={pcount}, marketing cms={mcount}",
              flush=True)
    print(f"  actuals close months: {sorted(actuals.keys())}", flush=True)

    data = {
        "snapshots": [s.strftime("%Y-%m-%d") for s in snapshots],
        "close_months": [cm.strftime("%Y-%m-%d") for cm in close_months],
        "pipeline": pipeline,
        "marketing": marketing,
        "actuals": actuals,
        "today": TODAY.strftime("%Y-%m-%d"),
    }

    html = (
        HTML_TEMPLATE
        .replace("__DATA_JSON__", json.dumps(data))
        .replace("__DEFAULT_FRAME_MS__", str(DEFAULT_FRAME_MS))
    )

    out_path = DIAG_DIR / "225_d100_pipeline_race.html"
    out_path.write_text(html, encoding="utf-8")
    print(f"\nWrote {out_path}", flush=True)


if __name__ == "__main__":
    build_html()
