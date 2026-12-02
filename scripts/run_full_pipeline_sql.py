import argparse
import logging
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.run_ids import generate_run_id
from src.demand_forecast.observability import (
    build_stage_health_row,
    evaluate_stage_gates,
    read_stage_metrics,
    write_stage_metrics,
    write_pipeline_health,
)
from src.demand_forecast.sql import connect_sql, parse_sku_pairs_count, record_stage_run
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast import forecast_spike_screen as spike_screen
from src.demand_forecast.pipeline_zero_line import add_policy_argument as add_zero_line_policy_argument
from src.demand_forecast.pipeline_zero_line import resolve_policy as resolve_zero_line_policy


BASE = REPO_ROOT
SQL_DEFAULTS = load_sql_defaults()
# Mirrors src.demand_forecast.publish_stabilizer.BLEND_TAU / REQUIRED_MODEL_CONFIG
# (kept literal so this entry point does not import pandas-heavy modules at parse time).
STABILIZER_BLEND_TAU = 0.30
STABILIZER_MODEL_CONFIG = "adaptive_bucket_guarded"


def _run(cmd: list[str]) -> None:
    print(">>", " ".join(cmd))
    subprocess.run(cmd, cwd=BASE, check=True)


def _pipeline_required_period(args) -> str:
    """Cycle month whose pipeline export must be filed: the as-of date's month, else today's."""
    as_of = getattr(args, "actuals_as_of_date", None)
    if as_of:
        d = datetime.fromisoformat(str(as_of)[:10]).date()
        return f"{d.year % 100:02d}{d.month:02d}"
    return "current"


def _run_capture_gate(cmd: list[str], verdict_file: Path, gate_prefix: str) -> None:
    """Like _run, but keeps the command's [GATE] lines in verdict_file (JSON) so a
    later stage can read a check that only prints its verdict. Same failure
    behaviour as _run: a nonzero exit raises after the verdict is written."""
    import json

    print(">>", " ".join(cmd))
    proc = subprocess.run(cmd, cwd=BASE, capture_output=True, text=True)
    sys.stdout.write(proc.stdout or "")
    sys.stderr.write(proc.stderr or "")
    gate_lines = [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith(gate_prefix)]
    verdict_file.parent.mkdir(parents=True, exist_ok=True)
    verdict_file.write_text(
        json.dumps({"exit_code": proc.returncode, "gate_lines": gate_lines}, indent=2), encoding="utf-8"
    )
    if proc.returncode != 0:
        raise subprocess.CalledProcessError(proc.returncode, cmd, proc.stdout, proc.stderr)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run full 3-stage forecast pipeline and load outputs to SQL with one run_id."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--data-source", choices=["sql", "auto", "excel"], default="sql")
    ap.add_argument("--fallback-policy", choices=["never", "manual", "auto"], default="never")
    ap.add_argument("--max-workers", type=int, default=None, help="Max worker processes for parallel SKU/candidate stages.")
    ap.add_argument(
        "--model-config",
        choices=["legacy", "adaptive_bucket", "adaptive_bucket_guarded"],
        default="adaptive_bucket_guarded",
        help=(
            "Forecast model configuration. 'adaptive_bucket_guarded' (production default, "
            "promoted 2026-07; validated at cutoffs 2025-05/08/11 vs adaptive_bucket: WAPE "
            "45.03/55.89/78.12 vs 46.80/55.00/79.78, spike metric better everywhere) = "
            "adaptive diff + bucket blend + forward-plausibility veto (stage-1 orders, stage-3 "
            "blend constituents AND the recommended-model path) + blend-weight shrinkage 0.3 / "
            "floor 0.05 / cap 0.60; it makes the manual SARIMA order overrides redundant. "
            "'adaptive_bucket' (2026-06 config) is the first rollback; 'legacy' reproduces "
            "pre-2026-06 behavior (fixed d=1,D=1 grid + per-horizon blend)."
        ),
    )
    ap.add_argument("--run-id", default=None, help="Optional explicit run_id. Default generates RUN_YYYYMMDD_HHMMSSZ.")
    ap.add_argument("--gate-policy", choices=["off", "warn", "fail"], default="warn")
    ap.add_argument("--max-skip-rate", type=float, default=None, help="Optional per-stage skip-rate gate in [0,1].")
    ap.add_argument(
        "--max-stage-runtime-seconds",
        type=float,
        default=None,
        help="Optional per-stage runtime gate in seconds.",
    )
    ap.add_argument(
        "--sku-pairs",
        default="",
        help='Optional SKU subset for stages 2/3, e.g. "204:D100,224:D100".',
    )
    ap.add_argument(
        "--skip-input-refresh",
        action="store_true",
        help="Skip both pre-refresh steps (actuals + Salesforce).",
    )
    ap.add_argument(
        "--skip-essbase-refresh",
        action="store_true",
        help="Skip pre-refresh Essbase workbook refresh step.",
    )
    ap.add_argument(
        "--skip-catalog-sync",
        action="store_true",
        help="Skip publishing product_catalog_master.xlsx to dim_product_bu_attributes (input_catalog_sync).",
    )
    ap.add_argument(
        "--skip-coverage-screen",
        action="store_true",
        help="Skip the Essbase coverage pre-screen (input_coverage_screen) and the post-load SQL roster check (input_coverage_sql).",
    )
    ap.add_argument(
        "--coverage-policy",
        choices=["warn", "fail"],
        default="warn",
        help="Essbase coverage screen policy: 'fail' blocks the run before any SQL load on a failing check; 'warn' prints [GATE] lines and continues.",
    )
    ap.add_argument(
        "--stabilizer",
        choices=["off", "on"],
        default="off",
        help=(
            "Whiplash publish stabilizer (the recipe validated by the 2026-08 whiplash campaign). "
            "'on' runs stage 3 at blend tau 0.30 and adds stage publish_stabilizer before the "
            "forecast load: h1-3 of the published series are pulled toward the previous cycle's "
            "published values (lin4, d=0.6) unless the just-closed month missed by >50%%, the "
            "series is exempt, or the anchor run is untrusted. 'off' = today's behavior "
            "(the one-command rollback). Requires --model-config adaptive_bucket_guarded."
        ),
    )
    ap.add_argument(
        "--stabilizer-ignore-prior",
        action="store_true",
        help="With --stabilizer on: publish raw for this run (e.g. last month's run was bad and is not registered yet).",
    )
    ap.add_argument(
        "--ensemble-blend",
        choices=["off", "on"],
        default="off",
        help=(
            "Ensemble blend (accuracy review 2026-11). 'on' adds stage ensemble_blend between stage 3 "
            "and the publish stabilizer: the published value of each product-month becomes the "
            "equal-weight mean of (stage-3 published, pooled cross-series model, mean of five simple "
            "methods), and that blended library is what the stabilizer reads and the forecast load "
            "writes. 12-month runs only: a run with --forecast-horizon other than 12 skips the stage "
            "and says so. 'off' = today's behavior (the one-command rollback)."
        ),
    )
    add_zero_line_policy_argument(ap)
    ap.add_argument(
        "--skip-pipeline-format-check",
        action="store_true",
        help="Skip the Salesforce pipeline report-identity screen (input_pipeline_format).",
    )
    ap.add_argument(
        "--pipeline-format-policy",
        choices=["warn", "fail"],
        default="warn",
        help=(
            "input_pipeline_format policy. 'warn' (default) reports a wrong report and "
            "continues; 'fail' stops the run before the Salesforce load. Flip to 'fail' "
            "once a cycle has run clean."
        ),
    )
    ap.add_argument(
        "--pipeline-freshness-policy",
        choices=["warn", "fail"],
        default="fail",
        help=(
            "input_pipeline_format freshness policy. 'fail' (default) stops the run before "
            "the Salesforce load when any BU is missing this cycle month's 'YYMM <BU> "
            "Pipeline.xlsx' (the month of --actuals-as-of-date, else today); 'warn' reports "
            "and continues. Added 2026-11-02 after 2610/2611 went unfiled for every BU."
        ),
    )
    ap.add_argument(
        "--skip-closed-opps-check",
        action="store_true",
        help="Skip the closed-opportunity freshness/completeness screen (input_closed_opps_freshness).",
    )
    ap.add_argument(
        "--closed-opps-policy",
        choices=["warn", "fail"],
        default="fail",
        help=(
            "input_closed_opps_freshness policy. 'fail' (default) stops the run before the "
            "Salesforce load when a BU's Closed Opportunities export is missing, truncated, "
            "another BU's, or not current through last month; 'warn' reports and continues."
        ),
    )
    ap.add_argument(
        "--skip-spike-screen",
        action="store_true",
        help="Skip the pre-publish watch-list spike screen (forecast_spike_screen).",
    )
    ap.add_argument(
        "--spike-policy",
        choices=["hold", "warn"],
        default="hold",
        help=(
            "forecast_spike_screen policy. 'hold' (default): when a watch-list product is flagged "
            "the run skips export_forecast_upload_csv, ends with a PUBLISH HELD banner and the "
            "review page, and nothing publishes until the hold is released with "
            "'python -m scripts.sql.export_forecast_upload_csv --release-spike-hold <run_id>'. "
            "'warn' prints the findings and publishes anyway. Test-target runs never publish, "
            "so they always screen as 'warn'."
        ),
    )
    ap.add_argument(
        "--spike-watchlist",
        default=None,
        help="Override config/forecast_watchlist.yaml for the spike screen.",
    )
    ap.add_argument(
        "--coverage-config",
        default=None,
        help="Override config/essbase_coverage.yaml for the coverage screen.",
    )
    ap.add_argument(
        "--max-missing-sku-pairs",
        type=int,
        default=None,
        help="Optional gate: max catalog products missing from the Essbase grids / fact tables (evaluated with --gate-policy).",
    )
    ap.add_argument(
        "--skip-actuals-refresh",
        action="store_true",
        help="Skip pre-refresh actuals load step.",
    )
    ap.add_argument(
        "--skip-budget-refresh",
        action="store_true",
        help="Skip pre-refresh budget load step.",
    )
    ap.add_argument(
        "--skip-shipments-refresh",
        action="store_true",
        help="Skip pre-refresh shipments load step.",
    )
    ap.add_argument(
        "--skip-forecasts-refresh",
        action="store_true",
        help="Skip pre-refresh forecasts input load step.",
    )
    ap.add_argument(
        "--skip-salesforce-refresh",
        action="store_true",
        help="Skip pre-refresh Salesforce load step.",
    )
    ap.add_argument(
        "--skip-fva-refresh",
        action="store_true",
        help=(
            "Skip the FVA grading step (fact_forecast_fva_monthly for the last closed month, "
            "lags 1+3) that runs right after the actuals load; it feeds the planning sheets' "
            "'Model accuracy: WAPE ...' confidence note."
        ),
    )
    ap.add_argument(
        "--actuals-mode",
        choices=["append_new_completed_months", "upsert_all", "replace_all"],
        default="upsert_all",
        help="Mode passed to scripts.sql.load_actuals_only_to_sql.",
    )
    ap.add_argument(
        "--actuals-as-of-date",
        default=None,
        help="Optional as-of date (YYYY-MM-DD) for actuals completed-month logic.",
    )
    ap.add_argument(
        "--budget-file",
        default=None,
        help="Optional explicit path to Budget_raw_data.xlsx for the budget load.",
    )
    ap.add_argument(
        "--budget-snapshot-month",
        default=None,
        help="Optional budget snapshot month (YYYY-MM). Defaults to current local month.",
    )
    ap.add_argument(
        "--shipments-file",
        default=None,
        help='Optional explicit path to "Shipments (scheduled and unscheduled).xlsx" for the shipments load.',
    )
    ap.add_argument(
        "--shipments-snapshot-month",
        default=None,
        help="Optional shipments snapshot month (YYYY-MM). Defaults to current local month.",
    )
    ap.add_argument(
        "--forecasts-file",
        default=None,
        help="Optional explicit path to Forecasts_raw_data.xlsx for the forecasts load.",
    )
    ap.add_argument(
        "--forecasts-snapshot-month",
        default=None,
        help="Optional forecasts snapshot month (YYYY-MM). Defaults to current local month.",
    )
    ap.add_argument(
        "--salesforce-merge-years",
        nargs="+",
        type=int,
        default=None,
        help="Optional list of 4-digit years to pass to Salesforce refresh merge.",
    )
    ap.add_argument(
        "--salesforce-merge-all-years",
        action="store_true",
        help="Force Salesforce merge to process ALL years instead of just the current year.",
    )
    ap.add_argument(
        "--salesforce-skip-merge",
        action="store_true",
        help="Pass through --skip-merge to Salesforce refresh.",
    )
    ap.add_argument(
        "--salesforce-skip-summary",
        action="store_true",
        help="Pass through --skip-summary to Salesforce refresh.",
    )
    ap.add_argument(
        "--salesforce-skip-closed-opps-combine",
        action="store_true",
        help="Pass through --skip-closed-opps-combine to Salesforce refresh.",
    )
    ap.add_argument(
        "--forecast-target-table",
        choices=["prod", "test"],
        default="prod",
        help=(
            "Target table for the stage-3 forecast load: 'prod' (fact_forecast_monthly, default) "
            "or 'test' (fact_forecast_monthly_test) for shadow/validation runs."
        ),
    )
    ap.add_argument(
        "--forecast-horizon",
        type=int,
        default=12,
        help=(
            "Stage-3 months forecast per SKU (passed to run_forecasts). Production is always 12; "
            "a longer horizon (e.g. 24 for the 0+12 planning file) requires --forecast-target-table test."
        ),
    )
    ap.add_argument(
        "--skip-upload-csv-export",
        action="store_true",
        help=(
            "Skip the final export of dbo.vw_forecast_upload_monthly to "
            "data/processed/forecast_upload_monthly.csv AND the Stats_Model_Forecast.xlsx "
            "publish (runs only for prod-target runs)."
        ),
    )
    ap.add_argument(
        "--skip-xlsx-publish",
        action="store_true",
        help=(
            "Still write the upload CSV but do not rewrite Stats_Model_Forecast.xlsx "
            "(the S&OP planning-file source; path from .local/forecast_publish.json)."
        ),
    )
    ap.add_argument(
        "--publish-xlsx",
        default=None,
        help=(
            "Override the Stats_Model_Forecast.xlsx path for this run "
            "(default: .local/forecast_publish.json 'stats_model_forecast_xlsx')."
        ),
    )
    args = ap.parse_args()
    if args.forecast_horizon != 12 and args.forecast_target_table == "prod":
        ap.error("--forecast-horizon other than 12 is for planning runs only; pass --forecast-target-table test")
    return args


