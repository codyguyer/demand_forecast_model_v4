"""Load config/product_transitions.csv into dbo.product_transition_map.

MERGE/upsert logic: inserts new rows, updates existing rows BUT preserves
transition_status if the row already exists (so graduated/manual_hold
states are never overwritten by a CSV reload).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.data_prep import normalize_code

SQL_DEFAULTS = load_sql_defaults()

DEFAULT_CSV = BASE / "config" / "product_transitions.csv"

REQUIRED_COLUMNS = {
    "legacy_product_code",
    "legacy_bu_code",
    "new_product_code",
    "new_bu_code",
    "relationship_type",
    "blend_weight",
}

VALID_RELATIONSHIP_TYPES = {"replacement", "partial_overlap", "related"}


def parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(
        description="Load product_transitions.csv into dbo.product_transition_map."
    )
    ap.add_argument("--server", default=SQL_DEFAULTS.server)
    ap.add_argument("--database", default=SQL_DEFAULTS.database)
    ap.add_argument("--driver", default=SQL_DEFAULTS.driver)
    ap.add_argument("--csv-file", default=str(DEFAULT_CSV))
    ap.add_argument("--dry-run", action="store_true")
    return ap.parse_args()


def connect(server: str, database: str, driver: str):
    import pyodbc

    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def table_exists(cur, table_name: str) -> bool:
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


def load_and_validate(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    missing = sorted(REQUIRED_COLUMNS - set(df.columns))
    if missing:
        raise ValueError(f"CSV missing required columns: {missing}")

    df["legacy_product_code"] = df["legacy_product_code"].apply(normalize_code)
    df["legacy_bu_code"] = df["legacy_bu_code"].apply(normalize_code)
    df["new_product_code"] = df["new_product_code"].apply(normalize_code)
    df["new_bu_code"] = df["new_bu_code"].apply(normalize_code)
    df["relationship_type"] = df["relationship_type"].str.strip().str.lower()
    df["blend_weight"] = pd.to_numeric(df["blend_weight"], errors="coerce").fillna(1.0)

    bad_types = set(df["relationship_type"].unique()) - VALID_RELATIONSHIP_TYPES
    if bad_types:
        raise ValueError(
            f"Invalid relationship_type values: {sorted(bad_types)}. "
            f"Must be one of {sorted(VALID_RELATIONSHIP_TYPES)}"
        )

    bad_weights = df[(df["blend_weight"] <= 0) | (df["blend_weight"] > 1)]
    if not bad_weights.empty:
        raise ValueError(
            f"blend_weight must be in (0, 1.0]. Bad rows:\n{bad_weights}"
        )

    # Parse optional blend_start_date
    if "blend_start_date" in df.columns:
        df["blend_start_date"] = pd.to_datetime(
            df["blend_start_date"], errors="coerce"
        ).dt.date
    else:
        df["blend_start_date"] = None

    if "notes" not in df.columns:
        df["notes"] = None

    dupes = df.duplicated(
        subset=["legacy_product_code", "legacy_bu_code", "new_product_code", "new_bu_code"],
        keep=False,
    )
    if dupes.any():
        raise ValueError(
            f"Duplicate transition mappings found:\n{df[dupes]}"
        )

    return df


MERGE_SQL = """\
MERGE dbo.product_transition_map AS tgt
USING (
    SELECT
        ? AS legacy_product_code,
        ? AS legacy_bu_code,
        ? AS new_product_code,
        ? AS new_bu_code,
        ? AS relationship_type,
        ? AS blend_weight,
        ? AS blend_start_date,
        ? AS notes
) AS src
ON  tgt.legacy_product_code = src.legacy_product_code
AND tgt.legacy_bu_code      = src.legacy_bu_code
AND tgt.new_product_code    = src.new_product_code
AND tgt.new_bu_code         = src.new_bu_code
WHEN MATCHED THEN UPDATE SET
    relationship_type = src.relationship_type,
    blend_weight      = src.blend_weight,
    blend_start_date  = src.blend_start_date,
    notes             = src.notes,
    updated_at_utc    = SYSUTCDATETIME()
WHEN NOT MATCHED BY TARGET THEN INSERT (
    legacy_product_code, legacy_bu_code,
    new_product_code, new_bu_code,
    relationship_type, blend_weight, blend_start_date,
    notes
) VALUES (
    src.legacy_product_code, src.legacy_bu_code,
    src.new_product_code, src.new_bu_code,
    src.relationship_type, src.blend_weight, src.blend_start_date,
    src.notes
);
"""


def main() -> int:
    args = parse_args()
    path = Path(args.csv_file).resolve()
    if not path.exists():
        raise FileNotFoundError(f"CSV not found: {path}")

    df = load_and_validate(path)
    print(f"Loaded {len(df)} transition mappings from {path.name}")

    if args.dry_run:
        print(
            json.dumps(
                {
                    "csv_file": str(path),
                    "row_count": int(len(df)),
                    "relationship_types": sorted(df["relationship_type"].unique().tolist()),
                    "new_products": sorted(df["new_product_code"].unique().tolist()),
                    "legacy_products": sorted(df["legacy_product_code"].unique().tolist()),
                },
                indent=2,
            )
        )
        return 0

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        if not table_exists(cur, "product_transition_map"):
            raise RuntimeError(
                "Table dbo.product_transition_map does not exist. "
                "Run db_architecture/sql_migrations/20260406_product_transition_map.sql first."
            )

        # Validate new_product_code values can resolve to a group_key
        # via dim_product.sku_list
        cur.execute(
            "SELECT product_code, business_unit_code, sku_list "
            "FROM dbo.dim_product "
            "WHERE sku_list IS NOT NULL AND sku_list <> N''"
        )
        sku_to_gk = {}
        for pc, bu, sku_list in cur.fetchall():
            bu_upper = (bu or "").strip().upper()
            for sku in str(sku_list).split("|"):
                sku_clean = sku.strip().upper()
                if sku_clean:
                    sku_to_gk[(sku_clean, bu_upper)] = pc

        unresolved = []
        for _, row in df.iterrows():
            key = (row["new_product_code"], row["new_bu_code"])
            if key not in sku_to_gk:
                unresolved.append(f"{row['new_product_code']} ({row['new_bu_code']})")
        if unresolved:
            print(
                f"WARNING: {len(unresolved)} new_product_code(s) could not be "
                f"resolved to a group_key via dim_product.sku_list:\n  "
                + "\n  ".join(sorted(set(unresolved)))
            )
            print(
                "  These products will not show transition labels in "
                "vw_forecast_upload_monthly until dim_product is updated."
            )

        inserted = 0
        updated = 0
        for _, row in df.iterrows():
            blend_start = row["blend_start_date"]
            if pd.isna(blend_start):
                blend_start = None

            notes = row.get("notes")
            if pd.isna(notes):
                notes = None

            cur.execute(
                MERGE_SQL,
                row["legacy_product_code"],
                row["legacy_bu_code"],
                row["new_product_code"],
                row["new_bu_code"],
                row["relationship_type"],
                float(row["blend_weight"]),
                blend_start,
                notes,
            )
            inserted += 1

        conn.commit()
        print(
            json.dumps(
                {"rows_merged": inserted, "csv_file": str(path)},
                indent=2,
            )
        )
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
