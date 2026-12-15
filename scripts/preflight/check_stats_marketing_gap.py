"""Stats-vs-marketing gap review for one forecast run (read-only, flag only).

Compares the run's published stats path with the marketing plan currently in force
(the newest snapshot in vw_marketing_forecast_monthly_2026_history at or before the
run's cycle month) and lists the products far apart. Writes ``review.md`` and
``gaps.xlsx`` to ``--output-dir`` (default ``outputs/<run_id>_stats_marketing_gap``)
and prints ``[gap-review] ...`` lines, ending with one ``[gap-review] SUMMARY`` line
that the v4 ops wrapper puts into OPS_STATUS_JSON.

Never prints ``[GATE]`` and never holds anything: exit 0 whether or not products are
flagged, 2 when the review itself could not run. The full v4 run calls it as the
``stats_marketing_gap_review`` stage, right after the spike screen and before the
Stats_Model_Forecast.xlsx publish, and ignores its exit code.

Run from the repo root::

    python -m scripts.preflight.check_stats_marketing_gap --run-id RUN_20261201_173203Z
    python -m scripts.preflight.check_stats_marketing_gap --run-id RUN_X --forecast-table test
"""

from __future__ import annotations

import argparse
import sys
import warnings
from datetime import date
from pathlib import Path
from typing import Optional

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import forecast_spike_screen as fss  # noqa: E402
from src.demand_forecast import stats_marketing_gap as smg  # noqa: E402

FORECAST_TABLES = {"prod": "dbo.fact_forecast_monthly", "test": "dbo.fact_forecast_monthly_test"}
MARKETING_VIEW = "dbo.vw_marketing_forecast_monthly_2026_history"
EXIT_ERROR = 2


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Stats-vs-marketing gap review (read-only, flag only).")
    p.add_argument("--run-id", required=True)
    p.add_argument("--forecast-table", choices=sorted(FORECAST_TABLES), default="prod")
    p.add_argument("--output-dir", default=None,
                   help="Where review.md + gaps.xlsx go (default: outputs/<run_id>_stats_marketing_gap).")
    p.add_argument("--snapshot-month", default=None,
                   help="YYYY-MM: compare with this marketing snapshot instead of the newest one in force.")
    return p.parse_args(argv)


def _d(value) -> date:
    return smg.month_start(value)


def cycle_month(run_id: str, load_dtm) -> date:
    from scripts.analysis import build_fva_monthly as fva

    parsed = fva.parse_run_date(run_id)
    return _d(parsed if parsed is not None else load_dtm)


