"""Pre-publish spike screen for the forecast watch list (read-only).

Checks one run's published forecast path for the products on
``config/forecast_watchlist.yaml`` before it is published to marketing:
a month that moved sharply since the previous published run, a single month far
above or below its neighbours, and a first quarter far off the same months last
year. Products in the Low / Very low confidence tier are listed as advisories.

Writes ``review.md`` (the page to read) to ``--output-dir`` (default
``outputs/<run_id>_forecast_spike_screen``). Prints ``[GATE] forecast_spike_screen ...``
lines only when the publish is HELD (flagged, or the screen could not run under hold),
because the v4 ops wrapper treats every ``[GATE]`` line as a breach; warn findings, a
clean screen and the advisories print as ``[spike-screen] ...``.

Policies and exit codes:
  hold (default)  flagged, or the screen could not run -> writes the hold record
                  (``outputs/forecast_spike_screen/publish_hold.json``) and exits 3;
                  the full run then skips the publish, ends with a PUBLISH HELD banner,
                  and export_forecast_upload_csv refuses to publish until
                  ``--release-spike-hold <run_id>``. Clean -> exits 0 and retires any
                  open hold left by an earlier run.
  warn            prints the findings and exits 0 (test-target runs always use warn).
  off             skips the screen.

Run from the repo root::

    python -m scripts.preflight.check_forecast_spikes --run-id RUN_20260901_132320Z
    python -m scripts.preflight.check_forecast_spikes --run-id RUN_X --forecast-table test --policy warn

It never edits a forecast; the review page points at /forecast-spike-fix.
"""

from __future__ import annotations

import argparse
import sys
import warnings
from pathlib import Path
from typing import Optional

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import forecast_spike_screen as fss  # noqa: E402

DEFAULT_WATCHLIST = BASE / "config" / "forecast_watchlist.yaml"
DEFAULT_HOLD_FILE = BASE / "outputs" / "forecast_spike_screen" / "publish_hold.json"
FORECAST_TABLES = {"prod": "dbo.fact_forecast_monthly", "test": "dbo.fact_forecast_monthly_test"}
# Prior published runs are looked up this far back; older runs are not "the last publish".
PRIOR_LOOKBACK_DAYS = 75

_FORECAST_COLS = ("product_code, bu_code, forecast_month, model_type, recommended_model, forecast_value, run_id, load_dtm, "
                  "training_history_source")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Pre-publish forecast spike screen (read-only).")
    p.add_argument("--run-id", required=True, help="The run whose forecast is about to be published.")
    p.add_argument(
        "--forecast-table",
        choices=sorted(FORECAST_TABLES),
        default="prod",
        help="Where the run's forecast rows live (prior published runs are always read from prod).",
    )
    p.add_argument("--watchlist", default=str(DEFAULT_WATCHLIST), help="Watch-list YAML.")
    p.add_argument(
        "--output-dir",
        default=None,
        help="Where review.md goes (default: outputs/<run_id>_forecast_spike_screen).",
    )
    p.add_argument(
        "--hold-file",
        default=str(DEFAULT_HOLD_FILE),
        help="The publish-hold record shared with export_forecast_upload_csv.",
    )
    fss.add_policy_argument(p)
    # Accepted for orchestrator symmetry; the connection comes from .local/sql_connection.json.
    p.add_argument("--server", default=None, help=argparse.SUPPRESS)
    p.add_argument("--database", default=None, help=argparse.SUPPRESS)
    p.add_argument("--driver", default=None, help=argparse.SUPPRESS)
    return p.parse_args(argv)


def _in_clause(n: int) -> str:
    return ", ".join("?" for _ in range(n))


