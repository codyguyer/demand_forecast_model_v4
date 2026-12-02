"""Essbase coverage pre-screen.

Reads the saved Smart View ad-hoc grids (never via Excel COM) and verifies, per
configured target workbook, that:

* every expected product has at least one member row (``member_present``),
* every required fiscal year carries all 12 months per member (``fy_complete``),
* the scoped period actually holds nonzero numeric data (``value_presence`` --
  the silent no-op / stale refresh detector),
* no member row is listed twice for the same period (``duplicate_member_rows``),
* raw members that carry value but map to no catalog product are surfaced
  (``unmapped_members_with_value``), and, post-load,
* the active ``dim_product`` roster is present in the loaded fact tables
  (``sql_roster_coverage``).

The member list inside a grid is frozen in the workbook (a refresh only re-pulls
values for members already typed in), so a product added to the catalog but never
added to the grid produces zero rows end-to-end and, without this screen, silently
gets no forecast. This module is pure logic: the CLI in
``scripts/preflight/check_essbase_coverage.py`` wires it to config, SQL and the
pipeline gate contract. Nothing here writes into a workbook.
"""

from __future__ import annotations

import csv
import fnmatch
import inspect
import json
import math
import numbers
import re
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

import pandas as pd

from .data_prep import normalize_code
from .paths import REPO_ROOT

SCHEMA_VERSION = 1

MONTH_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}
MONTH_NAMES = {v: k.title() for k, v in MONTH_MAP.items()}

_SCH_SHP_RE = re.compile(r"^SCH_SHP_DT_([A-Z]{3})_(\d{4})$")
_MON_YY_RE = re.compile(r"^([A-Za-z]{3})\s*[-']?\s*(\d{2,4})$")
_FY_RE = re.compile(r"FY\s*(\d{2,4})", re.IGNORECASE)
_PERDAY_RE = re.compile(r"P(\d{1,2})\s*-\s*DY(\d{1,2})", re.IGNORECASE)

FRAME_COLUMNS = [
    "sheet", "excel_row", "member_raw", "member_norm", "bu_norm",
    "fy", "month", "measure", "value", "bucket", "segment",
]

STATUS_ORDER = {"pass": 0, "skip": 0, "warn": 1, "fail": 2}


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _ingest():
    """Lazy import of the production mapping helpers (scripts.ingest.*).

    ``src`` normally must not depend on ``scripts``, but the catalog->group_key
    resolution MUST be the production one so the screen agrees with the loaders.
    Imported lazily so unit tests of the pure checks never need the scripts tree.
    """
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts.ingest import build_actuals_bookings_from_raw as ingest  # noqa: WPS433

    return ingest


def build_catalog_maps_compat(catalog_path: Path):
    """``build_catalog_maps`` with the dev/prod signature difference absorbed.

    Dev accepts ``canon_map``; passing ``{}`` skips the dim_product round-trip so
    the screen stays offline. Prod (older) has no such kwarg.
    """
    ingest = _ingest()
    params = inspect.signature(ingest.build_catalog_maps).parameters
    if "canon_map" in params:
        return ingest.build_catalog_maps(catalog_path, canon_map={})
    return ingest.build_catalog_maps(catalog_path)


def parse_fiscal_year(value: object) -> Optional[int]:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    digits = re.sub(r"\D", "", str(value))
    if not digits:
        return None
    year = int(digits)
    return 2000 + year if year < 100 else year


def parse_month_token(value: object) -> Optional[int]:
    text = normalize_code(value)
    if not text:
        return None
    return MONTH_MAP.get(text[:3])


def strip_prefix(value: str) -> str:
    return re.sub(r"^(PROD|ITEM)[_-]?", "", value or "", flags=re.IGNORECASE)


def _is_number(value: object) -> bool:
    """Real numeric scalar (Python or numpy), excluding bool and NaN. pandas hands
    back numpy.int64 for integer columns, which is NOT an ``int`` subclass."""
    if isinstance(value, (bool, str, bytes)) or value is None:
        return False
    if not isinstance(value, numbers.Real):
        return False
    try:
        return not pd.isna(value)
    except (TypeError, ValueError):
        return False


def last_complete_month(as_of: date) -> pd.Timestamp:
    first = pd.Timestamp(year=as_of.year, month=as_of.month, day=1)
    return first - pd.offsets.MonthBegin(1)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------------- #
# Config dataclasses
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SheetSpec:
    name: str
    layout_args: Mapping[str, Any] = field(default_factory=dict)
    measure: Optional[str] = None
    required: bool = True
    skip_reason: Optional[str] = None  # listed but deliberately not screened


@dataclass(frozen=True)
class FyRule:
    kind: str = "last_n_fy"  # last_n_fy | current_fy_only
    n: int = 5
    next_fy_from_month: Optional[int] = None

    def required_fys(self, as_of: date) -> list[int]:
        year = as_of.year
        if self.kind == "current_fy_only":
            fys = [year]
        elif self.kind == "last_n_fy":
            fys = list(range(year - max(int(self.n), 1) + 1, year + 1))
        else:
            raise ValueError(f"Unknown fy_rule kind: {self.kind!r}")
        if self.next_fy_from_month and as_of.month >= int(self.next_fy_from_month):
            fys.append(year + 1)
        return fys


@dataclass(frozen=True)
class RosterSpec:
    source: str = "catalog"  # catalog | dim_product | constant | prior_snapshot
    path: Optional[Path] = None
    discontinued: Optional[Path] = None
    members: tuple[str, ...] = ()
    bu: Optional[str] = None
    table: Optional[str] = None
    product_col: str = "product_code"
    bu_col: str = "bu_code"
    snapshot_col: str = "snapshot_month"
    segment_col: Optional[str] = None  # prior_snapshot: identity = product|segment (e.g. location)
    match: str = "catalog"  # catalog | token (prefix-insensitive literal match)


@dataclass(frozen=True)
class CheckSpec:
    name: str
    severity: str = "fail"  # fail | warn
    params: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class SqlTableSpec:
    name: str
    sql: str
    params_from: str = "none"  # none | snapshot_month | last_12_months
    bu_alias: Mapping[str, str] = field(default_factory=dict)
    severity: str = "fail"


@dataclass(frozen=True)
class CoverageTarget:
    key: str
    layout: str  # row_grid | column_grid | shipments_hierarchy | sql
    workbook: Optional[Path] = None
    sheets: tuple[SheetSpec, ...] = ()
    roster: RosterSpec = field(default_factory=RosterSpec)
    fy_rule: FyRule = field(default_factory=FyRule)
    checks: tuple[CheckSpec, ...] = ()
    tables: tuple[SqlTableSpec, ...] = ()
    default: bool = True
    phase: str = "pre_load"  # pre_load | post_load
    tags: tuple[str, ...] = ()
    required: bool = True
    bu_default: Optional[str] = None
    # Roster BU literal -> grid BU literal (e.g. catalog 'Division' rows sit under
    # D200 in the shipments hierarchy). Applied to the roster before workbook checks.
    bu_alias: Mapping[str, str] = field(default_factory=dict)
    # Grid BU literal -> roster BU literal, applied to the parsed grid frame before
    # members are resolved (e.g. the actuals/bookings "(Division)" sheets hold the
    # all-BU Division member, which the catalog labels D200).
    grid_bu_alias: Mapping[str, str] = field(default_factory=dict)
    description: str = ""


@dataclass
class CoverageConfig:
    targets: list[CoverageTarget]
    policy_default: str = "warn"
    month_close_grace_days: int = 0
    allowlist: Optional[Path] = None
    catalog: Optional[Path] = None
    discontinued: Optional[Path] = None
    base_dir: Path = REPO_ROOT
    source_path: Optional[Path] = None


class _SafeVars(dict):
    """format_map helper: unknown {placeholders} are left untouched."""

    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


_PATH_VARS: dict[str, str] = {}


def _resolve_path(value: Optional[str], base_dir: Path) -> Optional[Path]:
    if not value:
        return None
    text = str(value).format_map(_SafeVars(_PATH_VARS))
    p = Path(text)
    return p if p.is_absolute() else (base_dir / p)


