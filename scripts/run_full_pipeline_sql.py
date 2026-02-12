import argparse
import subprocess
import sys
from pathlib import Path
from typing import Callable, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.demand_forecast.run_ids import generate_run_id
from src.demand_forecast.sql import connect_sql, parse_sku_pairs_count, record_stage_run
from src.demand_forecast.config import load_sql_defaults


BASE = REPO_ROOT
SQL_DEFAULTS = load_sql_defaults()


def _run(cmd: list[str]) -> None:
    print(">>", " ".join(cmd))
    subprocess.run(cmd, cwd=BASE, check=True)


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Run full 3-stage forecast pipeline and load outputs to SQL with one run_id."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--data-source", choices=["sql", "auto", "excel"], default="sql")
    ap.add_argument("--run-id", default=None, help="Optional explicit run_id. Default generates RUN_YYYYMMDD_HHMMSSZ.")
    ap.add_argument(
        "--sku-pairs",
        default="",
        help='Optional SKU subset for stages 2/3, e.g. "204:D100,224:D100".',
    )
    return ap.parse_args()


def _sql_args(args: argparse.Namespace) -> list[str]:
    out: list[str] = []
    if args.server:
        out += ["--server", args.server]
    if args.database:
        out += ["--database", args.database]
    if args.driver:
        out += ["--driver", args.driver]
    return out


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


def main() -> int:
    args = parse_args()
    run_id = args.run_id or generate_run_id()
    print(f"Pipeline run_id: {run_id}")
    subset_count = parse_sku_pairs_count(args.sku_pairs)

    sql_args = _sql_args(args)

    # Stage 1: order selector (reads SQL/excel based on --data-source, outputs workbook).
    def _stage1() -> None:
        cmd_order = [
            sys.executable,
            "scripts/run_order_selector.py",
            "--data-source",
            args.data_source,
            "--write-mode",
            "db",
            *sql_args,
        ]
        if args.sku_pairs:
            cmd_order += ["--sku-pairs", args.sku_pairs]
        _run(cmd_order)
        _run(
            [sys.executable, "scripts/load_order_summary_only_to_sql.py", "--run-id", run_id, *sql_args]
        )
    _run_stage(args, run_id, "order_selector", _stage1, subset_key_count=subset_count)

    # Stage 2: multi-SKU engine.
    def _stage2() -> None:
        cmd_multi = [
            sys.executable,
            "scripts/run_multi_sku_engine.py",
            "--data-source",
            args.data_source,
            "--model-run-id",
            run_id,
            "--write-mode",
            "db",
            *sql_args,
        ]
        if args.sku_pairs:
            cmd_multi += ["--sku-pairs", args.sku_pairs]
        _run(cmd_multi)
        _run(
            [sys.executable, "scripts/load_multi_sku_only_to_sql.py", "--model-run-id", run_id, *sql_args]
        )
    _run_stage(args, run_id, "multi_sku_engine", _stage2, subset_key_count=subset_count)

    # Stage 3: forecasts.
    def _stage3() -> None:
        cmd_fc = [
            sys.executable,
            "scripts/run_forecasts.py",
            "--data-source",
            args.data_source,
            "--model-run-id",
            run_id,
            "--write-mode",
            "db",
            *sql_args,
        ]
        if args.sku_pairs:
            cmd_fc += ["--sku-pairs", args.sku_pairs]
        _run(cmd_fc)

        stats_file = _latest_stats_workbook()
        _run(
            [
                sys.executable,
                "scripts/load_forecast_only_to_sql.py",
                "--run-id",
                run_id,
                "--forecast-file",
                str(stats_file),
                *sql_args,
            ]
        )
    _run_stage(args, run_id, "run_forecasts", _stage3, subset_key_count=subset_count)

    print(f"Completed pipeline run_id={run_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
