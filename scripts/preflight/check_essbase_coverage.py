"""Essbase coverage pre-screen CLI.

Screens the saved Smart View grids (and, post-load, the fact tables) against the
expected product roster and prints the DPC-compatible ``==== TOTAL ==== `` line
plus ``[GATE] essbase_coverage ...`` lines. Exit 0 = no failing check, 1 = at
least one failing check (under ``--policy fail``), 2 = config / IO / SQL error.

Run from the repo root::

    python -m scripts.preflight.check_essbase_coverage                 # v4 pre-load screen
    python -m scripts.preflight.check_essbase_coverage --phase post_load --snapshot-month 2026-09
    python -m scripts.preflight.check_essbase_coverage --config <other.yaml> --tag report_side

This tool never writes into a workbook; ``remediation.md`` tells a human what to add.
"""

from __future__ import annotations

import argparse
import csv
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast import essbase_coverage as cov  # noqa: E402
from src.demand_forecast.observability import write_stage_metrics  # noqa: E402

DEFAULT_CONFIG = BASE / "config" / "essbase_coverage.yaml"


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Essbase coverage pre-screen (read-only).")
    p.add_argument("--config", default=str(DEFAULT_CONFIG), help="Coverage config YAML.")
    p.add_argument("--base-dir", default=None, help="Root that relative workbook/catalog paths in the config resolve against (default: this repo). Point at the prod repo to screen its workbooks with this checker.")
    p.add_argument("--allowlist", default=None, help="Override the allowlist CSV path from the config.")
    p.add_argument("--env", choices=["prod", "dev"], default="prod", help="Substitutes {env_suffix} ('' | '_dev') in config paths so dev dashboards screen their own workbooks.")
    p.add_argument("--path-var", action="append", default=[], metavar="KEY=VALUE", help="Extra {placeholder} substitutions for config paths (repeatable).")
    p.add_argument("--target", action="append", default=[], help="Target key to screen (repeatable). Default: targets with default: true.")
    p.add_argument("--tag", action="append", default=[], help="Screen every target carrying this tag (repeatable).")
    p.add_argument("--phase", choices=["pre_load", "post_load", "all"], default="pre_load")
    p.add_argument("--as-of", default=None, help="YYYY-MM-DD; defaults to today (local).")
    p.add_argument("--policy", choices=["warn", "fail"], default=None, help="Override policy_default from the config.")
    p.add_argument("--run-id", default=None)
    p.add_argument("--output-dir", default=None, help="Defaults to outputs/<run_id>_essbase_coverage.")
    p.add_argument("--snapshot-month", default=None, help="YYYY-MM default for post-load snapshot tables and prior_snapshot rosters (defaults to the current month).")
    p.add_argument("--budget-snapshot-month", default=None, help="YYYY-MM for tables with params_from: budget_snapshot_month (falls back to --snapshot-month).")
    p.add_argument("--forecasts-snapshot-month", default=None, help="YYYY-MM for tables with params_from: forecasts_snapshot_month (falls back to --snapshot-month).")
    p.add_argument("--shipments-snapshot-month", default=None, help="YYYY-MM for tables with params_from: shipments_snapshot_month (falls back to --snapshot-month).")
    p.add_argument("--server", default=None)
    p.add_argument("--database", default=None)
    p.add_argument("--driver", default=None)
    p.add_argument("--json-only", action="store_true", help="Print only the JSON report (still writes files).")
    p.add_argument("--list-targets", action="store_true")
    return p.parse_args(argv)


def _as_of(value: Optional[str]) -> date:
    if not value:
        return date.today()
    return datetime.strptime(value, "%Y-%m-%d").date()


def _run_id(value: Optional[str]) -> str:
    return value or datetime.now().strftime("COV_%Y%m%d_%H%M%S")


def _lock_file(workbook: Path) -> Optional[Path]:
    lock = workbook.parent / f"~${workbook.name}"
    return lock if lock.exists() else None


def _read_with_retry(target: cov.CoverageTarget, attempts: int = 3, delay: float = 5.0):
    last: Optional[Exception] = None
    for i in range(attempts):
        try:
            return cov.read_target_frame(target)
        except PermissionError as exc:  # workbook open elsewhere / OneDrive sync
            last = exc
            if i < attempts - 1:
                time.sleep(delay)
    assert last is not None
    raise last


def _select_targets(cfg: cov.CoverageConfig, args: argparse.Namespace) -> list[cov.CoverageTarget]:
    chosen = []
    keys = set(args.target)
    tags = set(args.tag)
    for t in cfg.targets:
        if keys or tags:
            if t.key in keys or (tags and tags & set(t.tags)):
                chosen.append(t)
        elif t.default:
            chosen.append(t)
    unknown = keys - {t.key for t in cfg.targets}
    if unknown:
        raise SystemExit(f"Unknown --target(s): {sorted(unknown)}. Known: {[t.key for t in cfg.targets]}")
    if args.phase != "all":
        chosen = [t for t in chosen if t.phase == args.phase]
    return chosen