def load_inputs(run_id: str, forecast_table: str, snapshot_override: Optional[str] = None) -> dict:
    """Everything smg.review needs, read in one connection (read-only)."""
    from scripts.analysis import build_fva_monthly as fva
    from src.demand_forecast.sql import connect as connect_sql

    warnings.filterwarnings("ignore", message="pandas only supports SQLAlchemy", category=UserWarning)
    conn = connect_sql()
    try:
        rows = pd.read_sql_query(
            "SELECT product_code, bu_code, forecast_month, model_type, recommended_model, forecast_value, load_dtm "
            f"FROM {FORECAST_TABLES[forecast_table]} WHERE run_id = ?",
            conn, params=[run_id],
        )
        if rows.empty:
            raise LookupError(f"No forecast rows for run_id={run_id} in {FORECAST_TABLES[forecast_table]}.")
        stats = fss.published_path(rows)
        cycle = cycle_month(run_id, pd.to_datetime(rows["load_dtm"]).min())

        cur = conn.cursor()
        canon = fva.load_canonical_case_map(cur)
        alias, uom, family = fva.load_catalog_maps(cur)
        if snapshot_override:
            snap: Optional[date] = _d(snapshot_override + "-01" if len(snapshot_override) == 7 else snapshot_override)
        else:
            cur.execute(f"SELECT max(snapshot_month) FROM {MARKETING_VIEW} WHERE snapshot_month <= ?", cycle)
            got = cur.fetchone()[0]
            snap = _d(got) if got is not None else None

        covered: list[date] = []
        mkt_rows = []
        if snap is not None:
            cur.execute(f"SELECT DISTINCT forecast_month FROM {MARKETING_VIEW} WHERE snapshot_month = ?", snap)
            planned = {_d(r[0]) for r in cur.fetchall()}
            months = sorted({_d(m) for m in stats["forecast_month"]})[:12]
            covered = [m for m in months if m in planned]
            for m in covered:
                qty, _ = fva.fetch_marketing_map(cur, m, snap, alias, canon)
                dollars = fva.fetch_marketing_dollars_map(cur, m, snap, alias, canon)
                for k in set(qty) | set(dollars):
                    mkt_rows.append({"product_code": k[0], "bu_code": k[1], "forecast_month": m,
                                     "forecast_quantity": qty.get(k, 0.0) or 0.0,
                                     "forecast_dollars": dollars.get(k, 0.0) or 0.0})
        marketing = pd.DataFrame(mkt_rows, columns=["product_code", "bu_code", "forecast_month",
                                                    "forecast_quantity", "forecast_dollars"])
        try:
            conf = pd.read_sql_query("SELECT product_code, bu_code, tier FROM dbo.vw_forecast_confidence_recent", conn)
            confidence = {smg.key_of(p, b): t for p, b, t in zip(conf["product_code"], conf["bu_code"], conf["tier"], strict=True)}
        except Exception as exc:  # noqa: BLE001 - optional context
            print(f"{smg.LOG_TAG} WARN confidence tiers unavailable ({type(exc).__name__})")
            confidence = {}
        try:
            fva_rows = pd.read_sql_query(
                "SELECT target_month, product_code, bu_code, forecaster, forecast_value, actual "
                "FROM dbo.fact_forecast_fva_monthly WHERE lag_months = 1 AND forecaster IN ('stats', 'marketing') "
                "AND target_month >= ? AND target_month < ?",
                conn, params=[(pd.Timestamp(cycle) - pd.DateOffset(months=12)).date(), cycle],
            )
        except Exception as exc:  # noqa: BLE001 - optional context
            print(f"{smg.LOG_TAG} WARN track record unavailable ({type(exc).__name__})")
            fva_rows = pd.DataFrame()
    finally:
        conn.close()

    names = {}
    for p, b in zip(stats["product_code"], stats["bu_code"], strict=True):
        names.setdefault(smg.key_of(p, b), fva.apply_canonical_case(str(p).strip(), canon))
    return {
        "stats": stats, "marketing": marketing, "covered_months": covered, "snapshot_month": snap,
        "measure_map": {smg.key_of(*k): v for k, v in uom.items()},
        "family_map": {smg.key_of(*k): v for k, v in family.items()},
        "confidence": confidence, "fva": fva_rows, "names": names,
    }


def run_review(args: argparse.Namespace, loader=load_inputs) -> tuple[int, Optional[smg.GapReport]]:
    out_dir = Path(args.output_dir) if args.output_dir else BASE / "outputs" / f"{args.run_id}_stats_marketing_gap"
    try:
        inputs = loader(args.run_id, args.forecast_table, getattr(args, "snapshot_month", None))
        report = smg.review(args.run_id, **inputs)
        out_dir.mkdir(parents=True, exist_ok=True)
        review_path = out_dir / "review.md"
        review_path.write_text(smg.review_markdown(report), encoding="utf-8")
        frame = smg.findings_frame(report)
        if not frame.empty:
            frame.to_excel(out_dir / "gaps.xlsx", index=False)
    except Exception as exc:  # noqa: BLE001 - a review error never stops anything
        print(f"{smg.LOG_TAG} ERROR {type(exc).__name__}: {exc}")
        return EXIT_ERROR, None
    print(f"{smg.LOG_TAG} {report.coverage_text()}")
    for f in report.flagged[:10]:
        w = f.headline()
        print(f"{smg.LOG_TAG} FLAG {f.product_code} {f.bu_code}: stats {'above' if w.gap > 0 else 'below'} "
              f"marketing by {smg._fmt(abs(w.gap_dollars), 'dollars')} ({smg._pct(w.gap_pct)}, next {len(w.months)} mo)")
    if len(report.flagged) > 10:
        print(f"{smg.LOG_TAG} ... {len(report.flagged) - 10} more on the review page")
    print(report.summary_line(review_path))
    return 0, report


def main(argv: Optional[list[str]] = None) -> int:
    code, _ = run_review(parse_args(argv))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
