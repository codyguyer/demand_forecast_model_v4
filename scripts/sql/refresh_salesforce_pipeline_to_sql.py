import argparse
import json
import logging
import re
import subprocess
import sys
import time
import uuid
import zipfile
from pathlib import Path
from typing import Optional

import pandas as pd

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.pipeline_zero_line import add_policy_argument as add_zero_line_policy_argument
from src.demand_forecast.pipeline_zero_line import resolve_policy as resolve_zero_line_policy
from src.demand_forecast.runtime_paths import resolve_input_file
from src.demand_forecast.salesforce_stage_totals import build_stage_4_7_monthly_totals
from src.demand_forecast.sql import connect

BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()
DEFAULT_PIPELINE_ROOT = BASE / "data" / "raw" / "salesforce"
DEFAULT_LEGACY_PIPELINE_ROOT = BASE / "salesforce_data"
DEFAULT_MERGE_SCRIPT = BASE / "scripts" / "salesforce" / "merge_pipeline.py"
DEFAULT_CLOSED_COMBINE_SCRIPT = BASE / "scripts" / "salesforce" / "combine_closed_opportunities.py"
DEFAULT_SUMMARY_SCRIPT = BASE / "scripts" / "salesforce" / "build_pipeline_report.py"
DEFAULT_SUMMARY_FILE = BASE / "data" / "processed" / "salesforce" / "Salesforce Pipeline Monthly Summary.xlsx"
DEFAULT_REFERENCE_FILE = BASE / "data" / "raw" / "sf_product_reference_key.csv"
DEFAULT_CLOSED_OPPS_FILE = BASE / "data" / "raw" / "salesforce" / "closed_opportunities_allBUs.xlsx"
DEFAULT_CLOSED_OPPS_DIR = BASE / "data" / "raw" / "salesforce" / "Closed Opportunities"
DEFAULT_MERGED_GLOB = "Merged Salesforce Pipeline *.xlsx"
LOGGER = logging.getLogger(__name__)
CANONICAL_RENAMES = [
    (re.compile(r"folding kennels", flags=re.IGNORECASE), "Space Savers"),
    (re.compile(r"artisan casework", flags=re.IGNORECASE), "Artizan Casework"),
]


def s(v):
    if pd.isna(v):
        return None
    t = str(v).strip()
    if not t:
        return None
    for pattern, replacement in CANONICAL_RENAMES:
        if pattern.search(t):
            return replacement
    return t


def _read_excel_with_retries(path: Path, retries: int = 3, sleep_seconds: float = 1.0) -> pd.DataFrame:
    last_exc = None
    for attempt in range(1, retries + 1):
        try:
            return pd.read_excel(path, sheet_name=0)
        except (zipfile.BadZipFile, PermissionError, OSError) as exc:
            last_exc = exc
            if attempt == retries:
                break
            time.sleep(sleep_seconds * attempt)
    if last_exc is not None:
        raise last_exc
    raise RuntimeError(f"Failed to read Excel file: {path}")


def d(v, month=False):
    x = pd.to_datetime(v, errors="coerce")
    if pd.isna(x):
        return None
    if month:
        x = x.to_period("M").to_timestamp()
    return x.date()


def _canonicalize_payload_obj(obj):
    if isinstance(obj, dict):
        return {k: _canonicalize_payload_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_canonicalize_payload_obj(v) for v in obj]
    if isinstance(obj, str):
        for pattern, replacement in CANONICAL_RENAMES:
            if pattern.search(obj):
                return replacement
        return obj
    return obj


def many(cur, sql, rows):
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def table_exists(cur, table_name):
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
        table_name,
    )
    return cur.fetchone() is not None


def assert_required_tables(cur):
    required = [
        "etl_load_audit",
        "fact_salesforce_monthly_summary_raw",
        "fact_salesforce_pipeline_snapshot_raw",
        "fact_sf_product_reference_raw",
        "fact_salesforce_closed_opportunities_raw",
        "fact_salesforce_monthly_totals_stage_4_7",
    ]
    missing = [t for t in required if not table_exists(cur, t)]
    if missing:
        raise RuntimeError(
            "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
            + "\n".join(f"- dbo.{x}" for x in missing)
        )


def replace_raw(cur, table, source_file, rows, sql):
    cur.execute(f"DELETE FROM dbo.{table} WHERE source_file=?", source_file)
    many(cur, sql, rows)