def load_coverage_config(path: Path, base_dir: Optional[Path] = None, path_vars: Optional[Mapping[str, str]] = None) -> CoverageConfig:
    """``path_vars`` substitute ``{name}`` placeholders in every path of the config
    (e.g. ``env_suffix`` = "" | "_dev" so the dev dashboards screen THEIR workbooks,
    never the production copies)."""
    import yaml  # type: ignore

    _PATH_VARS.clear()
    _PATH_VARS.update({"env_suffix": ""})
    _PATH_VARS.update({str(k): str(v) for k, v in (path_vars or {}).items()})
    payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(payload, dict) or "targets" not in payload:
        raise ValueError(f"Coverage config must be a mapping with a 'targets' key: {path}")
    root = Path(base_dir) if base_dir else _resolve_path(payload.get("base_dir"), Path(path).resolve().parent) or REPO_ROOT
    roster_defaults = payload.get("roster_defaults") or {}
    catalog = _resolve_path(roster_defaults.get("catalog"), root)
    discontinued = _resolve_path(roster_defaults.get("discontinued"), root)

    targets: list[CoverageTarget] = []
    for key, raw in (payload.get("targets") or {}).items():
        raw = raw or {}
        sheets = []
        for s in raw.get("sheets") or []:
            s = dict(s)
            name = s.pop("name")
            measure = s.pop("measure", None)
            required = bool(s.pop("required", True))
            skip_reason = s.pop("skip_reason", None)
            sheets.append(SheetSpec(name=name, layout_args=s, measure=measure, required=required, skip_reason=skip_reason))
        r = dict(raw.get("roster") or {})
        roster = RosterSpec(
            source=str(r.get("source", "catalog")),
            path=_resolve_path(r.get("path"), root) or catalog,
            discontinued=_resolve_path(r.get("discontinued"), root) or discontinued,
            members=tuple(str(m) for m in (r.get("members") or [])),
            bu=r.get("bu"),
            table=r.get("table"),
            product_col=str(r.get("product_col", "product_code")),
            bu_col=str(r.get("bu_col", "bu_code")),
            snapshot_col=str(r.get("snapshot_col", "snapshot_month")),
            segment_col=r.get("segment_col"),
            match=str(r.get("match", "catalog" if str(r.get("source", "catalog")) in {"catalog", "dim_product"} else "token")),
        )
        f = dict(raw.get("fy_rule") or {})
        fy_rule = FyRule(kind=str(f.get("kind", "last_n_fy")), n=int(f.get("n", 5)), next_fy_from_month=f.get("next_fy_from_month"))
        checks = []
        for cname, craw in (raw.get("checks") or {}).items():
            if isinstance(craw, str):
                checks.append(CheckSpec(name=cname, severity=craw))
            else:
                craw = dict(craw or {})
                sev = str(craw.pop("severity", "fail"))
                checks.append(CheckSpec(name=cname, severity=sev, params=craw))
        tables = tuple(
            SqlTableSpec(
                name=str(t["name"]),
                sql=str(t["sql"]),
                params_from=str(t.get("params_from", "none")),
                bu_alias={str(k).upper(): str(v).upper() for k, v in (t.get("bu_alias") or {}).items()},
                severity=str(t.get("severity", "fail")),
            )
            for t in (raw.get("tables") or [])
        )
        targets.append(
            CoverageTarget(
                key=str(key),
                layout=str(raw.get("layout", "row_grid")),
                workbook=_resolve_path(raw.get("workbook"), root),
                sheets=tuple(sheets),
                roster=roster,
                fy_rule=fy_rule,
                checks=tuple(checks),
                tables=tables,
                default=bool(raw.get("default", True)),
                phase=str(raw.get("phase", "post_load" if str(raw.get("layout")) == "sql" else "pre_load")),
                tags=tuple(str(t) for t in (raw.get("tags") or [])),
                required=bool(raw.get("required", True)),
                bu_default=raw.get("bu_default"),
                bu_alias={str(k).upper(): str(v).upper() for k, v in (raw.get("bu_alias") or {}).items()},
                grid_bu_alias={str(k).upper(): str(v).upper() for k, v in (raw.get("grid_bu_alias") or {}).items()},
                description=str(raw.get("description", "")),
            )
        )
    # The allowlist is CONFIG that travels with the YAML, not data that lives with
    # the workbooks: when --base-dir points at another repo's workbooks (screening
    # prod grids with the dev checker) keep using the allowlist next to this config.
    allowlist_raw = payload.get("allowlist")
    allowlist: Optional[Path] = None
    if allowlist_raw:
        config_root = Path(path).resolve().parent.parent
        candidates = [_resolve_path(allowlist_raw, root), _resolve_path(allowlist_raw, config_root), _resolve_path(allowlist_raw, Path(path).resolve().parent)]
        allowlist = next((c for c in candidates if c and c.exists()), candidates[0])
    return CoverageConfig(
        targets=targets,
        policy_default=str(payload.get("policy_default", "warn")),
        month_close_grace_days=int(payload.get("month_close_grace_days", 0) or 0),
        allowlist=allowlist,
        catalog=catalog,
        discontinued=discontinued,
        base_dir=root,
        source_path=Path(path),
    )


# --------------------------------------------------------------------------- #
# Layout adapters -> long frame
# --------------------------------------------------------------------------- #


def _empty_frame() -> pd.DataFrame:
    return pd.DataFrame(columns=FRAME_COLUMNS)


def _finish_frame(records: list[dict[str, Any]]) -> pd.DataFrame:
    if not records:
        return _empty_frame()
    df = pd.DataFrame.from_records(records)
    for col in FRAME_COLUMNS:
        if col not in df.columns:
            df[col] = None
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df["fy"] = pd.to_numeric(df["fy"], errors="coerce").astype("Int64")
    df["month"] = pd.to_numeric(df["month"], errors="coerce").astype("Int64")
    return df[FRAME_COLUMNS]


def read_row_grid(
    path: Path,
    sheet: str,
    skiprows: int,
    columns: Optional[Mapping[str, Any]] = None,
    measure: Optional[str] = None,
    bu_default: Optional[str] = None,
) -> pd.DataFrame:
    """Row-oriented Smart View grid: one row per member x BU x month x FY.

    Default column map mirrors ``load_raw_sheet`` in the actuals ingest
    (member | Division | Month | FY | value). ``columns.value`` may be a list of
    ``[col_idx, measure_name]`` pairs for long/tidy sheets carrying several
    measures (e.g. Marketing Forecast Data). ``excel_row`` is 1-based.
    """
    cols = {"member": 0, "bu": 1, "month": 2, "fy": 3, "value": 4}
    cols.update(dict(columns or {}))
    raw = pd.read_excel(path, sheet_name=sheet, header=None, skiprows=int(skiprows))
    value_spec = cols["value"]
    if isinstance(value_spec, (list, tuple)):
        value_cols = [(int(v[0]), str(v[1])) if isinstance(v, (list, tuple)) else (int(v), measure or "value") for v in value_spec]
    else:
        value_cols = [(int(value_spec), measure or "value")]

    records: list[dict[str, Any]] = []
    for idx, row in raw.iterrows():
        member = row.iloc[cols["member"]] if cols["member"] < len(row) else None
        month_raw = row.iloc[cols["month"]] if cols["month"] < len(row) else None
        fy_raw = row.iloc[cols["fy"]] if cols["fy"] < len(row) else None
        if pd.isna(member) or pd.isna(month_raw) or pd.isna(fy_raw):
            continue
        bu_raw = row.iloc[cols["bu"]] if cols.get("bu") is not None and cols["bu"] < len(row) else None
        bu_norm = normalize_code(bu_raw) if bu_raw is not None and not pd.isna(bu_raw) else normalize_code(bu_default)
        fy = parse_fiscal_year(fy_raw)
        month = parse_month_token(month_raw)
        if fy is None or month is None:
            continue
        excel_row = int(skiprows) + int(idx) + 1
        segment = None
        seg_idx = cols.get("segment")
        if seg_idx is not None and int(seg_idx) < len(row):
            # e.g. the location column in Marketing Forecast Data: the same product
            # legitimately repeats per location, so it is part of the duplicate key.
            segment = normalize_code(row.iloc[int(seg_idx)]) or None
        member_raw = str(member)
        member_norm = normalize_code(member)
        if cols.get("segment_in_key") and segment:
            # each (product, location) block is its own member: a block that vanishes
            # while the product survives at another location must still be a gap.
            member_raw = f"{member_raw.strip()}|{segment}"
            member_norm = f"{member_norm}|{segment}"
        for col_idx, mname in value_cols:
            value = row.iloc[col_idx] if col_idx < len(row) else None
            records.append(
                {
                    "sheet": sheet,
                    "excel_row": excel_row,
                    "member_raw": member_raw,
                    "member_norm": member_norm,
                    "bu_norm": bu_norm,
                    "fy": fy,
                    "month": month,
                    "measure": mname,
                    "value": value if _is_number(value) else float("nan"),
                    "bucket": None,
                    "segment": segment,
                }
            )
    return _finish_frame(records)


def _parse_period_header(kind: str, fy_value: object, month_value: object) -> tuple[Optional[int], Optional[int]]:
    if kind == "fy_month":
        return parse_fiscal_year(fy_value), parse_month_token(month_value)
    if kind == "mon_yy":
        text = str(month_value or "").strip()
        m = _MON_YY_RE.match(text)
        if not m:
            return None, None
        return parse_fiscal_year(m.group(2)), parse_month_token(m.group(1))
    if kind == "sch_shp":
        m = _SCH_SHP_RE.match(normalize_code(month_value))
        if not m:
            return None, None
        return int(m.group(2)), MONTH_MAP.get(m.group(1))
    if kind == "date":
        try:
            ts = pd.Timestamp(month_value)
        except Exception:  # noqa: BLE001
            return None, None
        if pd.isna(ts):
            return None, None
        return int(ts.year), int(ts.month)
    raise ValueError(f"Unknown period_kind: {kind!r}")


