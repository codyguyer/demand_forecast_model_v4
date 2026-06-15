"""Load config/product_transitions.csv into dbo.product_transition_map.

MERGE/upsert logic: inserts new rows, updates existing rows BUT preserves
transition_status if the row already exists (so graduated/manual_hold
states are never overwritten by a CSV reload).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.data_prep import normalize_code
from src.demand_forecast.sql import connect, upsert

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


def table_exists(cur, table_name: str) -> bool:
    # information_schema is standard on both SQL Server and Postgres.
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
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

        now = datetime.now(timezone.utc).replace(tzinfo=None)
        upsert_rows = []
        for _, row in df.iterrows():
            blend_start = row["blend_start_date"]
            if pd.isna(blend_start):
                blend_start = None

            notes = row.get("notes")
            if pd.isna(notes):
                notes = None

            upsert_rows.append(
                (
                    row["legacy_product_code"],
                    row["legacy_bu_code"],
                    row["new_product_code"],
                    row["new_bu_code"],
                    row["relationship_type"],
                    float(row["blend_weight"]),
                    blend_start,
                    notes,
                    now,
                )
            )

        # Upsert keyed on the 4 transition columns; transition_status is intentionally
        # NOT in value_cols so existing graduated/manual_hold states are preserved.
        upsert(
            cur,
            "product_transition_map",
            key_cols=["legacy_product_code", "legacy_bu_code", "new_product_code", "new_bu_code"],
            value_cols=["relationship_type", "blend_weight", "blend_start_date", "notes", "updated_at_utc"],
            rows=upsert_rows,
        )
        inserted = len(upsert_rows)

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
