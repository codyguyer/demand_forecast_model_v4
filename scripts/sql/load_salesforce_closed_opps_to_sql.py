import argparse
import json
import uuid
from pathlib import Path

import pandas as pd
from src.demand_forecast.config import load_sql_defaults

BASE = Path(__file__).resolve().parents[2]
SQL_DEFAULTS = load_sql_defaults()
DEFAULT_CLOSED_OPPS_FILE = BASE / "data" / "raw" / "salesforce" / "closed_opportunities_allBUs.xlsx"


def connect(server, database, driver):
    import pyodbc

    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def s(v):
    if pd.isna(v):
        return None
    t = str(v).strip()
    return t or None


def d(v, month=False):
    x = pd.to_datetime(v, errors="coerce")
    if pd.isna(x):
        return None
    if month:
        x = x.to_period("M").to_timestamp()
    return x.date()


def table_exists(cur, table_name):
    cur.execute(
        """
        SELECT 1
        FROM sys.tables t
        INNER JOIN sys.schemas s ON s.schema_id = t.schema_id
        WHERE s.name = 'dbo' AND t.name = ?
        """,
        table_name,
    )
    return cur.fetchone() is not None


def many(cur, sql, rows):
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def build_rows(df, source_file, batch_id):
    rows = []
    for ix, r in df.iterrows():
        payload = {k: (None if pd.isna(v) else v) for k, v in r.items()}
        rows.append(
            (
                source_file,
                int(ix) + 2,
                d(r.get("Close Date"), month=True),
                s(r.get("Opportunity ID")) if "Opportunity ID" in df.columns else None,
                s(r.get("Product Code")),
                s(r.get("Business Unit")),
                json.dumps(payload, default=str),
                str(batch_id),
            )
        )
    return rows


def parse_args():
    ap = argparse.ArgumentParser(description="Load closed opportunities raw file to SQL Server.")
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--closed-opps-file", default=str(DEFAULT_CLOSED_OPPS_FILE))
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def main():
    args = parse_args()
    source_file = Path(args.closed_opps_file).resolve()
    if not source_file.exists():
        raise FileNotFoundError(f"Closed opportunities file not found: {source_file}")

    df = pd.read_excel(source_file, sheet_name=0)
    rows = build_rows(df, source_file.name, uuid.uuid4())
    if args.dry_run:
        print(json.dumps({"source_file": str(source_file), "rows": len(rows)}, indent=2))
        return

    if not args.server:
        raise ValueError("--server is required")

    batch_id = uuid.uuid4()
    rows = build_rows(df, source_file.name, batch_id)
    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        required = ["etl_load_audit", "fact_salesforce_closed_opportunities_raw"]
        missing = [t for t in required if not table_exists(cur, t)]
        if missing:
            raise RuntimeError(
                "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
                + "\n".join(f"- dbo.{x}" for x in missing)
            )

        manifest = {
            "load_scope": "salesforce_closed_opps_only",
            "source_file": str(source_file),
            "row_count": len(rows),
        }
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            str(batch_id),
            json.dumps(manifest),
            "salesforce_closed_opps_only",
        )
        cur.execute("DELETE FROM dbo.fact_salesforce_closed_opportunities_raw WHERE source_file=?", source_file.name)
        many(
            cur,
            "INSERT INTO dbo.fact_salesforce_closed_opportunities_raw (source_file,source_row_number,close_month,opportunity_id,product_code,business_unit,row_payload_json,load_batch_id) VALUES (?,?,?,?,?,?,?,?)",
            rows,
        )
        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' WHERE load_batch_id=?",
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

    print(json.dumps({"load_batch_id": str(batch_id), "rows": len(rows)}, indent=2))


if __name__ == "__main__":
    main()
