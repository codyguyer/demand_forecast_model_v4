"""Build dbo.fact_forecast_fva_monthly - the Forecast Value Added (FVA) grading table.

For each SKU x closed target month x lag, grades three forecasters against actuals
in the SKU's native measure, recorded per row in ``measure``:

* ``units``   - quantity-mode SKUs (and SKUs with no catalog mode).
* ``dollars`` - dollar-mode SKUs (dim_product_bu_attributes.salesforce_feature_mode =
                'dollars': casework, kennels, ...). Their stats forecast and
                fact_actuals_monthly.actuals are both already in dollars, and the
                marketing forecast is read from forecast_dollars (forecast_quantity is
                0 for them). Graded since 2026-10-01; v1 excluded them.

Never add abs_error/actual across rows with different ``measure`` values: a BU
total would add dollars to units. Readers that aggregate across SKUs filter
``measure = 'units'`` (or group by it).

* ``stats``     - the published stats forecast: the row vw_forecast_upload_monthly
                  publishes (BLEND over recommended_model over the rest,
                  cycle.published_preference_rank) from dbo.fact_forecast_monthly, from the latest production run whose run
                  date falls in calendar month M-L (fallback: latest run before the end
                  of M-L; the chosen run_id is recorded in source_ref either way).
                  Run selection is per SKU so scoped single-SKU hotfix reloads and the
                  Jan/Feb-2026 per-SKU run-id era both resolve correctly.
* ``marketing`` - the committed marketing forecast at snapshot_month = M-L from
                  dbo.vw_marketing_forecast_monthly_2026_history (the snapshot HISTORY
                  view; the cleaned input table only retains the latest snapshot).
                  A missing snapshot/SKU is a real scope gap -> NULL forecast row.
* ``naive``     - seasonal naive baseline: actual of M-12 (source_ref 'sn-12').
                  Identical value at every lag; one row per lag for simple joins.

``fva_vs_naive`` (stats/marketing rows only) = abs_error(naive) - abs_error(forecaster)
at the same SKU/month/lag; positive = the forecaster adds value over seasonal naive.
``signed_error`` = forecast_value - actual (positive = over-forecast).

Product/BU normalization follows the repo conventions: normalize_code-style
strip/upper, dim_product canonical casing (naming authority), bu DIVISION -> D200
(reporting convention, matches the marketing history view), marketing raw codes mapped
through dim_product_bu_attributes.sku_list aliases, and the D200 'Total Casework'
location split (LOC1020 -> Artizan Casework, LOC1080 -> Synthesis Casework).

Writes are idempotent per (target_month, lag): existing pairs are skipped unless
--rebuild, which does a scoped DELETE+INSERT for those pairs only (never table-wide).

Usage:
    python -m scripts.analysis.build_fva_monthly --months 2026-01..2026-06 --lags 1,3
    python -m scripts.analysis.build_fva_monthly --dry-run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Optional

import pandas as pd

BASE = Path(__file__).resolve().parents[2]
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from src.demand_forecast.config import load_sql_defaults  # noqa: E402
from src.demand_forecast.cycle import published_preference_rank  # noqa: E402
from src.demand_forecast.sql import connect  # noqa: E402

SQL_DEFAULTS = load_sql_defaults()

TABLE_NAME = "fact_forecast_fva_monthly"
FORECASTERS = ("stats", "marketing", "naive")
NAIVE_SOURCE_REF = "sn-12"

# run_id date prefixes: pipeline era 'RUN_YYYYMMDD...' and the Jan/Feb-2026
# per-SKU era 'YYYYMMDDTHHMMSSffffffZ'.
_RUN_PREFIX_RE = re.compile(r"^RUN_(\d{8})")
_TSTAMP_RE = re.compile(r"^(\d{8})T\d")
# Non-production run tags that must never be graded as the published forecast.
_EXCLUDED_RUN_TOKENS = ("SHADOW", "OPT1", "TEST", "DEV", "VALIDATION", "OLDSET", "PGTEST")

_CASEWORK_LOCATION_MAP = {
    "LOC1020": "ARTIZAN CASEWORK",
    "LOC1080": "SYNTHESIS CASEWORK",
}

SQLSERVER_DDL = """
IF OBJECT_ID(N'dbo.fact_forecast_fva_monthly', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_forecast_fva_monthly (
        target_month DATE NOT NULL,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        lag_months SMALLINT NOT NULL,
        forecaster NVARCHAR(16) NOT NULL,
        forecast_value FLOAT NULL,
        actual FLOAT NULL,
        signed_error FLOAT NULL,
        abs_error FLOAT NULL,
        fva_vs_naive FLOAT NULL,
        source_ref NVARCHAR(64) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_forecast_fva_monthly_load_dtm DEFAULT (SYSUTCDATETIME()),
        measure NVARCHAR(8) NOT NULL CONSTRAINT DF_fact_forecast_fva_monthly_measure DEFAULT (N'units'),
        CONSTRAINT PK_fact_forecast_fva_monthly PRIMARY KEY (target_month, product_code, bu_code, lag_months, forecaster),
        CONSTRAINT CK_fact_forecast_fva_monthly_measure CHECK (measure IN (N'units', N'dollars'))
    );
    CREATE INDEX IX_fact_forecast_fva_monthly_bu
        ON dbo.fact_forecast_fva_monthly (bu_code, forecaster, lag_months, target_month);
END
"""

POSTGRES_DDL = """
CREATE TABLE IF NOT EXISTS fact_forecast_fva_monthly (
    target_month date NOT NULL,
    product_code varchar(50) NOT NULL,
    bu_code varchar(10) NOT NULL,
    lag_months smallint NOT NULL,
    forecaster varchar(16) NOT NULL,
    forecast_value double precision NULL,
    actual double precision NULL,
    signed_error double precision NULL,
    abs_error double precision NULL,
    fva_vs_naive double precision NULL,
    source_ref varchar(64) NULL,
    load_batch_id uuid NULL,
    load_dtm timestamp NOT NULL DEFAULT (now() at time zone 'utc'),
    measure varchar(8) NOT NULL DEFAULT 'units',
    CONSTRAINT pk_fact_forecast_fva_monthly PRIMARY KEY (target_month, product_code, bu_code, lag_months, forecaster),
    CONSTRAINT ck_fact_forecast_fva_monthly_measure CHECK (measure IN ('units', 'dollars'))
)
"""

POSTGRES_INDEX_DDL = """
CREATE INDEX IF NOT EXISTS ix_fact_forecast_fva_monthly_bu
    ON fact_forecast_fva_monthly (bu_code, forecaster, lag_months, target_month)
"""


# --------------------------------------------------------------------------- #
# Pure helpers (unit-tested; no DB access)
# --------------------------------------------------------------------------- #
def month_floor(d: date) -> date:
    return date(d.year, d.month, 1)


def add_months(d: date, delta: int) -> date:
    total = d.year * 12 + (d.month - 1) + delta
    return date(total // 12, total % 12 + 1, 1)


def parse_month_token(text: str) -> date:
    parsed = datetime.strptime(text.strip(), "%Y-%m")
    return date(parsed.year, parsed.month, 1)


def parse_months(spec: Optional[str], today: Optional[date] = None) -> list[date]:
    """Parse --months: 'YYYY-MM..YYYY-MM' range, comma list, or None -> last closed month.

    Only CLOSED months (strictly before the current month) are allowed.
    """
    today = today or date.today()
    current = month_floor(today)
    if spec is None or not spec.strip():
        months = [add_months(current, -1)]
    elif ".." in spec:
        start_text, end_text = spec.split("..", 1)
        start = parse_month_token(start_text)
        end = parse_month_token(end_text)
        if end < start:
            raise ValueError(f"--months range end {end_text.strip()} precedes start {start_text.strip()}")
        months = []
        cursor = start
        while cursor <= end:
            months.append(cursor)
            cursor = add_months(cursor, 1)
    else:
        months = sorted({parse_month_token(tok) for tok in spec.split(",") if tok.strip()})
    not_closed = [m for m in months if m >= current]
    if not_closed:
        raise ValueError(
            "FVA only grades CLOSED months (strictly before the current month); "
            f"rejected: {[m.isoformat() for m in not_closed]}"
        )
    return months


def parse_lags(spec: str) -> list[int]:
    lags = sorted({int(tok) for tok in spec.split(",") if tok.strip()})
    if not lags:
        raise ValueError("--lags produced no values")
    if any(lag < 0 for lag in lags):
        raise ValueError(f"--lags must be >= 0, got {lags}")
    return lags


def normalize_code(value: object) -> str:
    """strip/upper normalization matching scripts.ingest.build_actuals_bookings_from_raw."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip().upper()
    raw = str(value).strip()
    if raw.endswith(".0") and raw.replace(".", "", 1).isdigit():
        raw = raw[:-2]
    return raw.upper()


def normalize_bu(value: object) -> str:
    """Upper-case BU; DIVISION folds to D200 (reporting convention, matches the
    marketing history view and the budget loader)."""
    bu = normalize_code(value)
    return "D200" if bu == "DIVISION" else bu


def parse_run_date(run_id: object) -> Optional[date]:
    """Extract the run date from a run_id ('RUN_YYYYMMDD...' or 'YYYYMMDDT...')."""
    if run_id is None:
        return None
    text = str(run_id).strip()
    match = _RUN_PREFIX_RE.match(text) or _TSTAMP_RE.match(text)
    if not match:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d").date()
    except ValueError:
        return None


def is_production_run(run_id: object) -> bool:
    """True for runs eligible to be graded as the published stats forecast."""
    if parse_run_date(run_id) is None:
        return False
    upper = str(run_id).upper()
    return not any(token in upper for token in _EXCLUDED_RUN_TOKENS)


def select_run(candidates: list[tuple[str, date]], cutoff_month: date) -> Optional[str]:
    """Pick the published run for a cutoff calendar month from (run_id, run_date) pairs.

    Latest run whose run date falls IN cutoff_month wins; otherwise the latest run
    strictly BEFORE the end of cutoff_month (i.e. any earlier run). Ties on run_date
    break on run_id descending (timestamps embedded in the id make this the newer run).
    Returns None when no candidate qualifies.
    """
    cutoff_end = add_months(cutoff_month, 1)  # first day of the next month (exclusive)
    eligible = [(rid, rd) for rid, rd in candidates if rd is not None and rd < cutoff_end]
    if not eligible:
        return None
    in_month = [(rid, rd) for rid, rd in eligible if month_floor(rd) == cutoff_month]
    pool = in_month if in_month else eligible
    pool.sort(key=lambda pair: (pair[1], pair[0]), reverse=True)
    return pool[0][0]


def measure_for(key: tuple[str, str], uom_map: dict[tuple[str, str], str]) -> str:
    """'dollars' for dollar-mode SKUs, else 'units' (unknown mode = quantity)."""
    return "dollars" if uom_map.get(key, "") == "dollars" else "units"


def _error_fields(forecast: Optional[float], actual: Optional[float]) -> tuple[Optional[float], Optional[float]]:
    if forecast is None or actual is None:
        return None, None
    signed = float(forecast) - float(actual)
    return signed, abs(signed)


def assemble_fva_rows(
    target_month: date,
    lag_months: int,
    stats_map: dict[tuple[str, str], tuple[Optional[float], Optional[str]]],
    marketing_map: dict[tuple[str, str], Optional[float]],
    actual_map: dict[tuple[str, str], Optional[float]],
    naive_map: dict[tuple[str, str], Optional[float]],
    marketing_snapshot: date,
    measure_map: Optional[dict[tuple[str, str], str]] = None,
) -> pd.DataFrame:
    """Assemble the 3-forecaster row block for one (target_month, lag).

    Universe = union of SKUs present in the stats and marketing sources for the month.
    Missing side -> row with NULL forecast (real scope gap, never substituted).
    ``measure_map`` gives each SKU's measure ('units' when absent).
    """
    universe = sorted(set(stats_map) | set(marketing_map))
    snapshot_ref = marketing_snapshot.strftime("%Y-%m")
    records: list[dict] = []
    for key in universe:
        product_code, bu_code = key
        actual = actual_map.get(key)
        naive_fc = naive_map.get(key)
        stats_fc, stats_ref = stats_map.get(key, (None, None))
        marketing_fc = marketing_map.get(key)

        naive_signed, naive_abs = _error_fields(naive_fc, actual)
        for forecaster, forecast, source_ref in (
            ("stats", stats_fc, stats_ref),
            ("marketing", marketing_fc, snapshot_ref),
            ("naive", naive_fc, NAIVE_SOURCE_REF),
        ):
            signed, abs_err = _error_fields(forecast, actual)
            fva = None
            if forecaster in ("stats", "marketing") and abs_err is not None and naive_abs is not None:
                fva = naive_abs - abs_err
            records.append(
                {
                    "target_month": target_month,
                    "product_code": product_code,
                    "bu_code": bu_code,
                    "lag_months": int(lag_months),
                    "forecaster": forecaster,
                    "forecast_value": None if forecast is None else float(forecast),
                    "actual": None if actual is None else float(actual),
                    "signed_error": signed,
                    "abs_error": abs_err,
                    "fva_vs_naive": fva,
                    "source_ref": source_ref,
                    "measure": (measure_map or {}).get(key, "units"),
                }
            )
    columns = [
        "target_month",
        "product_code",
        "bu_code",
        "lag_months",
        "forecaster",
        "forecast_value",
        "actual",
        "signed_error",
        "abs_error",
        "fva_vs_naive",
        "source_ref",
        "measure",
    ]
    return pd.DataFrame(records, columns=columns)


def summarize(df: pd.DataFrame, label_map: Optional[dict[tuple[str, str], str]] = None) -> pd.DataFrame:
    """Per (group, forecaster, lag): WAPE, signed bias %, share of SKUs with FVA > 0.

    ``label_map`` optionally maps (product_code, bu_code) -> summary group label;
    default groups by bu_code.
    """
    if df.empty:
        return pd.DataFrame(
            columns=["group", "lag_months", "forecaster", "n_skus", "n_scored", "wape_pct", "bias_pct", "fva_pos_share_pct"]
        )
    work = df.copy()
    if label_map is None:
        work["group"] = work["bu_code"]
    else:
        work["group"] = [
            label_map.get((p, b), b) for p, b in zip(work["product_code"], work["bu_code"], strict=True)
        ]
    # Dollars and units are never pooled: dollar-mode SKUs get their own group.
    if "measure" in work.columns:
        work["group"] = [
            f"{g} ($)" if m == "dollars" else g for g, m in zip(work["group"], work["measure"], strict=True)
        ]
    out: list[dict] = []
    for (group, lag, forecaster), block in work.groupby(["group", "lag_months", "forecaster"], sort=True):
        scored = block.dropna(subset=["abs_error", "actual"])
        actual_sum = scored["actual"].sum()
        wape = float(scored["abs_error"].sum() / actual_sum * 100.0) if actual_sum else None
        bias = float(scored["signed_error"].sum() / actual_sum * 100.0) if actual_sum else None
        fva_rows = block.dropna(subset=["fva_vs_naive"])
        fva_share = float((fva_rows["fva_vs_naive"] > 0).mean() * 100.0) if len(fva_rows) else None
        out.append(
            {
                "group": group,
                "lag_months": int(lag),
                "forecaster": forecaster,
                "n_skus": int(block["product_code"].nunique()),
                "n_scored": int(len(scored)),
                "wape_pct": None if wape is None else round(wape, 1),
                "bias_pct": None if bias is None else round(bias, 1),
                "fva_pos_share_pct": None if fva_share is None else round(fva_share, 1),
            }
        )
    return pd.DataFrame(out)


# --------------------------------------------------------------------------- #
# DB fetch / mapping
# --------------------------------------------------------------------------- #
def _to_float(value: object) -> Optional[float]:
    if value is None:
        return None
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return None if pd.isna(result) else result


def load_canonical_case_map(cur) -> dict[str, str]:
    """{lower(product_code) -> dim_product casing}. dim_product is the naming authority."""
    cur.execute("SELECT DISTINCT product_code FROM dbo.dim_product WHERE product_code IS NOT NULL")
    canon: dict[str, str] = {}
    for (code,) in cur.fetchall():
        text = str(code).strip()
        if text:
            canon.setdefault(text.lower(), text)
    return canon


def apply_canonical_case(code: str, canon_map: dict[str, str]) -> str:
    return canon_map.get(code.strip().lower(), code)


def load_catalog_maps(cur) -> tuple[dict[tuple[str, str], str], dict[tuple[str, str], str], dict[tuple[str, str], str]]:
    """Build (alias_map, uom_map, family_map) from dim_product_bu_attributes.

    alias_map:  (UPPER(alias), bu) -> canonical group_key; aliases come from the
                pipe-separated sku_list plus the group_key itself.
    uom_map:    (group_key, bu) -> salesforce_feature_mode (lower).
    family_map: (group_key, bu) -> product_family.
    """
    cur.execute(
        "SELECT product_code, bu_code, sku_list, salesforce_feature_mode, product_family "
        "FROM dbo.dim_product_bu_attributes"
    )
    alias_map: dict[tuple[str, str], str] = {}
    uom_map: dict[tuple[str, str], str] = {}
    family_map: dict[tuple[str, str], str] = {}
    for group_key, bu_code, sku_list, mode, family in cur.fetchall():
        group = str(group_key).strip() if group_key is not None else ""
        bu = normalize_bu(bu_code)
        if not group or not bu:
            continue
        uom_map[(group, bu)] = str(mode).strip().lower() if mode is not None else ""
        family_map[(group, bu)] = str(family).strip() if family is not None else ""
        aliases = {normalize_code(group)}
        if sku_list is not None:
            aliases.update(normalize_code(tok) for tok in str(sku_list).split("|"))
        for alias in aliases:
            if alias:
                alias_map.setdefault((alias, bu), group)
    return alias_map, uom_map, family_map


def fetch_run_dates(cur) -> dict[str, date]:
    """run_id -> run date; parsed from the id, falling back to dim_forecast_run.run_created_at."""
    cur.execute("SELECT run_id, run_created_at FROM dbo.dim_forecast_run")
    out: dict[str, date] = {}
    for run_id, created_at in cur.fetchall():
        rid = str(run_id).strip()
        parsed = parse_run_date(rid)
        if parsed is None and created_at is not None:
            parsed = pd.Timestamp(created_at).date()
        if parsed is not None:
            out[rid] = parsed
    return out


def fetch_stats_rows(cur, target_month: date) -> list[tuple]:
    """Every model row for the month (product, bu, run, value, load_dtm, model_type,
    recommended_model, source_row_number); build_stats_map keeps the published one
    per (SKU, run).
    Until 2026-11 this read only recommended_model rows, which graded the
    recommended constituent instead of the published BLEND for SKUs whose run
    carried both (22 SKUs in the 2026-10 run)."""
    cur.execute(
        "SELECT product_code, bu_code, run_id, forecast_value, load_dtm, "
        "COALESCE(NULLIF(model_type, ''), model_label) AS model_type, recommended_model, "
        "source_row_number "
        "FROM dbo.fact_forecast_monthly WHERE forecast_month = ?",
        target_month,
    )
    return cur.fetchall()


def build_stats_map(
    stats_rows: list[tuple],
    run_dates: dict[str, date],
    cutoff_month: date,
    canon_map: dict[str, str],
) -> dict[tuple[str, str], tuple[Optional[float], Optional[str]]]:
    """Per-SKU published-forecast pick from eligible runs.

    Rows are (product, bu, run, value, load_dtm[, model_type, recommended_model
    [, source_row_number]]). Within one (SKU, run) the row vw_forecast_upload_monthly
    publishes wins, with the view's order: preference rank (BLEND < recommended <
    other; a single row is taken as-is), then source_row_number DESC, then model_type
    ascending; the freshest load breaks any remaining tie (scoped reload duplicates).
    5-tuples count as recommended rows.
    """
    rows_per_key: dict[tuple[str, str, str], int] = {}
    for row in stats_rows:
        k = (normalize_code(row[0]), normalize_bu(row[1]), str(row[2]).strip())
        rows_per_key[k] = rows_per_key.get(k, 0) + 1
    per_sku: dict[tuple[str, str], dict[str, tuple[Optional[float], tuple]]] = {}
    per_sku_runs: dict[tuple[str, str], dict[str, date]] = {}
    for row in stats_rows:
        product_code, bu_code, run_id, forecast_value, load_dtm = row[:5]
        model_type = str(row[5]) if len(row) >= 6 and row[5] is not None else ""
        multi = rows_per_key[(normalize_code(product_code), normalize_bu(bu_code), str(run_id).strip())] > 1
        rank = (published_preference_rank(row[5], row[6]) if multi else 0) if len(row) >= 7 else 1
        src = _to_float(row[7]) if len(row) >= 8 else None
        load_ts = pd.Timestamp(load_dtm).value if load_dtm is not None else 0
        # smaller sorts first: rank asc, source_row_number desc, model_type asc, load desc
        order = (rank, -(src or 0.0), model_type, -load_ts)
        rid = str(run_id).strip()
        if not is_production_run(rid):
            continue
        run_date = run_dates.get(rid) or parse_run_date(rid)
        if run_date is None:
            continue
        product = apply_canonical_case(normalize_code(product_code), canon_map)
        bu = normalize_bu(bu_code)
        if not product or not bu:
            continue
        key = (product, bu)
        existing = per_sku.setdefault(key, {})
        value = _to_float(forecast_value)
        if rid not in existing or order < existing[rid][1]:
            existing[rid] = (value, order)
        per_sku_runs.setdefault(key, {})[rid] = run_date
    result: dict[tuple[str, str], tuple[Optional[float], Optional[str]]] = {}
    for key, runs in per_sku_runs.items():
        chosen = select_run(list(runs.items()), cutoff_month)
        if chosen is None:
            continue
        result[key] = (per_sku[key][chosen][0], chosen)
    return result


def drop_location_child_duplicates(rows: list[tuple]) -> list[tuple]:
    """Keep only the "Location" total row when a member is also forecast under a Loc child.

    ``rows`` are ``(product_code_raw, bu_code, location_code, value)`` for ONE target
    month and snapshot. A few Vet members (ITEM_CMWS, ITEM_CMDT-60, ...) carry the
    same forecast under both LOC1080 and the "Location" total; summing both doubled
    their marketing forecast. D200 TOTAL CASEWORK is exempt: its LOC1020/LOC1080 rows
    are distinct products and a "Location" casework row would not map.
    """
    def key(r):
        return normalize_code(r[0]), normalize_bu(r[1])

    has_total = {key(r) for r in rows if normalize_code(r[2]) == "LOCATION"}
    kept = []
    for r in rows:
        raw, bu = key(r)
        if (raw, bu) in has_total and normalize_code(r[2]) != "LOCATION" \
                and not (bu == "D200" and raw == "TOTAL CASEWORK"):
            continue
        kept.append(r)
    return kept


def fetch_marketing_map(
    cur,
    target_month: date,
    snapshot_month: date,
    alias_map: dict[tuple[str, str], str],
    canon_map: dict[str, str],
) -> tuple[dict[tuple[str, str], float], dict[str, int]]:
    """Committed marketing quantity per canonical (group_key, bu) at the given snapshot.

    Returns (marketing_map, coverage) where coverage counts mapped/unmapped raw rows.
    Rows that do not map through the catalog alias list (ITEM_-level orphans,
    marketing-only rollups like 'ACCESSORIES') are excluded and counted.
    """
    cur.execute(
        "SELECT product_code_raw, bu_code, location_code, SUM(forecast_quantity) "
        "FROM dbo.vw_marketing_forecast_monthly_2026_history "
        "WHERE forecast_month = ? AND snapshot_month = ? "
        "GROUP BY product_code_raw, bu_code, location_code",
        target_month,
        snapshot_month,
    )
    marketing: dict[tuple[str, str], float] = {}
    mapped = 0
    unmapped = 0
    for raw_code, bu_code, location_code, quantity in drop_location_child_duplicates(cur.fetchall()):
        raw = normalize_code(raw_code)
        bu = normalize_bu(bu_code)
        location = normalize_code(location_code)
        group: Optional[str] = None
        if bu == "D200" and raw == "TOTAL CASEWORK":
            # 2026-05 grain change: one generic casework row split by location.
            target_group = _CASEWORK_LOCATION_MAP.get(location)
            if target_group is not None:
                group = apply_canonical_case(target_group, canon_map)
        else:
            group = alias_map.get((raw, bu))
        if group is None:
            unmapped += 1
            continue
        mapped += 1
        key = (group, bu)
        value = _to_float(quantity)
        if value is not None:
            marketing[key] = marketing.get(key, 0.0) + value
        else:
            marketing.setdefault(key, 0.0)
    return marketing, {"mapped_rows": mapped, "unmapped_rows": unmapped}


def fetch_actuals_map(cur, month: date, canon_map: dict[str, str]) -> dict[tuple[str, str], float]:
    """Units actuals per canonical (product, bu), keeping only the newest load.

    ``fact_actuals_monthly`` can carry casing-duplicate rows for one SKU/month
    from two loads (the 2026-07 case-twin incident). Blindly summing collisions
    doubles the actual, so for each canonical key only rows from the max
    ``load_dtm`` count; genuinely distinct raw codes sharing that load still sum
    (true aggregation). Mirrors ``scripts.sql.dedupe_actuals_case_twins``.
    """
    cur.execute(
        "SELECT product_code, bu_code, actuals, load_dtm FROM dbo.fact_actuals_monthly "
        "WHERE month_start = ?",
        month,
    )
    latest_ld: dict[tuple[str, str], datetime] = {}
    buckets: dict[tuple[str, str], dict[str, float]] = {}
    for product_code, bu_code, actuals, load_dtm in cur.fetchall():
        product = apply_canonical_case(normalize_code(product_code), canon_map)
        bu = normalize_bu(bu_code)
        if not product or not bu:
            continue
        value = _to_float(actuals)
        if value is None:
            continue
        key = (product, bu)
        ld = load_dtm or datetime.min
        raw = normalize_code(product_code)
        current = latest_ld.get(key)
        if current is None or ld > current:
            latest_ld[key] = ld
            buckets[key] = {raw: value}
        elif ld == current:
            buckets[key][raw] = value
    return {k: sum(v.values()) for k, v in buckets.items()}


def fetch_marketing_dollars_map(
    cur,
    target_month: date,
    snapshot_month: date,
    alias_map: dict[tuple[str, str], str],
    canon_map: dict[str, str],
) -> dict[tuple[str, str], float]:
    """Committed marketing DOLLARS per canonical (group_key, bu) at the snapshot.

    Mirror of :func:`fetch_marketing_map` but summing ``forecast_dollars``.
    Dollar-mode SKUs (casework, kennels, ...) carry their marketing forecast in
    this column; ``forecast_quantity`` is 0 for them, so readers comparing
    dollar-mode SKUs MUST use this map (the quantity map reads them as 0).
    """
    cur.execute(
        "SELECT product_code_raw, bu_code, location_code, SUM(forecast_dollars) "
        "FROM dbo.vw_marketing_forecast_monthly_2026_history "
        "WHERE forecast_month = ? AND snapshot_month = ? "
        "GROUP BY product_code_raw, bu_code, location_code",
        target_month,
        snapshot_month,
    )
    out: dict[tuple[str, str], float] = {}
    for raw_code, bu_code, location_code, dollars in drop_location_child_duplicates(cur.fetchall()):
        raw = normalize_code(raw_code)
        bu = normalize_bu(bu_code)
        location = normalize_code(location_code)
        if bu == "D200" and raw == "TOTAL CASEWORK":
            target_group = _CASEWORK_LOCATION_MAP.get(location)
            group = apply_canonical_case(target_group, canon_map) if target_group else None
        else:
            group = alias_map.get((raw, bu))
        if group is None:
            continue
        value = _to_float(dollars)
        key = (group, bu)
        if value is not None:
            out[key] = out.get(key, 0.0) + value
        else:
            out.setdefault(key, 0.0)
    return out


# --------------------------------------------------------------------------- #
# Table / write plumbing
# --------------------------------------------------------------------------- #
def table_exists(cur, table_name: str) -> bool:
    cur.execute(
        "SELECT 1 FROM information_schema.tables WHERE lower(table_name) = lower(?)",
        table_name,
    )
    return cur.fetchone() is not None


def ensure_fva_table(cur, backend: str) -> None:
    if backend == "postgres":
        cur.execute(POSTGRES_DDL)
        cur.execute(POSTGRES_INDEX_DDL)
    else:
        cur.execute(SQLSERVER_DDL)
    cur.execute(
        "SELECT 1 FROM information_schema.columns "
        "WHERE lower(table_name) = lower(?) AND lower(column_name) = 'measure'",
        TABLE_NAME,
    )
    if cur.fetchone() is None:
        raise RuntimeError(
            f"dbo.{TABLE_NAME} has no 'measure' column. Apply "
            "db_architecture/sql_migrations/20261001_fva_measure.sql (Postgres) or the "
            "sql_server_setup.sql ALTER (SQL Server) first, so dollar-graded rows can be "
            "told apart from unit rows."
        )


def existing_pair_counts(cur, months: list[date], lags: list[int]) -> dict[tuple[date, int], int]:
    """Rows already GRADED per (month, lag): stats rows with BOTH an actual and an error.

    Only graded rows count toward the idempotent skip. A block built before the
    month's actuals landed (actual NULL), or holding only marketing-side placeholders
    (stats forecast/abs_error NULL), is therefore rebuilt automatically on the next run
    instead of being preserved forever (Codex HIL findings, 2026-09-14).
    """
    counts: dict[tuple[date, int], int] = {}
    for month in months:
        for lag in lags:
            cur.execute(
                f"SELECT COUNT(*) FROM dbo.{TABLE_NAME} "
                "WHERE target_month = ? AND lag_months = ? AND forecaster = 'stats' "
                "AND actual IS NOT NULL AND abs_error IS NOT NULL",
                month,
                lag,
            )
            counts[(month, lag)] = int(cur.fetchone()[0])
    return counts


def insert_rows(cur, df: pd.DataFrame, batch_id: str) -> None:
    rows = [
        (
            row.target_month,
            row.product_code,
            row.bu_code,
            int(row.lag_months),
            row.forecaster,
            None if pd.isna(row.forecast_value) else float(row.forecast_value),
            None if pd.isna(row.actual) else float(row.actual),
            None if pd.isna(row.signed_error) else float(row.signed_error),
            None if pd.isna(row.abs_error) else float(row.abs_error),
            None if pd.isna(row.fva_vs_naive) else float(row.fva_vs_naive),
            None if row.source_ref is None or pd.isna(row.source_ref) else str(row.source_ref),
            batch_id,
            str(row.measure),
        )
        for row in df.itertuples(index=False)
    ]
    if not rows:
        return
    cur.executemany(
        f"""
        INSERT INTO dbo.{TABLE_NAME}
        (target_month,product_code,bu_code,lag_months,forecaster,forecast_value,actual,
         signed_error,abs_error,fva_vs_naive,source_ref,load_batch_id,measure)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows,
    )


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build dbo.fact_forecast_fva_monthly (stats vs marketing vs seasonal-naive FVA)."
    )
    parser.add_argument("--server", default=SQL_DEFAULTS.server)
    parser.add_argument("--database", default=SQL_DEFAULTS.database)
    parser.add_argument("--driver", default=SQL_DEFAULTS.driver)
    parser.add_argument(
        "--months",
        default=None,
        help="Closed months to build: 'YYYY-MM..YYYY-MM' range or comma list. Default: last closed month.",
    )
    parser.add_argument("--lags", default="1,3", help="Comma list of lag months (default '1,3').")
    parser.add_argument("--dry-run", action="store_true", help="Build + print summary; no SQL writes.")
    parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Scoped DELETE+INSERT for the requested (month, lag) pairs; without it existing pairs are skipped.",
    )
    return parser.parse_args()


def build_month_lag(
    cur,
    target_month: date,
    lag: int,
    run_dates: dict[str, date],
    canon_map: dict[str, str],
    alias_map: dict[tuple[str, str], str],
    uom_map: dict[tuple[str, str], str],
) -> tuple[pd.DataFrame, dict]:
    cutoff_month = add_months(target_month, -lag)
    stats_rows = fetch_stats_rows(cur, target_month)
    stats_map = build_stats_map(stats_rows, run_dates, cutoff_month, canon_map)
    marketing_map, marketing_coverage = fetch_marketing_map(
        cur, target_month, cutoff_month, alias_map, canon_map
    )
    actual_map = fetch_actuals_map(cur, target_month, canon_map)
    naive_map = fetch_actuals_map(cur, add_months(target_month, -12), canon_map)

    # Dollar-mode SKUs are graded in dollars: stats forecast and actuals are already
    # dollars; marketing comes from forecast_dollars (forecast_quantity is 0 for them).
    universe = set(stats_map) | set(marketing_map)
    measure_map = {k: measure_for(k, uom_map) for k in universe}
    dollar_keys = {k for k, m in measure_map.items() if m == "dollars"}
    if dollar_keys:
        dollars_map = fetch_marketing_dollars_map(
            cur, target_month, cutoff_month, alias_map, canon_map
        )
        marketing_map = {k: v for k, v in marketing_map.items() if k not in dollar_keys}
        for k in dollar_keys:
            if k in dollars_map:
                marketing_map[k] = dollars_map[k]
        for k in set(dollars_map) - universe:
            if measure_for(k, uom_map) == "dollars":
                marketing_map[k] = dollars_map[k]
                measure_map[k] = "dollars"
                dollar_keys.add(k)

    df = assemble_fva_rows(
        target_month, lag, stats_map, marketing_map, actual_map, naive_map, cutoff_month,
        measure_map=measure_map,
    )
    stats_rows = df[df["forecaster"] == "stats"] if not df.empty else df
    stats_graded = int(stats_rows.dropna(subset=["actual", "abs_error"]).shape[0]) if not df.empty else 0
    coverage = {
        "target_month": target_month.isoformat(),
        "lag_months": lag,
        "cutoff_month": cutoff_month.isoformat(),
        "stats_skus": len(stats_map),
        # stats rows that actually have an actual to grade against; 0 means the
        # target month's actuals are not loaded yet (block will be rebuilt next run).
        "stats_graded": stats_graded,
        "marketing_skus": len(marketing_map),
        "universe_skus": len(set(stats_map) | set(marketing_map)),
        "marketing_rows_mapped": marketing_coverage["mapped_rows"],
        "marketing_rows_unmapped": marketing_coverage["unmapped_rows"],
        "dollar_mode_skus_graded": len(dollar_keys),
        "rows": int(len(df)),
    }
    return df, coverage


def main() -> int:
    args = parse_args()
    months = parse_months(args.months)
    lags = parse_lags(args.lags)
    batch_id = str(uuid.uuid4())

    conn = connect(args.server, args.database, args.driver)
    try:
        cur = conn.cursor()
        backend = getattr(conn, "backend", "sqlserver")
        required = ["etl_load_audit", "fact_forecast_monthly", "fact_actuals_monthly", "dim_product"]
        missing = [t for t in required if not table_exists(cur, t)]
        if missing:
            raise RuntimeError(
                "Missing required SQL objects:\n" + "\n".join(f"- dbo.{x}" for x in missing)
            )

        canon_map = load_canonical_case_map(cur)
        alias_map, uom_map, family_map = load_catalog_maps(cur)
        run_dates = fetch_run_dates(cur)

        frames: list[pd.DataFrame] = []
        coverages: list[dict] = []
        for month in months:
            for lag in lags:
                df, coverage = build_month_lag(
                    cur, month, lag, run_dates, canon_map, alias_map, uom_map
                )
                frames.append(df)
                coverages.append(coverage)
        all_rows = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

        if args.dry_run:
            conn.rollback()
        else:
            ensure_fva_table(cur, backend)
            pair_counts = existing_pair_counts(cur, months, lags)
            skipped_pairs: list[str] = []
            written_pairs: list[str] = []
            manifest = {
                "load_scope": "forecast_fva_monthly",
                "months": [m.isoformat() for m in months],
                "lags": lags,
                "rebuild": bool(args.rebuild),
                "coverage": coverages,
            }
            cur.execute(
                "INSERT INTO dbo.etl_load_audit (load_batch_id,load_status,initiated_by,source_manifest,notes) "
                "VALUES (?,'RUNNING',SUSER_SNAME(),?,?)",
                batch_id,
                json.dumps(manifest),
                "fva_monthly_builder",
            )
            kept_frames: list[pd.DataFrame] = []
            for month in months:
                for lag in lags:
                    pair_df = all_rows[
                        (all_rows["target_month"] == month) & (all_rows["lag_months"] == lag)
                    ]
                    if pair_counts.get((month, lag), 0) > 0 and not args.rebuild:
                        skipped_pairs.append(f"{month.isoformat()}/lag{lag}")
                        continue
                    # scoped delete only - never table-wide
                    cur.execute(
                        f"DELETE FROM dbo.{TABLE_NAME} WHERE target_month = ? AND lag_months = ?",
                        month,
                        lag,
                    )
                    insert_rows(cur, pair_df, batch_id)
                    written_pairs.append(f"{month.isoformat()}/lag{lag}")
                    kept_frames.append(pair_df)
            cur.execute(
                "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),load_status='SUCCESS' "
                "WHERE load_batch_id=?",
                batch_id,
            )
            conn.commit()
            written_rows = int(sum(len(f) for f in kept_frames))
            print(
                json.dumps(
                    {
                        "load_batch_id": batch_id,
                        "backend": backend,
                        "rows_written": written_rows,
                        "pairs_written": written_pairs,
                        "pairs_skipped_existing": skipped_pairs,
                    },
                    indent=2,
                )
            )
    except Exception as ex:
        conn.rollback()
        if not args.dry_run:
            try:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE dbo.etl_load_audit SET load_finished_at_utc=SYSUTCDATETIME(),"
                    "load_status='FAILED',error_message=? WHERE load_batch_id=?",
                    str(ex),
                    batch_id,
                )
                conn.commit()
            except Exception:
                pass
        raise
    finally:
        conn.close()

    print("\n=== Coverage ===")
    print(json.dumps(coverages, indent=2))

    print("\n=== Per-BU summary (WAPE % / signed bias % / FVA>0 share %) ===")
    with pd.option_context("display.max_rows", None, "display.width", 200):
        print(summarize(all_rows).to_string(index=False))

        med_tables = {
            key: "D100 Medical Tables"
            for key, family in family_map.items()
            if key[1] == "D100" and str(family).strip().lower() == "medical tables"
        }
        if med_tables and not all_rows.empty:
            focus = all_rows[
                [
                    (p, b) in med_tables
                    for p, b in zip(all_rows["product_code"], all_rows["bu_code"], strict=True)
                ]
            ]
            if not focus.empty:
                print("\n=== D100 Medical Tables focus ===")
                print(summarize(focus, label_map=med_tables).to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
