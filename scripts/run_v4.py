"""One entrypoint for the v4 forecast pipeline (Phase B of the Codex-portability work).

Replaces the per-command Claude slash-command prose (`/v4-full`, `/v4-inputs`,
`/v4-phase1..3`) with a single self-guarding orchestrator so any agent (Codex or
Claude) runs the pipeline identically. The critical difference from the DPC
orchestrator is STREAMING: v4 stages are long, so each runs foreground+unbuffered
and is teed to `logs/` via `ops_lib.run_and_tee` — no `Monitor` tool needed (Codex
does not have one), and progress + a machine-readable `OPS_STATUS_JSON` line stream
live.

Modes:
  full     -> scripts/run_full_pipeline_sql.py (Essbase + inputs + 3 forecast phases).
              Extra flags after the known ones are forwarded verbatim to the pipeline
              (e.g. --sku-pairs, --skip-essbase-refresh, --forecast-target-table).
  inputs   -> the 6 input-load stages only (essbase, actuals, budget, shipments,
              forecasts inputs, salesforce), sequential, stop-on-first-fail.
  phase1   -> order selector + SQL load (generates a run_id unless --run-id given).
  phase2   -> multi-SKU engine + SQL load (requires --run-id).
  phase3   -> forecasts + SQL load (requires --run-id + --forecast-target-table).
  publish  -> scripts.sql.export_forecast_upload_csv (upload CSV + Stats_Model_Forecast.xlsx).
              Pass --release-spike-hold RUN_... after reviewing a held run's review page.

Publish hold: when the pipeline's forecast_spike_screen flags a watch-list product,
`--mode full` ends with the forecast LOADED but NOT published, exits 3, and its
OPS_STATUS_JSON carries publish_held=true + the review page + the release command.
A person reviews the page; `--mode publish --release-spike-hold <run_id>` publishes.

Guardrails (same philosophy as DPC): no outer retry loop; destructive
`--actuals-mode replace_all` is gated by ops_lib.confirm_destructive; Excel is only
asserted-absent for stages that actually drive Excel (the Essbase refresh).

FAST TEST (no Excel, no prod write):
  python -u scripts/run_v4.py --mode full -- --sku-pairs 204:D100,224:D100 \
      --skip-essbase-refresh --forecast-target-table test
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import ops_lib

SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_DIR = SCRIPTS_DIR.parent
LOG_DIR = REPO_DIR / "logs"
OUTPUTS_DIR = REPO_DIR / "outputs"
SPIKE_HOLD_FILE = OUTPUTS_DIR / "forecast_spike_screen" / "publish_hold.json"

# Exit codes shared with the pipeline / publish step (see forecast_spike_screen).
EXIT_PUBLISH_HELD = 3   # run_full_pipeline_sql.py: forecast loaded, publish held for review
EXIT_EXPORT_HELD = 4    # export_forecast_upload_csv: refused, a hold is open


def _py(*args: str) -> List[str]:
    return [sys.executable, "-u", *args]


def _banner(text: str) -> None:
    print("\n" + "=" * 72)
    print(text)
    print("=" * 72, flush=True)


def _new_run_id() -> str:
    return "RUN_" + datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")


def _latest_output_dir(suffix: str) -> Optional[Path]:
    """Newest outputs/*<suffix> directory by mtime (e.g. suffix='_run_order_selector')."""
    if not OUTPUTS_DIR.is_dir():
        return None
    cands = [p for p in OUTPUTS_DIR.iterdir() if p.is_dir() and p.name.endswith(suffix)]
    if not cands:
        return None
    return max(cands, key=lambda p: p.stat().st_mtime)


def _contains_flag(passthrough: List[str], flag: str) -> bool:
    return flag in passthrough


def _actuals_replace_all(passthrough: List[str]) -> bool:
    """True if the forwarded flags request the destructive actuals replace_all."""
    for i, tok in enumerate(passthrough):
        if tok in ("--actuals-mode", "--mode") and i + 1 < len(passthrough):
            if passthrough[i + 1] == "replace_all":
                return True
        if tok == "--actuals-mode=replace_all" or tok == "--mode=replace_all":
            return True
    return False


def _guard_destructive(passthrough: List[str], assume_yes: bool) -> bool:
    """Return True to proceed, False to STOP. Gates replace_all behind confirmation."""
    if not _actuals_replace_all(passthrough):
        return True
    print(
        "\n*** DESTRUCTIVE: --actuals-mode replace_all DELETES every row in "
        "dbo.fact_actuals_monthly before reloading. The safe default is upsert_all. ***",
        file=sys.stderr,
    )
    if ops_lib.confirm_destructive("--actuals-mode replace_all", assume_yes=assume_yes):
        return True
    print(
        "STOP: replace_all not confirmed. Re-run with --yes to authorize, or drop the "
        "flag to use the safe upsert_all default.",
        file=sys.stderr,
    )
    return False


def _run_stage(cmd: List[str], workflow: str, dry_run: bool) -> Optional[ops_lib.ProcResult]:
    if dry_run:
        print("$ " + " ".join(cmd) + "   [dry-run: not executed]", flush=True)
        return None
    return ops_lib.run_and_tee(cmd, LOG_DIR, workflow, cwd=REPO_DIR)


# --------------------------------------------------------------------------- scheduled changes

def _phase_state_file(run_id: str) -> Path:
    return OUTPUTS_DIR / f"{run_id}_scheduled_changes_state.json"


REPLAY_FLAGS = ("--as-of-month", "--simulate-scheduled-change")


def _is_replay(passthrough) -> bool:
    """True if any forwarded token is (or argparse could expand to) a replay flag, e.g. --as-of.
    Deliberately conservative: any '--' prefix of a replay flag counts (worst case = check-only)."""
    for tok in passthrough or ():
        name = str(tok).split("=", 1)[0]
        if name.startswith("--") and len(name) > 2 and any(f.startswith(name) for f in REPLAY_FLAGS):
            return True
    return False


def _scheduled_changes_gate(mode: str, run_id: str, dry_run: bool, target: Optional[str] = None,
                            passthrough: Optional[List[str]] = None) -> int:
    """Dated catalog changes (config/scheduled_changes.yaml) for the phase-by-phase path.

    phase1 APPLIES due changes only for an explicit production run (--forecast-target-table prod, no
    replay flags); any other phase1 only checks and stops if a due change is unapplied. It then records
    the applied-state signature and the run's intent for this run_id. phase2/3 re-read the signature
    and refuse unless it matches; a prod phase3 refuses a run whose phase1 was a replay. Any check
    error refuses. Returns 0 to continue, nonzero to stop.
    """
    if dry_run:
        print("[SCHEDULED] dry run: scheduled-change gate not executed", flush=True)
        return 0
    replay = _is_replay(passthrough)
    recorded = _phase_state_file(run_id)
    taint_file = OUTPUTS_DIR / f"{run_id}_replay_taint.json"
    tainted = taint_file.exists()
    if replay and not tainted:
        # sticky for this run_id: nothing ever clears it (not a phase1 rerun, not a failed retry), so
        # replay artifacts can never feed a production load; production needs a fresh run_id
        try:
            taint_file.write_text(json.dumps({"run_id": run_id, "first_replay_phase": mode}), encoding="utf-8")
        except OSError as exc:
            print(f"STOP: cannot record replay taint ({exc}).", file=sys.stderr)
            return 1
        tainted = True
    if mode == "phase3" and target == "prod" and tainted:
        print(f"STOP: run {run_id} included a replay phase ({taint_file.name}); its artifacts cannot be "
              "loaded to production. Start a fresh run_id with normal phases.", file=sys.stderr)
        return 1
    if mode == "phase1":
        apply = target == "prod" and not replay
        res = _run_stage(_py("-m", "scripts.ops.apply_scheduled_changes", "--apply" if apply else "--check",
                             "--state-json", str(recorded)), "v4_scheduled_changes", dry_run)
        if res is None or res.returncode != 0:
            why = ("a scheduled change is due but not applied; run phase1 with --forecast-target-table prod "
                   "(no replay flags) first" if res is not None and res.returncode == 3 and not apply
                   else "scheduled-change reconciliation failed; see the log above")
            print(f"STOP: {why}.", file=sys.stderr)
            return 1
        try:
            state = json.loads(recorded.read_text(encoding="utf-8"))
            state["intent"] = {"target": target, "replay": replay, "applied_by_phase1": apply}
            recorded.write_text(json.dumps(state, indent=2), encoding="utf-8")
        except (OSError, ValueError) as exc:
            print(f"STOP: cannot record scheduled-change state ({exc}).", file=sys.stderr)
            return 1
        return 0
    if not recorded.exists():
        print(f"STOP: {recorded.name} is missing: this run's phase1 did not record its scheduled-change "
              "state (run phase1 again with the current code).", file=sys.stderr)
        return 1
    now_file = OUTPUTS_DIR / f"{run_id}_scheduled_changes_state.{mode}.json"
    res = _run_stage(_py("-m", "scripts.ops.apply_scheduled_changes", "--check", "--state-json", str(now_file)),
                     "v4_scheduled_changes", dry_run)
    if res is None or res.returncode != 0:
        print(f"STOP: scheduled-change check failed (exit {None if res is None else res.returncode}); "
              "a due change is unapplied or the check errored. Re-run phase1.", file=sys.stderr)
        return 1
    try:
        rec = json.loads(recorded.read_text(encoding="utf-8"))
        after = json.loads(now_file.read_text(encoding="utf-8")).get("applied")
    except (OSError, ValueError) as exc:
        print(f"STOP: cannot read scheduled-change state ({exc}).", file=sys.stderr)
        return 1
    if rec.get("applied") != after:
        print(f"STOP: scheduled changes applied since this run's phase1 ({rec.get('applied')} -> {after}); "
              "its phase1 artifacts predate the change. Re-run from phase1.", file=sys.stderr)
        return 1
    if mode == "phase3" and target == "prod" and (rec.get("intent") or {}).get("replay", True):
        print("STOP: a production phase3 needs a phase1 that was a normal (non-replay) run with this code.",
              file=sys.stderr)
        return 1
    return 0


# --------------------------------------------------------------------------- full

def _run_full(args: argparse.Namespace, passthrough: List[str]) -> int:
    skips_excel = _contains_flag(passthrough, "--skip-essbase-refresh") or _contains_flag(
        passthrough, "--skip-input-refresh"
    )
    _banner("v4 FULL pipeline" + ("  [--skip-essbase-refresh: no Excel]" if skips_excel else ""))
    if not args.dry_run:
        if not skips_excel:
            ops_lib.assert_no_excel()
        if not _guard_destructive(passthrough, args.yes):
            return 2

    # Coverage flags are wrapper args (shared with --mode inputs); forward them to
    # the pipeline unless the caller already passed the pipeline-level spelling.
    forwarded = list(passthrough)
    if args.skip_coverage and "--skip-coverage-screen" not in forwarded:
        forwarded.append("--skip-coverage-screen")
    if args.skip_catalog_sync and "--skip-catalog-sync" not in forwarded:
        forwarded.append("--skip-catalog-sync")
    if "--coverage-policy" not in forwarded and not any(t.startswith("--coverage-policy=") for t in forwarded):
        forwarded += ["--coverage-policy", args.coverage_policy]
    # --ensemble-blend is a wrapper arg too (phase3 needs it), so argparse takes it out of
    # the passthrough; hand it back to the pipeline.
    if args.ensemble_blend == "on":
        forwarded += ["--ensemble-blend", "on"]
    cmd = _py("scripts/run_full_pipeline_sql.py", *forwarded)
    res = _run_stage(cmd, "v4_full", args.dry_run)
    if res is None:
        ops_lib.emit_status({"mode": "full", "dry_run": True, "passthrough": passthrough})
        return 0

    sig = ops_lib.scrape_pipeline_signals(res.tail)
    if res.returncode == EXIT_PUBLISH_HELD or sig["publish_held"]:
        # Not a failure: the forecast is loaded and waits for a person's review.
        hold = _read_hold()
        run_id = sig["run_id"] or hold.get("run_id")
        ops_lib.emit_status({
            "mode": "full", "ok": False, "publish_held": True, "published": False,
            "returncode": res.returncode, "seconds": res.seconds, "run_id": run_id,
            "products_flagged": hold.get("products_flagged", []), "hold_error": hold.get("error"),
            "review": hold.get("review"), "release_command": _release_command(run_id),
            "gate_breaches": sig["gate_breaches"], "contracts": sig["contracts"], "log": res.log_path,
        })
        _banner(
            f"v4 FULL: forecast LOADED, PUBLISH HELD for review  run_id={run_id}\n"
            f"Review: {hold.get('review')}\n"
            f"After review: {_release_command(run_id)}"
        )
        return EXIT_PUBLISH_HELD
    ok = res.returncode == 0 and sig["completed"] and not sig["gate_breaches"]
    ops_lib.emit_status({
        "mode": "full", "ok": ok, "returncode": res.returncode, "seconds": res.seconds,
        "run_id": sig["run_id"], "completed": sig["completed"],
        "published": (res.returncode == 0 and sig["completed"]
                      and not sig["not_published"] and not sig["export_skipped"]),
        "gate_breaches": sig["gate_breaches"], "contracts": sig["contracts"],
        "log": res.log_path,
    })
    if not ok:
        _report_fail("full", res)
        return 1
    _banner(f"v4 FULL complete  run_id={sig['run_id']}  ({res.seconds}s)"
            + ("  NOT PUBLISHED: the spike screen did not run" if sig["not_published"] else ""))
    return 0


def _hold_file(passthrough: Optional[List[str]] = None) -> Path:
    """The hold record the child actually used (a forwarded --hold-file wins)."""
    toks = passthrough or []
    for i, tok in enumerate(toks):
        if tok == "--hold-file" and i + 1 < len(toks):
            return Path(toks[i + 1])
        if tok.startswith("--hold-file="):
            return Path(tok.split("=", 1)[1])
    return SPIKE_HOLD_FILE


def _read_hold(passthrough: Optional[List[str]] = None) -> dict:
    try:
        return json.loads(_hold_file(passthrough).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _release_command(run_id: Optional[str]) -> str:
    return f"python -u scripts/run_v4.py --mode publish --release-spike-hold {run_id}"


# ------------------------------------------------------------------------ publish

def _run_publish(args: argparse.Namespace, passthrough: List[str]) -> int:
    """Upload CSV + Stats_Model_Forecast.xlsx. Refused by the publish step itself while a
    spike-screen hold is open, unless --release-spike-hold names the held run."""
    cmd = _py("-m", "scripts.sql.export_forecast_upload_csv", *passthrough)
    if args.release_spike_hold:
        cmd += ["--release-spike-hold", args.release_spike_hold]
    _banner("v4 PUBLISH" + (f"  releasing hold for {args.release_spike_hold}" if args.release_spike_hold else ""))
    res = _run_stage(cmd, "v4_publish", args.dry_run)
    if res is None:
        ops_lib.emit_status({"mode": "publish", "dry_run": True})
        return 0
    if res.returncode == EXIT_EXPORT_HELD:
        hold = _read_hold(passthrough)
        ops_lib.emit_status({
            "mode": "publish", "ok": False, "publish_held": True, "published": False,
            "run_id": hold.get("run_id"), "review": hold.get("review"),
            "release_command": _release_command(hold.get("run_id")), "log": res.log_path,
        })
        print(f"\nPUBLISH HELD: nothing was published. Review {hold.get('review')}, then run "
              f"{_release_command(hold.get('run_id'))}", file=sys.stderr)
        return EXIT_EXPORT_HELD
    ok = res.returncode == 0
    ops_lib.emit_status({"mode": "publish", "ok": ok, "published": ok, "returncode": res.returncode,
                         "released_hold": args.release_spike_hold if ok else None,
                         "seconds": res.seconds, "log": res.log_path})
    if not ok:
        _report_fail("publish", res)
        return 1
    _banner("v4 PUBLISH complete")
    return 0


# ------------------------------------------------------------------------- inputs

def _run_inputs(args: argparse.Namespace) -> int:
    sql_args: List[str] = []  # server/database/driver use their SQL defaults
    stages: List[tuple] = []
    pipeline_period = _inputs_pipeline_period(args)
    if not args.skip_salesforce:
        # First, before the Essbase refresh: is each BU's monthly Forecasting pipeline export
        # the right report and filed for this month? Same screen as /v4-full's
        # input_pipeline_format. A missing month fails here in seconds instead of after the
        # Excel refresh; the salesforce loader re-checks freshness on its own.
        screen = _py("-m", "scripts.preflight.check_pipeline_export_format", "--policy", "warn")
        if args.pipeline_freshness_policy != "off":
            screen += ["--require-period", pipeline_period,
                       "--freshness-policy", args.pipeline_freshness_policy]
        stages.append(("pipeline_format", screen))
    if not args.skip_essbase:
        stages.append(("essbase", _py("-m", "scripts.ingest.refresh_essbase_inputs")))
    coverage_available = (REPO_DIR / "scripts" / "preflight" / "check_essbase_coverage.py").is_file()
    if not args.skip_coverage and not coverage_available:
        if args.coverage_policy == "fail":
            # Fail closed: a blocking policy with no checker present must not run the loads.
            print("ERROR: --coverage-policy fail requested but scripts/preflight/check_essbase_coverage.py "
                  "is not present in this repo (promote the coverage screen first, or pass --skip-coverage).",
                  file=sys.stderr)
            ops_lib.emit_status({"mode": "inputs", "ok": False, "stage": "coverage", "error": "coverage checker missing"})
            return 2
        print("  NOTE: scripts/preflight/check_essbase_coverage.py not present in this repo "
              "(not promoted yet) -- coverage stages skipped (policy=warn).")
    if not args.skip_coverage and coverage_available:
        # Essbase coverage pre-screen: roster / FY completeness / stale month /
        # duplicates on the raw grids. Under --coverage-policy fail a failing check
        # stops here, before any SQL load (stop-on-first-fail below).
        stages.append(("coverage", _py("-m", "scripts.preflight.check_essbase_coverage",
                                       "--phase", "pre_load", "--policy", args.coverage_policy)))
    if not args.skip_catalog_sync:
        # Publish the prod catalog sheet to dim_product_bu_attributes (the official catalog
        # other teams read) before anything maps products. Scoped, never deletes; refuses
        # while a scheduled change is due but unapplied.
        stages.append(("catalog_sync", _py("-m", "scripts.sql.sync_product_catalog_to_sql", "--apply")))
    actuals = _py("-m", "scripts.sql.load_actuals_only_to_sql", "--mode", args.actuals_mode, *sql_args)
    if args.actuals_as_of_date:
        actuals += ["--as-of-date", args.actuals_as_of_date]
    stages.append(("actuals", actuals))
    if not args.skip_fva:
        # Grade the just-closed month's published stats forecast vs the actuals that
        # landed in the stage above (fact_forecast_fva_monthly, lags 1+3). Idempotent:
        # existing (month, lag) pairs are skipped unless --fva-rebuild. This is what
        # keeps the planning sheets' "Model accuracy: WAPE ..." note rolling forward.
        fva = _py("-m", "scripts.analysis.build_fva_monthly", "--lags", "1,3", *sql_args)
        if args.fva_months:
            fva += ["--months", args.fva_months]
        if args.fva_rebuild:
            fva.append("--rebuild")
        stages.append(("fva", fva))
    budget = _py("-m", "scripts.sql.load_budget_only_to_sql", *sql_args)
    if args.budget_snapshot_month:
        budget += ["--snapshot-month", args.budget_snapshot_month]
    stages.append(("budget", budget))
    shipments = _py("-m", "scripts.sql.load_shipments_only_to_sql", *sql_args)
    if args.shipments_snapshot_month:
        shipments += ["--snapshot-month", args.shipments_snapshot_month]
    stages.append(("shipments", shipments))
    forecasts = _py("-m", "scripts.sql.load_forecasts_only_to_sql", *sql_args)
    if args.forecasts_snapshot_month:
        forecasts += ["--snapshot-month", args.forecasts_snapshot_month]
    stages.append(("forecasts_input", forecasts))
    if not args.skip_salesforce:
        stages.append(("salesforce", _py("-m", "scripts.sql.refresh_salesforce_pipeline_to_sql",
                                         "--require-period", pipeline_period,
                                         "--pipeline-freshness-policy", args.pipeline_freshness_policy)))
    if not args.skip_coverage and coverage_available:
        # Post-load: every active dim_product pair must be present in the loaded
        # fact tables (otherwise the order selector silently drops it).
        coverage_sql = _py("-m", "scripts.preflight.check_essbase_coverage",
                           "--phase", "post_load", "--policy", args.coverage_policy)
        for flag, value in (("--budget-snapshot-month", args.budget_snapshot_month),
                            ("--forecasts-snapshot-month", args.forecasts_snapshot_month),
                            ("--shipments-snapshot-month", args.shipments_snapshot_month)):
            if value:
                coverage_sql += [flag, value]
        stages.append(("coverage_sql", coverage_sql))

    _banner(f"v4 INPUTS  stages: {', '.join(s for s, _ in stages)}")
    if not args.dry_run:
        if not args.skip_essbase:
            ops_lib.assert_no_excel()
        if args.actuals_mode == "replace_all" and not _guard_destructive(
            ["--actuals-mode", "replace_all"], args.yes
        ):
            return 2

    results = []
    for name, cmd in stages:
        _banner(f"[inputs] stage: {name}")
        res = _run_stage(cmd, f"v4_inputs_{name}", args.dry_run)
        if res is None:
            results.append((name, "DRY-RUN", None))
            continue
        if res.returncode != 0:
            ops_lib.emit_status({"mode": "inputs", "stage": name, "ok": False,
                                 "returncode": res.returncode, "log": res.log_path})
            _report_fail(f"inputs::{name}", res)
            _summarize_inputs(results + [(name, "FAIL", res.seconds)])
            return 1
        results.append((name, "PASS", res.seconds))
        ops_lib.emit_status({"mode": "inputs", "stage": name, "ok": True,
                             "seconds": res.seconds, "log": res.log_path})
    _summarize_inputs(results)
    return 0


def _inputs_pipeline_period(args: argparse.Namespace) -> str:
    """Cycle month the pipeline exports must cover: the --actuals-as-of-date month, else this month."""
    as_of = getattr(args, "actuals_as_of_date", None)
    if as_of:
        d = datetime.fromisoformat(str(as_of)[:10]).date()
        return f"{d.year % 100:02d}{d.month:02d}"
    return "current"


def _summarize_inputs(results: List[tuple]) -> None:
    _banner("v4 INPUTS summary")
    for name, status, secs in results:
        extra = f"  {secs}s" if secs is not None else ""
        print(f"  [{name:<16}] {status}{extra}")
    ok = all(st in ("PASS", "DRY-RUN") for _, st, _ in results)
    ops_lib.emit_status({"mode": "inputs", "ok": ok,
                         "results": [{"stage": n, "status": s} for n, s, _ in results]})


# -------------------------------------------------------------------------- phases

_PHASE_SPEC = {
    "phase1": {
        "label": "order selector",
        "script": "scripts.forecast.run_order_selector",
        "out_suffix": "_run_order_selector",
        "parquet": "order_search_summary.parquet",
        "loader": "scripts.sql.load_order_summary_only_to_sql",
        "loader_parquet_flag": "--order-parquet-file",
        "loader_runid_flag": "--run-id",
        "engine_runid_flag": None,          # phase1 tags run_id only at load time
        "next": "phase2",
    },
    "phase2": {
        "label": "multi-SKU engine",
        "script": "scripts.forecast.run_multi_sku_engine",
        "out_suffix": "_run_multi_sku_engine",
        "parquet": "multi_sku_parquet",     # a directory, loaded with --multi-parquet-dir
        "loader": "scripts.sql.load_multi_sku_only_to_sql",
        "loader_parquet_flag": "--multi-parquet-dir",
        "loader_runid_flag": "--model-run-id",
        "engine_runid_flag": "--model-run-id",
        "next": "phase3",
    },
    "phase3": {
        "label": "forecasts",
        "script": "scripts.forecast.run_forecasts",
        "out_suffix": "_run_forecasts",
        "parquet": "forecast_library.parquet",
        "loader": "scripts.sql.load_forecast_only_to_sql",
        "loader_parquet_flag": "--forecast-parquet-file",
        "loader_runid_flag": "--run-id",
        "engine_runid_flag": "--model-run-id",
        "next": None,
    },
}


ENSEMBLE_BLEND_LIBRARY = "forecast_library_ensemble.parquet"
REVISED_ACTUALS_NAME = "all_products_actuals_and_bookings_revised.xlsx"


def _passthrough_value(passthrough: List[str], flag: str) -> Optional[str]:
    """Value of `flag` in the passthrough, in either `--flag value` or `--flag=value` form."""
    for i, tok in enumerate(passthrough):
        if tok == flag and i + 1 < len(passthrough):
            return passthrough[i + 1]
        if tok.startswith(flag + "="):
            return tok.split("=", 1)[1]
    return None


def _run_phase(mode: str, args: argparse.Namespace, passthrough: List[str]) -> int:
    spec = _PHASE_SPEC[mode]
    run_id = args.run_id
    if mode == "phase1" and not run_id:
        run_id = _new_run_id()
        print(f"Generated run_id: {run_id}", flush=True)
    if mode in ("phase2", "phase3") and not run_id:
        print(f"ERROR: --mode {mode} requires --run-id RUN_YYYYMMDD_HHMMSSZ from the prior phase.",
              file=sys.stderr)
        return 2
    if mode == "phase3" and not args.forecast_target_table:
        print("ERROR: --mode phase3 requires --forecast-target-table {prod|test} "
              "(test writes go to fact_forecast_monthly_test).", file=sys.stderr)
        return 2

    _banner(f"v4 {mode.upper()}: {spec['label']}  run_id={run_id}")

    gate = _scheduled_changes_gate(mode, run_id, args.dry_run, args.forecast_target_table, passthrough)
    if gate != 0:
        ops_lib.emit_status({"mode": mode, "stage": "scheduled_changes", "ok": False, "run_id": run_id})
        return gate

    # Stage A: the forecast engine. Forecast-only phases never touch Excel.
    engine = _py("-m", spec["script"], "--data-source", "sql", "--fallback-policy", "never",
                 "--write-mode", "db")
    if spec["engine_runid_flag"]:
        engine += [spec["engine_runid_flag"], run_id]
    engine += passthrough
    res = _run_stage(engine, f"v4_{mode}_engine", args.dry_run)
    if res is not None and res.returncode != 0:
        ops_lib.emit_status({"mode": mode, "stage": "engine", "ok": False,
                             "run_id": run_id, "returncode": res.returncode, "log": res.log_path})
        _report_fail(f"{mode}::engine", res)
        return 1

    # Stage B: locate the freshest output parquet.
    if args.dry_run:
        parquet = f"outputs/<latest{spec['out_suffix']}>/{spec['parquet']}"
    else:
        out_dir = _latest_output_dir(spec["out_suffix"])
        if out_dir is None:
            print(f"ERROR: no outputs/*{spec['out_suffix']} directory found after the engine ran.",
                  file=sys.stderr)
            ops_lib.emit_status({"mode": mode, "stage": "locate", "ok": False, "run_id": run_id})
            return 1
        parquet = str(out_dir / spec["parquet"])
        print(f"Latest output: {out_dir.name} -> {spec['parquet']}", flush=True)

    # Stage B2 (phase3, --ensemble-blend on): blend the published values and load THAT file.
    if mode == "phase3" and args.ensemble_blend == "on":
        horizon = _passthrough_value(passthrough, "--forecast-horizon")
        if horizon is not None and horizon != "12":
            print(f"[ensemble] --ensemble-blend on is SKIPPED: --forecast-horizon {horizon} "
                  "(the blend covers 12-month runs only).", flush=True)
        else:
            run_dir = (f"outputs/<latest{spec['out_suffix']}>" if args.dry_run else str(out_dir))
            blended = f"{run_dir}/{ENSEMBLE_BLEND_LIBRARY}" if args.dry_run else str(out_dir / ENSEMBLE_BLEND_LIBRARY)
            blend = _py("-m", "scripts.forecast.run_ensemble_blend",
                        "--forecast-library", parquet,
                        "--actuals", (f"{run_dir}/{REVISED_ACTUALS_NAME}" if args.dry_run
                                      else str(out_dir / REVISED_ACTUALS_NAME)),
                        "--out-dir", str(OUTPUTS_DIR / f"{run_id}_ensemble_blend"),
                        "--library-out", blended)
            resb = _run_stage(blend, f"v4_{mode}_ensemble_blend", args.dry_run)
            if resb is not None and (resb.returncode != 0 or not Path(blended).exists()):
                ops_lib.emit_status({"mode": mode, "stage": "ensemble_blend", "ok": False,
                                     "run_id": run_id, "returncode": resb.returncode, "log": resb.log_path})
                _report_fail(f"{mode}::ensemble_blend", resb)
                return 1
            parquet = blended
            print(f"Ensemble blend applied -> loading {ENSEMBLE_BLEND_LIBRARY}", flush=True)

    # Stage C: SQL load with the run_id contract.
    loader = _py("-m", spec["loader"], spec["loader_runid_flag"], run_id,
                 spec["loader_parquet_flag"], parquet)
    if mode == "phase3":
        loader += ["--target-table", args.forecast_target_table]
    res2 = _run_stage(loader, f"v4_{mode}_load", args.dry_run)
    if res2 is None:
        ops_lib.emit_status({"mode": mode, "dry_run": True, "run_id": run_id})
        return 0
    ok = res2.returncode == 0
    ops_lib.emit_status({"mode": mode, "ok": ok, "run_id": run_id,
                         "returncode": res2.returncode, "seconds": res2.seconds, "log": res2.log_path})
    if not ok:
        _report_fail(f"{mode}::load", res2)
        return 1
    _banner(f"v4 {mode.upper()} complete  run_id={run_id}"
            + (f"  next: --mode {spec['next']} --run-id {run_id}" if spec["next"] else ""))
    return 0


# --------------------------------------------------------------------------- shared

def _report_fail(where: str, res: ops_lib.ProcResult) -> None:
    real = [line for line in res.tail if not ops_lib.is_benign(line)]
    benign = [line for line in res.tail if ops_lib.is_benign(line)]
    print(f"\n[{where}] FAILED (exit {res.returncode}). STOP. See {res.log_path}", file=sys.stderr)
    if real:
        print("Likely-relevant lines:", file=sys.stderr)
        for line in real[-20:]:
            print("  " + line, file=sys.stderr)
    if benign:
        print(f"({len(benign)} benign warning line(s) suppressed.)", file=sys.stderr)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Run the v4 forecast pipeline (full / inputs / phase1-3) with streaming + status.",
    )
    p.add_argument("--mode", required=True,
                   choices=["full", "inputs", "phase1", "phase2", "phase3", "publish"])
    p.add_argument("--release-spike-hold", metavar="RUN_ID",
                   help="publish: release the spike-screen hold for this run after reviewing its review page.")
    p.add_argument("--dry-run", action="store_true",
                   help="Print the exact subprocess commands without executing.")
    p.add_argument("--yes", action="store_true",
                   help="Authorize a destructive flag (e.g. --actuals-mode replace_all) non-interactively.")
    # phase / passthrough knobs
    p.add_argument("--run-id", help="Explicit run_id (phase2/3 require it; phase1 generates one).")
    p.add_argument("--forecast-target-table", choices=["prod", "test"],
                   help="phase3: forecast load target (test -> fact_forecast_monthly_test). phase1: pass prod "
                        "to let it apply a due scheduled change (config/scheduled_changes.yaml).")
    p.add_argument("--ensemble-blend", choices=["off", "on"], default="off",
                   help="full/phase3: 'on' blends the published values (stage-3 published, pooled cross-series "
                        "model, mean of five simple methods) and loads the blended library. full: forwarded to "
                        "the pipeline, which runs it before the publish stabilizer. phase3: runs it between the "
                        "engine and the load (phase3 has no stabilizer step). 12-month runs only. Default off.")
    # inputs knobs
    p.add_argument("--skip-essbase", action="store_true", help="inputs: skip the Essbase refresh stage.")
    p.add_argument("--skip-coverage", action="store_true",
                   help="inputs/full: skip the Essbase coverage pre-screen (coverage) and post-load roster check (coverage_sql).")
    p.add_argument("--coverage-policy", choices=["warn", "fail"], default="warn",
                   help="inputs/full: coverage screen policy; 'fail' blocks before any SQL load on a failing check (forwarded to the pipeline in full mode).")
    p.add_argument("--skip-salesforce", action="store_true", help="inputs: skip the Salesforce refresh stage.")
    p.add_argument("--pipeline-freshness-policy", choices=["fail", "warn", "off"], default="fail",
                   help="inputs: 'fail' (default) stops when a BU lacks this month's 'YYMM <BU> Pipeline.xlsx' "
                        "(the --actuals-as-of-date month, else today); 'warn' reports and loads; 'off' skips. "
                        "Full mode uses run_full_pipeline_sql's own --pipeline-freshness-policy (warn/fail).")
    p.add_argument("--skip-catalog-sync", action="store_true",
                   help="inputs/full: skip publishing product_catalog_master.xlsx to dim_product_bu_attributes.")
    p.add_argument("--skip-fva", action="store_true",
                   help="inputs: skip the FVA grading stage (fact_forecast_fva_monthly for the last closed month).")
    p.add_argument("--fva-months",
                   help="inputs: FVA months to grade, 'YYYY-MM' / 'YYYY-MM..YYYY-MM' / comma list (default: last closed month).")
    p.add_argument("--fva-rebuild", action="store_true",
                   help="inputs: re-grade already-graded (month, lag) pairs (scoped DELETE+INSERT).")
    p.add_argument("--actuals-mode", default="upsert_all",
                   choices=["append_new_completed_months", "upsert_all", "replace_all"],
                   help="inputs: actuals load mode (default upsert_all; replace_all is gated).")
    p.add_argument("--actuals-as-of-date", help="inputs: override actuals as-of date YYYY-MM-DD.")
    p.add_argument("--budget-snapshot-month", help="inputs: override budget snapshot month YYYY-MM.")
    p.add_argument("--shipments-snapshot-month", help="inputs: override shipments snapshot month YYYY-MM.")
    p.add_argument("--forecasts-snapshot-month", help="inputs: override forecasts-input snapshot month YYYY-MM.")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    # Everything after a literal `--` (or unknown flags) is forwarded to the pipeline
    # / forecast engine verbatim (e.g. --sku-pairs, --skip-essbase-refresh, --max-workers).
    args, passthrough = build_parser().parse_known_args(argv)
    passthrough = [a for a in passthrough if a != "--"]

    try:
        if args.mode == "full":
            return _run_full(args, passthrough)
        if args.mode == "publish":
            return _run_publish(args, passthrough)
        if args.mode == "inputs":
            if passthrough:
                print(f"ERROR: --mode inputs takes no passthrough flags; got {passthrough}. "
                      "Use the named --skip-* / --*-snapshot-month options.", file=sys.stderr)
                return 2
            return _run_inputs(args)
        return _run_phase(args.mode, args, passthrough)
    except RuntimeError as exc:  # preflight (e.g. Excel running)
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
