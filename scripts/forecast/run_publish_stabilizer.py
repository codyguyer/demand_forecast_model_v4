"""Stage `publish_stabilizer`: apply the frozen whiplash recipe to a run's stage-3
forecast before the phase-3 SQL load, and persist the raw-vs-published audit.

Logic: src/demand_forecast/publish_stabilizer.py. Design + Codex review:
docs/projects/active/whiplash_production_design.md.

Two modes:

  compute  (default) read stage-3 forecast_library.parquet, find each SKU's anchor
           (the latest PRODUCTION run dated in the immediately preceding cycle
           month, read from dbo.fact_forecast_monthly only; product absent there ->
           raw, never an older month), classify anchor runs (bad-prior escape),
           read the just-closed month's actuals, write the stabilized parquet +
           audit parquet + summary.json.

  --persist-audit FILE   load an audit parquet into dbo.fact_forecast_stabilization
           (prod target) or dbo.fact_forecast_stabilization_test, scoped
           DELETE + INSERT by run_id. Run after the forecast load succeeded.

    python -m scripts.forecast.run_publish_stabilizer --run-id RUN_... \\
        --forecast-parquet-in outputs/<run>_run_forecasts/forecast_library.parquet \\
        --forecast-parquet-out outputs/<run>_run_forecasts/forecast_library_stabilized.parquet \\
        --out-dir outputs/<run>_publish_stabilizer --target-table prod
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional

import pandas as pd
import yaml

from src.demand_forecast import publish_stabilizer as ps
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.cycle import (
    add_months,
    fetch_run_dates,
    is_production_run,
    month_floor,
)
from src.demand_forecast.sql import connect
from src.demand_forecast.sql.db import get_backend
from src.demand_forecast.sql.writer import record_stage_run

BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()
DEFAULT_CONFIG = BASE / "config" / "publish_stabilizer.yaml"

PROD_TABLE = "dbo.fact_forecast_stabilization"
TEST_TABLE = "dbo.fact_forecast_stabilization_test"
GATES_STAGE = "input_gates"            # fact_pipeline_stage_run row written by every run
PUBLISHED_STAGE = "published_export"   # written when Stats_Model_Forecast.xlsx carried the run

AUDIT_COLUMNS = (
    "run_id", "product_code", "bu_code", "forecast_month", "horizon", "model_type",
    "raw_value", "prior_value", "prior_run_id", "d_eff", "published_value", "reason",
    "stabilizer_version",
)


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg["incident_runs"] = {str(e["run_id"]).strip() for e in (cfg.get("incident_runs") or [])}
    cfg["trusted_pre_feature_runs"] = {
        str(e["run_id"]).strip() for e in (cfg.get("trusted_pre_feature_runs") or [])
    }
    cfg["exempt_file"] = BASE / (cfg.get("exempt_file") or "config/whiplash_damping_exempt_d200_casework.csv")
    return cfg


# --------------------------------------------------------------------------- #
# Run-status records (fact_pipeline_stage_run) shared with the orchestrator/export
# --------------------------------------------------------------------------- #
def record_input_gates(conn, run_id: str, notes: dict) -> None:
    """Write/refresh this run's input-gate record (read next cycle by the anchor check)."""
    record_stage_run(conn=conn, run_id=run_id, stage_name=GATES_STAGE, stage_status="SUCCESS",
                     notes=json.dumps(notes, sort_keys=True, default=str))


def record_published_export(conn, run_ids: list[str], notes: dict) -> None:
    for rid in sorted({str(r).strip() for r in run_ids if str(r).strip()}):
        record_stage_run(conn=conn, run_id=rid, stage_name=PUBLISHED_STAGE, stage_status="SUCCESS",
                         notes=json.dumps(notes, sort_keys=True, default=str))