ENSEMBLE_BLEND_HORIZON = 12  # mirrors src.demand_forecast.ensemble_blend.HMAX
ENSEMBLE_BLEND_LIBRARY = "forecast_library_ensemble.parquet"


def _ensemble_blend_mode(args: argparse.Namespace) -> str:
    """'off', 'on', or 'skipped_non_12_month' (flag on, but a planning run with a longer horizon:
    the pooled model covers leads 1-12 only and the 24-month run stays on the stage-3 method)."""
    if getattr(args, "ensemble_blend", "off") != "on":
        return "off"
    if getattr(args, "forecast_horizon", ENSEMBLE_BLEND_HORIZON) != ENSEMBLE_BLEND_HORIZON:
        return "skipped_non_12_month"
    return "on"


def _validate_ensemble_blend(args: argparse.Namespace) -> None:
    """Fail before any stage runs, not ninety minutes in at stage 3."""
    if _ensemble_blend_mode(args) != "on":
        return
    import importlib.util

    if importlib.util.find_spec("lightgbm") is None:
        raise ValueError(
            "--ensemble-blend on needs the lightgbm package (pip install -r requirements.txt). "
            "Install it, or run with --ensemble-blend off."
        )


def _build_ensemble_blend_cmd(forecast_run_dir: Path, blend_dir: Path) -> list[str]:
    """Ensemble-blend stage on stage 3's own outputs: its library and the stitched, completed-month
    history it wrote beside it (so a successor product carries its legacy history). The blended
    library lands in the stage-3 run folder; the audit and metrics in the stage's own folder.
    No --long-horizon: a library with leads beyond 12 must stop the run, not be half-blended."""
    return [
        sys.executable,
        "-m",
        "scripts.forecast.run_ensemble_blend",
        "--forecast-library",
        str(forecast_run_dir / "forecast_library.parquet"),
        "--actuals",
        str(forecast_run_dir / "all_products_actuals_and_bookings_revised.xlsx"),
        "--out-dir",
        str(blend_dir),
        "--library-out",
        str(forecast_run_dir / ENSEMBLE_BLEND_LIBRARY),
    ]