def load_frames(run_id: str, forecast_table: str, watchlist: fss.Watchlist):
    """Return (current, prior, actuals, confidence) frames for the watch-list products."""
    from src.demand_forecast.sql import connect as connect_sql

    products = sorted({p.product_code for p in watchlist.products}
                      | {c for p in watchlist.products for c in p.reference_codes})
    keys = watchlist.all_keys()
    table = FORECAST_TABLES[forecast_table]
    conn = connect_sql()
    # pandas warns on every read through the psycopg2 wrapper (not SQLAlchemy); harmless here.
    warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy", category=UserWarning)
    try:
        current = pd.read_sql_query(
            f"SELECT {_FORECAST_COLS} FROM {table} WHERE run_id = ? AND product_code IN ({_in_clause(len(products))})",
            conn,
            params=[run_id, *products],
        )
        if current.empty:
            raise LookupError(f"No watch-list forecast rows for run_id={run_id} in {table}.")
        run_loaded = pd.to_datetime(current["load_dtm"]).min()
        first_month = pd.to_datetime(current["forecast_month"]).min()
        prior = pd.read_sql_query(
            f"SELECT {_FORECAST_COLS} FROM dbo.fact_forecast_monthly "
            f"WHERE run_id <> ? AND load_dtm < ? AND load_dtm >= ? AND forecast_month >= ? "
            f"AND product_code IN ({_in_clause(len(products))})",
            conn,
            params=[
                run_id,
                run_loaded.to_pydatetime(),
                (run_loaded - pd.Timedelta(days=PRIOR_LOOKBACK_DAYS)).to_pydatetime(),
                first_month.date(),
                *products,
            ],
        )
        actuals = pd.read_sql_query(
            f"SELECT product_code, bu_code, month_start, actuals FROM dbo.fact_actuals_monthly "
            f"WHERE month_start >= ? AND month_start < ? AND product_code IN ({_in_clause(len(products))})",
            conn,
            params=[(first_month - pd.DateOffset(months=24)).date(), first_month.date(), *products],
        )
        try:
            confidence = pd.read_sql_query(
                "SELECT product_code, bu_code, tier AS forecast_confidence_tier, wape AS forecast_confidence_wape "
                "FROM dbo.vw_forecast_confidence_recent",
                conn,
            )
        except Exception as exc:  # noqa: BLE001 - the advisory is optional
            print(f"[WARN] {fss.GATE_NAME}: confidence tiers unavailable ({type(exc).__name__}); skipping advisories")
            confidence = pd.DataFrame()
    finally:
        conn.close()

    def _watch_only(df: pd.DataFrame) -> pd.DataFrame:
        if df.empty:
            return df
        k = list(zip(df["product_code"].astype(str).str.strip().str.upper(), df["bu_code"].astype(str).str.strip().str.upper(), strict=True))
        return df[[x in keys for x in k]].copy()

    return _watch_only(current), _watch_only(prior), _watch_only(actuals), _watch_only(confidence)


def latest_prior_path(prior_rows: pd.DataFrame) -> pd.DataFrame:
    """Each product's path from the run marketing last saw for it.

    Mirrors vw_forecast_upload_monthly (migration 20260501_harden_forecast_upload_monthly):
    per product, the run with the latest MAX(load_dtm), run_id DESC as the tie-break,
    and within that run the BLEND row, else the recommended model. Choosing per
    product (not one global "previous run") copes with January's per-SKU run_ids,
    stitched refreshes, mid-month re-runs and single-SKU scoped reloads.
    """
    cols = ["product_code", "bu_code", "forecast_month", "forecast_value"]
    if prior_rows.empty:
        return pd.DataFrame(columns=cols)
    rows = prior_rows.copy()
    rows["_key"] = list(zip(rows["product_code"].astype(str).str.upper(), rows["bu_code"].astype(str).str.upper(), strict=True))
    run_loaded = (
        rows.groupby(["_key", "run_id"])["load_dtm"].max().reset_index()
        .sort_values(["_key", "load_dtm", "run_id"], ascending=[True, False, False])
        .drop_duplicates("_key", keep="first")
    )
    chosen = set(zip(run_loaded["_key"], run_loaded["run_id"], strict=True))
    picked = rows[[(k, r) in chosen for k, r in zip(rows["_key"], rows["run_id"], strict=True)]]
    out = fss.published_path(picked.drop(columns=["_key"]))[cols]
    # keep each product's run and training provenance (the screen needs it for reference_codes)
    run_of = {k: r for k, r in chosen}
    out["run_id"] = [run_of.get((str(p).upper(), str(b).upper())) for p, b in zip(out["product_code"], out["bu_code"])]
    if "training_history_source" in picked.columns:
        src = (picked.assign(_k=list(zip(picked["product_code"].astype(str).str.upper(),
                                        picked["bu_code"].astype(str).str.upper(), strict=True)))
               .groupby("_k")["training_history_source"].agg(lambda v: next((x for x in v if pd.notna(x)), None)))
        out["training_history_source"] = [src.get((str(p).upper(), str(b).upper()))
                                          for p, b in zip(out["product_code"], out["bu_code"])]
    return out