class _Rosters:
    """Lazy, cached roster/resolver factory so the catalog is read once."""

    def __init__(self, cfg: cov.CoverageConfig, args: argparse.Namespace):
        self.cfg = cfg
        self.args = args
        self._catalog: dict[Path, cov.Roster] = {}
        self._maps: dict[Path, Any] = {}
        self._conn = None

    def conn(self):
        if self._conn is None:
            from src.demand_forecast.sql import connect

            self._conn = connect(self.args.server, self.args.database, self.args.driver)
        return self._conn

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:  # noqa: BLE001
                pass

    def catalog_roster(self, path: Path, discontinued: Optional[Path]) -> cov.Roster:
        if path not in self._catalog:
            self._catalog[path] = cov.roster_from_catalog(path, discontinued)
        return self._catalog[path]

    def catalog_maps(self, path: Path):
        if path not in self._maps:
            self._maps[path] = cov.build_catalog_maps_compat(path)
        return self._maps[path]

    def for_target(self, t: cov.CoverageTarget) -> tuple[cov.Roster, cov.ResolverFn]:
        r = t.roster
        if r.source == "catalog":
            if not r.path:
                raise ValueError(f"target {t.key}: catalog roster needs roster_defaults.catalog or roster.path")
            roster = self.catalog_roster(Path(r.path), r.discontinued)
            resolver = cov.catalog_resolver(self.catalog_maps(Path(r.path))) if r.match == "catalog" else cov.token_resolver(roster)
        elif r.source == "dim_product":
            roster = cov.roster_from_dim_product(self.conn(), r.discontinued)
            resolver = cov.catalog_resolver(self.catalog_maps(Path(r.path))) if (r.match == "catalog" and r.path) else cov.token_resolver(roster)
        elif r.source == "constant":
            roster = cov.roster_constant(r.members, bu=r.bu or t.bu_default)
            resolver = cov.token_resolver(roster)
        elif r.source == "prior_snapshot":
            if not r.table:
                raise ValueError(f"target {t.key}: prior_snapshot roster needs roster.table")
            prior = _prior_month(self.args.snapshot_month)
            roster = cov.roster_prior_snapshot(self.conn(), r.table, product_col=r.product_col, bu_col=r.bu_col, snapshot_col=r.snapshot_col, snapshot_month=prior, segment_col=r.segment_col)
            resolver = cov.token_resolver(roster)
        else:
            raise ValueError(f"target {t.key}: unknown roster source {r.source!r}")
        return roster, resolver


def _prior_month(snapshot_month: Optional[str]) -> str:
    base = datetime.strptime(snapshot_month, "%Y-%m") if snapshot_month else datetime.now()
    year, month = (base.year, base.month - 1) if base.month > 1 else (base.year - 1, 12)
    return f"{year:04d}-{month:02d}-01"


def _snapshot_param(snapshot_month: Optional[str]) -> Optional[str]:
    if not snapshot_month:
        now = datetime.now()
        return f"{now.year:04d}-{now.month:02d}-01"
    parsed = datetime.strptime(snapshot_month, "%Y-%m")
    return f"{parsed.year:04d}-{parsed.month:02d}-01"