def read_column_grid(
    path: Path,
    sheet: str,
    *,
    data_row: int,
    month_row: Optional[int] = None,
    fy_row: Optional[int] = None,
    member_axis: str = "rows",
    member_col: int = 1,
    member_row: Optional[int] = None,
    data_col_start: int = 2,
    period_kind: str = "fy_month",
    fy_col: Optional[int] = None,
    day_col: Optional[int] = None,
    bu_default: Optional[str] = None,
    measure: Optional[str] = None,
    only_rows: Optional[Sequence[int]] = None,
) -> pd.DataFrame:
    """Column-oriented grids (openpyxl, cached values only).

    ``member_axis='rows'``: members down ``member_col``, periods across columns
    from ``data_col_start`` described by ``fy_row``/``month_row`` (FY forward-
    filled across columns). ``member_axis='columns'``: members across
    ``member_row``, one row per day with FY in ``fy_col`` (``FYxx``) and the
    period in ``day_col`` (``Pmm-DYdd``). A cell counts only when it is an
    int/float -- ``'#REF!'`` and other error strings never count.
    """
    from openpyxl import load_workbook

    wb = load_workbook(path, read_only=True, data_only=True)
    try:
        if sheet not in wb.sheetnames:
            raise KeyError(f"Sheet not found: {sheet!r} in {path}")
        rows = list(wb[sheet].iter_rows(values_only=True))
    finally:
        wb.close()
    width = max((len(r) for r in rows), default=0)

    def cell(r: int, c: int) -> object:
        if r < 0 or r >= len(rows):
            return None
        row = rows[r]
        return row[c] if c < len(row) else None

    records: list[dict[str, Any]] = []
    bu_norm = normalize_code(bu_default)
    mname = measure or "value"
    if member_axis == "rows":
        if month_row is None:
            raise ValueError("member_axis='rows' requires month_row")
        periods: list[tuple[int, Optional[int], Optional[int]]] = []
        current_fy: Optional[int] = None
        for c in range(int(data_col_start) - 1, width):
            fy_val = cell(int(fy_row) - 1, c) if fy_row else None
            if fy_val is not None and str(fy_val).strip():
                parsed = parse_fiscal_year(fy_val)
                if parsed is not None:
                    current_fy = parsed
            fy, month = _parse_period_header(period_kind, current_fy if fy_row else None, cell(int(month_row) - 1, c))
            if period_kind == "fy_month" and fy is None:
                fy = current_fy
            if month is None:
                continue
            periods.append((c, fy, month))
        row_indexes = [int(r) - 1 for r in only_rows] if only_rows else range(int(data_row) - 1, len(rows))
        for r in row_indexes:
            member = cell(r, int(member_col) - 1)
            if member is None or not str(member).strip():
                continue
            for c, fy, month in periods:
                value = cell(r, c)
                records.append(
                    {
                        "sheet": sheet, "excel_row": r + 1, "member_raw": str(member),
                        "member_norm": normalize_code(member), "bu_norm": bu_norm,
                        "fy": fy, "month": month, "measure": mname,
                        "value": value if _is_number(value) else float("nan"), "bucket": None,
                    }
                )
    elif member_axis == "columns":
        if member_row is None or fy_col is None or day_col is None:
            raise ValueError("member_axis='columns' requires member_row, fy_col and day_col")
        members: list[tuple[int, str]] = []
        for c in range(int(data_col_start) - 1, width):
            m = cell(int(member_row) - 1, c)
            if m is not None and str(m).strip():
                members.append((c, str(m)))
        for r in range(int(data_row) - 1, len(rows)):
            fy_m = _FY_RE.search(str(cell(r, int(fy_col) - 1) or ""))
            day_m = _PERDAY_RE.search(str(cell(r, int(day_col) - 1) or ""))
            if not fy_m or not day_m:
                continue
            fy = parse_fiscal_year(fy_m.group(1))
            month = int(day_m.group(1))
            for c, member in members:
                value = cell(r, c)
                records.append(
                    {
                        "sheet": sheet, "excel_row": r + 1, "member_raw": member,
                        "member_norm": normalize_code(member), "bu_norm": bu_norm,
                        "fy": fy, "month": month, "measure": mname,
                        "value": value if _is_number(value) else float("nan"), "bucket": None,
                    }
                )
    else:
        raise ValueError(f"Unknown member_axis: {member_axis!r}")
    return _finish_frame(records)


def read_shipments_hierarchy(
    path: Path,
    sheet: str,
    *,
    header_row: int,
    data_row: int,
    kind: str = "scheduled",
    geography: Optional[str] = "Americas",
) -> pd.DataFrame:
    """v4 shipments workbook: BU | Geography | Location | Product | Metric, then
    month buckets (``SCH_SHP_DT_MON_YYYY``) or backlog buckets across columns.

    ``header_row``/``data_row`` are 0-based frame indexes, exactly as the
    shipments loader's ``SCHEDULED_SPECS``/``UNSCHEDULED_SPECS`` express them.
    Reuses the loader's casework location split and geography filter.
    """
    ingest_ship = _shipments_loader()
    raw = pd.read_excel(path, sheet_name=sheet, header=None)
    if raw.shape[0] <= int(header_row):
        return _empty_frame()
    header_values = raw.iloc[int(header_row), 5:]
    columns: list[tuple[int, Optional[int], Optional[int], Optional[str]]] = []
    for col_idx, header_value in zip(range(5, raw.shape[1]), header_values.tolist(), strict=False):
        if kind == "scheduled":
            fy, month = _parse_period_header("sch_shp", None, header_value)
            if month is not None:
                columns.append((col_idx, fy, month, None))
        else:
            bucket = ingest_ship._normalize_bucket_name(header_value)
            if bucket:
                columns.append((col_idx, None, None, bucket))
    body = raw.iloc[int(data_row):, :5].copy()
    body.columns = ["raw_bu_code", "geography", "location", "raw_product_code", "metric_name"]
    body = ingest_ship._apply_geography_filter(body, geography)
    body = body.dropna(subset=["raw_product_code"]).copy()
    records: list[dict[str, Any]] = []
    for row_idx, row in body.iterrows():
        bu_norm = normalize_code(row["raw_bu_code"])
        product = row["raw_product_code"]
        effective = ingest_ship._resolve_split_product(row["raw_bu_code"], row["location"], product)
        measure = ingest_ship._metric_to_measure(row["metric_name"]) or "unknown"
        segment = normalize_code(row["location"]) or None
        for col_idx, fy, month, bucket in columns:
            value = raw.iat[row_idx, col_idx]
            records.append(
                {
                    "sheet": sheet, "excel_row": int(row_idx) + 1, "member_raw": str(effective),
                    "member_norm": normalize_code(effective), "bu_norm": bu_norm,
                    "fy": fy, "month": month, "measure": measure,
                    "value": value if _is_number(value) else float("nan"), "bucket": bucket,
                    "segment": segment,
                }
            )
    return _finish_frame(records)


def _shipments_loader():
    root = str(REPO_ROOT)
    if root not in sys.path:
        sys.path.insert(0, root)
    from scripts.sql import load_shipments_only_to_sql as ship  # noqa: WPS433

    return ship


def read_target_frame(target: CoverageTarget) -> tuple[pd.DataFrame, list[dict[str, Any]]]:
    """Read every screened sheet of a workbook target into one frame.

    Returns ``(frame, sheet_infos)``; sheets with ``skip_reason`` are listed but
    not read. Missing sheets raise unless ``required: false``.
    """
    frames: list[pd.DataFrame] = []
    infos: list[dict[str, Any]] = []
    if target.workbook is None:
        raise ValueError(f"Target {target.key} has no workbook")
    for spec in target.sheets:
        info: dict[str, Any] = {"name": spec.name, "measure": spec.measure, "rows": 0, "members": 0, "fys": []}
        if spec.skip_reason:
            info["skipped"] = spec.skip_reason
            infos.append(info)
            continue
        args = dict(spec.layout_args)
        try:
            if target.layout == "row_grid":
                df = read_row_grid(
                    target.workbook, spec.name, skiprows=int(args.pop("skiprows", 0)),
                    columns=args.pop("columns", None), measure=spec.measure,
                    bu_default=args.pop("bu_default", target.bu_default),
                )
            elif target.layout == "column_grid":
                df = read_column_grid(
                    target.workbook, spec.name, measure=spec.measure,
                    bu_default=args.pop("bu_default", target.bu_default), **args,
                )
            elif target.layout == "shipments_hierarchy":
                df = read_shipments_hierarchy(target.workbook, spec.name, **args)
            else:
                raise ValueError(f"Unknown layout {target.layout!r} for target {target.key}")
        except (KeyError, ValueError) as exc:
            if "Sheet not found" in str(exc) or "Worksheet named" in str(exc):
                if spec.required:
                    raise
                info["skipped"] = f"sheet missing: {exc}"
                infos.append(info)
                continue
            raise
        info["rows"] = int(len(df))
        info["members"] = int(df["member_norm"].nunique()) if len(df) else 0
        info["fys"] = sorted(int(x) for x in df["fy"].dropna().unique()) if len(df) else []
        infos.append(info)
        frames.append(df)
    frame = pd.concat(frames, ignore_index=True) if frames else _empty_frame()
    if target.grid_bu_alias and not frame.empty:
        frame["bu_norm"] = frame["bu_norm"].map(lambda b: target.grid_bu_alias.get(b, b))
    return frame, infos