def _campaign_stage_flags(model_config: str, stage: str) -> list[str]:
    """Extra per-stage CLI flags activated by --model-config.

    The smooth-transition contract: 'legacy' returns [] for every stage, so the
    pipeline reproduces pre-2026-06 behavior exactly. 'adaptive_bucket' injects
    --diff-policy adaptive into stage 1 and --blend-weight-mode bucket into stage 3
    (the validated cand_adapt_bucket config). 'adaptive_bucket_guarded' layers the
    2026-07 guard set on top; it must pass the Run A / Run B as-of backtest
    protocol before becoming the default. Stage-2 parallelism is the engine's
    own default and is intentionally NOT flag-gated here.
    """
    if model_config == "adaptive_bucket":
        return {
            "order_selector": ["--diff-policy", "adaptive"],
            "run_forecasts": ["--blend-weight-mode", "bucket"],
        }.get(stage, [])
    if model_config == "adaptive_bucket_guarded":
        # The validated guardV set (2026-07 campaign): forward veto + blend-weight
        # robustness only. The bias corrector, streak-relaxed gate, and pre-2023
        # bookings mask were tested and EXCLUDED: the mask drops whole pre-2023
        # rows from exog fits (+0.9pp WAPE, D200 +11pp at the 2025-08 cutoff) and
        # the corrector amplifies turning-point misses; both remain available as
        # stage flags for future redesigned arms.
        return {
            "order_selector": [
                "--diff-policy", "adaptive",
                "--forward-veto", "on",
            ],
            "run_forecasts": [
                "--blend-weight-mode", "bucket",
                "--forward-veto", "on",
                "--blend-weight-shrinkage", "0.3",
                "--blend-weight-floor", "0.05",
                "--blend-weight-cap", "0.60",
            ],
        }.get(stage, [])
    return []


def _sql_args(args: argparse.Namespace) -> list[str]:
    out: list[str] = []
    if args.server:
        out += ["--server", args.server]
    if args.database:
        out += ["--database", args.database]
    if args.driver:
        out += ["--driver", args.driver]
    return out


def _build_actuals_refresh_cmd(args: argparse.Namespace, sql_args: list[str]) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.load_actuals_only_to_sql",
        "--mode",
        args.actuals_mode,
        *sql_args,
    ]
    if args.actuals_as_of_date:
        cmd += ["--as-of-date", args.actuals_as_of_date]
    return cmd


def _build_fva_refresh_cmd(sql_args: list[str]) -> list[str]:
    """Grade the last closed month's published stats forecast (idempotent per month/lag)."""
    return [
        sys.executable,
        "-m",
        "scripts.analysis.build_fva_monthly",
        "--lags",
        "1,3",
        *sql_args,
    ]


def _build_essbase_refresh_cmd() -> list[str]:
    return [
        sys.executable,
        "-m",
        "scripts.ingest.refresh_essbase_inputs",
    ]


def _build_coverage_screen_cmd(
    args: argparse.Namespace, sql_args: list[str], run_id: str, phase: str, stage_name: str
) -> list[str]:
    """Essbase coverage screen: ``pre_load`` reads the raw workbooks (no SQL),
    ``post_load`` diffs dim_product against the loaded fact tables."""
    cmd = [
        sys.executable,
        "-m",
        "scripts.preflight.check_essbase_coverage",
        "--phase",
        phase,
        "--policy",
        args.coverage_policy,
        "--run-id",
        run_id,
        "--output-dir",
        str(BASE / "outputs" / f"{run_id}_{stage_name}"),
    ]
    if args.coverage_config:
        cmd += ["--config", args.coverage_config]
    if phase == "post_load":
        # each snapshot table is checked against ITS OWN resolved month
        cmd += [
            *sql_args,
            "--budget-snapshot-month", _resolved_budget_snapshot_month(args)[:7],
            "--forecasts-snapshot-month", _resolved_forecasts_snapshot_month(args)[:7],
            "--shipments-snapshot-month", _resolved_shipments_snapshot_month(args)[:7],
        ]
    return cmd


def _build_budget_refresh_cmd(args: argparse.Namespace, sql_args: list[str]) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.load_budget_only_to_sql",
        *sql_args,
    ]
    if args.budget_file:
        cmd += ["--budget-file", args.budget_file]
    if args.budget_snapshot_month:
        cmd += ["--snapshot-month", args.budget_snapshot_month]
    return cmd


def _resolved_budget_snapshot_month(args: argparse.Namespace) -> str:
    if args.budget_snapshot_month:
        return f"{args.budget_snapshot_month.strip()}-01"
    now = datetime.now()
    return f"{now.year:04d}-{now.month:02d}-01"


def _build_shipments_refresh_cmd(args: argparse.Namespace, sql_args: list[str]) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.load_shipments_only_to_sql",
        *sql_args,
    ]
    if args.shipments_file:
        cmd += ["--shipments-file", args.shipments_file]
    if args.shipments_snapshot_month:
        cmd += ["--snapshot-month", args.shipments_snapshot_month]
    return cmd


def _resolved_shipments_snapshot_month(args: argparse.Namespace) -> str:
    if args.shipments_snapshot_month:
        return f"{args.shipments_snapshot_month.strip()}-01"
    now = datetime.now()
    return f"{now.year:04d}-{now.month:02d}-01"


def _build_spike_screen_cmd(args: argparse.Namespace, run_id: str) -> list[str]:
    """Pre-publish watch-list spike screen (read-only). Runs after the forecast load
    and before export_forecast_upload_csv, so --spike-policy hold keeps a flagged
    forecast from publishing until it is reviewed. Test-target runs never publish,
    so their screen is always advisory ('warn')."""
    is_prod = args.forecast_target_table == "prod"
    cmd = [
        sys.executable,
        "-m",
        "scripts.preflight.check_forecast_spikes",
        "--run-id",
        run_id,
        "--forecast-table",
        "prod" if is_prod else "test",
        "--policy",
        args.spike_policy if is_prod else "warn",
        "--output-dir",
        str(BASE / "outputs" / f"{run_id}_forecast_spike_screen"),
    ]
    if args.spike_watchlist:
        cmd += ["--watchlist", args.spike_watchlist]
    return cmd


def _publish_held_banner(run_id: str) -> str:
    hold_file = BASE / "outputs" / "forecast_spike_screen" / "publish_hold.json"
    hold = spike_screen.read_hold(hold_file) or {"run_id": run_id, "products_flagged": []}
    review = Path(str(hold.get("review") or BASE / "outputs" / f"{run_id}_forecast_spike_screen" / "review.md"))
    try:
        text = review.read_text(encoding="utf-8")
    except OSError:
        text = f"(review page not readable: {review})"
    return spike_screen.hold_banner(hold, text)


def _build_upload_export_cmd(args: argparse.Namespace, sql_args: list[str]) -> list[str]:
    """Final stage: upload-view CSV + Stats_Model_Forecast.xlsx publish (prod target only)."""
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.export_forecast_upload_csv",
        *sql_args,
    ]
    if getattr(args, "skip_xlsx_publish", False):
        cmd += ["--no-publish-xlsx"]
    publish_xlsx = getattr(args, "publish_xlsx", None)
    if publish_xlsx:
        cmd += ["--publish-xlsx", str(publish_xlsx)]
    return cmd


def _build_salesforce_refresh_cmd(args: argparse.Namespace, sql_args: list[str]) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.refresh_salesforce_pipeline_to_sql",
        *sql_args,
    ]
    if args.salesforce_merge_years:
        cmd += ["--merge-years", *[str(y) for y in args.salesforce_merge_years]]
    elif args.salesforce_merge_all_years:
        cmd += ["--merge-all-years"]
    else:
        now = datetime.now()
        if now.month == 1:
            cmd += ["--merge-years", str(now.year - 1), str(now.year)]
        else:
            cmd += ["--merge-years", str(now.year)]
    if args.salesforce_skip_merge:
        cmd += ["--skip-merge"]
    if args.salesforce_skip_summary:
        cmd += ["--skip-summary"]
    if args.salesforce_skip_closed_opps_combine:
        cmd += ["--skip-closed-opps-combine"]
    # The loader enforces the same freshness rule as input_pipeline_format; pass the
    # run's month and policy so a replay is judged on its own as-of month.
    cmd += [
        "--require-period", _pipeline_required_period(args),
        "--pipeline-freshness-policy", getattr(args, "pipeline_freshness_policy", "fail"),
    ]
    cmd += _zero_line_policy_flags(args)
    return cmd