BU_FOLDER_CONFIG = {
    "Dental": {
        "folders": ["Dental Open Pipeline History", "Dental"],
        "pattern": "*Dental Pipeline.xlsx",
    },
    "Medical": {
        "folders": ["Medical Open Pipeline History", "Medical"],
        "pattern": "*Medical Pipeline.xlsx",
    },
    "Vet": {
        "folders": ["Vet Open Pipeline History", "Vet"],
        "pattern": "*Pipeline.xlsx",
    },
}


def resolve_bu_folder(root: Path, folder_candidates: list[str]) -> Optional[Path]:
    for folder_name in folder_candidates:
        folder = root / folder_name
        if folder.exists():
            return folder
    return None


def discover_bu_inputs(root: Path):
    patterns = {
        "Dental": BU_FOLDER_CONFIG["Dental"]["pattern"],
        "Medical": BU_FOLDER_CONFIG["Medical"]["pattern"],
        "Vet": BU_FOLDER_CONFIG["Vet"]["pattern"],
    }
    files = []
    for bu, pattern in patterns.items():
        candidates = BU_FOLDER_CONFIG[bu]["folders"]
        folder = resolve_bu_folder(root, candidates)
        if folder is None:
            continue
        if folder.name != candidates[0]:
            LOGGER.warning(
                "Using legacy BU folder '%s' for %s. Rename to '%s' to align with the new layout.",
                folder.name,
                bu,
                candidates[0],
            )
        for fp in sorted(folder.glob(pattern)):
            if fp.is_file():
                files.append((bu, fp))
    return files


def run_script(script_path: Path, args):
    module_cmd = None
    try:
        rel = script_path.resolve().relative_to(BASE.resolve())
        if rel.suffix == ".py":
            module_name = ".".join(rel.with_suffix("").parts)
            module_cmd = [sys.executable, "-m", module_name, *args]
    except Exception:
        module_cmd = None

    cmd = module_cmd or [sys.executable, str(script_path), *args]
    subprocess.run(cmd, check=True, cwd=str(BASE))


def load_salesforce_rows(summary_file: Path, merged_files, reference_file: Path, closed_opps_file: Path):
    summary_df = _read_excel_with_retries(summary_file)
    ref_df = pd.read_csv(reference_file)
    closed_df = _read_excel_with_retries(closed_opps_file) if closed_opps_file.exists() else pd.DataFrame()

    pipeline_by_file = {}
    for fp in merged_files:
        pipeline_by_file[fp] = _read_excel_with_retries(fp)

    return summary_df, pipeline_by_file, ref_df, closed_df


def build_monthly_rows(summary_df: pd.DataFrame, source_file: str, batch_id: uuid.UUID):
    rows = []
    for ix, r in summary_df.iterrows():
        payload = _canonicalize_payload_obj({k: (None if pd.isna(v) else v) for k, v in r.items()})
        rows.append(
            (
                source_file,
                int(ix) + 2,
                d(r.get("Month"), month=True),
                s(r.get("group_key")),
                s(r.get("BU")),
                json.dumps(payload, default=str),
                str(batch_id),
            )
        )
    return rows


def build_pipeline_rows(df: pd.DataFrame, source_file: str, batch_id: uuid.UUID):
    rows = []
    for ix, r in df.iterrows():
        payload = _canonicalize_payload_obj({k: (None if pd.isna(v) else v) for k, v in r.items()})
        rows.append(
            (
                source_file,
                int(ix) + 2,
                d(r.get("Month"), month=True),
                s(r.get("Product Code")),
                s(r.get("Business Unit")),
                json.dumps(payload, default=str),
                str(batch_id),
            )
        )
    return rows


def build_reference_rows(ref_df: pd.DataFrame, source_file: str, batch_id: uuid.UUID):
    rows = []
    for ix, r in ref_df.iterrows():
        rows.append(
            (
                source_file,
                int(ix) + 2,
                s(r.get("business_unit_code")),
                s(r.get("salesforce_product_name")),
                s(r.get("group_key")),
                s(r.get("Units")),
                str(batch_id),
            )
        )
    return rows


def build_closed_rows(closed_df: pd.DataFrame, source_file: str, batch_id: uuid.UUID):
    rows = []
    for ix, r in closed_df.iterrows():
        payload = _canonicalize_payload_obj({k: (None if pd.isna(v) else v) for k, v in r.items()})
        rows.append(
            (
                source_file,
                int(ix) + 2,
                d(r.get("Close Date"), month=True),
                s(r.get("Opportunity ID")) if "Opportunity ID" in closed_df.columns else None,
                s(r.get("Product Code")),
                s(r.get("Business Unit")),
                json.dumps(payload, default=str),
                str(batch_id),
            )
        )
    return rows