# --------------------------------------------------------------------------- #
# Rosters + member resolution
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RosterEntry:
    group_key: str
    group_norm: str
    bu_norm: str
    sku_tokens: tuple[str, ...] = ()
    feature_mode: str = "quantity"


@dataclass
class Roster:
    source: str
    entries: list[RosterEntry]
    archived_pairs: int = 0
    discontinued_excluded: int = 0

    def pairs(self) -> set[tuple[str, str]]:
        return {(e.group_norm, e.bu_norm) for e in self.entries}

    def by_pair(self) -> dict[tuple[str, str], RosterEntry]:
        return {(e.group_norm, e.bu_norm): e for e in self.entries}


def _load_discontinued_pairs(csv_path: Optional[Path]) -> set[tuple[str, str]]:
    if not csv_path or not Path(csv_path).exists():
        return set()
    df = pd.read_csv(csv_path)
    if not {"product_code", "bu_code"} <= set(df.columns):
        raise ValueError(f"Discontinued SKU file missing product_code/bu_code columns: {csv_path}")
    return {(normalize_code(p), normalize_code(b)) for p, b in zip(df["product_code"], df["bu_code"], strict=False) if normalize_code(p) and normalize_code(b)}


def _tokens(value: object) -> tuple[str, ...]:
    if isinstance(value, str) and value.strip():
        return tuple(t.strip() for t in value.split("|") if t.strip())
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return ()
    return (str(value).strip(),)


def _roster_from_catalog_frame(df: pd.DataFrame, source: str, discontinued: set[tuple[str, str]]) -> Roster:
    from .discontinued import normalize_catalog_forecast_status

    required = {"group_key", "business_unit_code"}
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Catalog roster missing columns: {sorted(missing)}")
    df = normalize_catalog_forecast_status(df)
    entries: list[RosterEntry] = []
    archived = 0
    excluded = 0
    seen: set[tuple[str, str]] = set()
    for _, row in df.iterrows():
        g = normalize_code(row.get("group_key"))
        bu = normalize_code(row.get("business_unit_code"))
        if not g or not bu:
            continue
        if str(row.get("forecast_status", "active")).lower() != "active":
            archived += 1
            continue
        is_active = row.get("is_active", True)
        if isinstance(is_active, (bool, int)) and not bool(is_active):
            archived += 1
            continue
        if (g, bu) in discontinued:
            excluded += 1
            continue
        if (g, bu) in seen:
            continue
        seen.add((g, bu))
        entries.append(
            RosterEntry(
                group_key=str(row.get("group_key")).strip(),
                group_norm=g,
                bu_norm=bu,
                sku_tokens=_tokens(row.get("sku_list")),
                feature_mode=str(row.get("salesforce_feature_mode") or "quantity").strip().lower(),
            )
        )
    return Roster(source=source, entries=entries, archived_pairs=archived, discontinued_excluded=excluded)


def roster_from_catalog(catalog_path: Path, discontinued_csv: Optional[Path] = None) -> Roster:
    df = pd.read_excel(catalog_path)
    return _roster_from_catalog_frame(df, f"catalog:{Path(catalog_path).name}", _load_discontinued_pairs(discontinued_csv))


def roster_from_dim_product(conn: Any, discontinued_csv: Optional[Path] = None) -> Roster:
    cur = conn.cursor()
    cur.execute(
        "SELECT product_code, business_unit_code, sku_list, salesforce_feature_mode, is_active, forecast_status "
        "FROM dbo.dim_product"
    )
    rows = cur.fetchall()
    df = pd.DataFrame(
        [tuple(r) for r in rows],
        columns=["group_key", "business_unit_code", "sku_list", "salesforce_feature_mode", "is_active", "forecast_status"],
    )
    return _roster_from_catalog_frame(df, "dim_product", _load_discontinued_pairs(discontinued_csv))


def roster_constant(members: Iterable[str], bu: Optional[str] = None) -> Roster:
    entries = []
    for m in members:
        text = str(m).strip()
        if not text:
            continue
        entries.append(RosterEntry(group_key=text, group_norm=normalize_code(text), bu_norm=normalize_code(bu), sku_tokens=(text,)))
    return Roster(source="constant", entries=entries)


def roster_prior_snapshot(
    conn: Any,
    table: str,
    *,
    product_col: str,
    bu_col: str,
    snapshot_col: str,
    snapshot_month: str,
    segment_col: Optional[str] = None,
) -> Roster:
    """Products present in the previous load of ``table`` (e.g. Marketing Forecast
    Data): anything that vanished since the last snapshot is a coverage gap. With
    ``segment_col`` (location) the identity is ``product|segment`` per block."""
    cur = conn.cursor()
    seg_sql = f", {segment_col}" if segment_col else ""
    cur.execute(
        f"SELECT DISTINCT {product_col}, {bu_col}{seg_sql} FROM {table} WHERE {snapshot_col} = ?",
        (snapshot_month,),
    )
    entries = []
    for row in cur.fetchall():
        prod, bu = row[0], row[1]
        seg = normalize_code(row[2]) if segment_col and len(row) > 2 else ""
        g = normalize_code(prod)
        if not g:
            continue
        key = f"{str(prod).strip()}|{seg}" if seg else str(prod).strip()
        entries.append(RosterEntry(group_key=key, group_norm=f"{g}|{seg}" if seg else g, bu_norm=normalize_code(bu), sku_tokens=(key,)))
    return Roster(source=f"prior_snapshot:{table}@{snapshot_month}", entries=entries)


ResolverFn = Callable[[str, str], Optional[str]]


def catalog_resolver(catalog_maps: Any) -> ResolverFn:
    ingest = _ingest()

    def _resolve(member_raw: str, bu_norm: str) -> Optional[str]:
        g = ingest.map_group_key(member_raw, bu_norm, catalog_maps)
        return normalize_code(g) if g else None

    return _resolve


def token_resolver(roster: Roster) -> ResolverFn:
    """Literal member match for constant / prior-snapshot rosters: exact
    normalized token, or prefix-stripped (``Prod_224`` == ``224``)."""
    exact: dict[str, str] = {}
    stripped: dict[str, str] = {}
    for e in roster.entries:
        for tok in e.sku_tokens or (e.group_key,):
            exact.setdefault(normalize_code(tok), e.group_norm)
            stripped.setdefault(strip_prefix(normalize_code(tok)), e.group_norm)

    def _resolve(member_raw: str, bu_norm: str) -> Optional[str]:
        norm = normalize_code(member_raw)
        return exact.get(norm) or stripped.get(strip_prefix(norm))

    return _resolve


def resolve_members(frame: pd.DataFrame, resolver: ResolverFn) -> pd.DataFrame:
    """Add ``group_norm`` (resolved catalog product, '' when unmapped)."""
    out = frame.copy()
    if out.empty:
        out["group_norm"] = pd.Series(dtype=object)
        return out
    cache: dict[tuple[str, str], str] = {}
    resolved: list[str] = []
    for member, bu in zip(out["member_raw"], out["bu_norm"], strict=False):
        key = (str(member), str(bu))
        if key not in cache:
            cache[key] = resolver(str(member), str(bu)) or ""
        resolved.append(cache[key])
    out["group_norm"] = resolved
    return out


# --------------------------------------------------------------------------- #
# Findings, results, allowlist
# --------------------------------------------------------------------------- #


@dataclass
class Finding:
    check: str
    target: str
    sheet: str = ""
    group_key: str = ""
    bu: str = ""
    member: str = ""
    fy: Optional[int] = None
    month: Optional[int] = None
    excel_rows: list[int] = field(default_factory=list)
    value: Optional[float] = None
    detail: str = ""
    extra: dict[str, Any] = field(default_factory=dict)
    suppressed_by: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        d = {
            "check": self.check, "target": self.target, "sheet": self.sheet,
            "group_key": self.group_key, "bu": self.bu, "member": self.member,
            "fy": self.fy, "month": self.month, "excel_rows": list(self.excel_rows),
            "value": self.value, "detail": self.detail,
        }
        d.update({k: v for k, v in self.extra.items() if k not in d})
        if self.suppressed_by:
            d["suppressed_by"] = self.suppressed_by
        return d