def fetch_run_records(cur, run_ids: list[str]) -> tuple[dict[str, dict], set[str]]:
    """(run_id -> input_gates notes, set of run_ids recorded as published)."""
    if not run_ids:
        return {}, set()
    marks = ",".join("?" * len(run_ids))
    cur.execute(
        f"SELECT run_id, stage_name, stage_status, notes FROM dbo.fact_pipeline_stage_run "
        f"WHERE run_id IN ({marks}) AND stage_name IN (?, ?)",
        *run_ids, GATES_STAGE, PUBLISHED_STAGE,
    )
    gates: dict[str, dict] = {}
    published: set[str] = set()
    for rid, stage, status, notes in cur.fetchall():
        rid = str(rid).strip()
        if stage == GATES_STAGE:
            try:
                gates[rid] = json.loads(notes) if notes else {}
            except (TypeError, ValueError):
                # unreadable record = cannot prove the run was clean
                gates[rid] = {"failed_checks": ["unreadable input_gates record"]}
            # RUNNING = the attempt never confirmed its load (classify -> untrusted)
            gates[rid]["_record_status"] = str(status or "").upper()
        elif stage == PUBLISHED_STAGE and str(status).upper() == "SUCCESS":
            published.add(rid)
    return gates, published


# --------------------------------------------------------------------------- #
# Anchor (prior published values)
# --------------------------------------------------------------------------- #
def anchor_candidate_runs(run_dates: dict[str, date], run_id: str) -> list[str]:
    prev = ps.previous_cycle_month(run_id)
    if prev is None:
        return []
    # Only fact_forecast_monthly is ever read, so test-target runs (incl. the 24-month
    # planning run RUN_YYYYMMDD_PLAN24, which loads to the _test table) cannot anchor;
    # PLAN runs are also excluded by name in case one is ever loaded to prod.
    return sorted(
        rid for rid, d in run_dates.items()
        if d is not None and month_floor(d) == prev and is_production_run(rid) and rid != run_id
        and "PLAN" not in rid.upper()
    )


def fetch_anchor_rows(cur, runs: list[str], first_month: date, last_month: date) -> pd.DataFrame:
    cols = ["product_code", "bu_code", "run_id", "forecast_month", "forecast_value", "model_type",
            "model_label", "recommended_model", "source_row_number", "load_dtm"]
    if not runs:
        return pd.DataFrame(columns=cols)
    marks = ",".join("?" * len(runs))
    cur.execute(
        f"SELECT {', '.join(cols)} FROM dbo.fact_forecast_monthly "
        f"WHERE run_id IN ({marks}) AND forecast_month >= ? AND forecast_month <= ?",
        *runs, first_month, last_month,
    )
    return pd.DataFrame.from_records(cur.fetchall(), columns=cols)


def reduce_to_anchor(rows: pd.DataFrame) -> pd.DataFrame:
    """One published row per (product, bu, month) from each SKU's anchor run:
    the run with the latest load among the candidate runs (the upload view's
    run_pick order: run load_dtm DESC, run_id DESC), then the view's in-run
    published-row rule."""
    if rows.empty:
        return rows.assign(model_type=pd.Series(dtype=str))
    df = rows.copy()
    blank = df["model_type"].isna() | (df["model_type"].astype(str).str.strip() == "")
    df.loc[blank, "model_type"] = df.loc[blank, "model_label"]
    df["_p"] = df["product_code"].map(ps.normalize_code)
    df["_b"] = df["bu_code"].map(ps.normalize_bu)
    df["_rid"] = df["run_id"].astype(str).str.strip()
    run_load = df.groupby(["_p", "_b", "_rid"])["load_dtm"].max().reset_index()
    run_load = run_load.sort_values(["_p", "_b", "load_dtm", "_rid"], ascending=[True, True, False, False])
    pick = run_load.drop_duplicates(["_p", "_b"], keep="first")[["_p", "_b", "_rid"]]
    df = df.merge(pick, on=["_p", "_b", "_rid"], how="inner")
    out = df.loc[ps.select_published_rows(df).to_numpy()]
    return out[["product_code", "bu_code", "run_id", "forecast_month", "forecast_value", "model_type"]]