def run(args: argparse.Namespace) -> cov.CoverageReport:
    path_vars = {"env_suffix": "_dev" if args.env == "dev" else ""}
    for item in args.path_var:
        if "=" not in item:
            raise ValueError(f"--path-var expects KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        path_vars[k.strip()] = v
    cfg = cov.load_coverage_config(Path(args.config), base_dir=Path(args.base_dir) if args.base_dir else None, path_vars=path_vars)
    policy = args.policy or cfg.policy_default
    as_of = _as_of(args.as_of)
    run_id = _run_id(args.run_id)
    allow_path = Path(args.allowlist) if args.allowlist else cfg.allowlist
    rules = cov.load_allowlist(allow_path)  # strict: a configured-but-missing or malformed file raises -> exit 2
    report = cov.CoverageReport(
        run_id=run_id, as_of=as_of, policy=policy, last_complete_month=cov.last_complete_month(as_of),
        config_path=str(cfg.source_path), allowlist_path=str(allow_path) if allow_path else None,
    )
    targets = _select_targets(cfg, args)
    if not targets:
        raise ValueError(
            f"no targets selected for phase={args.phase} (target={args.target or '-'}, tag={args.tag or '-'}); "
            f"known: {[(t.key, t.phase, list(t.tags)) for t in cfg.targets]}"
        )
    snapshot_months = {
        k: _snapshot_param(v) for k, v in (("budget", args.budget_snapshot_month), ("forecasts", args.forecasts_snapshot_month), ("shipments", args.shipments_snapshot_month)) if v
    }
    rosters = _Rosters(cfg, args)
    try:
        for t in targets:
            ctx = cov.build_context(as_of, t.fy_rule, month_close_grace_days=cfg.month_close_grace_days,
                                    snapshot_month=_snapshot_param(args.snapshot_month), snapshot_months=snapshot_months)
            tinfo: dict[str, Any] = {"key": t.key, "layout": t.layout, "workbook": str(t.workbook) if t.workbook else None, "phase": t.phase, "required_fys": ctx.required_fys}
            try:
                roster, resolver = rosters.for_target(t)
                if not report.roster_info or t.roster.source == "catalog":
                    report.roster_info = {"source": roster.source, "active_pairs": len(roster.entries), "archived_pairs": roster.archived_pairs, "discontinued_excluded": roster.discontinued_excluded}
                if t.layout == "sql":
                    results = cov.run_sql_roster_coverage(rosters.conn(), roster, t, ctx)
                else:
                    assert t.workbook is not None
                    if not t.workbook.exists():
                        if not t.required:
                            report.results.append(cov.CheckResult(target=t.key, check="read", severity="warn", status="skip", message=f"workbook missing: {t.workbook}"))
                            report.targets.append(tinfo)
                            continue
                        raise FileNotFoundError(f"workbook not found: {t.workbook}")
                    lock = _lock_file(t.workbook)
                    if lock:
                        raise PermissionError(f"workbook is open in Excel (lock file {lock.name}); close it and rerun")
                    tinfo["mtime_utc"] = datetime.fromtimestamp(t.workbook.stat().st_mtime, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    frame, sheet_infos = _read_with_retry(t)
                    frame = cov.resolve_members(frame, resolver)
                    tinfo["sheets"] = sheet_infos
                    tinfo["rows"] = int(len(frame))
                    results = cov.run_workbook_checks(frame, roster, t, ctx)
                for r in results:
                    r.findings, r.suppressed = cov.apply_allowlist(r.findings, rules, as_of)
                    if not r.findings and r.status in {"warn", "fail"}:
                        r.status = "pass"
                        r.message = (r.message + "; " if r.message else "") + f"{len(r.suppressed)} finding(s) suppressed by allowlist"
                report.results.extend(results)
            except Exception as exc:  # noqa: BLE001 - one broken target must not hide the others
                report.errors.append(f"{t.key}: {type(exc).__name__}: {exc}")
                report.results.append(cov.CheckResult(target=t.key, check="read", severity="fail", status="fail", message=f"{type(exc).__name__}: {exc}"))
            report.targets.append(tinfo)
    finally:
        rosters.close()
    expired = cov.expired_allowlist_result(rules, as_of)
    if expired:
        report.results.append(expired)
    cov.apply_policy(report.results, policy)
    return report


def write_outputs(report: cov.CoverageReport, output_dir: Path, stage_name: str) -> dict[str, str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    report_path = output_dir / "coverage_report.json"
    report_path.write_text(report.to_json(), encoding="utf-8")
    csv_path = output_dir / "coverage_findings.csv"
    rows = report.findings_rows()
    fieldnames = ["status", "check", "target", "sheet", "group_key", "bu", "member", "fy", "month", "excel_rows", "value", "detail", "suppressed_by"]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)
    rem_path = output_dir / "remediation.md"
    rem_path.write_text(report.remediation_markdown(), encoding="utf-8")
    artifacts = {"coverage_report": str(report_path), "coverage_findings": str(csv_path), "remediation": str(rem_path)}
    write_stage_metrics(run_dir=output_dir, stage_name=stage_name, runtime_seconds=0.0, metrics=report.metrics(), artifacts=artifacts)
    artifacts["stage_metrics"] = str(output_dir / "stage_metrics.json")
    return artifacts


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    if args.list_targets:
        cfg = cov.load_coverage_config(Path(args.config), path_vars={"env_suffix": "_dev" if args.env == "dev" else ""})
        for t in cfg.targets:
            print(f"{t.key:24} layout={t.layout:20} phase={t.phase:9} default={t.default!s:5} tags={','.join(t.tags)}  {t.workbook or ''}")
        return 0
    t0 = time.time()
    try:
        report = run(args)
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR: {type(exc).__name__}: {exc}")
        print("==== TOTAL: 0/1 passed; 1 failed ====")
        return 2
    if not report.executed() and not report.errors:
        print("ERROR: no checks executed (no target selected or every target skipped)")
        print("==== TOTAL: 0/1 passed; 1 failed ====")
        return 2
    stage_name = "input_coverage_sql" if args.phase == "post_load" else "input_coverage_screen"
    out_dir = Path(args.output_dir) if args.output_dir else BASE / "outputs" / f"{report.run_id}_essbase_coverage"
    artifacts = write_outputs(report, out_dir, stage_name)
    # patch runtime into stage_metrics (write_outputs wrote 0.0 before we knew it)
    write_stage_metrics(run_dir=out_dir, stage_name=stage_name, runtime_seconds=time.time() - t0, metrics=report.metrics(), artifacts=artifacts)
    if args.json_only:
        # pure JSON on stdout (machine-readable); the TOTAL line goes to stderr
        print(report.to_json())
        print(report.total_line(), file=sys.stderr)
        return report.exit_code
    print(report.render_table())
    print(f"report: {artifacts['coverage_report']}")
    print(f"remediation: {artifacts['remediation']}")
    for line in report.gate_lines():
        print(line)
    print(report.total_line())
    return report.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