@dataclass
class CheckResult:
    target: str
    check: str
    severity: str
    status: str  # pass | warn | fail | skip
    findings: list[Finding] = field(default_factory=list)
    suppressed: list[Finding] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    message: str = ""
    downgraded: bool = False
    # A result so severe that neither policy=warn nor the allowlist may soften it
    # (e.g. most of a grid's roster vanished at once). See hard_fail_missing_share.
    policy_exempt: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target, "check": self.check, "severity": self.severity,
            "status": self.status, "downgraded": self.downgraded, "policy_exempt": self.policy_exempt,
            "message": self.message,
            "finding_count": len(self.findings), "suppressed_count": len(self.suppressed),
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "suppressed": [f.to_dict() for f in self.suppressed],
        }


@dataclass(frozen=True)
class AllowRule:
    check: str = "*"
    target: str = "*"
    group_key: str = "*"
    bu: str = "*"
    member: str = "*"
    reason: str = ""
    expires: Optional[date] = None
    line_no: int = 0

    def label(self) -> str:
        return f"allowlist#{self.line_no}: {self.reason or '(no reason)'}"

    def is_expired(self, as_of: date) -> bool:
        return self.expires is not None and as_of > self.expires

    def matches(self, f: Finding) -> bool:
        def ok(pattern: str, value: str) -> bool:
            p = normalize_code(pattern)
            v = normalize_code(value)
            return p in {"", "*"} or fnmatch.fnmatchcase(v, p) or fnmatch.fnmatchcase(strip_prefix(v), strip_prefix(p))

        return (
            ok(self.check, f.check) and ok(self.target, f.target) and ok(self.group_key, f.group_key)
            and ok(self.bu, f.bu) and ok(self.member, f.member)
        )


ALLOWLIST_COLUMNS = ["check", "target", "group_key", "bu", "member", "reason", "expires"]


def load_allowlist(path: Optional[Path]) -> list[AllowRule]:
    """Strict: the header must be exactly ALLOWLIST_COLUMNS (a misspelled selector
    column would otherwise default to '*' and silently widen suppression), and a
    rule with every selector set to '*' is rejected. A configured-but-missing file
    is the caller's error (see the CLI), not an empty allowlist."""
    if not path:
        return []
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"allowlist not found: {path}")
    rules: list[AllowRule] = []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        fieldnames = [c.strip() for c in (reader.fieldnames or [])]
        if fieldnames != ALLOWLIST_COLUMNS:
            raise ValueError(f"allowlist {path.name}: header must be exactly {','.join(ALLOWLIST_COLUMNS)}; got {','.join(fieldnames)}")
        for i, row in enumerate(reader, start=2):
            if not any((v or "").strip() for v in row.values()):
                continue
            if None in row or any(k not in ALLOWLIST_COLUMNS for k in row):
                raise ValueError(f"allowlist {path.name} line {i}: wrong number of columns")
            selectors = [(row.get(c) or "*").strip() or "*" for c in ("check", "target", "group_key", "bu", "member")]
            if all(sel == "*" for sel in selectors):
                raise ValueError(f"allowlist {path.name} line {i}: an all-wildcard rule would suppress every finding; narrow it")
            expires_raw = (row.get("expires") or "").strip()
            expires = datetime.strptime(expires_raw, "%Y-%m-%d").date() if expires_raw else None
            rules.append(
                AllowRule(
                    check=(row.get("check") or "*").strip() or "*",
                    target=(row.get("target") or "*").strip() or "*",
                    group_key=(row.get("group_key") or "*").strip() or "*",
                    bu=(row.get("bu") or "*").strip() or "*",
                    member=(row.get("member") or "*").strip() or "*",
                    reason=(row.get("reason") or "").strip(),
                    expires=expires,
                    line_no=i,
                )
            )
    return rules


def apply_allowlist(findings: list[Finding], rules: Sequence[AllowRule], as_of: date) -> tuple[list[Finding], list[Finding]]:
    kept: list[Finding] = []
    suppressed: list[Finding] = []
    active_rules = [r for r in rules if not r.is_expired(as_of)]
    for f in findings:
        rule = next((r for r in active_rules if r.matches(f)), None)
        if rule is None:
            kept.append(f)
        else:
            f.suppressed_by = rule.label()
            suppressed.append(f)
    return kept, suppressed


def apply_allowlist_to_result(result: "CheckResult", rules: Sequence[AllowRule], as_of: date) -> None:
    """Suppress allowlisted findings; a result left with none passes, unless it is a
    policy-exempt hard fail (a broken grid can never be allowlisted away)."""
    result.findings, result.suppressed = apply_allowlist(result.findings, rules, as_of)
    if not result.findings and result.status in {"warn", "fail"} and not result.policy_exempt:
        result.status = "pass"
        result.message = (result.message + "; " if result.message else "") + f"{len(result.suppressed)} finding(s) suppressed by allowlist"


def expired_allowlist_result(rules: Sequence[AllowRule], as_of: date) -> Optional[CheckResult]:
    expired = [r for r in rules if r.is_expired(as_of)]
    if not expired:
        return None
    findings = [
        Finding(check="allowlist_expired", target="allowlist", group_key=r.group_key, bu=r.bu, member=r.member,
                detail=f"expired {r.expires.isoformat()} ({r.reason})", extra={"line_no": r.line_no})
        for r in expired
    ]
    return CheckResult(target="allowlist", check="allowlist_expired", severity="warn", status="warn", findings=findings,
                       summary={"expired_rules": len(expired)}, message="expired allowlist rules still present; delete or renew them")


# --------------------------------------------------------------------------- #
# Checks
# --------------------------------------------------------------------------- #


@dataclass
class CheckContext:
    as_of: date
    required_fys: list[int]
    last_complete_month: pd.Timestamp
    month_close_grace_days: int = 0
    snapshot_month: Optional[str] = None
    # per-table snapshot months (YYYY-MM-01): budget / forecasts / shipments fall
    # back to ``snapshot_month`` when not given separately.
    snapshot_months: dict[str, str] = field(default_factory=dict)

    def snapshot_for(self, key: str) -> Optional[str]:
        return self.snapshot_months.get(key) or self.snapshot_month

    @property
    def current_fy(self) -> int:
        return self.as_of.year

    @property
    def in_close_grace(self) -> bool:
        return self.month_close_grace_days > 0 and self.as_of.day <= self.month_close_grace_days


def _status_for(findings: list[Finding], severity: str) -> str:
    if not findings:
        return "pass"
    return "fail" if severity == "fail" else "warn"


def _suggest_sheet(target: CoverageTarget, entry: RosterEntry) -> str:
    for spec in target.sheets:
        if spec.skip_reason:
            continue
        if (spec.measure or "quantity") == entry.feature_mode:
            return spec.name
    for spec in target.sheets:
        if not spec.skip_reason:
            return spec.name
    return ""