def _zero_line_policy_flags(args: argparse.Namespace) -> list[str]:
    """Forward the resolved 0%/$0 pipeline-line policy to the stages that sum units."""
    return [
        "--pipeline-zero-line-policy",
        resolve_zero_line_policy(getattr(args, "pipeline_zero_line_policy", None)),
    ]


def _build_forecasts_refresh_cmd(args: argparse.Namespace, sql_args: list[str]) -> list[str]:
    cmd = [
        sys.executable,
        "-m",
        "scripts.sql.load_forecasts_only_to_sql",
        *sql_args,
    ]
    if args.forecasts_file:
        cmd += ["--forecasts-file", args.forecasts_file]
    if args.forecasts_snapshot_month:
        cmd += ["--snapshot-month", args.forecasts_snapshot_month]
    return cmd


def _resolved_forecasts_snapshot_month(args: argparse.Namespace) -> str:
    if args.forecasts_snapshot_month:
        return f"{args.forecasts_snapshot_month.strip()}-01"
    now = datetime.now()
    return f"{now.year:04d}-{now.month:02d}-01"


def _record_stage(
    args: argparse.Namespace,
    run_id: str,
    stage_name: str,
    status: str,
    subset_key_count: int = 0,
    error_message: Optional[str] = None,
) -> None:
    conn = connect_sql(args.server, args.database, args.driver)
    try:
        record_stage_run(
            conn=conn,
            run_id=run_id,
            stage_name=stage_name,
            stage_status=status,
            subset_key_count=subset_key_count,
            error_message=error_message,
        )
    finally:
        conn.close()


COVERAGE_GATE_STAGES = ("input_coverage_screen", "input_coverage_sql")


def _coverage_measured(stage_name: str, run_dir: Optional[Path]) -> tuple[dict, list[str]]:
    """Measured outcome of one coverage stage from its coverage_report.json:
    (summary, failed check labels). A check counts as FAILED only when its final
    status is 'fail' (or the screen errored / its report is unreadable). Checks
    downgraded fail->warn by policy=warn are recorded but not counted: they are the
    known recurring gaps (9 per run on both RUN_20261005_135620Z and
    RUN_20261102_114046Z), and counting them would switch damping off every month."""
    import json

    if run_dir is None:
        return {"ran": False}, []
    report = run_dir / "coverage_report.json"
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ran": True, "report": "unreadable"}, [f"{stage_name}:report_unreadable ({exc.__class__.__name__})"]
    checks = data.get("checks") or []
    failed = [f"{stage_name}:{c.get('target')}:{c.get('check')}" for c in checks if c.get("status") == "fail"]
    if data.get("errors"):
        failed.append(f"{stage_name}:errors ({len(data['errors'])})")
    if data.get("exit_code") not in (0, None):
        failed.append(f"{stage_name}:exit_code {data.get('exit_code')}")
    summary = {
        "ran": True,
        "policy": data.get("policy"),
        "exit_code": data.get("exit_code"),
        "totals": data.get("totals"),
        "downgraded": sorted(f"{c.get('target')}:{c.get('check')}" for c in checks if c.get("downgraded")),
    }
    return summary, failed


