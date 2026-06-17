"""Marketing vs stats head-to-head for the Med Tables Feb-May-2026 panel.

Builds an apples-to-apples comparison of marketing's planning-sheet forecasts
vs the production stats model on the same 14-SKU panel as the existing
diagnostic. Computes per-cell errors, aggregate scorecard (WAPE, bias%,
win-rate, binomial significance), and decomposes the losing model's miss by
SKU / forecast_month / horizon.

This is the May-window sibling of the 2026-04 head-to-head module. The panel
forecast-month window is extended through 2026-05-01 so the quarterly 225/D100
cumulative investigation has a May-aware panel. The 2026-04 module is left
frozen so the April investigation's imports do not shift.

Run from the v4 repo root:
    python diagnostics/2026-05_med_tables_head_to_head/build_head_to_head.py
"""
from __future__ import annotations

import json
import sys
import warnings
from math import comb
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

BU = "D100"
HISTORY_START = pd.Timestamp("2024-01-01")
PANEL_FORECAST_MONTHS = [
    pd.Timestamp("2026-01-01"),
    pd.Timestamp("2026-02-01"),
    pd.Timestamp("2026-03-01"),
    pd.Timestamp("2026-04-01"),
    pd.Timestamp("2026-05-01"),
]
# 14-SKU Med Tables panel, matching the existing diagnostic's grid.
# 103/203 is excluded because its product_code_raw key doesn't round-trip
# through the marketing PROD_<code> convention.
PANEL_SKUS = [
    "204", "224", "225", "230", "244",
    "626", "626_S_WD", "626_S_WS",
    "630", "631", "640", "641", "646", "647",
]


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

def pull_actuals(skus: list[str]) -> pd.DataFrame:
    placeholders = ",".join(["?"] * len(skus))
    return q(
        f"""
        SELECT product_code, bu_code, month_start, actuals
          FROM fact_actuals_monthly
         WHERE bu_code = 'D100'
           AND product_code IN ({placeholders})
           AND month_start BETWEEN ? AND '2026-05-01'
         ORDER BY product_code, month_start
        """,
        tuple(skus) + (HISTORY_START.date(),),
    )


