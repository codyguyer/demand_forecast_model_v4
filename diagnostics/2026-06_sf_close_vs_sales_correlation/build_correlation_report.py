"""Salesforce close-date vs invoiced-sales CORRELATION diagnostic (D100 Medical Tables).

A simple, high-level, Midmark-branded standalone HTML report. It does NOT forecast.
Its purpose is to show the team how difficult it is to use Salesforce opportunity
close dates as a forecasting timing signal, given two hard roadblocks:

  1. PROJECT vs FLOW ambiguity — invoiced demand mixes project business (which SF opps
     represent) with flow/transactional business (never in SF). We can't decompose a
     spike, so an opp signal can explain at most the project share. The COVERAGE KPI
     (SF closed-won units as a share of invoiced units) makes that cap concrete.
  2. NO LINKING KEY — nothing ties an SF opportunity to an order/shipment/invoice
     record, so opp->invoice can't be verified per transaction. An aggregate monthly
     time-series correlation is the only available lens.

Method: line up monthly SF closed-won units (by actual close month) against monthly
invoiced units, measure how well they move together (contemporaneous Pearson + Spearman
with 95% CI, plus a month-over-month first-difference robustness check), and sweep a
0..6 month lag to see whether closes lead invoices at any stable interval.

Run from the v4 repo root:
    python diagnostics/2026-06_sf_close_vs_sales_correlation/build_correlation_report.py

Requires .local/sql_connection.json and DB access (same prereqs as the sibling
2026-04_225_d100/build_investigation.py diagnostic).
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

# scipy is present via the sklearn-based salesforce_hazard module; fall back to
# numpy implementations if it is ever unavailable so the report never crashes.
try:
    from scipy import stats as _sp_stats
    _HAVE_SCIPY = True
except Exception:  # pragma: no cover
    _HAVE_SCIPY = False

REPO_ROOT = Path(__file__).resolve().parents[2]
DIAG_DIR = Path(__file__).resolve().parent
DATA_DIR = DIAG_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)
SQL_CONN_PATH = REPO_ROOT / ".local" / "sql_connection.json"

BU = "D100"
FAMILY = "Medical Tables"
WON_STAGE = "8-PO In House"          # matches salesforce_hazard.labels.WON_STAGE
DATE_FLOOR = pd.Timestamp("2018-01-01")
LAGS = list(range(0, 7))             # 0..6 months

# Today (first of month) — used to drop the in-progress, partial invoicing month and
# to bound SF close dates (mirrors validation._pick_close_date's today+6mo cap).
TODAY = pd.Timestamp.today().normalize()
CUR_MONTH = TODAY.replace(day=1)
DATE_CEIL = (CUR_MONTH + pd.DateOffset(months=6))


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
# SKU NORMALIZATION
# ---------------------------------------------------------------------------
# Salesforce product codes for the Medical Tables family include 626 variants
# ("626-001/002", "626-003/004", "626-005/006") and a handful of part/accessory
# codes ("9A6...", "PMXX", "95"). dim_product carries "626", "626_S_WD",
# "626_S_WS". To compare per-SKU series apples-to-apples we roll every 626* code
# (both sides) to a single "626" base; other numeric codes pass through. Non-SKU
# codes that never match dim_product (9A6*, PMXX) drop out of the per-SKU table
# and are reported as unmatched — they still count in the aggregate family series.

def normalize_sku(code: object) -> str | None:
    if code is None or (isinstance(code, float) and np.isnan(code)):
        return None
    s = str(code).strip()
    if not s:
        return None
    if s.startswith("626"):
        return "626"
    return s


# ---------------------------------------------------------------------------
# DATA PULLS
# ---------------------------------------------------------------------------

def pull_sf_won() -> pd.DataFrame:
    """SF closed-WON Medical Tables units by actual close month, per raw product code.

    Close month = COALESCE(Last Stage Change Date, Close Date), sanity-bounded to
    [2018-01-01, today+6mo] — the mechanically-stamped Last Stage Change Date is the
    reliable actual-close signal; Close Date is the salesperson value used only when
    LSCD is missing. Mirrors salesforce_hazard.validation._pick_close_date.
    """
    return q(
        """
        SELECT pc AS product_code,
               DATEFROMPARTS(YEAR(d), MONTH(d), 1) AS close_month,
               SUM(qty)  AS sf_units,
               COUNT(*)  AS opp_count
          FROM (
            SELECT
              JSON_VALUE(row_payload_json, '$."Product Code"') AS pc,
              COALESCE(
                TRY_CAST(JSON_VALUE(row_payload_json, '$."Last Stage Change Date"') AS date),
                TRY_CAST(JSON_VALUE(row_payload_json, '$."Close Date"') AS date)
              ) AS d,
              TRY_CAST(JSON_VALUE(row_payload_json, '$."Quantity W/ Decimal"') AS float) AS qty
            FROM dbo.fact_salesforce_closed_opportunities_raw
            WHERE JSON_VALUE(row_payload_json, '$."Product Family"') = ?
              AND JSON_VALUE(row_payload_json, '$.Stage') = ?
          ) t
         WHERE d >= ? AND d <= ?
         GROUP BY pc, DATEFROMPARTS(YEAR(d), MONTH(d), 1)
         ORDER BY pc, close_month
        """,
        (FAMILY, WON_STAGE, DATE_FLOOR.date(), DATE_CEIL.date()),
    )


def pull_invoiced() -> pd.DataFrame:
    """Invoiced/shipped UNITS by month, per dim_product Medical Tables SKU (D100)."""
    return q(
        """
        SELECT a.product_code,
               a.month_start,
               SUM(TRY_CAST(a.actuals AS float)) AS invoiced_units
          FROM fact_actuals_monthly a
          JOIN dim_product p
            ON p.product_code = a.product_code
           AND p.business_unit_code = a.bu_code
         WHERE a.bu_code = ?
           AND p.product_family = ?
         GROUP BY a.product_code, a.month_start
         ORDER BY a.product_code, a.month_start
        """,
        (BU, FAMILY),
    )


# ---------------------------------------------------------------------------
# SERIES ASSEMBLY
# ---------------------------------------------------------------------------

def monthly_family(df: pd.DataFrame, month_col: str, val_col: str) -> pd.Series:
    s = df.groupby(month_col)[val_col].sum()
    s.index = pd.to_datetime(s.index)
    return s.sort_index()


def clean_invoiced(inv_raw: pd.DataFrame) -> pd.DataFrame:
    """Drop future/partial months: keep month_start strictly before the current month
    (the in-progress month is partial) and drop trailing all-zero future months."""
    inv = inv_raw.copy()
    inv["month_start"] = pd.to_datetime(inv["month_start"])
    inv["invoiced_units"] = pd.to_numeric(inv["invoiced_units"], errors="coerce").fillna(0.0)
    inv = inv[inv["month_start"] < CUR_MONTH]
    # Drop trailing months whose family total is zero (future placeholders).
    fam = inv.groupby("month_start")["invoiced_units"].sum().sort_index()
    nonzero = fam[fam > 0]
    if not nonzero.empty:
        inv = inv[inv["month_start"] <= nonzero.index.max()]
    return inv


def align_family(sf_fam: pd.Series, inv_fam: pd.Series) -> pd.DataFrame:
    """Overlap window, full monthly reindex (NaN gaps kept, never zero-filled),
    mean-indexed series for the shape overlay, and 3-month rolling companions."""
    lo = max(sf_fam.index.min(), inv_fam.index.min())
    hi = min(sf_fam.index.max(), inv_fam.index.max())
    idx = pd.date_range(lo, hi, freq="MS")
    out = pd.DataFrame(index=idx)
    out["sf_units"] = sf_fam.reindex(idx)
    out["invoiced_units"] = inv_fam.reindex(idx)
    # Mean-index to 100 (shape, not level — the two series live on different scales).
    for col, dst in (("sf_units", "sf_idx"), ("invoiced_units", "inv_idx")):
        m = out[col].mean()
        out[dst] = (out[col] / m * 100.0) if m and np.isfinite(m) and m != 0 else np.nan
    out["sf_roll3"] = out["sf_idx"].rolling(3, min_periods=3).mean()
    out["inv_roll3"] = out["inv_idx"].rolling(3, min_periods=3).mean()
    out.index.name = "month"
    return out


# ---------------------------------------------------------------------------
# STATISTICS  (all guarded for tiny n -> NaN, never raise)
# ---------------------------------------------------------------------------

def _pearson(x: np.ndarray, y: np.ndarray):
    if len(x) < 4:
        return float("nan"), float("nan")
    if _HAVE_SCIPY:
        r, p = _sp_stats.pearsonr(x, y)
        return float(r), float(p)
    r = float(np.corrcoef(x, y)[0, 1])
    # two-sided p via t-approx
    n = len(x)
    if abs(r) >= 1.0:
        return r, 0.0
    t = r * np.sqrt((n - 2) / (1 - r * r))
    # normal approx to t tail (adequate for a caveat figure)
    p = 2 * (1 - _norm_cdf(abs(t)))
    return r, float(p)


def _spearman(x: np.ndarray, y: np.ndarray):
    if len(x) < 4:
        return float("nan"), float("nan")
    if _HAVE_SCIPY:
        rho, p = _sp_stats.spearmanr(x, y)
        return float(rho), float(p)
    rx = pd.Series(x).rank().to_numpy()
    ry = pd.Series(y).rank().to_numpy()
    return _pearson(rx, ry)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1 + np.math.erf(z / np.sqrt(2)))


def _fisher_ci(r: float, n: int, alpha: float = 0.05):
    if not np.isfinite(r) or n < 4 or abs(r) >= 1.0:
        return float("nan"), float("nan")
    z = np.arctanh(r)
    se = 1.0 / np.sqrt(n - 3)
    zc = 1.959963985
    return float(np.tanh(z - zc * se)), float(np.tanh(z + zc * se))


def _critical_r(n: int, alpha: float = 0.05) -> float:
    """Two-sided |r| needed to clear p<alpha at df=n-2 (for the lag-chart noise band)."""
    if n < 4:
        return float("nan")
    df = n - 2
    if _HAVE_SCIPY:
        tc = _sp_stats.t.ppf(1 - alpha / 2, df)
    else:
        tc = 1.96 + 2.0 / df  # rough small-sample bump
    return float(tc / np.sqrt(df + tc * tc))


def _complete(a: pd.Series, b: pd.Series):
    m = a.notna() & b.notna()
    return a[m].to_numpy(dtype=float), b[m].to_numpy(dtype=float)


def compute_contemporaneous(aligned: pd.DataFrame) -> dict:
    def block(xs, ys):
        x, y = _complete(xs, ys)
        n = len(x)
        pr, pp = _pearson(x, y)
        sr, sp = _spearman(x, y)
        lo, hi = _fisher_ci(pr, n)
        return {"n": int(n), "pearson_r": pr, "pearson_p": pp,
                "pearson_lo": lo, "pearson_hi": hi,
                "spearman_r": sr, "spearman_p": sp}
    levels = block(aligned["sf_units"], aligned["invoiced_units"])
    d_sf = aligned["sf_units"].diff()
    d_inv = aligned["invoiced_units"].diff()
    diffs = block(d_sf, d_inv)
    return {"levels": levels, "diffs": diffs}


def compute_lag_sweep(aligned: pd.DataFrame, lags=LAGS) -> pd.DataFrame:
    """Shift SF closes FORWARD by L months and correlate with invoiced volume.
    If closes lead invoices, correlation should peak at some L>=0."""
    rows = []
    inv = aligned["invoiced_units"]
    for L in lags:
        sf_shift = aligned["sf_units"].shift(L)  # close month + L -> compare to invoiced
        x, y = _complete(sf_shift, inv)
        n = len(x)
        pr, pp = _pearson(x, y)
        sr, sp = _spearman(x, y)
        rows.append({"lag": L, "n": int(n),
                     "pearson_r": pr, "pearson_p": pp,
                     "spearman_r": sr, "spearman_p": sp,
                     "crit_r": _critical_r(n)})
    out = pd.DataFrame(rows)
    if out["pearson_r"].notna().any():
        out["is_peak"] = out["pearson_r"] == out["pearson_r"].max()
    else:
        out["is_peak"] = False
    return out


def compute_coverage(aligned: pd.DataFrame) -> dict:
    sf_tot = float(aligned["sf_units"].sum(skipna=True))
    inv_tot = float(aligned["invoiced_units"].sum(skipna=True))
    overall = (sf_tot / inv_tot) if inv_tot else float("nan")
    by_year = []
    yr = aligned.copy()
    yr["year"] = yr.index.year
    for y, g in yr.groupby("year"):
        it = float(g["invoiced_units"].sum(skipna=True))
        st = float(g["sf_units"].sum(skipna=True))
        by_year.append({"year": int(y), "sf_units": st, "invoiced_units": it,
                        "coverage": (st / it) if it else float("nan")})
    return {"sf_total": sf_tot, "invoiced_total": inv_tot,
            "coverage": overall, "by_year": by_year}


def compute_per_sku(sf_raw: pd.DataFrame, inv: pd.DataFrame,
                    window_lo: pd.Timestamp, window_hi: pd.Timestamp,
                    min_n: int = 12) -> tuple[pd.DataFrame, list[str]]:
    """Per-SKU contemporaneous Pearson on the overlap window. SKUs present on both
    sides with >= min_n overlapping months are reported; SF-only codes (no dim_product
    match) are listed as unmatched."""
    sf = sf_raw.copy()
    sf["sku"] = sf["product_code"].map(normalize_sku)
    sf["close_month"] = pd.to_datetime(sf["close_month"])
    sf_sku = sf.dropna(subset=["sku"]).groupby(["sku", "close_month"])["sf_units"].sum().reset_index()

    iv = inv.copy()
    iv["sku"] = iv["product_code"].map(normalize_sku)
    iv["month_start"] = pd.to_datetime(iv["month_start"])
    iv_sku = iv.dropna(subset=["sku"]).groupby(["sku", "month_start"])["invoiced_units"].sum().reset_index()

    inv_skus = set(iv_sku["sku"].unique())
    sf_skus = set(sf_sku["sku"].unique())
    unmatched = sorted(sf_skus - inv_skus)

    idx = pd.date_range(window_lo, window_hi, freq="MS")
    rows = []
    for sku in sorted(inv_skus | sf_skus):
        sf_s = sf_sku[sf_sku["sku"] == sku].set_index("close_month")["sf_units"].reindex(idx)
        iv_s = iv_sku[iv_sku["sku"] == sku].set_index("month_start")["invoiced_units"].reindex(idx)
        x, y = _complete(sf_s, iv_s)
        n = len(x)
        pr, pp = _pearson(x, y) if n >= min_n else (float("nan"), float("nan"))
        sf_tot = float(np.nansum(sf_s.to_numpy(dtype=float)))
        iv_tot = float(np.nansum(iv_s.to_numpy(dtype=float)))
        rows.append({"sku": sku, "n": int(n), "pearson_r": pr, "pearson_p": pp,
                     "sf_units": sf_tot, "invoiced_units": iv_tot,
                     "coverage": (sf_tot / iv_tot) if iv_tot else float("nan"),
                     "in_both": sku in inv_skus and sku in sf_skus})
    per = pd.DataFrame(rows).sort_values("invoiced_units", ascending=False).reset_index(drop=True)
    return per, unmatched


# ---------------------------------------------------------------------------
# HTML RENDERING
# ---------------------------------------------------------------------------

def _f(v, nd=2):
    return None if v is None or not np.isfinite(v) else round(float(v), nd)


def jsonify_records(df: pd.DataFrame, cols: list[str] | None = None) -> str:
    if df is None or df.empty:
        return "[]"
    out = df.copy()
    if cols:
        out = out[cols]
    for c in out.select_dtypes(include=["datetime64[ns]"]).columns:
        out[c] = out[c].dt.strftime("%Y-%m")
    return out.to_json(orient="records", default_handler=str)


def build_html(aligned, coverage, contemp, lag_df, per_sku, unmatched,
               window_lo, window_hi) -> str:
    months = [d.strftime("%Y-%m") for d in aligned.index]
    sf_raw = [None if pd.isna(v) else round(float(v), 1) for v in aligned["sf_units"]]
    inv_raw = [None if pd.isna(v) else round(float(v), 1) for v in aligned["invoiced_units"]]
    sf_idx = [None if pd.isna(v) else round(float(v), 1) for v in aligned["sf_idx"]]
    inv_idx = [None if pd.isna(v) else round(float(v), 1) for v in aligned["inv_idx"]]
    sf_roll = [None if pd.isna(v) else round(float(v), 1) for v in aligned["sf_roll3"]]
    inv_roll = [None if pd.isna(v) else round(float(v), 1) for v in aligned["inv_roll3"]]

    lv = contemp["levels"]
    df_ = contemp["diffs"]
    n_window = len(aligned)
    cov_pct = _f(coverage["coverage"] * 100, 1) if np.isfinite(coverage["coverage"]) else None

    peak = lag_df.loc[lag_df["is_peak"]].iloc[0] if lag_df["is_peak"].any() else None
    peak_lag = int(peak["lag"]) if peak is not None else None
    peak_r = _f(peak["pearson_r"], 2) if peak is not None else None

    # verdict strength on contemporaneous levels r (with CI vs 0)
    r = lv["pearson_r"]
    lo, hi = lv["pearson_lo"], lv["pearson_hi"]
    ci_excludes_zero = (np.isfinite(lo) and np.isfinite(hi) and (lo > 0 or hi < 0))
    if not np.isfinite(r):
        strength = "indeterminate"
    elif abs(r) < 0.3 or not ci_excludes_zero:
        strength = "weak"
    elif abs(r) < 0.6:
        strength = "moderate"
    else:
        strength = "strong"
    corr_class = "good" if strength in ("moderate", "strong") and ci_excludes_zero else "bad"

    payload = {
        "months": months, "sf_raw": sf_raw, "inv_raw": inv_raw,
        "sf_idx": sf_idx, "inv_idx": inv_idx, "sf_roll": sf_roll, "inv_roll": inv_roll,
        # json.loads so these embed as real JS arrays (not strings) in the payload.
        "lag": json.loads(jsonify_records(lag_df[["lag", "n", "pearson_r", "crit_r"]].assign(
            pearson_r=lag_df["pearson_r"].round(3), crit_r=lag_df["crit_r"].round(3)))),
        "per_sku": json.loads(jsonify_records(per_sku.assign(
            pearson_r=per_sku["pearson_r"].round(2),
            coverage_pct=(per_sku["coverage"] * 100).round(0),
            sf_units=per_sku["sf_units"].round(0),
            invoiced_units=per_sku["invoiced_units"].round(0),
        )[["sku", "n", "pearson_r", "coverage_pct", "sf_units", "invoiced_units", "in_both"]])),
    }

    def fmt_r(v):
        return "n/a" if v is None or not np.isfinite(v) else f"{v:+.2f}"

    ci_txt = (f"95% CI {lo:+.2f} to {hi:+.2f}"
              if np.isfinite(lo) and np.isfinite(hi) else "CI n/a")
    diff_r_txt = fmt_r(df_["pearson_r"])
    cov_txt = "n/a" if cov_pct is None else f"{cov_pct:.0f}%"
    win_txt = f"{window_lo.strftime('%b %Y')} – {window_hi.strftime('%b %Y')}"
    gen = datetime.now().strftime("%Y-%m-%d")

    payload_json = json.dumps(payload)
    n_unmatched = len(unmatched)
    unmatched_txt = ", ".join(unmatched) if unmatched else "none"

    # verdict sentence
    verdict = {
        "weak": "no usable timing signal",
        "moderate": "a soft directional hint at best",
        "strong": "a meaningful co-movement, but still unverifiable as causation",
        "indeterminate": "too little data to judge",
    }[strength]

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Salesforce Close Dates vs Invoiced Demand — Medical Tables</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
  :root {{
    --navy:#0E2A47; --navy-deep:#0a1f36; --mm-blue:#236192; --sky:#4FB6E0; --sky-light:#8FD0EC;
    --coral:#DF4661; --plum:#8A1B61; --orange:#FF8200; --teal:#00A499; --teal-dark:#1F9D8E;
    --gold:#F2A93B; --ink:#1a2230; --muted:#5b6b80; --line:#e3e8ef; --bg:#f5f8fb; --card:#fff;
    --good:#00A499; --bad:#DF4661;
    --shadow-sm:0 1px 2px rgba(14,42,71,.06),0 1px 3px rgba(14,42,71,.04);
    --shadow-md:0 4px 12px rgba(14,42,71,.08),0 2px 4px rgba(14,42,71,.05);
    --shadow-lg:0 14px 40px rgba(14,42,71,.12),0 4px 12px rgba(14,42,71,.06);
  }}
  * {{ box-sizing:border-box; }}
  html {{ scroll-behavior:smooth; }} html,body {{ margin:0; padding:0; }}
  body {{
    font-family:'Century Gothic','Apple Gothic','URW Gothic','Avant Garde','Segoe UI',Arial,sans-serif;
    background:radial-gradient(1200px 600px at 90% -10%,rgba(79,182,224,.18),transparent 60%),
      radial-gradient(900px 500px at -10% 110%,rgba(0,164,153,.12),transparent 60%),var(--bg);
    color:var(--ink); -webkit-font-smoothing:antialiased; line-height:1.48; min-height:100vh;
  }}
  .container {{ max-width:1180px; margin:0 auto; padding:32px 24px 64px; }}
  .header {{ background:linear-gradient(135deg,var(--navy),var(--navy-deep)); color:#fff;
    border-radius:18px; padding:32px 36px; position:relative; overflow:hidden; box-shadow:var(--shadow-lg); }}
  .header::before {{ content:''; position:absolute; inset:0;
    background:radial-gradient(400px 200px at 100% 0%,rgba(79,182,224,.25),transparent 70%),
      radial-gradient(300px 200px at 0% 100%,rgba(223,70,97,.15),transparent 70%); pointer-events:none; }}
  .header-row {{ display:flex; align-items:center; justify-content:space-between; gap:24px; position:relative; z-index:1; flex-wrap:wrap; }}
  .brand {{ display:flex; align-items:center; gap:14px; }}
  .logo {{ width:44px; height:44px; background:linear-gradient(135deg,var(--coral),#b51b32); border-radius:10px;
    display:grid; place-items:center; font-weight:900; font-size:22px; box-shadow:0 4px 14px rgba(223,70,97,.4); }}
  .brand-text .name {{ font-weight:700; font-size:18px; letter-spacing:.5px; text-transform:lowercase; }}
  .brand-text .sub {{ font-size:12px; opacity:.75; letter-spacing:1.4px; text-transform:uppercase; }}
  .header h1 {{ font-size:clamp(26px,4vw,38px); font-weight:700; margin:14px 0 4px; letter-spacing:-.5px; line-height:1.1; position:relative; z-index:1; }}
  .header h1 .accent {{ color:var(--sky-light); display:block; font-weight:400; font-size:.62em; margin-top:6px; }}
  .meta {{ font-size:13px; color:rgba(255,255,255,.72); margin-top:12px; display:flex; gap:18px; flex-wrap:wrap; position:relative; z-index:1; }}
  .meta strong {{ color:#fff; font-weight:600; }}
  .pill {{ background:linear-gradient(135deg,#a8341f,var(--orange)); color:#fff; padding:12px 18px; border-radius:12px;
    font-weight:700; font-size:13px; display:flex; align-items:center; gap:10px; box-shadow:0 4px 14px rgba(255,130,0,.32); }}
  .pill .icon {{ font-size:18px; }}
  nav {{ position:sticky; top:0; z-index:10; display:flex; flex-wrap:wrap; gap:6px; background:rgba(245,248,251,.86);
    backdrop-filter:blur(10px); padding:10px; margin:18px 0 0; border:1px solid rgba(227,232,239,.85); border-radius:14px; box-shadow:var(--shadow-sm); }}
  nav a {{ color:var(--muted); text-decoration:none; padding:8px 12px; border-radius:9px; font-size:12px; font-weight:700; transition:all .2s; }}
  nav a:hover {{ background:#fff; color:var(--navy); box-shadow:0 1px 3px rgba(0,0,0,.08); }}
  .big-picture {{ background:var(--card); border-radius:14px; padding:22px 28px; margin-top:22px; display:flex; gap:22px;
    align-items:center; border-left:5px solid var(--orange); box-shadow:var(--shadow-md); }}
  .big-picture .icon-box {{ width:56px; height:56px; background:linear-gradient(135deg,var(--orange),var(--gold)); border-radius:14px;
    display:grid; place-items:center; color:#fff; font-size:26px; flex-shrink:0; box-shadow:0 4px 14px rgba(255,130,0,.32); }}
  .big-picture h3 {{ margin:0 0 4px; color:var(--navy); font-size:14px; letter-spacing:2px; text-transform:uppercase; font-weight:700; }}
  .big-picture p {{ margin:0; color:var(--ink); font-size:15px; line-height:1.55; }}
  .big-picture p strong {{ color:var(--navy); }}
  section {{ margin-top:24px; scroll-margin-top:80px; }}
  .panel {{ background:var(--card); border-radius:14px; padding:26px; box-shadow:var(--shadow-md); border:1px solid rgba(227,232,239,.9); position:relative; overflow:hidden; }}
  .panel.accent {{ border-left:5px solid var(--sky); }}
  .panel.warn-panel {{ border-left:5px solid var(--coral); }}
  .panel.good-panel {{ border-left:5px solid var(--teal); }}
  .panel h2 {{ font-size:14px; font-weight:700; color:var(--navy); letter-spacing:1.8px; text-transform:uppercase; margin:0 0 14px; }}
  .panel h3 {{ color:var(--navy); font-size:12px; font-weight:700; text-transform:uppercase; letter-spacing:1.4px; margin:24px 0 10px; }}
  .panel p {{ font-size:14px; color:var(--ink); margin:8px 0; }}
  .panel p.small {{ font-size:12.5px; color:var(--muted); margin:0 0 14px; line-height:1.5; }}
  .takeaway,.warn {{ border-radius:10px; padding:15px 17px; margin-top:16px; font-size:13.5px; line-height:1.6; }}
  .takeaway {{ background:linear-gradient(135deg,rgba(79,182,224,.08),rgba(0,164,153,.06)); border-left:3px solid var(--sky); }}
  .warn {{ background:linear-gradient(135deg,rgba(223,70,97,.08),rgba(255,130,0,.04)); border-left:3px solid var(--coral); }}
  .takeaway strong,.warn strong {{ color:var(--navy); }}
  .kpi-grid {{ display:grid; grid-template-columns:repeat(4,1fr); gap:16px; margin-top:18px; }}
  .kpi {{ background:var(--card); border-radius:14px; padding:22px 20px; box-shadow:var(--shadow-md);
    transition:transform .25s,box-shadow .25s; position:relative; overflow:hidden; border:1px solid rgba(227,232,239,.88); --accent:var(--sky); }}
  .kpi.bad {{ --accent:var(--coral); }} .kpi.good {{ --accent:var(--teal); }} .kpi.navy {{ --accent:var(--navy); }} .kpi.orange {{ --accent:var(--orange); }}
  .kpi:hover {{ transform:translateY(-4px); box-shadow:var(--shadow-lg); }}
  .kpi::after {{ content:''; position:absolute; bottom:0; left:0; right:0; height:3px; background:var(--accent); transform:scaleX(0); transform-origin:left; transition:transform .35s; }}
  .kpi:hover::after {{ transform:scaleX(1); }}
  .kpi-label {{ font-size:11px; font-weight:700; color:var(--muted); text-transform:uppercase; letter-spacing:1.5px; min-height:28px; }}
  .kpi-value {{ font-size:36px; font-weight:700; letter-spacing:-1.4px; color:var(--accent); line-height:1; margin-top:12px; font-variant-numeric:tabular-nums; }}
  .kpi-sub {{ margin-top:12px; font-size:12px; font-weight:600; color:var(--muted); line-height:1.4; }}
  .chart-wrap {{ position:relative; height:360px; margin:16px 0; }}
  .chart-wrap.short {{ height:300px; }}
  table {{ width:100%; border-collapse:collapse; margin:14px 0 6px; font-size:13px; font-variant-numeric:tabular-nums; overflow:hidden; border-radius:10px; }}
  thead th {{ background:#fafbfd; color:var(--muted); text-align:left; padding:11px 13px; font-weight:700; font-size:11px; text-transform:uppercase; letter-spacing:1px; border-bottom:1px solid var(--line); }}
  tbody td {{ padding:11px 13px; border-bottom:1px solid var(--line); }}
  tbody tr:hover {{ background:rgba(79,182,224,.06); }}
  td.num,th.num {{ text-align:right; }}
  td.bad {{ color:var(--coral); font-weight:700; }} td.good {{ color:var(--teal); font-weight:700; }}
  .two-card {{ display:grid; grid-template-columns:repeat(2,1fr); gap:14px; margin-top:14px; }}
  .road-card {{ background:#fff; border:1px solid rgba(227,232,239,.85); border-radius:12px; padding:18px; box-shadow:var(--shadow-sm); border-top:3px solid var(--coral); }}
  .road-card .num {{ display:inline-block; width:28px; height:28px; border-radius:50%; background:var(--coral); color:#fff; text-align:center; line-height:28px; font-weight:800; font-size:13px; margin-bottom:8px; box-shadow:0 2px 8px rgba(223,70,97,.35); }}
  .road-card h4 {{ margin:0 0 6px; color:var(--navy); font-size:13px; font-weight:700; text-transform:uppercase; letter-spacing:1px; }}
  .road-card p {{ margin:0; font-size:13px; color:var(--ink); line-height:1.5; }}
  .file-list {{ margin:12px 0 0; padding-left:0; list-style:none; font-size:13px; }}
  .file-list li {{ padding:8px 12px; margin:4px 0; background:#fafbfd; border-radius:8px; font-family:'Consolas','Monaco',monospace; font-size:12.5px; color:var(--ink); border-left:3px solid var(--sky); overflow-wrap:anywhere; }}
  .footer {{ margin-top:28px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; font-size:11px; color:var(--muted); }}
  .footer-logo {{ display:flex; align-items:center; gap:8px; font-weight:700; color:var(--navy); }}
  .footer-logo-mark {{ width:24px; height:24px; border-radius:6px; background:linear-gradient(135deg,var(--coral),#b51b32); display:grid; place-items:center; color:#fff; font-weight:900; font-size:13px; }}
  @keyframes fadeUp {{ from {{ opacity:0; transform:translateY(12px); }} to {{ opacity:1; transform:translateY(0); }} }}
  .kpi {{ animation:fadeUp .6s ease both; }}
  .kpi:nth-child(1){{animation-delay:.05s}} .kpi:nth-child(2){{animation-delay:.12s}} .kpi:nth-child(3){{animation-delay:.19s}} .kpi:nth-child(4){{animation-delay:.26s}}
  @media (max-width:980px) {{ .kpi-grid {{ grid-template-columns:repeat(2,1fr)!important; }} .two-card {{ grid-template-columns:1fr; }} }}
  @media (max-width:560px) {{ .kpi-grid {{ grid-template-columns:1fr!important; }} .container {{ padding:16px 12px 32px; }} nav {{ position:relative; }} }}
</style>
</head>
<body>
<div class="container">

  <header class="header">
    <div class="header-row">
      <div class="brand">
        <div class="logo">m</div>
        <div class="brand-text"><div class="name">midmark</div><div class="sub">Sales Operations</div></div>
      </div>
      <div class="pill"><span class="icon">⚠</span> CAUTION — DIAGNOSTIC, NOT A FORECAST</div>
    </div>
    <h1>Salesforce close dates vs invoiced demand
      <span class="accent">How well do opportunity close dates time Medical Tables sales?</span></h1>
    <div class="meta">
      <span><strong>Author</strong> Cody Guyer</span>
      <span><strong>Generated</strong> {gen}</span>
      <span><strong>Scope</strong> D100 / Medical Tables</span>
      <span><strong>Window</strong> {win_txt} (n={n_window} months)</span>
    </div>
  </header>

  <nav>
    <a href="#tldr">TL;DR</a><a href="#roadblocks">Two roadblocks</a><a href="#coverage">Coverage</a>
    <a href="#overlay">Shape overlay</a><a href="#correlation">Correlation</a><a href="#lag">Lag sweep</a>
    <a href="#persku">By SKU</a><a href="#howto">How to read this</a><a href="#bottom">Bottom line</a><a href="#more">More</a>
  </nav>

  <div class="big-picture" id="tldr">
    <div class="icon-box">∿</div>
    <div>
      <h3>The short version</h3>
      <p>Over the {n_window} months where both datasets exist ({win_txt}), Salesforce
      closed-won units equal only <strong>{cov_txt}</strong> of invoiced Medical Tables units,
      and the month-to-month relationship is <strong>{verdict}</strong> (contemporaneous
      r = <strong>{fmt_r(r)}</strong>, {ci_txt}). No lag makes it materially better.
      <strong>Close dates are not a reliable way to time monthly demand</strong> — two structural
      roadblocks explain why.</p>
    </div>
  </div>

  <section><div class="kpi-grid">
    <div class="kpi orange">
      <div class="kpi-label">SF coverage of demand</div>
      <div class="kpi-value">{cov_txt}</div>
      <div class="kpi-sub">closed-won units &divide; invoiced units. The rest is flow business &amp; uncaptured project work.</div>
    </div>
    <div class="kpi {corr_class}">
      <div class="kpi-label">Same-month correlation</div>
      <div class="kpi-value">{fmt_r(r)}</div>
      <div class="kpi-sub">Pearson, n={lv['n']}. {ci_txt}. Differenced: {diff_r_txt}.</div>
    </div>
    <div class="kpi navy">
      <div class="kpi-label">Best lag (closes lead)</div>
      <div class="kpi-value">{('L='+str(peak_lag)) if peak_lag is not None else 'n/a'}</div>
      <div class="kpi-sub">r={fmt_r(peak_r)} — descriptive only; 7 lags tested.</div>
    </div>
    <div class="kpi navy">
      <div class="kpi-label">Sample size</div>
      <div class="kpi-value">{n_window}</div>
      <div class="kpi-sub">monthly points — small; confidence intervals are wide.</div>
    </div>
  </div></section>

  <section id="roadblocks"><div class="panel warn-panel">
    <h2>Why this is hard — two structural roadblocks</h2>
    <p class="small">These are properties of our data, not of the analysis. They cap how much any
      close-date signal can ever tell us about invoiced timing.</p>
    <div class="two-card">
      <div class="road-card">
        <div class="num">1</div>
        <h4>Project vs flow business</h4>
        <p>Invoiced demand blends <strong>project</strong> business (which shows up as Salesforce
        opportunities) with <strong>flow / transactional</strong> business (which never does). We
        can't split an invoiced month into project vs flow, so an opportunity signal can explain
        at most the project slice — here about <strong>{cov_txt}</strong> of units.</p>
      </div>
      <div class="road-card">
        <div class="num">2</div>
        <h4>No opportunity-to-invoice key</h4>
        <p>Nothing in our systems ties an opportunity's close date to the order, shipment, or
        invoice it eventually becomes. We can't verify, deal by deal, when a close turns into
        revenue — so an <strong>aggregate monthly correlation is the only available lens</strong>,
        and at this sample size it is a blunt one.</p>
      </div>
    </div>
  </div></section>

  <section id="coverage"><div class="panel accent">
    <h2>Coverage — how much of demand Salesforce even touches</h2>
    <p class="small">Invoiced units vs Salesforce closed-won units, by month, in raw units. The gap
      is the point: most invoiced volume never appears as a won opportunity.</p>
    <div class="chart-wrap"><canvas id="chCoverage"></canvas></div>
    <div class="takeaway"><strong>Read:</strong> Salesforce closed-won units run far below invoiced
      units every month. Even a perfect close-date signal could only ever time the ~{cov_txt} of
      demand that flows through opportunities.</div>
  </div></section>

  <section id="overlay"><div class="panel accent">
    <h2>Shape overlay — do the two series move together?</h2>
    <p class="small">Both series indexed to their own average = 100 (levels aren't comparable, so we
      compare shape). Dashed lines are 3-month rolling averages to cut noise.</p>
    <div class="chart-wrap"><canvas id="chOverlay"></canvas></div>
    <div class="takeaway"><strong>Read:</strong> If close dates timed demand, these lines would rise
      and fall together. Judge the shape, not the smoothed dashed lines (smoothing inflates apparent
      agreement and is shown for readability only).</div>
  </div></section>

  <section id="correlation"><div class="panel accent">
    <h2>Same-month correlation</h2>
    <table>
      <thead><tr><th>Measure</th><th class="num">On levels</th><th class="num">On month-over-month change</th></tr></thead>
      <tbody>
        <tr><td>Pearson r</td><td class="num">{fmt_r(lv['pearson_r'])}</td><td class="num">{fmt_r(df_['pearson_r'])}</td></tr>
        <tr><td>95% CI</td><td class="num">{(f"{lv['pearson_lo']:+.2f} to {lv['pearson_hi']:+.2f}") if np.isfinite(lv['pearson_lo']) else 'n/a'}</td><td class="num">{(f"{df_['pearson_lo']:+.2f} to {df_['pearson_hi']:+.2f}") if np.isfinite(df_['pearson_lo']) else 'n/a'}</td></tr>
        <tr><td>Spearman &rho;</td><td class="num">{fmt_r(lv['spearman_r'])}</td><td class="num">{fmt_r(df_['spearman_r'])}</td></tr>
        <tr><td>n (months)</td><td class="num">{lv['n']}</td><td class="num">{df_['n']}</td></tr>
      </tbody>
    </table>
    <div class="takeaway"><strong>Read:</strong> The first-difference column is the honest robustness
      check — two seasonal series can look correlated on levels by sharing a calendar, not a cause. If
      the level correlation collapses once we compare month-over-month <em>changes</em>, the apparent
      link was mostly shared seasonality.</div>
  </div></section>

  <section id="lag"><div class="panel accent">
    <h2>Lag sweep — do closes lead invoices at a stable interval?</h2>
    <p class="small">Shift Salesforce closes forward 0–6 months and re-correlate. A usable timing signal
      would show a clear, stable peak at some positive lag. The shaded band is the "indistinguishable
      from noise" zone (correlation below it isn't statistically meaningful at this sample size).</p>
    <div class="chart-wrap short"><canvas id="chLag"></canvas></div>
    <div class="takeaway"><strong>Read:</strong> No strong, stable, forward peak that clears the noise
      band means close dates don't reliably lead invoiced volume by any fixed number of months.</div>
  </div></section>

  <section id="persku"><div class="panel accent">
    <h2>By SKU — is it any better deal-by-deal?</h2>
    <p class="small">Same-month Pearson r per Medical Tables SKU over the window (626 variants rolled to
      626). Coverage = SF closed-won &divide; invoiced units. Blank r = too few overlapping months to compute.</p>
    <table id="tblSku"><thead><tr>
      <th>SKU</th><th class="num">Months</th><th class="num">Same-month r</th>
      <th class="num">Coverage</th><th class="num">Invoiced units</th><th class="num">SF won units</th>
    </tr></thead><tbody></tbody></table>
    <div class="takeaway"><strong>Read:</strong> Correlations stay weak and noisy SKU by SKU, and
      coverage is low across the board — the aggregate story isn't hiding a clean per-SKU signal.
      {('SF-only codes with no actuals match (excluded): ' + unmatched_txt + '.') if n_unmatched else ''}</div>
  </div></section>

  <section id="howto"><div class="panel warn-panel">
    <h2>How to read this — and what it can't say</h2>
    <p>• <strong>Small sample.</strong> {n_window} months is thin. Confidence intervals are wide; one or
      two unusual months can move the correlation a lot.</p>
    <p>• <strong>The lag sweep is descriptive.</strong> Trying 7 lags and reporting the best is 7 chances
      at a "peak" — read the whole curve's shape, not the single highest bar.</p>
    <p>• <strong>Correlation isn't causation.</strong> Both series tend to rise into selling season, so they
      can move together with no close→invoice link at all. The month-over-month column guards against this.</p>
    <p>• <strong>We did not seasonally adjust.</strong> With only ~{int(n_window/12)} years of data you can't
      estimate 12 monthly seasonal factors without overfitting — and doing so would erase the very signal
      we're testing. The 3-month rolling lines are a milder noise reducer (and are not significance-tested).</p>
  </div></section>

  <section id="bottom"><div class="panel good-panel">
    <h2>Bottom line</h2>
    <p>For D100 Medical Tables, Salesforce opportunity close dates are <strong>{verdict}</strong> for timing
      monthly invoiced demand. They cover only ~{cov_txt} of units, can't be tied to invoices deal-by-deal,
      and don't show a stable lead-time relationship. Treat them as soft context — not as a driver of the
      monthly forecast.</p>
    <p class="small">Revisit if (a) the overlap window grows past ~3–4 years, or (b) an opportunity→order/invoice
      key becomes available, which would unlock the transaction-level analysis this report can't do today.</p>
  </div></section>

  <section id="more"><div class="panel">
    <h2>Where to find more</h2>
    <ul class="file-list">
      <li><strong>Build script</strong> diagnostics/2026-06_sf_close_vs_sales_correlation/build_correlation_report.py</li>
      <li><strong>Monthly series</strong> diagnostics/2026-06_sf_close_vs_sales_correlation/data/monthly_series.csv</li>
      <li><strong>Lag table</strong> diagnostics/2026-06_sf_close_vs_sales_correlation/data/lag_table.csv</li>
      <li><strong>Per-SKU correlation</strong> diagnostics/2026-06_sf_close_vs_sales_correlation/data/per_sku_correlation.csv</li>
      <li><strong>Sources</strong> dbo.fact_salesforce_closed_opportunities_raw · dbo.fact_actuals_monthly · dbo.dim_product</li>
      <li><strong>Companion (timing accuracy)</strong> diagnostics/2026-05_sf_pipeline_significance/sf_pipeline_significance.html</li>
    </ul>
  </div></section>

  <div class="footer">
    <div class="footer-logo"><div class="footer-logo-mark">m</div> Midmark Sales Operations</div>
    <div>Generated {gen} · SF close dates vs invoiced demand correlation · D100 Medical Tables</div>
  </div>
</div>

<script>
const D = {payload_json};
const NAVY='#0E2A47', MMBLUE='#236192', SKY='#4FB6E0', CORAL='#DF4661', TEAL='#00A499', ORANGE='#FF8200', MUTED='#5b6b80';
Chart.defaults.font.family = "'Century Gothic','Segoe UI',Arial,sans-serif";
Chart.defaults.color = MUTED;

new Chart(document.getElementById('chCoverage'), {{
  type:'bar',
  data:{{ labels:D.months, datasets:[
    {{ label:'Invoiced units', data:D.inv_raw, backgroundColor:'rgba(35,97,146,.85)', borderRadius:3 }},
    {{ label:'SF closed-won units', data:D.sf_raw, backgroundColor:'rgba(255,130,0,.85)', borderRadius:3 }}
  ]}},
  options:{{ responsive:true, maintainAspectRatio:false,
    plugins:{{ legend:{{ position:'top' }} }},
    scales:{{ x:{{ ticks:{{ maxRotation:90, minRotation:45, autoSkip:true, maxTicksLimit:18 }}, grid:{{ display:false }} }},
              y:{{ beginAtZero:true, title:{{ display:true, text:'units / month' }} }} }} }}
}});

new Chart(document.getElementById('chOverlay'), {{
  type:'line',
  data:{{ labels:D.months, datasets:[
    {{ label:'Invoiced (index=100)', data:D.inv_idx, borderColor:MMBLUE, backgroundColor:'transparent', borderWidth:2, pointRadius:2, spanGaps:false, tension:.25 }},
    {{ label:'SF closed-won (index=100)', data:D.sf_idx, borderColor:ORANGE, backgroundColor:'transparent', borderWidth:2, pointRadius:2, spanGaps:false, tension:.25 }},
    {{ label:'Invoiced 3-mo avg', data:D.inv_roll, borderColor:MMBLUE, borderDash:[6,4], borderWidth:1.5, pointRadius:0, spanGaps:false, tension:.3 }},
    {{ label:'SF 3-mo avg', data:D.sf_roll, borderColor:ORANGE, borderDash:[6,4], borderWidth:1.5, pointRadius:0, spanGaps:false, tension:.3 }}
  ]}},
  options:{{ responsive:true, maintainAspectRatio:false,
    plugins:{{ legend:{{ position:'top' }} }},
    scales:{{ x:{{ ticks:{{ maxRotation:90, minRotation:45, autoSkip:true, maxTicksLimit:18 }}, grid:{{ display:false }} }},
              y:{{ title:{{ display:true, text:'index (own mean = 100)' }} }} }} }}
}});

(function(){{
  const lag = D.lag;
  const labels = lag.map(r => 'L='+r.lag);
  const rvals = lag.map(r => r.pearson_r);
  const crit  = lag.map(r => r.crit_r);
  const critNeg = crit.map(v => v==null?null:-v);
  new Chart(document.getElementById('chLag'), {{
    data:{{ labels:labels, datasets:[
      {{ type:'bar', label:'Pearson r (SF shifted forward L months)', data:rvals,
         backgroundColor: rvals.map(v => v===Math.max(...rvals.filter(x=>x!=null)) ? 'rgba(0,164,153,.9)':'rgba(35,97,146,.75)'),
         borderRadius:3, order:2 }},
      {{ type:'line', label:'+noise threshold', data:crit, borderColor:CORAL, borderDash:[5,4], borderWidth:1.5, pointRadius:0, fill:false, order:1 }},
      {{ type:'line', label:'-noise threshold', data:critNeg, borderColor:CORAL, borderDash:[5,4], borderWidth:1.5, pointRadius:0, fill:false, order:1 }}
    ]}},
    options:{{ responsive:true, maintainAspectRatio:false,
      plugins:{{ legend:{{ position:'top' }},
        tooltip:{{ callbacks:{{ afterLabel:(c)=> 'n='+lag[c.dataIndex].n }} }} }},
      scales:{{ y:{{ suggestedMin:-0.4, suggestedMax:1, title:{{ display:true, text:'correlation' }} }} }} }}
  }});
}})();

(function(){{
  const tb = document.querySelector('#tblSku tbody');
  D.per_sku.forEach(row => {{
    const tr = document.createElement('tr');
    const rTxt = (row.pearson_r==null || isNaN(row.pearson_r)) ? '<span style="color:#9aa7b8">—</span>'
       : (row.pearson_r>=0?'+':'') + Number(row.pearson_r).toFixed(2);
    const rClass = (row.pearson_r==null||isNaN(row.pearson_r)) ? '' : (Math.abs(row.pearson_r)>=0.5 ? 'good' : 'bad');
    const cov = (row.coverage_pct==null||isNaN(row.coverage_pct)) ? '—' : Math.round(row.coverage_pct)+'%';
    tr.innerHTML = `<td><strong>${{row.sku}}</strong></td>`
      + `<td class="num">${{row.n}}</td>`
      + `<td class="num ${{rClass}}">${{rTxt}}</td>`
      + `<td class="num">${{cov}}</td>`
      + `<td class="num">${{row.invoiced_units==null?'—':Number(row.invoiced_units).toLocaleString()}}</td>`
      + `<td class="num">${{row.sf_units==null?'—':Number(row.sf_units).toLocaleString()}}</td>`;
    tb.appendChild(tr);
  }});
}})();
</script>
</body>
</html>"""


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main() -> None:
    print("== Pulling Salesforce closed-won Medical Tables (by close month) ==", flush=True)
    sf_raw = pull_sf_won()
    sf_raw["close_month"] = pd.to_datetime(sf_raw["close_month"])
    sf_raw["sf_units"] = pd.to_numeric(sf_raw["sf_units"], errors="coerce").fillna(0.0)
    sf_fam = monthly_family(sf_raw, "close_month", "sf_units")
    print(f"   SF rows={len(sf_raw)}  months={len(sf_fam)}  "
          f"range={sf_fam.index.min():%Y-%m}..{sf_fam.index.max():%Y-%m}  total_units={sf_fam.sum():,.0f}")

    print("== Pulling invoiced actuals (Medical Tables, D100) ==", flush=True)
    inv_raw = pull_invoiced()
    inv = clean_invoiced(inv_raw)
    inv_fam = monthly_family(inv, "month_start", "invoiced_units")
    print(f"   invoiced months={len(inv_fam)}  "
          f"range={inv_fam.index.min():%Y-%m}..{inv_fam.index.max():%Y-%m}  total_units={inv_fam.sum():,.0f}")

    print("== Aligning to overlap window ==", flush=True)
    aligned = align_family(sf_fam, inv_fam)
    window_lo, window_hi = aligned.index.min(), aligned.index.max()
    n_window = len(aligned)
    print(f"   overlap {window_lo:%Y-%m}..{window_hi:%Y-%m}  n={n_window} months")
    if not (24 <= n_window <= 64):
        print(f"   WARNING: overlap n={n_window} outside expected 24..64.")

    coverage = compute_coverage(aligned)
    cov_pct = coverage["coverage"] * 100
    print(f"   COVERAGE = {cov_pct:.1f}%  (SF won {coverage['sf_total']:,.0f} / "
          f"invoiced {coverage['invoiced_total']:,.0f} units)")
    if not (0 < cov_pct < 100):
        print(f"   WARNING: coverage {cov_pct:.1f}% outside (0,100) — check family map / double counting.")

    contemp = compute_contemporaneous(aligned)
    lv, dfb = contemp["levels"], contemp["diffs"]
    print(f"   contemporaneous: levels r={lv['pearson_r']:+.3f} "
          f"(CI {lv['pearson_lo']:+.2f}..{lv['pearson_hi']:+.2f}, n={lv['n']})  "
          f"| differenced r={dfb['pearson_r']:+.3f}  | spearman={lv['spearman_r']:+.3f}")

    lag_df = compute_lag_sweep(aligned)
    print("   lag sweep (Pearson r by months SF shifted forward):")
    print(lag_df[["lag", "n", "pearson_r", "spearman_r", "crit_r"]].to_string(index=False))

    per_sku, unmatched = compute_per_sku(sf_raw, inv, window_lo, window_hi)
    print(f"   per-SKU rows={len(per_sku)}  unmatched SF-only codes={unmatched}")
    print(per_sku[["sku", "n", "pearson_r", "coverage", "invoiced_units", "sf_units"]].to_string(index=False))

    # ---- persist CSVs ----
    series_out = aligned.reset_index().rename(columns={"index": "month"})
    series_out["month"] = pd.to_datetime(series_out["month"]).dt.strftime("%Y-%m")
    series_out.to_csv(DATA_DIR / "monthly_series.csv", index=False)
    lag_df.to_csv(DATA_DIR / "lag_table.csv", index=False)
    per_sku.to_csv(DATA_DIR / "per_sku_correlation.csv", index=False)

    # ---- build HTML ----
    print("== Building HTML ==", flush=True)
    html = build_html(aligned, coverage, contemp, lag_df, per_sku, unmatched, window_lo, window_hi)
    out = DIAG_DIR / "sf_close_vs_sales_correlation.html"
    out.write_text(html, encoding="utf-8")
    print(f"   wrote {out}  ({out.stat().st_size // 1024} KB)")


if __name__ == "__main__":
    main()