def check_member_present(frame: pd.DataFrame, roster: Roster, target: CoverageTarget, ctx: CheckContext, spec: CheckSpec) -> CheckResult:
    covered: set[tuple[str, str]] = set()
    if not frame.empty:
        covered = {(g, b) for g, b in zip(frame["group_norm"], frame["bu_norm"], strict=False) if g}
    findings: list[Finding] = []
    hard_share = spec.params.get("hard_fail_missing_share")
    if hard_share is not None:
        hard_share = float(hard_share)
        if not (math.isfinite(hard_share) and 0.0 < hard_share <= 1.0):
            raise ValueError(f"{target.key}.member_present hard_fail_missing_share must be in (0, 1], got {hard_share!r}")
    min_roster = int(spec.params.get("min_roster_pairs", 1))
    if len(roster.entries) < min_roster:
        # An empty/tiny authoritative roster is exactly when the gate must fail closed.
        findings.append(Finding(check="member_present", target=target.key,
                                detail=f"roster '{roster.source}' has {len(roster.entries)} active pair(s) (< {min_roster}); refusing to treat an empty roster as full coverage"))
        return CheckResult(target=target.key, check="member_present", severity=spec.severity, status="fail", findings=findings,
                           summary={"roster_pairs": len(roster.entries), "covered_pairs": 0, "missing_pairs": 0},
                           policy_exempt=hard_share is not None)
    min_member_rows = spec.params.get("min_member_rows")
    if min_member_rows is not None and not frame.empty:
        # Grids where the same label legitimately appears on several rows (BF
        # Flow-Project: project block + flow block) -- require the row count too.
        rows = int(frame[frame["group_norm"] != ""]["excel_row"].nunique())
        if rows < int(min_member_rows):
            findings.append(Finding(check="member_present", target=target.key,
                                    detail=f"only {rows} member row(s) resolved (expected >= {int(min_member_rows)}); a typed row is missing from the grid",
                                    extra={"member_rows": rows, "min_member_rows": int(min_member_rows)}))
    if bool(spec.params.get("require_numeric_per_row", False)) and not frame.empty:
        # Every resolved member row must carry at least one numeric cached value
        # (zero allowed; blank / #REF! / text never count) -- a formula row whose
        # references broke still resolves by label but is dead.
        scoped = frame[frame["group_norm"] != ""]
        if "fy" in scoped.columns and ctx.current_fy in set(int(x) for x in scoped["fy"].dropna().unique()):
            scoped = scoped[scoped["fy"] == ctx.current_fy]
        numeric_rows = set(scoped[scoped["value"].notna()]["excel_row"].astype(int))
        for (sheet, row), grp in scoped.groupby(["sheet", "excel_row"]):
            if int(row) not in numeric_rows:
                findings.append(Finding(check="member_present", target=target.key, sheet=str(sheet), member=str(grp["member_raw"].iloc[0]).strip(),
                                        group_key=str(grp["group_norm"].iloc[0]), bu=str(grp["bu_norm"].iloc[0]), excel_rows=[int(row)],
                                        detail=f"row {int(row)} ({str(grp['member_raw'].iloc[0]).strip()}) has no numeric cached value in the current FY (blank / #REF!); the row is dead"))
    for entry in roster.entries:
        if (entry.group_norm, entry.bu_norm) in covered:
            continue
        months = [(MONTH_NAMES[m], f"FY{fy % 100:02d}") for fy in ctx.required_fys for m in range(1, 13)]
        findings.append(
            Finding(
                check="member_present", target=target.key, sheet=_suggest_sheet(target, entry),
                group_key=entry.group_key, bu=entry.bu_norm, member="|".join(entry.sku_tokens),
                detail=f"no grid member for {entry.group_key} ({entry.bu_norm}); add {len(months)} rows "
                       f"({', '.join(f'FY{fy % 100:02d}' for fy in ctx.required_fys)} x Jan..Dec)",
                extra={"sku_tokens": list(entry.sku_tokens), "rows_to_add": len(months),
                       "feature_mode": entry.feature_mode, "required_fys": list(ctx.required_fys)},
            )
        )
    missing_pairs = len(roster.pairs() - covered)
    result = CheckResult(
        target=target.key, check="member_present", severity=spec.severity, status=_status_for(findings, spec.severity),
        findings=findings,
        summary={"roster_pairs": len(roster.entries), "covered_pairs": len(covered & roster.pairs()), "missing_pairs": len(findings)},
    )
    if hard_share is not None and roster.entries:
        share = missing_pairs / len(roster.pairs())
        if share >= hard_share:
            # A near-total loss is a broken grid (2026-10-01: a shifted Bookings grid left
            # 274/276 pairs uncovered and policy=warn let the run publish), never a known gap.
            result.status = "fail"
            result.policy_exempt = True
            result.summary["missing_share"] = round(share, 4)
            result.summary["hard_fail_missing_share"] = hard_share
            result.message = (
                f"{missing_pairs}/{len(roster.pairs())} roster pairs ({share:.0%}) have no grid member "
                f"(>= {hard_share:.0%}): the grid layout is broken. Hard fail; policy=warn and the "
                "allowlist do not apply."
            )
    return result


def check_fy_complete(frame: pd.DataFrame, roster: Roster, target: CoverageTarget, ctx: CheckContext, spec: CheckSpec) -> CheckResult:
    findings: list[Finding] = []
    fys_mode = str(spec.params.get("fys", "required"))
    if frame.empty:
        return CheckResult(target=target.key, check="fy_complete", severity=spec.severity, status="pass", summary={"members": 0})
    present_fys = sorted(int(x) for x in frame["fy"].dropna().unique())
    fys = ctx.required_fys if fys_mode == "required" else present_fys
    if fys_mode == "required_present":  # required FYs that the sheet carries at all
        fys = [fy for fy in ctx.required_fys if fy in present_fys]
    sub = frame.dropna(subset=["fy", "month"])
    have = sub.groupby(["sheet", "member_norm", "bu_norm", "fy"])["month"].agg(lambda s: set(int(x) for x in s))
    members = sub.groupby(["sheet", "member_norm", "bu_norm"])["excel_row"].min()
    for (sheet, member, bu), first_row in members.items():
        group = sub[(sub["sheet"] == sheet) & (sub["member_norm"] == member) & (sub["bu_norm"] == bu)]["group_norm"].iloc[0]
        for fy in fys:
            got = have.get((sheet, member, bu, fy), set())
            missing = [m for m in range(1, 13) if m not in got]
            if missing:
                findings.append(
                    Finding(
                        check="fy_complete", target=target.key, sheet=sheet, group_key=group or member, bu=bu, member=member, fy=fy,
                        excel_rows=[int(first_row)],
                        detail=f"FY{fy % 100:02d} missing {len(missing)} month(s): {', '.join(MONTH_NAMES[m] for m in missing)}",
                        extra={"missing_months": missing},
                    )
                )
    return CheckResult(
        target=target.key, check="fy_complete", severity=spec.severity, status=_status_for(findings, spec.severity),
        findings=findings, summary={"members": int(len(members)), "fys_checked": list(fys), "gaps": len(findings)},
    )


def check_value_presence(frame: pd.DataFrame, roster: Roster, target: CoverageTarget, ctx: CheckContext, spec: CheckSpec) -> CheckResult:
    scope = str(spec.params.get("scope", "last_complete_month"))
    min_rows = int(spec.params.get("min_nonzero_rows", 1))
    per_sheet = bool(spec.params.get("per_sheet", True))
    findings: list[Finding] = []
    if frame.empty:
        findings.append(Finding(check="value_presence", target=target.key, detail="no rows read from any sheet"))
        return CheckResult(target=target.key, check="value_presence", severity=spec.severity, status=_status_for(findings, spec.severity), findings=findings, summary={"scope": scope})
    numeric = frame[frame["value"].notna() & (frame["value"] != 0)]
    if scope == "last_complete_month":
        lcm = ctx.last_complete_month
        scoped = numeric[(numeric["fy"] == lcm.year) & (numeric["month"] == lcm.month)]
        label = f"{MONTH_NAMES[lcm.month]} FY{lcm.year % 100:02d}"
    elif scope == "current_fy":
        scoped = numeric[numeric["fy"] == ctx.current_fy]
        label = f"FY{ctx.current_fy % 100:02d}"
    elif scope == "any":
        scoped = numeric
        label = "any period"
    else:
        raise ValueError(f"Unknown value_presence scope: {scope!r}")
    sheets = sorted(frame["sheet"].unique()) if per_sheet else ["*"]
    summary: dict[str, Any] = {"scope": scope, "period": label, "nonzero_rows_by_sheet": {}}
    for sheet in sheets:
        sub = scoped if sheet == "*" else scoped[scoped["sheet"] == sheet]
        # A sheet with no rows in scope at all (e.g. unscheduled backlog tabs with no month axis) is
        # judged by 'any' rows instead of the period filter.
        in_scope_rows = frame if sheet == "*" else frame[frame["sheet"] == sheet]
        if scope != "any" and in_scope_rows["month"].isna().all():
            sub = numeric if sheet == "*" else numeric[numeric["sheet"] == sheet]
        count = int(len(sub))
        summary["nonzero_rows_by_sheet"][sheet] = count
        if count < min_rows:
            findings.append(
                Finding(
                    check="value_presence", target=target.key, sheet="" if sheet == "*" else sheet, value=float(count),
                    detail=f"only {count} nonzero numeric cell(s) in {label} (min {min_rows}); Smart View refresh may have silently no-oped or the month is not closed",
                    extra={"scope": scope, "period": label, "min_nonzero_rows": min_rows},
                )
            )
    status = _status_for(findings, spec.severity)
    downgraded = False
    if status == "fail" and scope == "last_complete_month" and ctx.in_close_grace:
        status, downgraded = "warn", True
    return CheckResult(target=target.key, check="value_presence", severity=spec.severity, status=status, findings=findings, summary=summary, downgraded=downgraded,
                       message="within month-close grace window; downgraded to warn" if downgraded else "")


