import argparse
import json
import sys
import uuid
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.discontinued import normalize_catalog_forecast_status
from src.demand_forecast.sql import connect

SQL_DEFAULTS = load_sql_defaults()


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Load product_catalog_master.xlsx into dbo.dim_product_bu_attributes for BU-grain reporting joins."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument(
        "--catalog-file",
        default=r"c:\Users\cguyer\OneDrive - Midmark Corporation\Documents\Sales Ops\Reporting\Ad Hoc Reports\Forecast Reports\product_catalog_master.xlsx",
    )
    ap.add_argument("--sheet-name", default="product_catalog_master")
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
        table_name,
    )
    return cur.fetchone() is not None


def many(cur, sql: str, rows: list[tuple]) -> None:
    if not rows:
        return
    cur.fast_executemany = True
    cur.executemany(sql, rows)


def s(v):
    if pd.isna(v):
        return None
    t = str(v).strip()
    return t or None


def normalize(df: pd.DataFrame) -> pd.DataFrame:
    required = {
        "group_key",
        "business_unit_code",
        "business_unit_name",
        "sku_list",
        "product_family",
        "marketing_manager",
        "salesforce_feature_mode",
    }
    missing = sorted(required - set(df.columns))
    if missing:
        raise ValueError(f"Catalog missing required columns: {missing}")

    out = normalize_catalog_forecast_status(df)
    out = out[list(required) + ["forecast_status"]].copy()
    for c in out.columns:
        out[c] = out[c].map(s)

    out["business_unit_code"] = out["business_unit_code"].replace({"Division": "D200"})
    out["business_unit_name"] = out["business_unit_name"].replace({"Division": "D200"})
    out["group_key"] = out["group_key"].astype(str).str.strip()
    out["business_unit_code"] = out["business_unit_code"].astype(str).str.strip().str.upper()
    out["sku_list"] = out["sku_list"].astype(str).str.strip()
    out["salesforce_feature_mode"] = out["salesforce_feature_mode"].astype(str).str.strip().str.lower()
    # Guard: salesforce_feature_mode must be 'dollars' or 'quantity'
    valid_sf_modes = {"dollars", "quantity"}
    actual_modes = set(out["salesforce_feature_mode"].dropna().unique()) - {None, "None"}
    bad_modes = actual_modes - valid_sf_modes
    if bad_modes:
        raise ValueError(
            f"product_catalog_master.xlsx has invalid salesforce_feature_mode values: {sorted(bad_modes)}. "
            f"Must be one of {sorted(valid_sf_modes)}. "
            f"Check that columns are not shifted/misaligned in the Excel file."
        )

    # Product retired from reporting scope.
    out = out[out["group_key"].str.upper() != "CHRG-SVC371"].copy()
    out = out.dropna(subset=["group_key", "business_unit_code"])
    out = out.drop_duplicates(subset=["group_key", "business_unit_code"], keep="last")
    return out


RETIRED = (
    "load_product_catalog_bu_to_sql.py is RETIRED (2026-10-22): it deletes and reloads the whole table, "
    "which would undo applied scheduled archives and the marketing-only sku_list aliases. "
    "dim_product_bu_attributes is now published by: python -m scripts.sql.sync_product_catalog_to_sql "
    "[--apply]  (runs inside /v4-inputs and /v4-full)."
)


def main() -> int:
    print(RETIRED, file=sys.stderr)
    return 2
    args = parse_args()  # noqa: F841 -- unreachable; kept for reference only
    path = Path(args.catalog_file).resolve()
    if not path.exists():
        raise FileNotFoundError(f"Catalog file not found: {path}")

    raw = pd.read_excel(path, sheet_name=args.sheet_name)
    catalog = normalize(raw)
    # A scheduled archive that is due (config/scheduled_changes.yaml) wins over a stale workbook,
    # whichever catalog file this reload reads (v4 or Reporting).
    from src.demand_forecast.scheduled_changes import catalog_reload_guard, due_changes
    from src.demand_forecast.data_prep import normalize_code as _nc
    forced = set()
    if due_changes(BASE):  # nothing due -> no extra connection, no DB read
        gconn = connect(args.server, args.database, args.driver)
        try:
            forced = catalog_reload_guard(gconn, BASE)  # refuses while a due change is unapplied
        finally:
            gconn.close()
    if forced:
        hit = [(_nc(g), _nc(b)) in forced and str(st).strip().lower() != "archived"
               for g, b, st in zip(catalog["group_key"], catalog["business_unit_code"], catalog["forecast_status"])]
        for (_, r), h in zip(catalog.iterrows(), hit):
            if h:
                print(f"[SCHEDULED] keeping {r['group_key']}/{r['business_unit_code']} archived "
                      f"(scheduled change applied; workbook says {r['forecast_status']!r})")
        catalog.loc[hit, "forecast_status"] = "archived"
    batch_id = str(uuid.uuid4())
    rows = [
        (
            r["group_key"],
            r["business_unit_code"],
            r["business_unit_name"],
            r["sku_list"],
            r["product_family"],
            r["marketing_manager"],
            r["salesforce_feature_mode"],
            r["forecast_status"],
            path.name,
            batch_id,
        )
        for _, r in catalog.iterrows()
    ]

    if args.dry_run:
        print(
            json.dumps(
                {
                    "catalog_file": str(path),
                    "rows_raw": int(len(raw)),
                    "rows_normalized": int(len(catalog)),
                    "distinct_bu": sorted(catalog["business_unit_code"].dropna().unique().tolist()),
                    "distinct_mode": sorted(catalog["salesforce_feature_mode"].dropna().unique().tolist()),
                },
                indent=2,
            )
        )
        return 0

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        required = ["etl_load_audit", "dim_product_bu_attributes"]
        missing = [t for t in required if not table_exists(cur, t)]
        if missing:
            raise RuntimeError(
                "Missing required SQL objects. Re-run db_architecture/sql_server_setup.sql.\n"
                + "\n".join(f"- dbo.{x}" for x in missing)
            )

        manifest = {
            "load_scope": "product_catalog_bu_attributes",
            "source_file": str(path),
            "row_count": len(rows),
        }
        cur.execute(
            "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
            batch_id,
            json.dumps(manifest),
            "product_catalog_bu_attributes_loader",
        )

        cur.execute("DELETE FROM dbo.dim_product_bu_attributes")
        many(
            cur,
            """
            INSERT INTO dbo.dim_product_bu_attributes
            (product_code,bu_code,bu_name,sku_list,product_family,marketing_manager,salesforce_feature_mode,forecast_status,source_file,load_batch_id)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            """,
            rows,
        )

        cur.execute(
            "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' WHERE load_batch_id=?",
            batch_id,
        )
        conn.commit()
    except Exception as ex:
        conn.rollback()
        try:
            cur = conn.cursor()
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='FAILED',error_message=? WHERE load_batch_id=?",
                str(ex),
                batch_id,
            )
            conn.commit()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    print(json.dumps({"load_batch_id": batch_id, "rows_loaded": len(rows)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