def build_stage_4_7_total_rows(
    pipeline_by_file, ref_df: pd.DataFrame, batch_id: uuid.UUID, zero_line_policy: Optional[str] = None
):
    pipeline_df = pd.concat([df.copy() for df in pipeline_by_file.values()], ignore_index=True) if pipeline_by_file else pd.DataFrame()
    totals_df = build_stage_4_7_monthly_totals(
        pipeline_df, ref_df, normalize_value=s, zero_line_policy=zero_line_policy
    )
    rows = []
    for _, r in totals_df.iterrows():
        rows.append(
            (
                d(r.get("month_value"), month=True),
                s(r.get("group_key")),
                s(r.get("bu_code")),
                float(r.get("sum_quantity", 0) or 0),
                float(r.get("sum_total_price", 0) or 0),
                float(r.get("sum_factored_revenue", 0) or 0),
                float(r.get("sum_factored_quantity", 0) or 0),
                str(batch_id),
            )
        )
    return rows


def parse_args():
    ap = argparse.ArgumentParser(
        description="Refresh Salesforce BU pipeline files, rebuild merged summaries, and load Salesforce raw tables to SQL Server."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--pipeline-root", default=str(DEFAULT_PIPELINE_ROOT))
    ap.add_argument("--merge-script", default=str(DEFAULT_MERGE_SCRIPT))
    ap.add_argument("--combine-closed-opps-script", default=str(DEFAULT_CLOSED_COMBINE_SCRIPT))
    ap.add_argument("--summary-script", default=str(DEFAULT_SUMMARY_SCRIPT))
    ap.add_argument("--summary-file", default=str(DEFAULT_SUMMARY_FILE))
    ap.add_argument("--reference-file", default=str(DEFAULT_REFERENCE_FILE))
    ap.add_argument("--closed-opps-dir", default=str(DEFAULT_CLOSED_OPPS_DIR))
    ap.add_argument("--closed-opps-file", default=str(DEFAULT_CLOSED_OPPS_FILE))
    ap.add_argument("--skip-merge", action="store_true")
    ap.add_argument("--skip-closed-opps-combine", action="store_true")
    ap.add_argument("--skip-summary", action="store_true")
    ap.add_argument(
        "--merge-years",
        nargs="+",
        type=int,
        default=None,
        help="Optional list of 4-digit years to merge only (example: --merge-years 2026).",
    )
    ap.add_argument(
        "--require-period",
        default="current",
        help="Cycle month (YYMM, or 'current' = this month) every BU's 'YYMM <BU> Pipeline.xlsx' "
             "must exist for before anything loads. Replays pass the month of their as-of date.",
    )
    ap.add_argument(
        "--pipeline-freshness-policy",
        choices=["fail", "warn", "off"],
        default="fail",
        help="fail (default) stops before loading when a BU lacks --require-period's export; "
             "warn reports and loads anyway; off skips the check. Added 2026-11-02 after "
             "2610/2611 went unfiled for every BU and every loader path accepted it.",
    )
    add_zero_line_policy_argument(ap)
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def pipeline_freshness_gate(pipeline_root: Path, require_period: str, policy: str) -> int:
    """Every path that loads Salesforce pipeline data (/v4-full, /v4-inputs, the planning-sheet
    and sterilizer refreshes, manual runs) goes through this loader, so the freshness rule lives
    here rather than in each caller. Returns 1 when the load must stop."""
    if policy == "off":
        print("[GATE] pipeline_export_freshness SKIPPED (--pipeline-freshness-policy off)")
        return 0
    from scripts.preflight import check_pipeline_export_format as pef_check

    period = pef_check.resolve_period(require_period)
    missing = pef_check.missing_for_period(pipeline_root, sorted(pef_check.BU_FOLDERS), period)
    lines, code = pef_check.freshness_report(missing, period, policy)
    for line in lines:
        print(line)
    return code


def main():
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = parse_args()
    pipeline_root = Path(args.pipeline_root).resolve()
    if not pipeline_root.exists() and DEFAULT_LEGACY_PIPELINE_ROOT.exists():
        pipeline_root = DEFAULT_LEGACY_PIPELINE_ROOT
    merge_script = Path(args.merge_script).resolve()
    combine_script = Path(args.combine_closed_opps_script).resolve()
    summary_script = Path(args.summary_script).resolve()
    summary_file = Path(args.summary_file).resolve()
    summary_file.parent.mkdir(parents=True, exist_ok=True)
    closed_opps_dir = Path(args.closed_opps_dir).resolve()
    closed_opps_file = Path(args.closed_opps_file).resolve()
    reference_file_arg = Path(args.reference_file)
    if reference_file_arg.is_absolute():
        reference_file = reference_file_arg.resolve()
    else:
        candidate = (BASE / reference_file_arg).resolve()
        if candidate.exists():
            reference_file = candidate
        else:
            reference_file = resolve_input_file(reference_file_arg.name)

    if not pipeline_root.exists():
        raise FileNotFoundError(f"Pipeline root folder not found: {pipeline_root}")
    if not reference_file.exists():
        raise FileNotFoundError(f"Reference file not found: {reference_file}")

    if pipeline_freshness_gate(
        pipeline_root,
        getattr(args, "require_period", "current"),
        getattr(args, "pipeline_freshness_policy", "fail"),
    ):
        print("SALESFORCE LOAD STOPPED -- nothing was merged or loaded. File the missing "
              "month(s) above, then rerun.", file=sys.stderr)
        raise SystemExit(1)

    bu_inputs = discover_bu_inputs(pipeline_root)
    merged_files_before = sorted(pipeline_root.glob(DEFAULT_MERGED_GLOB))

    merged_performed = False
    if not args.skip_merge:
        if bu_inputs:
            if not merge_script.exists():
                raise FileNotFoundError(f"Merge script not found: {merge_script}")
            merge_cmd = ["--root", str(pipeline_root), "--output-dir", str(pipeline_root)]
            if args.merge_years:
                merge_cmd += ["--years", *[str(y) for y in args.merge_years]]
            run_script(merge_script, merge_cmd)
            merged_performed = True
        elif not merged_files_before:
            raise RuntimeError(
                "No BU input files found under renamed BU history folders (or legacy Dental/Medical/Vet) and no pre-existing merged pipeline files found."
            )

    closed_opps_combined = False
    if not args.skip_closed_opps_combine:
        if not combine_script.exists():
            raise FileNotFoundError(f"Closed opportunities combine script not found: {combine_script}")
        run_script(
            combine_script,
            [
                "--input-dir",
                str(closed_opps_dir),
                "--output-file",
                str(closed_opps_file),
                "--strict",
            ],
        )
        closed_opps_combined = True

    if not closed_opps_file.exists():
        raise FileNotFoundError(f"Closed opportunities file not found: {closed_opps_file}")

    closed_opps_combined_rowcount = len(_read_excel_with_retries(closed_opps_file))

    if not args.skip_summary:
        if not summary_script.exists():
            raise FileNotFoundError(f"Summary script not found: {summary_script}")
        run_script(
            summary_script,
            [
                "--root",
                str(pipeline_root),
                "--output",
                str(summary_file),
                "--reference",
                str(reference_file),
                "--closed-opps",
                str(closed_opps_file),
                "--data-source",
                "excel",
                "--pipeline-zero-line-policy",
                resolve_zero_line_policy(args.pipeline_zero_line_policy),
            ],
        )

    merged_files = sorted(pipeline_root.glob(DEFAULT_MERGED_GLOB))
    if not merged_files:
        raise RuntimeError(f"No merged pipeline files found at {pipeline_root} matching '{DEFAULT_MERGED_GLOB}'.")
    if not summary_file.exists():
        raise FileNotFoundError(f"Monthly summary file not found: {summary_file}")

    summary_df, pipeline_by_file, ref_df, closed_df = load_salesforce_rows(
        summary_file,
        merged_files,
        reference_file,
        closed_opps_file,
    )

    monthly_rowcount = len(summary_df)
    pipeline_rowcounts_by_file = {fp.name: len(df) for fp, df in pipeline_by_file.items()}
    pipeline_rowcount_total = sum(pipeline_rowcounts_by_file.values())
    reference_rowcount = len(ref_df)
    closed_rowcount = len(closed_df)

    resolved = {
        "pipeline_root": str(pipeline_root),
        "summary_file": str(summary_file),
        "reference_file": str(reference_file),
        "closed_opps_dir": str(closed_opps_dir),
        "closed_opps_file": str(closed_opps_file),
        "closed_opps_combined": closed_opps_combined,
        "merged_files": [fp.name for fp in merged_files],
        "merged_from_bu_inputs": merged_performed,
        "merge_years": args.merge_years,
        "bu_inputs_found": [str(fp) for _, fp in bu_inputs],
        "rowcounts": {
            "monthly_summary": monthly_rowcount,
            "pipeline_total": pipeline_rowcount_total,
            "pipeline_by_file": pipeline_rowcounts_by_file,
            "sf_reference": reference_rowcount,
            "closed_opportunities_combined_file": closed_opps_combined_rowcount,
            "closed_opportunities": closed_rowcount,
        },
    }

    if args.dry_run:
        print("Dry run succeeded.\n" + json.dumps(resolved, indent=2))
        return

    if not args.server:
        raise ValueError("--server is required for non-dry run")

    batch_id = uuid.uuid4()
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        assert_required_tables(cur)

        manifest_payload = dict(resolved)
        manifest_payload["load_scope"] = "salesforce_pipeline_only"

        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            str(batch_id),
            json.dumps(manifest_payload),
            "salesforce_pipeline_only",
        )

        monthly_rows = build_monthly_rows(summary_df, summary_file.name, batch_id)
        replace_raw(
            cur,
            "fact_salesforce_monthly_summary_raw",
            summary_file.name,
            build_monthly_rows(summary_df, summary_file.name, batch_id),
            "INSERT INTO dbo.fact_salesforce_monthly_summary_raw (source_file,source_row_number,month_value,group_key,bu_code,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?)",
        )

        pipeline_total = 0
        for fp, df in pipeline_by_file.items():
            pipeline_rows = build_pipeline_rows(df, fp.name, batch_id)
            replace_raw(
                cur,
                "fact_salesforce_pipeline_snapshot_raw",
                fp.name,
                pipeline_rows,
                "INSERT INTO dbo.fact_salesforce_pipeline_snapshot_raw (source_file,source_row_number,month_value,product_code,business_unit,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?)",
            )
            pipeline_total += len(pipeline_rows)

        reference_rows = build_reference_rows(ref_df, reference_file.name, batch_id)
        replace_raw(
            cur,
            "fact_sf_product_reference_raw",
            reference_file.name,
            reference_rows,
            "INSERT INTO dbo.fact_sf_product_reference_raw (source_file,source_row_number,business_unit_code,salesforce_product_name,group_key,units,load_batch_id) VALUES (?,?,?,?,?,?,?)",
        )

        stage_4_7_rows = build_stage_4_7_total_rows(
            pipeline_by_file, ref_df, batch_id, zero_line_policy=args.pipeline_zero_line_policy
        )
        cur.execute("DELETE FROM dbo.fact_salesforce_monthly_totals_stage_4_7")
        many(
            cur,
            "INSERT INTO dbo.fact_salesforce_monthly_totals_stage_4_7 (month_value,group_key,bu_code,sum_quantity,sum_total_price,sum_factored_revenue,sum_factored_quantity,load_batch_id) VALUES (?,?,?,?,?,?,?,?)",
            stage_4_7_rows,
        )

        closed_rows = build_closed_rows(closed_df, closed_opps_file.name, batch_id)
        replace_raw(
            cur,
            "fact_salesforce_closed_opportunities_raw",
            closed_opps_file.name,
            closed_rows,
            "INSERT INTO dbo.fact_salesforce_closed_opportunities_raw (source_file,source_row_number,close_month,opportunity_id,product_code,business_unit,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?,?)",
        )

        result = {
            "load_scope": "salesforce_pipeline_only",
            "monthly_summary_rows": monthly_rowcount,
            "pipeline_rows": pipeline_total,
            "reference_rows": len(reference_rows),
            "stage_4_7_monthly_totals_rows": len(stage_4_7_rows),
            "closed_combined_file_rows": closed_opps_combined_rowcount,
            "closed_rows": len(closed_rows),
            "merged_files": [fp.name for fp in merged_files],
        }

        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS',source_manifest=? WHERE load_batch_id=?",
            json.dumps({**manifest_payload, "result": result}),
            str(batch_id),
        )
        conn.commit()
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',error_message=? WHERE load_batch_id=?",
                str(ex),
                str(batch_id),
            )
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    print(
        json.dumps(
            {
                "load_batch_id": str(batch_id),
                "load_scope": "salesforce_pipeline_only",
                "rowcounts": {
                    "monthly_summary": monthly_rowcount,
                    "pipeline_total": pipeline_total,
                    "sf_reference": len(reference_rows),
                    "sf_stage_4_7_monthly_totals": len(stage_4_7_rows),
                    "closed_opportunities": len(closed_rows),
                },
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