def check_duplicate_member_rows(frame: pd.DataFrame, roster: Roster, target: CoverageTarget, ctx: CheckContext, spec: CheckSpec) -> CheckResult:
    findings: list[Finding] = []
    mapped_only = bool(spec.params.get("mapped_only", True))
    if mapped_only and not frame.empty and "group_norm" in frame.columns:
        # Hierarchy rollup labels ("Other", "Products") legitimately repeat under
        # different parents; only members that resolve to a catalog product count.
        frame = frame[frame["group_norm"] != ""]
    if frame.empty:
        return CheckResult(target=target.key, check="duplicate_member_rows", severity=spec.severity, status="pass", summary={"duplicate_groups": 0})
    keyed = frame.assign(
        _fy=frame["fy"].astype(object).where(frame["fy"].notna(), -1),
        _month=frame["month"].astype(object).where(frame["month"].notna(), -1),
        _bucket=frame["bucket"].fillna(""),
        _measure=frame["measure"].fillna(""),
        _segment=frame["segment"].fillna("") if "segment" in frame.columns else "",
    )
    key_cols = ["sheet", "member_norm", "bu_norm", "_fy", "_month", "_measure", "_bucket", "_segment"]
    # A duplicate is the same member/period typed on MORE THAN ONE Excel row. Column
    # grids that repeat the period band per distributor (BF "Dist. total orders")
    # put the same (member, FY, month) on one row many times -- not a duplicate.
    sizes = keyed.groupby(key_cols)["excel_row"].agg(lambda s: sorted(set(int(x) for x in s)))
    dups = sizes[sizes.map(len) > 1]
    # Collapse per member/FY so the operator sees "rows 120-131 duplicate rows 12-23", not 12 findings.
    grouped: dict[tuple[str, str, str, Any, str], set[int]] = {}
    for (sheet, member, bu, fy, _month, measure, _bucket, _segment), rows in dups.items():
        grouped.setdefault((sheet, member, bu, fy, measure), set()).update(int(r) for r in rows)
    for (sheet, member, bu, fy, measure), rows in sorted(grouped.items(), key=lambda kv: (kv[0][0], kv[0][1], str(kv[0][3]))):
        group = frame[(frame["sheet"] == sheet) & (frame["member_norm"] == member)]["group_norm"].iloc[0]
        srows = sorted(rows)
        findings.append(
            Finding(
                check="duplicate_member_rows", target=target.key, sheet=sheet, group_key=group or member, bu=bu, member=member,
                fy=None if fy == -1 else int(fy), excel_rows=srows,
                detail=f"{member} ({bu}) listed more than once for {'FY%02d' % (int(fy) % 100) if fy != -1 else 'the same bucket'} [{measure}]; "
                       f"{len(srows)} rows across Excel rows {srows[0]}..{srows[-1]}; loaders SUM duplicates -> keep the first block, delete the rest",
                extra={"row_count": len(srows), "measure": measure},
            )
        )
    return CheckResult(target=target.key, check="duplicate_member_rows", severity=spec.severity, status=_status_for(findings, spec.severity),
                       findings=findings, summary={"duplicate_groups": len(findings)})


def check_unmapped_members_with_value(frame: pd.DataFrame, roster: Roster, target: CoverageTarget, ctx: CheckContext, spec: CheckSpec) -> CheckResult:
    findings: list[Finding] = []
    if frame.empty:
        return CheckResult(target=target.key, check="unmapped_members_with_value", severity=spec.severity, status="pass", summary={"unmapped_members": 0})
    unmapped = frame[(frame["group_norm"] == "") & frame["value"].notna() & (frame["value"] != 0)]
    if ctx.required_fys:
        unmapped = unmapped[unmapped["fy"].isna() | unmapped["fy"].isin(ctx.required_fys)]
    agg = unmapped.groupby(["sheet", "member_raw", "bu_norm"]).agg(total=("value", lambda s: float(s.abs().sum())), first_row=("excel_row", "min"), rows=("excel_row", "size"))
    for (sheet, member, bu), row in agg.sort_values("total", ascending=False).iterrows():
        findings.append(
            Finding(
                check="unmapped_members_with_value", target=target.key, sheet=sheet, bu=bu, member=str(member).strip(), value=float(row["total"]),
                excel_rows=[int(row["first_row"])],
                detail=f"{str(member).strip()} ({bu}) carries |value| {row['total']:,.0f} across {int(row['rows'])} rows but maps to no catalog product (dropped to raw_mapping_issues)",
            )
        )
    return CheckResult(target=target.key, check="unmapped_members_with_value", severity=spec.severity, status=_status_for(findings, spec.severity),
                       findings=findings, summary={"unmapped_members": len(findings), "unmapped_abs_value": float(agg["total"].sum()) if len(agg) else 0.0})


CHECKS: dict[str, Callable[..., CheckResult]] = {
    "member_present": check_member_present,
    "fy_complete": check_fy_complete,
    "value_presence": check_value_presence,
    "duplicate_member_rows": check_duplicate_member_rows,
    "unmapped_members_with_value": check_unmapped_members_with_value,
}


def alias_roster(roster: Roster, bu_alias: Mapping[str, str]) -> Roster:
    if not bu_alias:
        return roster
    entries = [
        RosterEntry(group_key=e.group_key, group_norm=e.group_norm, bu_norm=bu_alias.get(e.bu_norm, e.bu_norm), sku_tokens=e.sku_tokens, feature_mode=e.feature_mode)
        for e in roster.entries
    ]
    return Roster(source=roster.source, entries=entries, archived_pairs=roster.archived_pairs, discontinued_excluded=roster.discontinued_excluded)


def run_workbook_checks(frame: pd.DataFrame, roster: Roster, target: CoverageTarget, ctx: CheckContext) -> list[CheckResult]:
    results: list[CheckResult] = []
    roster = alias_roster(roster, target.bu_alias)
    # The same fold on the catalog side, so a catalog row still labelled
    # 'Division' and a grid row folded to D200 agree (either order of rollout).
    roster = alias_roster(roster, target.grid_bu_alias)
    for spec in target.checks:
        fn = CHECKS.get(spec.name)
        if fn is None:
            raise ValueError(f"Unknown check {spec.name!r} on target {target.key}")
        results.append(fn(frame, roster, target, ctx, spec))
    return results


def _sql_params(table: SqlTableSpec, ctx: CheckContext) -> tuple:
    if table.params_from == "none":
        return ()
    if table.params_from in {"snapshot_month", "budget_snapshot_month", "forecasts_snapshot_month", "shipments_snapshot_month"}:
        key = table.params_from.replace("_snapshot_month", "") if table.params_from != "snapshot_month" else "snapshot"
        value = ctx.snapshot_month if key == "snapshot" else ctx.snapshot_for(key)
        if not value:
            raise ValueError(f"sql table {table.name} needs --{table.params_from.replace('_', '-')}")
        return (value,)
    if table.params_from == "last_12_months":
        start = (ctx.last_complete_month - pd.offsets.MonthBegin(11)).date().isoformat()
        return (start,)
    raise ValueError(f"Unknown params_from {table.params_from!r} for {table.name}")


def run_sql_roster_coverage(conn: Any, roster: Roster, target: CoverageTarget, ctx: CheckContext) -> list[CheckResult]:
    """Post-load: every active roster pair must appear in each configured fact table."""
    results: list[CheckResult] = []
    expected = roster.by_pair()
    if not expected:
        return [CheckResult(target=target.key, check=f"sql_roster_coverage:{t.name}", severity=t.severity, status="fail",
                            findings=[Finding(check="sql_roster_coverage", target=target.key, sheet=t.name,
                                              detail=f"roster '{roster.source}' is empty; refusing to treat an empty dim_product as full coverage")],
                            summary={"expected_pairs": 0, "loaded_pairs": 0, "missing_pairs": 0}) for t in target.tables]
    for table in target.tables:
        cur = conn.cursor()
        cur.execute(table.sql, _sql_params(table, ctx))
        loaded = set()
        for prod, bu in cur.fetchall():
            b = normalize_code(bu)
            loaded.add((normalize_code(prod), table.bu_alias.get(b, b)))
        aliased_expected = {(g, table.bu_alias.get(b, b)): e for (g, b), e in expected.items()}
        findings = [
            Finding(check="sql_roster_coverage", target=target.key, sheet=table.name, group_key=e.group_key, bu=b, member="|".join(e.sku_tokens),
                    detail=f"{e.group_key} ({b}) is active in dim_product but has no rows in {table.name}",
                    extra={"table": table.name, "params_from": table.params_from})
            for (g, b), e in sorted(aliased_expected.items()) if (g, b) not in loaded
        ]
        results.append(
            CheckResult(
                target=target.key, check=f"sql_roster_coverage:{table.name}", severity=table.severity,
                status=_status_for(findings, table.severity), findings=findings,
                summary={"expected_pairs": len(aliased_expected), "loaded_pairs": len(loaded), "missing_pairs": len(findings), "params": list(_sql_params(table, ctx))},
            )
        )
    return results


# --------------------------------------------------------------------------- #
# Policy + report
# --------------------------------------------------------------------------- #


def apply_policy(results: list[CheckResult], policy: str) -> None:
    if policy == "fail":
        return
    if policy != "warn":
        raise ValueError(f"Unknown policy {policy!r}")
    for r in results:
        if r.status == "fail" and not r.policy_exempt:
            r.status = "warn"
            r.downgraded = True
            r.message = (r.message + "; " if r.message else "") + "policy=warn downgraded fail->warn"