def run_screen(args: argparse.Namespace, loader=load_frames) -> tuple[int, Optional[fss.ScreenReport]]:
    if args.policy == fss.POLICY_OFF:
        print("[spike-screen] SKIPPED policy=off")
        return 0, None
    out_dir = Path(args.output_dir) if args.output_dir else BASE / "outputs" / f"{args.run_id}_forecast_spike_screen"
    review_path = out_dir / "review.md"
    hold_file = Path(args.hold_file)
    try:
        watchlist = fss.load_watchlist(Path(args.watchlist))
        current_rows, prior_rows, actuals, confidence = loader(args.run_id, args.forecast_table, watchlist)
        report = fss.screen(
            args.run_id,
            watchlist,
            fss.published_path(current_rows),
            latest_prior_path(prior_rows),
            actuals,
            confidence,
        )
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        # Under hold an error holds the publish, so it is a gate; under warn it is not.
        prefix = f"[GATE] {fss.GATE_NAME}" if args.policy == fss.POLICY_HOLD else "[spike-screen]"
        print(f"{prefix} ERROR {error}")
        print("==== TOTAL: 0/1 passed; 1 failed ====")
        if args.policy != fss.POLICY_HOLD:
            return 0, None
        out_dir.mkdir(parents=True, exist_ok=True)
        review_path.write_text(
            f"# Forecast spike review: {args.run_id}\n\nThe spike screen could not run ({error}), so the "
            "watch-list products were NOT checked. Look over the forecast by hand (or fix the error and "
            "rerun `python -m scripts.preflight.check_forecast_spikes --run-id "
            f"{args.run_id}`), then publish with:\n\n    {fss.release_command(args.run_id)}\n",
            encoding="utf-8",
        )
        fss.place_error_hold(hold_file, args.run_id, error, review_path)
        print(f"[spike-screen] publish held for {args.run_id}; review: {review_path}")
        return fss.EXIT_HELD, None

    for line in report.gate_lines(args.policy):
        print(line)
    print(report.total_line())
    code = fss.exit_code(report, args.policy)
    out_dir.mkdir(parents=True, exist_ok=True)
    review_path.write_text(
        report.review_markdown(fss.release_command(args.run_id) if code == fss.EXIT_HELD else None),
        encoding="utf-8",
    )
    print(f"[spike-screen] review page: {review_path}")
    if args.policy == fss.POLICY_HOLD:
        if code == fss.EXIT_HELD:
            fss.place_hold(hold_file, report, review_path)
            print(f"[spike-screen] publish held for {args.run_id}")
        else:
            earlier = fss.supersede_hold(hold_file, args.run_id)
            if earlier:
                print(f"[spike-screen] earlier open hold for {earlier['run_id']} retired: this run screened clean")
    return code, report


def main(argv: Optional[list[str]] = None) -> int:
    code, _ = run_screen(parse_args(argv))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
