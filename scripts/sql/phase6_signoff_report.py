import argparse
import json
from pathlib import Path
from typing import List, Tuple

import pandas as pd

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.runtime_paths import create_run_dir


BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()


def connect(server: str, database: str, driver: str):
    import pyodbc

    c = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(c, autocommit=False)


def parse_sku_pairs(raw: str) -> List[Tuple[str, str]]:
    pairs = []
    for token in raw.split(","):
        val = token.strip()
        if not val:
            continue
        if ":" not in val:
            raise ValueError(f"Invalid sku pair token: {val}")
        p, b = val.split(":", 1)
        pairs.append((p.strip().upper(), b.strip().upper()))
    return pairs


def fetch_scalar(cur, sql: str, params=None):
    cur.execute(sql, params or [])
    row = cur.fetchone()
    return row[0] if row else None


def main() -> int:
    ap = argparse.ArgumentParser(description="Generate Phase 6 SQL sign-off report for one run_id.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--sku-pairs", default="")
    args = ap.parse_args()

    sku_pairs = parse_sku_pairs(args.sku_pairs) if args.sku_pairs else []

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()

        stage_rows = pd.read_sql_query(
            """
            SELECT run_id, stage_name, stage_status, stage_run_timestamp_utc, stage_finished_at_utc, subset_key_count, error_message
            FROM dbo.fact_pipeline_stage_run
            WHERE run_id = ?
            ORDER BY stage_name
            """,
            conn,
            params=[args.run_id],
        )
        audit_rows = pd.read_sql_query(
            """
            SELECT load_batch_id, load_status, load_started_at_utc, load_finished_at_utc, source_manifest
            FROM dbo.etl_load_audit
            WHERE source_manifest LIKE ?
            ORDER BY load_started_at_utc DESC
            """,
            conn,
            params=[f"%{args.run_id}%"],
        )

        rowcounts = {
            "fact_order_search_summary": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_order_search_summary WHERE run_id = ?", [args.run_id]) or 0),
            "fact_model_summary": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_model_summary WHERE run_id = ?", [args.run_id]) or 0),
            "fact_recommended_model_summary": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_recommended_model_summary WHERE run_id = ?", [args.run_id]) or 0),
            "fact_model_rankings": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_model_rankings WHERE run_id = ?", [args.run_id]) or 0),
            "fact_holdout_forecast_actuals": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_holdout_forecast_actuals WHERE run_id = ?", [args.run_id]) or 0),
            "fact_holdout_forecast_actuals_detail": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_holdout_forecast_actuals_detail WHERE run_id = ?", [args.run_id]) or 0),
            "fact_forecast_monthly": int(fetch_scalar(cur, "SELECT COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id = ?", [args.run_id]) or 0),
        }

        sku_checks = []
        for product_code, bu_code in sku_pairs:
            cnt = int(
                fetch_scalar(
                    cur,
                    """
                    SELECT COUNT(*)
                    FROM dbo.fact_forecast_monthly
                    WHERE run_id = ? AND UPPER(product_code)=? AND UPPER(bu_code)=?
                    """,
                    [args.run_id, product_code, bu_code],
                )
                or 0
            )
            sku_checks.append(
                {
                    "product_code": product_code,
                    "bu_code": bu_code,
                    "forecast_rows": cnt,
                }
            )

        view_counts = pd.read_sql_query(
            """
            SELECT forecast_version, COUNT(*) AS row_count
            FROM dbo.vw_forecast_upload_monthly
            GROUP BY forecast_version
            ORDER BY forecast_version
            """,
            conn,
        ).to_dict(orient="records")

        stage_success = (
            set(stage_rows["stage_name"].tolist()) >= {"order_selector", "multi_sku_engine", "run_forecasts"}
            and stage_rows["stage_status"].eq("SUCCESS").all()
        )
        loaders_success = True
        if not audit_rows.empty:
            loaders_success = audit_rows["load_status"].eq("SUCCESS").all()

        summary = {
            "run_id": args.run_id,
            "stage_success_all": bool(stage_success),
            "loader_audit_success_all": bool(loaders_success),
            "rowcounts": rowcounts,
            "view_rowcounts_by_version": view_counts,
            "sku_forecast_row_checks": sku_checks,
        }

        run_dir = create_run_dir("phase6_signoff")
        out_json = run_dir / f"phase6_signoff_{args.run_id}.json"
        out_md = run_dir / f"phase6_signoff_{args.run_id}.md"
        out_json.write_text(json.dumps(summary, indent=2), encoding="utf-8")

        lines = [
            f"# Phase 6 Sign-off Report",
            "",
            f"- run_id: `{args.run_id}`",
            f"- stage_success_all: `{summary['stage_success_all']}`",
            f"- loader_audit_success_all: `{summary['loader_audit_success_all']}`",
            "",
            "## Rowcounts",
        ]
        for k, v in rowcounts.items():
            lines.append(f"- {k}: {v}")
        lines.append("")
        lines.append("## Forecast Upload View Counts")
        for r in view_counts:
            lines.append(f"- {r['forecast_version']}: {r['row_count']}")
        if sku_checks:
            lines.append("")
            lines.append("## SKU Forecast Row Checks")
            for r in sku_checks:
                lines.append(f"- {r['product_code']}:{r['bu_code']} -> {r['forecast_rows']}")
        out_md.write_text("\n".join(lines), encoding="utf-8")

        print(json.dumps({"report_json": str(out_json), "report_md": str(out_md), **summary}, indent=2))
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())