def pull_marketing(skus: list[str]) -> pd.DataFrame:
    """All marketing forecast cells: every snapshot_month × forecast_month."""
    raw_codes = [f"PROD_{s}" for s in skus]
    placeholders = ",".join(["?"] * len(raw_codes))
    df = q(
        f"""
        SELECT product_code_raw, bu_code, snapshot_month, forecast_month,
               forecast_quantity
          FROM vw_marketing_forecast_monthly_2026_history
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
    return df[["product_code", "snapshot_month", "forecast_month", "forecast_quantity"]]


def pull_stats(skus: list[str]) -> pd.DataFrame:
    """Latest stats recommended forecast per (SKU, forecast_month, run_month).

    Snapshot equivalent for stats = run_month_start, extracted from the run_id
    YYYYMMDD substring (with optional RUN_ prefix). Within each run_month we
    pick the latest run by load_dtm. Mirrors the bucketing in the existing
    SKU-225 trajectory query.
    """
    placeholders = ",".join(["?"] * len(skus))
    df = q(
        f"""
        WITH parsed AS (
          SELECT f.product_code, f.bu_code, f.forecast_month, f.forecast_value,
                 f.run_id, f.load_dtm, f.horizon_months_ahead, f.training_end,
                 TRY_CONVERT(date,
                   STUFF(STUFF(
                     SUBSTRING(f.run_id,
                       CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8),
                     5, 0, N'-'), 8, 0, N'-')
                 ) AS run_date
            FROM fact_forecast_monthly f
           WHERE f.product_code IN ({placeholders})
             AND f.bu_code = 'D100'
             AND f.forecast_month BETWEEN '2026-01-01' AND '2026-05-01'
             AND f.recommended_model = 1
        ),
        bucketed AS (
          SELECT *,
                 DATEFROMPARTS(YEAR(run_date), MONTH(run_date), 1) AS run_month_start
            FROM parsed
           WHERE run_date IS NOT NULL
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
    return df


# ---------------------------------------------------------------------------
# GRID CONSTRUCTION
# ---------------------------------------------------------------------------

def latest_at_or_before(forecaster_df: pd.DataFrame, snapshot_col: str,
                        qty_col: str) -> pd.DataFrame:
    """For each (SKU, forecast_month), pick the latest snapshot ≤ forecast_month."""
    df = forecaster_df.copy()
    df = df[df[snapshot_col] <= df["forecast_month"]]
    df = df.sort_values(["product_code", "forecast_month", snapshot_col])
    latest = df.groupby(["product_code", "forecast_month"], as_index=False).tail(1)
    return latest[["product_code", "forecast_month", snapshot_col, qty_col]].rename(
        columns={snapshot_col: f"{qty_col}_snapshot"}
    )


def build_primary_grid(mkt: pd.DataFrame, stats_df: pd.DataFrame,
                       actuals: pd.DataFrame) -> pd.DataFrame:
    """One row per (SKU, forecast_month) — 14×4 = 56 cells max.

    Each cell carries marketing's freshest forecast and stats' freshest
    forecast (latest snapshot ≤ forecast_month for both), plus the actual.
    """
    mkt_latest = latest_at_or_before(
        mkt.rename(columns={"forecast_quantity": "marketing_qty"}),
        snapshot_col="snapshot_month",
        qty_col="marketing_qty",
    )
    stats_latest = latest_at_or_before(
        stats_df.rename(columns={"run_month_start": "snapshot_month",
                                 "stats_quantity": "stats_qty"}),
        snapshot_col="snapshot_month",
        qty_col="stats_qty",
    )

    # Cartesian SKU × forecast_month panel as the spine.
    spine = pd.DataFrame(
        [(s, fm) for s in PANEL_SKUS for fm in PANEL_FORECAST_MONTHS],
        columns=["product_code", "forecast_month"],
    )

    actuals_panel = (
        actuals.rename(columns={"month_start": "forecast_month",
                                "actuals": "actual_units"})
        [["product_code", "forecast_month", "actual_units"]]
        .assign(forecast_month=lambda d: pd.to_datetime(d["forecast_month"]))
    )

    grid = (
        spine
        .merge(mkt_latest, how="left", on=["product_code", "forecast_month"])
        .merge(stats_latest, how="left", on=["product_code", "forecast_month"])
        .merge(actuals_panel, how="left", on=["product_code", "forecast_month"])
    )

    return _attach_errors_and_winner(grid)


def _attach_errors_and_winner(grid: pd.DataFrame) -> pd.DataFrame:
    grid["marketing_err"] = grid["marketing_qty"] - grid["actual_units"]
    grid["stats_err"] = grid["stats_qty"] - grid["actual_units"]
    grid["marketing_abs_err"] = grid["marketing_err"].abs()
    grid["stats_abs_err"] = grid["stats_err"].abs()
    both_ok = grid[["marketing_abs_err", "stats_abs_err"]].notna().all(axis=1)
    winner = pd.Series(pd.NA, index=grid.index, dtype="object")
    winner[both_ok & (grid["marketing_abs_err"] < grid["stats_abs_err"])] = "marketing"
    winner[both_ok & (grid["stats_abs_err"] < grid["marketing_abs_err"])] = "stats"
    winner[both_ok & (grid["marketing_abs_err"] == grid["stats_abs_err"])] = "tie"
    grid["winner"] = winner
    return grid


def build_horizon_grid(mkt: pd.DataFrame, stats_df: pd.DataFrame,
                       actuals: pd.DataFrame) -> pd.DataFrame:
    """One row per (SKU, forecast_month, snapshot_month) — full cross-product.

    Captures every cell where both forecasters issued at the same snapshot,
    so we can stratify by horizon = forecast_month - snapshot_month (months).
    """
    mkt_r = mkt.rename(columns={"forecast_quantity": "marketing_qty"})
    stats_r = stats_df.rename(columns={"run_month_start": "snapshot_month",
                                       "stats_quantity": "stats_qty"})
    actuals_panel = (
        actuals.rename(columns={"month_start": "forecast_month",
                                "actuals": "actual_units"})
        [["product_code", "forecast_month", "actual_units"]]
        .assign(forecast_month=lambda d: pd.to_datetime(d["forecast_month"]))
    )

    grid = (
        mkt_r.merge(
            stats_r[["product_code", "forecast_month", "snapshot_month", "stats_qty"]],
            how="inner",
            on=["product_code", "forecast_month", "snapshot_month"],
        )
        .merge(actuals_panel, how="left", on=["product_code", "forecast_month"])
    )
    grid["horizon_months"] = (
        (grid["forecast_month"].dt.year - grid["snapshot_month"].dt.year) * 12
        + (grid["forecast_month"].dt.month - grid["snapshot_month"].dt.month)
    )
    grid = grid[grid["snapshot_month"] <= grid["forecast_month"]].copy()
    return _attach_errors_and_winner(grid)


# ---------------------------------------------------------------------------
# SCORECARD
# ---------------------------------------------------------------------------

def wape(forecast: pd.Series, actual: pd.Series) -> float:
    a = actual.fillna(0)
    f = forecast.fillna(0)
    denom = a.abs().sum()
    if denom == 0:
        return np.nan
    return (f - a).abs().sum() / denom


def bias_pct(forecast: pd.Series, actual: pd.Series) -> float:
    a = actual.fillna(0)
    f = forecast.fillna(0)
    denom = a.abs().sum()
    if denom == 0:
        return np.nan
    return (f - a).sum() / denom


def binom_two_sided_p(k: int, n: int, p: float = 0.5) -> float:
    """Two-sided binomial test against fair-coin null."""
    if n == 0:
        return np.nan
    # PMF k via comb; sum tails at least as extreme as observed.
    expected = n * p
    if k == expected:
        return 1.0
    # Sum probability of outcomes with PMF ≤ PMF(k)
    pmf_k = comb(n, k) * (p ** k) * ((1 - p) ** (n - k))
    total = 0.0
    for i in range(n + 1):
        pmf_i = comb(n, i) * (p ** i) * ((1 - p) ** (n - i))
        if pmf_i <= pmf_k + 1e-12:
            total += pmf_i
    return min(total, 1.0)


def scorecard(grid: pd.DataFrame, cohort_label: str) -> dict:
    g = grid.dropna(subset=["actual_units", "marketing_qty", "stats_qty"]).copy()
    if g.empty:
        return {"cohort": cohort_label, "n_cells": 0}
    n = len(g)
    mkt_wins = int((g["winner"] == "marketing").sum())
    stats_wins = int((g["winner"] == "stats").sum())
    ties = int((g["winner"] == "tie").sum())
    decisive = mkt_wins + stats_wins
    p_winrate = binom_two_sided_p(stats_wins, decisive) if decisive > 0 else np.nan

    return {
        "cohort": cohort_label,
        "n_cells": n,
        "marketing_wape": wape(g["marketing_qty"], g["actual_units"]),
        "stats_wape": wape(g["stats_qty"], g["actual_units"]),
        "marketing_bias_pct": bias_pct(g["marketing_qty"], g["actual_units"]),
        "stats_bias_pct": bias_pct(g["stats_qty"], g["actual_units"]),
        "marketing_wins": mkt_wins,
        "stats_wins": stats_wins,
        "ties": ties,
        "stats_winrate_decisive": stats_wins / decisive if decisive > 0 else np.nan,
        "binom_p_two_sided": p_winrate,
        "total_actual_units": float(g["actual_units"].sum()),
    }


def cohorted_scorecards(grid: pd.DataFrame, by: str, label_fmt) -> pd.DataFrame:
    rows = []
    for key, sub in grid.groupby(by, sort=True):
        rows.append(scorecard(sub, label_fmt(key)))
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# LOSER DIAGNOSIS
# ---------------------------------------------------------------------------

def diagnose_loser(grid: pd.DataFrame) -> dict:
    """Identify the losing model (higher WAPE) and decompose its miss.

    Returns a dict with the loser name, per-SKU contribution to absolute
    error, and a residual pattern note. If WAPE is within 1pp, calls it a
    tie and reports both decompositions.
    """
    g = grid.dropna(subset=["actual_units", "marketing_qty", "stats_qty"]).copy()
    if g.empty:
        return {"loser": None, "reason": "no overlapping cells"}

    mkt_wape = wape(g["marketing_qty"], g["actual_units"])
    stats_wape = wape(g["stats_qty"], g["actual_units"])
    gap = abs(mkt_wape - stats_wape)
    tie = gap < 0.01  # within 1pp WAPE

    loser_name = (
        "tie" if tie else
        ("marketing" if mkt_wape > stats_wape else "stats")
    )

    out = {
        "loser": loser_name,
        "marketing_wape": float(mkt_wape),
        "stats_wape": float(stats_wape),
        "gap_pp": float(gap * 100),
        "tie_threshold_pp": 1.0,
    }

    # Per-SKU contribution to absolute error (the loser, or both if tied).
    for model in (["marketing", "stats"] if tie else [loser_name]):
        err_col = f"{model}_abs_err"
        sku_contrib = (
            g.groupby("product_code")
            .apply(lambda d: pd.Series({
                "abs_err_sum": d[err_col].sum(),
                "actual_sum": d["actual_units"].sum(),
                "wape": d[err_col].sum() / max(d["actual_units"].sum(), 1e-9),
                "n_cells": len(d),
                "bias_units": (d[f"{model}_err"]).sum(),
            }))
            .reset_index()
            .sort_values("abs_err_sum", ascending=False)
        )
        sku_contrib["share_of_total_abs_err"] = (
            sku_contrib["abs_err_sum"] / sku_contrib["abs_err_sum"].sum()
        )
        out[f"{model}_sku_contribution"] = sku_contrib

    return out


# ---------------------------------------------------------------------------
# MAIN
# ---------------------------------------------------------------------------

def main() -> int:
    print("== Head-to-head: Med Tables, Jan-May 2026 ==", flush=True)
    print(f"Panel: {len(PANEL_SKUS)} SKUs × {len(PANEL_FORECAST_MONTHS)} forecast_months", flush=True)

    print("\nPulling actuals, marketing, stats...", flush=True)
    actuals = pull_actuals(PANEL_SKUS)
    mkt = pull_marketing(PANEL_SKUS)
    stats_df = pull_stats(PANEL_SKUS)
    print(f"  actuals rows:   {len(actuals):>5}")
    print(f"  marketing rows: {len(mkt):>5}  (snap×fm cells)")
    print(f"  stats rows:     {len(stats_df):>5}  (run_month×fm cells)")
    actuals.to_csv(DATA_DIR / "actuals.csv", index=False)
    mkt.to_csv(DATA_DIR / "marketing_cells.csv", index=False)
    stats_df.to_csv(DATA_DIR / "stats_cells.csv", index=False)

    print("\nBuilding primary grid (latest snapshot ≤ forecast_month)...", flush=True)
    primary = build_primary_grid(mkt, stats_df, actuals)
    primary.to_csv(DATA_DIR / "primary_grid.csv", index=False)
    print(f"  primary grid:   {len(primary):>5} cells, "
          f"{primary['marketing_qty'].notna().sum()} mkt populated, "
          f"{primary['stats_qty'].notna().sum()} stats populated, "
          f"{primary[['marketing_qty','stats_qty','actual_units']].notna().all(axis=1).sum()} fully populated")

    print("\nBuilding horizon grid (every snap×fm where both forecasters issued)...", flush=True)
    horizon = build_horizon_grid(mkt, stats_df, actuals)
    horizon.to_csv(DATA_DIR / "horizon_grid.csv", index=False)
    print(f"  horizon grid:   {len(horizon):>5} cells across "
          f"{sorted(horizon['horizon_months'].dropna().unique().astype(int).tolist())} horizons")

    print("\n== SCORECARD: primary (latest-snapshot view) ==", flush=True)
    primary_score = scorecard(primary, "primary_56cell")
    for k, v in primary_score.items():
        if isinstance(v, float):
            print(f"  {k:<28}: {v:>.4f}")
        else:
            print(f"  {k:<28}: {v}")

    print("\n== SCORECARD: by SKU (primary) ==", flush=True)
    by_sku = cohorted_scorecards(primary, "product_code", lambda k: f"sku_{k}")
    by_sku.to_csv(DATA_DIR / "scorecard_by_sku.csv", index=False)
    print(by_sku.to_string(index=False, float_format=lambda x: f"{x:.3f}"))

    print("\n== SCORECARD: by forecast_month (primary) ==", flush=True)
    by_fm = cohorted_scorecards(
        primary, "forecast_month",
        lambda k: f"fm_{pd.Timestamp(k).strftime('%Y-%m')}",
    )
    by_fm.to_csv(DATA_DIR / "scorecard_by_forecast_month.csv", index=False)
    print(by_fm.to_string(index=False, float_format=lambda x: f"{x:.3f}"))

    print("\n== SCORECARD: by horizon (horizon grid) ==", flush=True)
    by_h = cohorted_scorecards(
        horizon, "horizon_months",
        lambda k: f"h_{int(k):02d}",
    )
    by_h.to_csv(DATA_DIR / "scorecard_by_horizon.csv", index=False)
    print(by_h.to_string(index=False, float_format=lambda x: f"{x:.3f}"))

    print("\n== LOSER DIAGNOSIS (primary view) ==", flush=True)
    diag = diagnose_loser(primary)
    print(f"  loser:           {diag['loser']}")
    print(f"  marketing_wape:  {diag['marketing_wape']:.4f}")
    print(f"  stats_wape:      {diag['stats_wape']:.4f}")
    print(f"  gap_pp:          {diag['gap_pp']:.2f}")
    for model in ("marketing", "stats"):
        key = f"{model}_sku_contribution"
        if key in diag:
            print(f"\n  Top SKU contributors for {model} absolute error:")
            print(diag[key].head(6).to_string(index=False, float_format=lambda x: f"{x:.3f}"))
            diag[key].to_csv(DATA_DIR / f"loser_diag_{model}_by_sku.csv", index=False)

    # Save a one-row summary of the scorecard for narrative use
    pd.DataFrame([primary_score]).to_csv(DATA_DIR / "scorecard_primary.csv", index=False)

    # Loser-cohort trajectory: for the top-N contributors to the loser's
    # absolute error, dump a (SKU × forecast_month × snapshot_month) view
    # so we can see how the marketing trajectory and the stats trajectory
    # evolved vs the eventual actual.
    loser_name = diag["loser"]
    models_to_diag = ["marketing", "stats"] if loser_name == "tie" else [loser_name]
    for model in models_to_diag:
        contrib = diag.get(f"{model}_sku_contribution")
        if contrib is None or contrib.empty:
            continue
        top_skus = contrib.head(5)["product_code"].tolist()
        traj = horizon[horizon["product_code"].isin(top_skus)].copy()
        traj = traj.sort_values(["product_code", "forecast_month", "snapshot_month"])
        traj_path = DATA_DIR / f"loser_trajectory_{model}_top5.csv"
        traj.to_csv(traj_path, index=False)
        print(f"\nWrote trajectory for top-5 {model} loser SKUs ({top_skus}) -> {traj_path.name}")

    # Bias direction summary: for each model, count how many SKUs are net-over
    # vs net-under (by sum of cell-level forecast - actual). Helps the "is the
    # over-bias systemic or noisy" question.
    print("\n== BIAS DIRECTION BY SKU (sign of cumulative bias_units, primary view) ==", flush=True)
    g = primary.dropna(subset=["actual_units", "marketing_qty", "stats_qty"]).copy()
    bias_dir = (
        g.groupby("product_code")
        .agg(
            mkt_bias=("marketing_err", "sum"),
            stats_bias=("stats_err", "sum"),
            actual_sum=("actual_units", "sum"),
        )
        .reset_index()
    )
    bias_dir["mkt_dir"] = np.where(bias_dir["mkt_bias"] > 0, "over",
                                   np.where(bias_dir["mkt_bias"] < 0, "under", "flat"))
    bias_dir["stats_dir"] = np.where(bias_dir["stats_bias"] > 0, "over",
                                     np.where(bias_dir["stats_bias"] < 0, "under", "flat"))
    bias_dir.to_csv(DATA_DIR / "bias_direction_by_sku.csv", index=False)
    print(bias_dir.to_string(index=False, float_format=lambda x: f"{x:.1f}"))
    print(f"\n  marketing: {(bias_dir['mkt_dir']=='over').sum()} over / "
          f"{(bias_dir['mkt_dir']=='under').sum()} under / "
          f"{(bias_dir['mkt_dir']=='flat').sum()} flat")
    print(f"  stats:     {(bias_dir['stats_dir']=='over').sum()} over / "
          f"{(bias_dir['stats_dir']=='under').sum()} under / "
          f"{(bias_dir['stats_dir']=='flat').sum()} flat")

    print("\nDone. CSVs written to", DATA_DIR)
    return 0


if __name__ == "__main__":
    sys.exit(main())