@dataclass
class CoverageReport:
    run_id: str
    as_of: date
    policy: str
    last_complete_month: pd.Timestamp
    results: list[CheckResult] = field(default_factory=list)
    targets: list[dict[str, Any]] = field(default_factory=list)
    roster_info: dict[str, Any] = field(default_factory=dict)
    config_path: Optional[str] = None
    allowlist_path: Optional[str] = None
    errors: list[str] = field(default_factory=list)

    # -- totals ------------------------------------------------------------
    def executed(self) -> list[CheckResult]:
        return [r for r in self.results if r.status != "skip"]

    def counts(self) -> dict[str, int]:
        ex = self.executed()
        return {
            "executed": len(ex),
            "passed": sum(1 for r in ex if r.status == "pass"),
            "warned": sum(1 for r in ex if r.status == "warn"),
            "failed": sum(1 for r in ex if r.status == "fail"),
            "skipped": len(self.results) - len(ex),
        }

    @property
    def exit_code(self) -> int:
        if self.errors:
            return 2
        return 1 if self.counts()["failed"] else 0

    def total_line(self) -> str:
        c = self.counts()
        return f"==== TOTAL: {c['passed']}/{c['executed']} passed; {c['failed']} failed ===="

    def gate_lines(self) -> list[str]:
        lines = []
        for r in self.executed():
            if r.status in {"warn", "fail"}:
                lines.append(f"[GATE] essbase_coverage {r.target}.{r.check}: {len(r.findings)} (threshold=0) [{r.status.upper()}]")
        return lines

    def metrics(self) -> dict[str, Any]:
        by_check: dict[str, int] = {}
        for r in self.executed():
            base = r.check.split(":")[0]
            by_check[base] = by_check.get(base, 0) + len(r.findings)
        stale = sorted({r.target for r in self.executed() if r.check == "value_presence" and r.findings})
        # Only fail-SEVERITY checks feed the gate metric (severity, not status: the
        # warn policy downgrades status). A warn-severity member_present (e.g. the
        # shipments hierarchy, where a product with no open orders is legitimately
        # absent) must not trip --max-missing-sku-pairs.
        missing_pairs = {
            (f.group_key.upper(), f.bu.upper())
            for r in self.executed()
            if r.severity == "fail" and (r.check == "member_present" or r.check.startswith("sql_roster_coverage"))
            for f in r.findings if f.group_key
        }
        c = self.counts()
        return {
            "sku_pairs_total": int(self.roster_info.get("active_pairs", 0) or 0),
            "skipped_sku_count": 0,
            "output_rows": sum(len(r.findings) for r in self.executed()),
            "input_rows": sum(int(t.get("rows", 0) or 0) for t in self.targets),
            "row_counts": {t["key"]: int(t.get("rows", 0) or 0) for t in self.targets},
            # distinct (product, BU) pairs missing from ANY grid or fact table (unsuppressed)
            "missing_sku_pairs": len(missing_pairs),
            "missing_pair_findings": by_check.get("member_present", 0) + by_check.get("sql_roster_coverage", 0),
            "duplicate_member_rows": by_check.get("duplicate_member_rows", 0),
            "stale_targets": len(stale),
            "stale_target_keys": stale,
            "unmapped_members": by_check.get("unmapped_members_with_value", 0),
            "coverage_failed_checks": c["failed"],
            "coverage_warned_checks": c["warned"],
            "coverage_executed_checks": c["executed"],
        }

    # -- renderers ---------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION,
            "run_id": self.run_id,
            "as_of": self.as_of.isoformat(),
            "last_complete_month": self.last_complete_month.strftime("%Y-%m"),
            "policy": self.policy,
            "generated_at_utc": _utc_now_iso(),
            "config_path": self.config_path,
            "allowlist_path": self.allowlist_path,
            "roster": self.roster_info,
            "targets": self.targets,
            "checks": [r.to_dict() for r in self.results],
            "totals": self.counts(),
            "metrics": self.metrics(),
            "errors": list(self.errors),
            "exit_code": self.exit_code,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, default=str)

    def render_table(self) -> str:
        lines = [f"Essbase coverage screen  run_id={self.run_id}  as_of={self.as_of}  last_complete_month={self.last_complete_month:%Y-%m}  policy={self.policy}"]
        if self.roster_info:
            lines.append(f"roster: {self.roster_info.get('source')}  active_pairs={self.roster_info.get('active_pairs')}  archived={self.roster_info.get('archived_pairs')}  discontinued_excluded={self.roster_info.get('discontinued_excluded')}")
        lines.append(f"{'STATUS':6} {'TARGET':22} {'CHECK':38} {'FINDINGS':>8} {'SUPPR':>5}  SUMMARY")
        for r in self.results:
            summ = ", ".join(f"{k}={v}" for k, v in r.summary.items() if not isinstance(v, (dict, list)))
            if r.message:
                summ = (summ + "; " if summ else "") + r.message
            lines.append(f"{r.status.upper():6} {r.target[:22]:22} {r.check[:38]:38} {len(r.findings):>8} {len(r.suppressed):>5}  {summ}")
        for r in self.results:
            for f in r.findings[:25]:
                lines.append(f"    - [{r.status.upper()}] {r.target}.{r.check}: {f.detail}")
            if len(r.findings) > 25:
                lines.append(f"    ... {len(r.findings) - 25} more (see coverage_findings.csv)")
        for e in self.errors:
            lines.append(f"ERROR: {e}")
        return "\n".join(lines)

    def findings_rows(self) -> list[dict[str, Any]]:
        rows = []
        for r in self.results:
            for f in r.findings:
                d = f.to_dict()
                d["status"] = r.status
                d["excel_rows"] = ";".join(str(x) for x in f.excel_rows)
                rows.append(d)
            for f in r.suppressed:
                d = f.to_dict()
                d["status"] = "suppressed"
                d["excel_rows"] = ";".join(str(x) for x in f.excel_rows)
                rows.append(d)
        return rows

    def remediation_markdown(self) -> str:
        out = [f"# Essbase coverage remediation ({self.as_of})", "", "Manual grid edits only. Never let a script write into a Smart View workbook.", ""]
        by_target: dict[str, list[tuple[CheckResult, Finding]]] = {}
        for r in self.executed():
            for f in r.findings:
                by_target.setdefault(r.target, []).append((r, f))
        if not by_target:
            out.append("No findings. Nothing to do.")
            return "\n".join(out)
        for tkey, items in by_target.items():
            tinfo = next((t for t in self.targets if t["key"] == tkey), {})
            out.append(f"## {tkey}  ({tinfo.get('workbook', '')})")
            out.append("")
            for r, f in items:
                if r.check == "member_present":
                    fys = ", ".join(f"FY{fy % 100:02d}" for fy in f.extra.get("required_fys", []))
                    tok = f.extra.get("sku_tokens") or [f.group_key]
                    out.append(f"- **Add member** `{tok[0]}` (BU `{f.bu}`) to sheet `{f.sheet}`: {f.extra.get('rows_to_add')} rows = Jan..Dec x {fys}; "
                               f"type the member in col A, BU in col B, month in col C, FY in col D, then Smart View Refresh. "
                               f"(product: {f.group_key}; feature mode: {f.extra.get('feature_mode')})")
                elif r.check == "duplicate_member_rows":
                    out.append(f"- **Delete duplicate rows** for `{f.member}` (BU `{f.bu}`) on sheet `{f.sheet}`: Excel rows {f.excel_rows[0]}..{f.excel_rows[-1]} "
                               f"({f.extra.get('row_count')} rows); keep the first 12-row block, delete the rest, then Refresh.")
                elif r.check == "fy_complete":
                    out.append(f"- **Add missing months** for `{f.member}` (BU `{f.bu}`) sheet `{f.sheet}` FY{(f.fy or 0) % 100:02d}: {f.detail} (first row {f.excel_rows[0] if f.excel_rows else '?'})")
                elif r.check == "value_presence":
                    out.append(f"- **Refresh again / check month close** on `{f.sheet or tkey}`: {f.detail}")
                elif r.check.startswith("sql_roster_coverage"):
                    out.append(f"- **Not loaded**: {f.detail} -- fix the grid (see pre-load findings) and rerun the input loads.")
                else:
                    out.append(f"- {r.check}: {f.detail}")
            out.append("")
        return "\n".join(out)


def build_context(
    as_of: date,
    fy_rule: FyRule,
    *,
    month_close_grace_days: int = 0,
    snapshot_month: Optional[str] = None,
    snapshot_months: Optional[Mapping[str, str]] = None,
) -> CheckContext:
    return CheckContext(
        as_of=as_of,
        required_fys=fy_rule.required_fys(as_of),
        last_complete_month=last_complete_month(as_of),
        month_close_grace_days=month_close_grace_days,
        snapshot_month=snapshot_month,
        snapshot_months=dict(snapshot_months or {}),
    )