def _pipeline_format_measured(run_dir: Optional[Path]) -> tuple[dict, list[str]]:
    """Pipeline report-identity + freshness verdict from verdict.json. Clean = exit 0,
    a '[GATE] pipeline_export_format OK' line, and otherwise only
    '[GATE] pipeline_export_freshness OK (...)' lines (the check prints that one
    first and last). Any other gate line (wrong report, MISSING_FOLDER, NO_FILES,
    ERROR, a freshness WARN/FAIL = trained on an unfiled pipeline month) or a
    missing verdict counts as a failed check, also under policy=warn."""
    import json

    stage = "input_pipeline_format"
    if run_dir is None:
        return {"ran": False}, []
    try:
        data = json.loads((run_dir / "verdict.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ran": True, "verdict": "unreadable"}, [f"{stage}:verdict_unreadable ({exc.__class__.__name__})"]
    lines = data.get("gate_lines") or []
    format_ok = "[GATE] pipeline_export_format OK"
    others = [ln for ln in lines if ln != format_ok]
    ok = (
        data.get("exit_code") == 0
        and format_ok in lines
        and all(ln.startswith("[GATE] pipeline_export_freshness OK") for ln in others)
    )
    bad = [ln for ln in others if not ln.startswith("[GATE] pipeline_export_freshness OK")]
    return {"ran": True, "exit_code": data.get("exit_code"), "gate_lines": lines}, (
        [] if ok else [f"{stage}:{'; '.join(bad or lines) or 'no verdict line'}"]
    )


def _closed_opps_measured(run_dir: Optional[Path]) -> tuple[dict, list[str]]:
    """Closed-opportunity freshness verdict from verdict.json (prod-only screen). Clean =
    exit 0 and exactly '[GATE] closed_opps_freshness OK'; a WARN (policy=warn lets a
    stale or truncated export through), ERROR or missing verdict is a failed check."""
    import json

    stage = "input_closed_opps_freshness"
    if run_dir is None:
        return {"ran": False}, []
    try:
        data = json.loads((run_dir / "verdict.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {"ran": True, "verdict": "unreadable"}, [f"{stage}:verdict_unreadable ({exc.__class__.__name__})"]
    lines = data.get("gate_lines") or []
    ok = data.get("exit_code") == 0 and lines == ["[GATE] closed_opps_freshness OK"]
    return {"ran": True, "exit_code": data.get("exit_code"), "gate_lines": lines}, (
        [] if ok else [f"{stage}:{'; '.join(lines) or 'no verdict line'}"]
    )


def _input_gate_notes(
    args: argparse.Namespace,
    stage_run_dirs: Optional[dict] = None,
    attempt_id: Optional[str] = None,
) -> dict:
    """This run's input-gate record (read next cycle by the publish stabilizer's
    bad-prior escape). A configured 'warn' policy is recorded but is NOT an override;
    skipping a screen is (the coverage screen, whose near-total-loss hard fail guards
    against a Bookings-wipe-style incident, and the pipeline report-identity screen).
    failed_checks = measured coverage results (_coverage_measured) plus the pipeline
    report-identity verdict (_pipeline_format_measured) plus, in prod, the
    closed-opportunity freshness verdict (_closed_opps_measured)."""
    stage_run_dirs = stage_run_dirs or {}
    # Skipping a screen means its failure could not have been seen, so the run cannot
    # vouch for its inputs (neither skip is passed by run_v4 / the /v4-* commands).
    blocking_overrides = []
    if args.skip_coverage_screen:
        blocking_overrides.append("skip_coverage_screen")
    if args.skip_pipeline_format_check:
        blocking_overrides.append("skip_pipeline_format_check")
    if getattr(args, "skip_closed_opps_check", False):
        # prod-only screen (input_closed_opps_freshness, policy fail by default)
        blocking_overrides.append("skip_closed_opps_check")
    measured: dict = {}
    failed_checks: list[str] = []
    for stage in COVERAGE_GATE_STAGES:
        summary, failed = _coverage_measured(stage, stage_run_dirs.get(stage))
        measured[stage] = summary
        failed_checks += failed
    summary, failed = _pipeline_format_measured(stage_run_dirs.get("input_pipeline_format"))
    measured["input_pipeline_format"] = summary
    failed_checks += failed
    summary, failed = _closed_opps_measured(stage_run_dirs.get("input_closed_opps_freshness"))
    measured["input_closed_opps_freshness"] = summary
    failed_checks += failed
    return {
        "attempt_id": attempt_id,
        "failed_checks": failed_checks,
        "measured": measured,
        "blocking_overrides": blocking_overrides,
        "policies": {
            "coverage_policy": args.coverage_policy,
            "pipeline_format_policy": args.pipeline_format_policy,
            "closed_opps_policy": getattr(args, "closed_opps_policy", None),
            "spike_policy": args.spike_policy,
            "gate_policy": args.gate_policy,
        },
        "skipped": {
            "input_refresh": bool(args.skip_input_refresh),
            "spike_screen": bool(args.skip_spike_screen),
            "pipeline_format_check": bool(args.skip_pipeline_format_check),
        },
        "data_source": args.data_source,
        "forecast_target_table": args.forecast_target_table,
        "model_config": args.model_config,
        "stabilizer": args.stabilizer,
        "ensemble_blend": _ensemble_blend_mode(args),
        "sku_subset": bool(args.sku_pairs),
    }


def _input_gates_stage_name(args: argparse.Namespace) -> str:
    # A test-target run that reuses a production run_id must never overwrite the
    # production run's record (Codex diff review 2026-11-02 #2).
    return "input_gates" if args.forecast_target_table == "prod" else "input_gates_test"


def _record_input_gates(args: argparse.Namespace, run_id: str, status: str, notes: dict) -> None:
    """status RUNNING before the forecast load, SUCCESS only after it landed. A
    re-attempt under the same run_id that fails before loading leaves RUNNING, so
    the stabilizer treats the run as untrusted instead of letting a newer attempt's
    record vouch for rows an older attempt loaded."""
    import json

    conn = connect_sql(args.server, args.database, args.driver)
    try:
        record_stage_run(
            conn=conn,
            run_id=run_id,
            stage_name=_input_gates_stage_name(args),
            stage_status=status,
            notes=json.dumps(notes, sort_keys=True, default=str),
        )
    finally:
        conn.close()


def _run_stage(
    args: argparse.Namespace,
    run_id: str,
    stage_name: str,
    stage_cmd: Callable[[], None],
    subset_key_count: int = 0,
) -> None:
    _record_stage(args, run_id, stage_name, "RUNNING", subset_key_count=subset_key_count)
    try:
        stage_cmd()
    except Exception as exc:
        _record_stage(
            args,
            run_id,
            stage_name,
            "FAILED",
            subset_key_count=subset_key_count,
            error_message=str(exc),
        )
        raise
    _record_stage(args, run_id, stage_name, "SUCCESS", subset_key_count=subset_key_count)


def _latest_stats_workbook() -> Path:
    output_files = sorted(BASE.glob("outputs/*_run_forecasts/stats_model_forecasts_*.xlsx"))
    if output_files:
        return output_files[-1]
    files = sorted((BASE / "data" / "processed").glob("stats_model_forecasts_*.xlsx"))
    if not files:
        raise FileNotFoundError("No stats_model_forecasts_*.xlsx found in data/processed after run_forecasts.")
    return files[-1]


def _latest_stage_run_dir(stage_suffix: str) -> Path:
    candidates = sorted(BASE.glob(f"outputs/*_{stage_suffix}"))
    if not candidates:
        raise FileNotFoundError(f"No outputs dir found for stage suffix '{stage_suffix}'.")
    return candidates[-1]


def _query_row_count(args: argparse.Namespace, sql: str, params: list[object]) -> int:
    conn = connect_sql(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        cur.execute(sql, params)
        row = cur.fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def _assert_contract_rows(
    args: argparse.Namespace,
    run_id: str,
    *,
    stage_name: str,
    object_name: str,
    sql: str,
    params: list[object],
    min_rows: int = 1,
) -> None:
    count = _query_row_count(args, sql, params)
    print(f"[contract] {stage_name}: {object_name} rows for run_id={run_id}: {count}")
    if count < min_rows:
        raise RuntimeError(
            f"Stage contract failed for {stage_name}: expected at least {min_rows} row(s) in "
            f"{object_name} for run_id={run_id}, found {count}."
        )


def _capture_refresh_stage_metrics(
    *,
    run_id: str,
    stage_name: str,
    runtime_seconds: float,
    row_counts: dict[str, int],
) -> Path:
    run_dir = BASE / "outputs" / f"{run_id}_{stage_name}"
    run_dir.mkdir(parents=True, exist_ok=True)
    write_stage_metrics(
        run_dir=run_dir,
        stage_name=stage_name,
        runtime_seconds=runtime_seconds,
        metrics={
            "sku_pairs_total": 0,
            "skipped_sku_count": 0,
            "output_rows": 0,
            "input_rows": 0,
            "row_counts": row_counts,
        },
        artifacts={},
    )
    return run_dir


def main() -> int:
    args = parse_args()
    if args.max_skip_rate is not None and not (0.0 <= args.max_skip_rate <= 1.0):
        raise ValueError("--max-skip-rate must be between 0 and 1.")
    if args.max_stage_runtime_seconds is not None and args.max_stage_runtime_seconds < 0:
        raise ValueError("--max-stage-runtime-seconds must be >= 0.")
    if args.stabilizer == "on" and args.model_config != STABILIZER_MODEL_CONFIG:
        raise ValueError(
            f"--stabilizer on was validated on --model-config {STABILIZER_MODEL_CONFIG}; "
            f"got {args.model_config!r}."
        )
    if args.stabilizer_ignore_prior and args.stabilizer != "on":
        raise ValueError("--stabilizer-ignore-prior only applies with --stabilizer on.")
    _validate_ensemble_blend(args)
    if _ensemble_blend_mode(args) == "skipped_non_12_month":
        print(
            f"[ensemble] --ensemble-blend on is SKIPPED for this run: --forecast-horizon "
            f"{args.forecast_horizon} (the blend covers 12-month runs only)."
        )
    run_id = args.run_id or generate_run_id()
    print(f"Pipeline run_id: {run_id}")
    subset_count = parse_sku_pairs_count(args.sku_pairs)

    sql_args = _sql_args(args)
    stage_run_dirs: dict[str, Path] = {}
    stage_error: Optional[Exception] = None

    def _refresh_actuals() -> None:
        _run(
            [
                sys.executable,
                "-m",
                "scripts.ingest.build_actuals_bookings_from_raw",
                "--skip-refresh",
            ]
        )
        _run(_build_actuals_refresh_cmd(args, sql_args))

    def _refresh_fva() -> None:
        _run(_build_fva_refresh_cmd(sql_args))

    def _catalog_sync() -> None:
        # Publish the prod catalog sheet to dim_product_bu_attributes, the official catalog
        # other teams read. Same rule as scheduled_changes: only a PRODUCTION-target run
        # writes; a test-target run prints the plan. Never deletes.
        cmd = [sys.executable, "-m", "scripts.sql.sync_product_catalog_to_sql"]
        if args.forecast_target_table == "prod":
            cmd.append("--apply")
        _run(cmd)

    def _refresh_essbase() -> None:
        _run(_build_essbase_refresh_cmd())

    def _coverage_screen() -> None:
        _run(_build_coverage_screen_cmd(args, sql_args, run_id, "pre_load", "input_coverage_screen"))

    def _pipeline_format_screen() -> None:
        # Output is captured so the verdict lands in verdict.json, which the
        # input_gates record reads (the check itself only prints).
        _run_capture_gate(
            [
                sys.executable,
                "-m",
                "scripts.preflight.check_pipeline_export_format",
                "--policy",
                args.pipeline_format_policy,
                "--require-period",
                _pipeline_required_period(args),
                "--freshness-policy",
                getattr(args, "pipeline_freshness_policy", "fail"),
            ],
            BASE / "outputs" / f"{run_id}_input_pipeline_format" / "verdict.json",
            gate_prefix="[GATE] pipeline_export_",
        )

    def _closed_opps_screen() -> None:
        # Captured like the pipeline report check: the input_gates record reads the
        # verdict, so a policy=warn pass on a stale export cannot anchor next cycle.
        _run_capture_gate(
            [
                sys.executable,
                "-m",
                "scripts.preflight.check_closed_opps_freshness",
                "--policy",
                args.closed_opps_policy,
            ],
            BASE / "outputs" / f"{run_id}_input_closed_opps_freshness" / "verdict.json",
            gate_prefix="[GATE] closed_opps_freshness",
        )

    def _coverage_sql() -> None:
        _run(_build_coverage_screen_cmd(args, sql_args, run_id, "post_load", "input_coverage_sql"))

    def _refresh_budget() -> None:
        _run(_build_budget_refresh_cmd(args, sql_args))

    def _refresh_shipments() -> None:
        _run(_build_shipments_refresh_cmd(args, sql_args))

    def _refresh_forecasts() -> None:
        _run(_build_forecasts_refresh_cmd(args, sql_args))

    def _refresh_salesforce() -> None:
        _run(_build_salesforce_refresh_cmd(args, sql_args))

    publish_held = False
    publish_unscreened = False

    def _spike_screen() -> None:
        nonlocal publish_held
        try:
            _run(_build_spike_screen_cmd(args, run_id))
        except subprocess.CalledProcessError as exc:
            if exc.returncode != spike_screen.EXIT_HELD:
                raise
            # Not a failure: the forecast is loaded and waits for a reviewed release.
            publish_held = True

    def _export_upload_csv() -> None:
        _run(_build_upload_export_cmd(args, sql_args))

    # Stage 1: order selector (reads SQL/excel based on --data-source, outputs workbook).
    def _stage1() -> None:
        cmd_order = [
            sys.executable,
            "-m",
            "scripts.forecast.run_order_selector",
            "--data-source",
            args.data_source,
            "--fallback-policy",
            args.fallback_policy,
            "--write-mode",
            "db",
            *sql_args,
        ]
        if args.sku_pairs:
            cmd_order += ["--sku-pairs", args.sku_pairs]
        if args.max_workers is not None:
            cmd_order += ["--max-workers", str(args.max_workers)]
        cmd_order += _campaign_stage_flags(args.model_config, "order_selector")
        _run(cmd_order)
        order_run_dir = _latest_stage_run_dir("run_order_selector")
        stage_run_dirs["order_selector"] = order_run_dir
        order_parquet = order_run_dir / "order_search_summary.parquet"
        _run(
            [
                sys.executable,
                "-m",
                "scripts.sql.load_order_summary_only_to_sql",
                "--run-id",
                run_id,
                "--order-parquet-file",
                str(order_parquet),
                *sql_args,
            ]
        )
        _assert_contract_rows(
            args,
            run_id,
            stage_name="order_selector",
            object_name="dbo.fact_order_search_summary",
            sql="SELECT COUNT(*) FROM dbo.fact_order_search_summary WHERE run_id = ?",
            params=[run_id],
        )
    # Stage 2: multi-SKU engine.
    def _stage2() -> None:
        cmd_multi = [
            sys.executable,
            "-m",
            "scripts.forecast.run_multi_sku_engine",
            "--data-source",
            args.data_source,
            "--fallback-policy",
            args.fallback_policy,
            "--model-run-id",
            run_id,
            "--write-mode",
            "db",
            *sql_args,
        ]
        if args.sku_pairs:
            cmd_multi += ["--sku-pairs", args.sku_pairs]
        if args.max_workers is not None:
            cmd_multi += ["--max-workers", str(args.max_workers)]
        cmd_multi += _campaign_stage_flags(args.model_config, "multi_sku_engine")
        cmd_multi += _zero_line_policy_flags(args)
        _run(cmd_multi)
        multi_run_dir = _latest_stage_run_dir("run_multi_sku_engine")
        stage_run_dirs["multi_sku_engine"] = multi_run_dir
        multi_parquet_dir = multi_run_dir / "multi_sku_parquet"
        _run(
            [
                sys.executable,
                "-m",
                "scripts.sql.load_multi_sku_only_to_sql",
                "--model-run-id",
                run_id,
                "--multi-parquet-dir",
                str(multi_parquet_dir),
                *sql_args,
            ]
        )
        _assert_contract_rows(
            args,
            run_id,
            stage_name="multi_sku_engine",
            object_name="dbo.fact_model_summary",
            sql="SELECT COUNT(*) FROM dbo.fact_model_summary WHERE run_id = ?",
            params=[run_id],
        )
        _assert_contract_rows(
            args,
            run_id,
            stage_name="multi_sku_engine",
            object_name="dbo.fact_holdout_forecast_actuals",
            sql="SELECT COUNT(*) FROM dbo.fact_holdout_forecast_actuals WHERE run_id = ?",
            params=[run_id],
        )
    # Stage 3: forecasts.
    def _stage3() -> None:
        cmd_fc = [
            sys.executable,
            "-m",
            "scripts.forecast.run_forecasts",
            "--data-source",
            args.data_source,
            "--fallback-policy",
            args.fallback_policy,
            "--model-run-id",
            run_id,
            "--write-mode",
            "db",
            *sql_args,
        ]
        if args.sku_pairs:
            cmd_fc += ["--sku-pairs", args.sku_pairs]
        if args.max_workers is not None:
            cmd_fc += ["--max-workers", str(args.max_workers)]
        cmd_fc += _campaign_stage_flags(args.model_config, "run_forecasts")
        cmd_fc += _zero_line_policy_flags(args)
        if args.forecast_horizon != 12:
            cmd_fc += ["--forecast-horizon", str(args.forecast_horizon)]
        if args.stabilizer == "on":
            cmd_fc += ["--blend-tau", str(STABILIZER_BLEND_TAU)]
        _run(cmd_fc)
        forecast_run_dir = _latest_stage_run_dir("run_forecasts")
        stage_run_dirs["run_forecasts"] = forecast_run_dir
        forecast_parquet = forecast_run_dir / "forecast_library.parquet"
        if _ensemble_blend_mode(args) == "on":
            # Before the stabilizer: it damps whatever is about to be published, so it must
            # read the blended library. forecast_library.parquet stays untouched beside it.
            blend_dir = BASE / "outputs" / f"{run_id}_ensemble_blend"
            _run(_build_ensemble_blend_cmd(forecast_run_dir, blend_dir))
            forecast_parquet = forecast_run_dir / ENSEMBLE_BLEND_LIBRARY
            if not forecast_parquet.exists():
                raise RuntimeError(f"--ensemble-blend on was requested but no {forecast_parquet} was written")
            stage_run_dirs["ensemble_blend"] = blend_dir
        # Every run leaves an input-gate record; next cycle's stabilizer reads it to
        # decide whether this run may anchor (bad-prior escape). RUNNING before the
        # load, SUCCESS right after it, so the record always describes the attempt
        # whose rows are in fact_forecast_monthly.
        import uuid

        gate_notes = _input_gate_notes(args, stage_run_dirs, attempt_id=str(uuid.uuid4()))
        _record_input_gates(args, run_id, "RUNNING", gate_notes)
        stabilizer_audit = None
        if args.stabilizer == "on":
            stab_dir = BASE / "outputs" / f"{run_id}_publish_stabilizer"
            stabilized = forecast_run_dir / "forecast_library_stabilized.parquet"
            cmd_stab = [
                sys.executable,
                "-m",
                "scripts.forecast.run_publish_stabilizer",
                "--run-id",
                run_id,
                "--target-table",
                args.forecast_target_table,
                "--model-config",
                args.model_config,
                "--forecast-parquet-in",
                str(forecast_parquet),
                "--forecast-parquet-out",
                str(stabilized),
                "--out-dir",
                str(stab_dir),
                *sql_args,
            ]
            if args.stabilizer_ignore_prior:
                cmd_stab.append("--ignore-prior")
            _run(cmd_stab)
            stage_run_dirs["publish_stabilizer"] = stab_dir
            forecast_parquet = stabilized
            stabilizer_audit = stab_dir / "stabilization_audit.parquet"
        _run(
            [
                sys.executable,
                "-m",
                "scripts.sql.load_forecast_only_to_sql",
                "--run-id",
                run_id,
                "--forecast-parquet-file",
                str(forecast_parquet),
                "--target-table",
                args.forecast_target_table,
                *sql_args,
            ]
        )
        _record_input_gates(args, run_id, "SUCCESS", gate_notes)
        if stabilizer_audit is not None:
            # after the forecast load succeeded: the audit never describes rows that did not land
            _run(
                [
                    sys.executable,
                    "-m",
                    "scripts.forecast.run_publish_stabilizer",
                    "--run-id",
                    run_id,
                    "--target-table",
                    args.forecast_target_table,
                    "--persist-audit",
                    str(stabilizer_audit),
                    *sql_args,
                ]
            )
        forecast_table = (
            "dbo.fact_forecast_monthly"
            if args.forecast_target_table == "prod"
            else "dbo.fact_forecast_monthly_test"
        )
        _assert_contract_rows(
            args,
            run_id,
            stage_name="run_forecasts",
            object_name=forecast_table,
            sql=f"SELECT COUNT(*) FROM {forecast_table} WHERE run_id = ?",
            params=[run_id],
        )
    def _scheduled_changes() -> None:
        # Dated catalog changes (config/scheduled_changes.yaml), e.g. the 2026-12-01 224/225 -> 228/229
        # cutover. Only a PRODUCTION-target run applies a due change; a test-target run only reports.
        # A due change that cannot be applied raises here and stops the run before any forecast.
        from src.demand_forecast import scheduled_changes as sched
        from src.demand_forecast.sql import connect as _connect
        mode = "apply" if args.forecast_target_table == "prod" else "check"
        reports = sched.run_scheduled_changes(BASE, _connect, mode=mode)
        for rep in reports:
            print(f"[SCHEDULED] {rep.change_id} effective {rep.effective_on}: due={rep.due} "
                  f"applied_before={rep.db_applied_before and rep.files_applied_before} applied_now={rep.applied}")
            for action in rep.actions:
                print(f"[SCHEDULED]   - {action}")
        if mode == "check" and sched.unapplied_due(reports):
            print("[SCHEDULED] NOTE: a due change is not applied yet; this test-target run does not apply it.")

    try:
        _run_stage(args, run_id, "scheduled_changes", _scheduled_changes, subset_key_count=subset_count)
        if not args.skip_input_refresh and not args.skip_essbase_refresh:
            t0 = time.time()
            _run_stage(args, run_id, "input_refresh_essbase", _refresh_essbase, subset_key_count=subset_count)
            stage_run_dirs["input_refresh_essbase"] = _capture_refresh_stage_metrics(
                run_id=run_id,
                stage_name="input_refresh_essbase",
                runtime_seconds=time.time() - t0,
                row_counts={},
            )
        if not args.skip_coverage_screen:
            # Pre-load screen of the raw Essbase grids (roster / FY completeness /
            # stale month / duplicates). Deliberately OUTSIDE --skip-input-refresh /
            # --skip-essbase-refresh: it screens the workbooks as they are on disk,
            # and only --skip-coverage-screen disables it. A non-zero exit under
            # --coverage-policy fail stops the run before any SQL load.
            _run_stage(args, run_id, "input_coverage_screen", _coverage_screen, subset_key_count=subset_count)
            stage_run_dirs["input_coverage_screen"] = BASE / "outputs" / f"{run_id}_input_coverage_screen"
        if not args.skip_input_refresh:
            if not args.skip_catalog_sync and args.data_source in {"sql", "auto"}:
                _run_stage(args, run_id, "input_catalog_sync", _catalog_sync, subset_key_count=subset_count)
            if not args.skip_actuals_refresh:
                t0 = time.time()
                _run_stage(args, run_id, "input_refresh_actuals", _refresh_actuals, subset_key_count=subset_count)
                actuals_row_count = -1
                if args.data_source in {"sql", "auto"}:
                    actuals_row_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_actuals_monthly",
                        [],
                    )
                stage_run_dirs["input_refresh_actuals"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_actuals",
                    runtime_seconds=time.time() - t0,
                    row_counts={"fact_actuals_monthly": actuals_row_count},
                )
            if not args.skip_actuals_refresh and not args.skip_fva_refresh and args.data_source in {"sql", "auto"}:
                # Grade the just-closed month against the actuals that just landed
                # (fact_forecast_fva_monthly, lags 1+3). Feeds the planning sheets'
                # "Model accuracy: WAPE ..." note; idempotent per (month, lag).
                t0 = time.time()
                _run_stage(args, run_id, "input_refresh_fva", _refresh_fva, subset_key_count=subset_count)
                fva_row_count = _query_row_count(
                    args,
                    "SELECT COUNT(*) FROM dbo.fact_forecast_fva_monthly "
                    "WHERE forecaster = 'stats' AND actual IS NOT NULL AND abs_error IS NOT NULL",
                    [],
                )
                stage_run_dirs["input_refresh_fva"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_fva",
                    runtime_seconds=time.time() - t0,
                    row_counts={"fact_forecast_fva_monthly_stats_graded": fva_row_count},
                )
            if not args.skip_budget_refresh:
                t0 = time.time()
                _run_stage(args, run_id, "input_refresh_budget", _refresh_budget, subset_key_count=subset_count)
                budget_row_count = -1
                if args.data_source in {"sql", "auto"}:
                    budget_row_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_budget_monthly WHERE snapshot_month = ?",
                        [_resolved_budget_snapshot_month(args)],
                    )
                stage_run_dirs["input_refresh_budget"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_budget",
                    runtime_seconds=time.time() - t0,
                    row_counts={"fact_budget_monthly": budget_row_count},
                )
            if not args.skip_shipments_refresh:
                t0 = time.time()
                _run_stage(args, run_id, "input_refresh_shipments", _refresh_shipments, subset_key_count=subset_count)
                scheduled_shipments_count = -1
                unscheduled_shipments_count = -1
                if args.data_source in {"sql", "auto"}:
                    scheduled_shipments_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_shipments_scheduled_monthly WHERE snapshot_month = ?",
                        [_resolved_shipments_snapshot_month(args)],
                    )
                    unscheduled_shipments_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_shipments_unscheduled_snapshot WHERE snapshot_month = ?",
                        [_resolved_shipments_snapshot_month(args)],
                    )
                stage_run_dirs["input_refresh_shipments"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_shipments",
                    runtime_seconds=time.time() - t0,
                    row_counts={
                        "fact_shipments_scheduled_monthly": scheduled_shipments_count,
                        "fact_shipments_unscheduled_snapshot": unscheduled_shipments_count,
                    },
                )
            if not args.skip_forecasts_refresh:
                t0 = time.time()
                _run_stage(args, run_id, "input_refresh_forecasts", _refresh_forecasts, subset_key_count=subset_count)
                forecasts_row_count = -1
                if args.data_source in {"sql", "auto"}:
                    forecasts_row_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_forecast_input_monthly WHERE snapshot_month = ?",
                        [_resolved_forecasts_snapshot_month(args)],
                    )
                stage_run_dirs["input_refresh_forecasts"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_forecasts",
                    runtime_seconds=time.time() - t0,
                    row_counts={"fact_forecast_input_monthly": forecasts_row_count},
                )
            if not args.skip_pipeline_format_check:
                # Confirm the monthly pipeline files really are the "Forecasting <BU>
                # Pipeline" report before the loader reads them. The similar-looking
                # "Sales Ops_Open Pipe" report shares 11 column names but is missing
                # every demand-planning field, and loading it is silently wrong rather
                # than an error. /dpc-phase3 has guarded the X: copies since 2026-08-06.
                _run_stage(args, run_id, "input_pipeline_format", _pipeline_format_screen,
                           subset_key_count=subset_count)
                stage_run_dirs["input_pipeline_format"] = BASE / "outputs" / f"{run_id}_input_pipeline_format"
            if not args.skip_closed_opps_check:
                # The closed-opps files feed the 24-month closed-window features for every
                # training month, so they must be the full history and current through last
                # month. A stale, 15,000-row-capped (formatted/subscription) or mislabeled
                # export loads without error and is silently wrong. Added 2026-10-02.
                # Deliberately NOT tied to --skip-salesforce-refresh: a resume that skips the
                # load must not be the way a stale month slips through.
                _run_stage(args, run_id, "input_closed_opps_freshness", _closed_opps_screen,
                           subset_key_count=subset_count)
                stage_run_dirs["input_closed_opps_freshness"] = (
                    BASE / "outputs" / f"{run_id}_input_closed_opps_freshness"
                )
            if not args.skip_salesforce_refresh:
                t0 = time.time()
                _run_stage(args, run_id, "input_refresh_salesforce", _refresh_salesforce, subset_key_count=subset_count)
                sf_summary_count = -1
                sf_pipeline_count = -1
                sf_closed_count = -1
                if args.data_source in {"sql", "auto"}:
                    sf_summary_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_salesforce_monthly_summary_raw",
                        [],
                    )
                    sf_pipeline_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_salesforce_pipeline_snapshot_raw",
                        [],
                    )
                    sf_closed_count = _query_row_count(
                        args,
                        "SELECT COUNT(*) FROM dbo.fact_salesforce_closed_opportunities_raw",
                        [],
                    )
                stage_run_dirs["input_refresh_salesforce"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_salesforce",
                    runtime_seconds=time.time() - t0,
                    row_counts={
                        "fact_salesforce_monthly_summary_raw": sf_summary_count,
                        "fact_salesforce_pipeline_snapshot_raw": sf_pipeline_count,
                        "fact_salesforce_closed_opportunities_raw": sf_closed_count,
                    },
                )
            else:
                logging.warning("SKIPPING input_refresh_salesforce -- --skip-salesforce-refresh is set")
                stage_run_dirs["input_refresh_salesforce"] = _capture_refresh_stage_metrics(
                    run_id=run_id,
                    stage_name="input_refresh_salesforce",
                    runtime_seconds=0.0,
                    row_counts={
                        "fact_salesforce_monthly_summary_raw": -1,
                        "fact_salesforce_pipeline_snapshot_raw": -1,
                        "fact_salesforce_closed_opportunities_raw": -1,
                        "skipped": True,
                    },
                )

            if (not args.skip_actuals_refresh) and args.data_source in {"sql", "auto"}:
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_actuals",
                    object_name="dbo.fact_actuals_monthly",
                    sql="SELECT COUNT(*) FROM dbo.fact_actuals_monthly",
                    params=[],
                )
            if (not args.skip_budget_refresh) and args.data_source in {"sql", "auto"}:
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_budget",
                    object_name="dbo.fact_budget_monthly",
                    sql="SELECT COUNT(*) FROM dbo.fact_budget_monthly WHERE snapshot_month = ?",
                    params=[_resolved_budget_snapshot_month(args)],
                )
            if (not args.skip_shipments_refresh) and args.data_source in {"sql", "auto"}:
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_shipments",
                    object_name="dbo.fact_shipments_scheduled_monthly",
                    sql="SELECT COUNT(*) FROM dbo.fact_shipments_scheduled_monthly WHERE snapshot_month = ?",
                    params=[_resolved_shipments_snapshot_month(args)],
                )
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_shipments",
                    object_name="dbo.fact_shipments_unscheduled_snapshot",
                    sql="SELECT COUNT(*) FROM dbo.fact_shipments_unscheduled_snapshot WHERE snapshot_month = ?",
                    params=[_resolved_shipments_snapshot_month(args)],
                )
            if (not args.skip_forecasts_refresh) and args.data_source in {"sql", "auto"}:
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_forecasts",
                    object_name="dbo.fact_forecast_input_monthly",
                    sql="SELECT COUNT(*) FROM dbo.fact_forecast_input_monthly WHERE snapshot_month = ?",
                    params=[_resolved_forecasts_snapshot_month(args)],
                )
            if (not args.skip_salesforce_refresh) and args.data_source in {"sql", "auto"}:
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_salesforce",
                    object_name="dbo.fact_salesforce_monthly_summary_raw",
                    sql="SELECT COUNT(*) FROM dbo.fact_salesforce_monthly_summary_raw",
                    params=[],
                )
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_salesforce",
                    object_name="dbo.fact_salesforce_pipeline_snapshot_raw",
                    sql="SELECT COUNT(*) FROM dbo.fact_salesforce_pipeline_snapshot_raw",
                    params=[],
                )
                _assert_contract_rows(
                    args,
                    run_id,
                    stage_name="input_refresh_salesforce",
                    object_name="dbo.fact_salesforce_closed_opportunities_raw",
                    sql="SELECT COUNT(*) FROM dbo.fact_salesforce_closed_opportunities_raw",
                    params=[],
                )

        if not args.skip_coverage_screen and args.data_source in {"sql", "auto"}:
            # Post-load: every active dim_product pair must have landed in the fact
            # tables, otherwise the order selector's groupby silently drops it. Also
            # outside --skip-input-refresh: it checks the tables as they are.
            _run_stage(args, run_id, "input_coverage_sql", _coverage_sql, subset_key_count=subset_count)
            stage_run_dirs["input_coverage_sql"] = BASE / "outputs" / f"{run_id}_input_coverage_sql"

        _run_stage(args, run_id, "order_selector", _stage1, subset_key_count=subset_count)
        _run_stage(args, run_id, "multi_sku_engine", _stage2, subset_key_count=subset_count)
        _run_stage(args, run_id, "run_forecasts", _stage3, subset_key_count=subset_count)
        spike_screened = False
        if not args.skip_spike_screen and args.data_source in {"sql", "auto"}:
            # Watch-list spike screen on the loaded forecast, before anything is
            # published to marketing. Read-only; under --spike-policy hold a flagged
            # run skips the Stats_Model_Forecast.xlsx publish below and waits for a
            # reviewed release.
            _run_stage(args, run_id, "forecast_spike_screen", _spike_screen, subset_key_count=subset_count)
            stage_run_dirs["forecast_spike_screen"] = BASE / "outputs" / f"{run_id}_forecast_spike_screen"
            spike_screened = True
        publishing = args.forecast_target_table == "prod" and not args.skip_upload_csv_export
        if publish_held:
            logging.warning(
                "SKIPPING export_forecast_upload_csv -- the spike screen is holding the publish for review"
            )
        elif publishing and not spike_screened:
            # An unscreened forecast is never published automatically; a person checks
            # it and publishes by hand.
            publish_unscreened = True
            logging.warning(
                "SKIPPING export_forecast_upload_csv -- the spike screen did not run "
                "(--skip-spike-screen or --data-source excel). Check the forecast, then publish with "
                "'python -m scripts.sql.export_forecast_upload_csv'."
            )
        elif publishing:
            _run_stage(
                args,
                run_id,
                "export_forecast_upload_csv",
                _export_upload_csv,
                subset_key_count=subset_count,
            )
        elif args.forecast_target_table != "prod":
            logging.warning(
                "SKIPPING export_forecast_upload_csv -- forecast target table is "
                "'%s', so the upload view has no new rows for this run",
                args.forecast_target_table,
            )
        else:
            logging.warning("SKIPPING export_forecast_upload_csv -- --skip-upload-csv-export is set")
    except Exception as exc:
        stage_error = exc
    stage_rows = []
    for stage_name in [
        "input_refresh_essbase",
        "input_coverage_screen",
        "input_refresh_actuals",
        "input_refresh_fva",
        "input_refresh_budget",
        "input_refresh_shipments",
        "input_refresh_forecasts",
        "input_refresh_salesforce",
        "input_coverage_sql",
        "order_selector",
        "multi_sku_engine",
        "run_forecasts",
    ]:
        run_dir = stage_run_dirs.get(stage_name)
        if run_dir is None:
            continue
        try:
            payload = read_stage_metrics(run_dir)
            stage_rows.append(build_stage_health_row(run_id, payload))
        except Exception as exc:
            print(f"[WARN] Failed to load stage metrics for {stage_name}: {exc}")
    breaches = []
    if args.gate_policy != "off":
        breaches = evaluate_stage_gates(
            stage_rows,
            max_skip_rate=args.max_skip_rate,
            max_runtime_seconds=args.max_stage_runtime_seconds,
            max_missing_sku_pairs=args.max_missing_sku_pairs,
        )
    health_dir = BASE / "outputs" / f"{run_id}_pipeline_health"
    health_json, health_csv = write_pipeline_health(
        output_dir=health_dir,
        run_id=run_id,
        stage_rows=stage_rows,
        breaches=breaches,
        gate_policy=args.gate_policy,
    )
    print(f"Pipeline health summary: {health_json}")
    print(f"Pipeline health stage table: {health_csv}")
    if breaches:
        for breach in breaches:
            print(
                f"[GATE] {breach['stage_name']} {breach['gate_name']}: "
                f"{breach['actual']} (threshold={breach['threshold']})"
            )
        if args.gate_policy == "fail":
            raise RuntimeError("Operational gate failure(s) detected; see health_summary.json")

    if stage_error is not None:
        raise stage_error
    if publish_held:
        # Last thing on screen, so the hold cannot scroll past unnoticed.
        print(_publish_held_banner(run_id))
        print(f"Completed pipeline run_id={run_id} -- PUBLISH HELD for review")
        return spike_screen.EXIT_HELD
    if publish_unscreened:
        print(
            f"Completed pipeline run_id={run_id} -- NOT PUBLISHED: the spike screen did not run. "
            "Check the forecast, then run 'python -m scripts.sql.export_forecast_upload_csv'."
        )
        return 0
    print(f"Completed pipeline run_id={run_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