# --------------------------------------------------------------------------- #
# Actuals for the just-closed month (same reader as the FVA table)
# --------------------------------------------------------------------------- #
def fetch_closed_actuals(cur, month: date) -> dict[tuple[str, str], float]:
    from scripts.analysis.build_fva_monthly import fetch_actuals_map, load_canonical_case_map

    raw = fetch_actuals_map(cur, month, load_canonical_case_map(cur))
    out: dict[tuple[str, str], float] = {}
    for (p, b), v in raw.items():
        k = (ps.normalize_code(p), ps.normalize_bu(b))
        out[k] = out.get(k, 0.0) + float(v)
    return out


def actuals_fingerprint(actuals: dict[tuple[str, str], float]) -> str:
    payload = json.dumps(sorted((p, b, round(v, 6)) for (p, b), v in actuals.items()))
    return hashlib.sha256(payload.encode()).hexdigest()


# --------------------------------------------------------------------------- #
# compute
# --------------------------------------------------------------------------- #
def compute(args: argparse.Namespace) -> int:
    if args.model_config != ps.REQUIRED_MODEL_CONFIG:
        raise SystemExit(
            f"publish_stabilizer was validated on --model-config {ps.REQUIRED_MODEL_CONFIG}; "
            f"refusing to run on {args.model_config!r}."
        )
    cfg = load_config(Path(args.config))
    exempt = ps.load_exempt_series(cfg["exempt_file"])
    forecast = pd.read_parquet(args.forecast_parquet_in)
    run_id = str(args.run_id).strip()
    forecast["run_id"] = run_id

    te = pd.to_datetime(forecast["training_end"]).dropna().dt.to_period("M").dt.to_timestamp().unique()
    last_closed = pd.Timestamp(te.max()).date() if len(te) else None

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        run_dates = fetch_run_dates(cur)
        runs = anchor_candidate_runs(run_dates, run_id)
        rows = (fetch_anchor_rows(cur, runs, last_closed, add_months(last_closed, 3))
                if last_closed else fetch_anchor_rows(cur, [], date.min, date.min))
        prior = reduce_to_anchor(rows)
        anchor_runs = sorted(prior["run_id"].astype(str).str.strip().unique()) if len(prior) else []
        gates, published = fetch_run_records(cur, anchor_runs)
        actuals = fetch_closed_actuals(cur, last_closed) if last_closed else {}
    finally:
        conn.close()

    untrusted = {}
    for rid in anchor_runs:
        verdict = ps.classify_anchor_run(rid, gates.get(rid), rid in published,
                                         cfg["incident_runs"], cfg["trusted_pre_feature_runs"])
        if verdict:
            untrusted[rid] = verdict

    res = ps.stabilize(forecast, prior, actuals, exempt, untrusted,
                       ignore_prior=args.ignore_prior, run_id=run_id)

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    res.forecast.to_parquet(args.forecast_parquet_out, index=False)
    res.audit.to_parquet(out_dir / "stabilization_audit.parquet", index=False)
    summary = dict(res.summary)
    summary.update({
        "target_table": args.target_table,
        "anchor_candidate_runs": runs,
        "actuals_month": str(last_closed) if last_closed else None,
        "actuals_sku_count": len(actuals),
        "actuals_sha256": actuals_fingerprint(actuals),
        "exempt_file": str(cfg["exempt_file"].relative_to(BASE)),
        "exempt_sha256": hashlib.sha256(cfg["exempt_file"].read_bytes()).hexdigest(),
        "blend_tau": ps.BLEND_TAU,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "note": ("h13_revision_reduction compares published vs raw against the same prior; "
                 "it is a monitoring figure, not the campaign's G1 statistic."),
    })
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (out_dir / "metrics.json").write_text(json.dumps({"stage": "publish_stabilizer", **summary},
                                                     indent=2, default=str), encoding="utf-8")

    reasons = ", ".join(f"{k} {v}" for k, v in summary["reasons"].items())
    rate = summary["trigger_fire_rate"]
    red = summary["h13_revision_reduction"]
    print(f"[stabilizer] {run_id}: anchors {anchor_runs or 'none'}"
          + (f" (untrusted: {untrusted})" if untrusted else "")
          + f"; rows: {reasons}; trigger {'n/a' if rate is None else f'{rate:.3f}'}"
          + f"; h1-3 revision vs raw {'n/a' if red is None else f'-{red:.1%}'}")
    if summary["run_mismatch"]:
        print(f"[stabilizer] WARN published RAW for the whole run: {summary['run_mismatch']}")
    return 0


# --------------------------------------------------------------------------- #
# persist
# --------------------------------------------------------------------------- #
def _table_exists(cur, table: str) -> bool:
    name = table.split(".")[-1]
    if get_backend() == "postgres":
        cur.execute("SELECT 1 FROM information_schema.tables WHERE table_name = ?", name)
    else:
        cur.execute("SELECT 1 FROM sys.tables WHERE name = ?", name)
    return cur.fetchone() is not None


def _val(v):
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def persist(args: argparse.Namespace) -> int:
    audit = pd.read_parquet(args.persist_audit)
    table = PROD_TABLE if args.target_table == "prod" else TEST_TABLE
    run_id = str(args.run_id).strip()
    if len(audit) and set(audit["run_id"].astype(str).str.strip()) != {run_id}:
        raise SystemExit(f"audit parquet run_id(s) {sorted(set(audit['run_id']))} != --run-id {run_id}")
    rows = [
        (
            run_id, str(r.product_code), str(r.bu_code), pd.Timestamp(r.forecast_month).date(),
            None if _val(r.horizon) is None else int(r.horizon), _val(r.model_type),
            _val(float(r.raw_value)) if _val(r.raw_value) is not None else None,
            _val(float(r.prior_value)) if _val(r.prior_value) is not None else None,
            _val(r.prior_run_id), float(r.d_eff),
            _val(float(r.published_value)) if _val(r.published_value) is not None else None,
            str(r.reason), str(r.stabilizer_version),
        )
        for r in audit.itertuples(index=False)
    ]
    batch_id = str(uuid.uuid4())
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        if not _table_exists(cur, table):
            raise SystemExit(
                f"{table} does not exist. Apply db_architecture/sql_migrations/"
                "20261102_fact_forecast_stabilization.sql (Postgres, owner sbfb_data_owner) or "
                "db_architecture/sql_server_setup.sql (SQL Server) first."
            )
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest) "
            "VALUES (?,'RUNNING',SUSER_SNAME(),?)",
            batch_id, json.dumps({"table": table, "run_id": run_id, "rows": len(rows)}),
        )
        cur.execute(f"DELETE FROM {table} WHERE run_id = ?", run_id)  # scoped, never table-wide
        if rows:
            cur.fast_executemany = True
            cur.executemany(
                f"INSERT INTO {table} ({','.join(AUDIT_COLUMNS)},load_batch_id) "
                f"VALUES ({','.join(['?'] * (len(AUDIT_COLUMNS) + 1))})",
                [row + (batch_id,) for row in rows],
            )
        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' "
            "WHERE load_batch_id=?",
            batch_id,
        )
        conn.commit()
        print(f"[stabilizer] persisted {len(rows):,} audit rows for {run_id} -> {table}")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Whiplash publish stabilizer (stage publish_stabilizer).")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--target-table", choices=["prod", "test"], required=True)
    ap.add_argument("--forecast-parquet-in")
    ap.add_argument("--forecast-parquet-out")
    ap.add_argument("--out-dir")
    ap.add_argument("--config", default=str(DEFAULT_CONFIG))
    ap.add_argument("--model-config", default=ps.REQUIRED_MODEL_CONFIG)
    ap.add_argument("--ignore-prior", action="store_true",
                    help="Publish raw for this run (operator override, e.g. a bad prior not yet registered).")
    ap.add_argument("--persist-audit", metavar="AUDIT_PARQUET",
                    help="Load this audit parquet into the stabilization table instead of computing.")
    args = ap.parse_args(argv)
    if not args.persist_audit and not (args.forecast_parquet_in and args.forecast_parquet_out and args.out_dir):
        ap.error("compute mode needs --forecast-parquet-in, --forecast-parquet-out and --out-dir")
    return args


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    return persist(args) if args.persist_audit else compute(args)


if __name__ == "__main__":
    sys.exit(main())
