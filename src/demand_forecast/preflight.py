from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional, Sequence

FALLBACK_POLICIES = {"never", "manual", "auto"}


@dataclass(frozen=True)
class ExcelDependency:
    name: str
    path: Path
    required: bool = True
    sheet: Optional[str] = None
    required_columns: Sequence[str] = ()


@dataclass(frozen=True)
class SqlDependency:
    table: str
    required_columns: Sequence[str] = ()
    required: bool = True


def validate_fallback_policy(data_source: str, fallback_policy: str) -> str:
    policy = (fallback_policy or "").strip().lower()
    if policy not in FALLBACK_POLICIES:
        raise ValueError(
            f"Invalid --fallback-policy '{fallback_policy}'. "
            f"Expected one of: {sorted(FALLBACK_POLICIES)}"
        )
    if data_source == "excel" and policy == "auto":
        raise ValueError("--fallback-policy auto is only valid when --data-source auto.")
    return policy


def allows_implicit_excel_fallback(data_source: str, fallback_policy: str) -> bool:
    return data_source == "auto" and fallback_policy == "auto"


def required_preflight_passed(checks: Iterable[Mapping[str, Any]]) -> bool:
    for check in checks:
        if bool(check.get("required")) and str(check.get("status")) != "ok":
            return False
    return True


def write_preflight_artifact(
    *,
    run_dir: Path,
    stage_name: str,
    data_source: str,
    fallback_policy: str,
    checks: Sequence[Mapping[str, Any]],
    contract_schema_version: Optional[str] = None,
) -> dict[str, Any]:
    passed = required_preflight_passed(checks)
    payload = {
        "stage_name": stage_name,
        "timestamp_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_source": data_source,
        "fallback_policy": fallback_policy,
        "contract_schema_version": contract_schema_version,
        "status": "pass" if passed else "fail",
        "checks": list(checks),
    }
    out_path = run_dir / "preflight.json"
    out_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


def check_excel_dependencies(dependencies: Sequence[ExcelDependency]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    for dep in dependencies:
        status = "ok"
        message = ""
        missing: list[str] = []
        details: dict[str, Any] = {
            "path": str(dep.path),
            "sheet": dep.sheet,
            "required_columns": list(dep.required_columns),
        }
        if not dep.path.exists():
            status = "missing"
            message = "Input file not found."
        elif dep.sheet or dep.required_columns:
            try:
                import pandas as pd

                xls = pd.ExcelFile(dep.path)
                if dep.sheet:
                    if dep.sheet not in xls.sheet_names:
                        status = "missing"
                        missing.append(f"sheet:{dep.sheet}")
                    else:
                        frame = pd.read_excel(xls, sheet_name=dep.sheet, nrows=0)
                        cols = set(frame.columns.astype(str))
                        miss_cols = [c for c in dep.required_columns if c not in cols]
                        if miss_cols:
                            status = "missing"
                            missing.extend([f"column:{c}" for c in miss_cols])
                elif dep.required_columns:
                    frame = pd.read_excel(xls, sheet_name=xls.sheet_names[0], nrows=0)
                    cols = set(frame.columns.astype(str))
                    miss_cols = [c for c in dep.required_columns if c not in cols]
                    if miss_cols:
                        status = "missing"
                        missing.extend([f"column:{c}" for c in miss_cols])
            except Exception as exc:  # pragma: no cover - defensive to avoid hard crash in preflight
                status = "error"
                message = f"Failed reading workbook metadata: {exc}"

        if missing and not message:
            message = "Missing required workbook dependency."
        checks.append(
            {
                "kind": "excel",
                "name": dep.name,
                "required": dep.required,
                "status": status,
                "message": message,
                "missing": missing,
                "details": details,
            }
        )
    return checks


def check_sql_dependencies(conn: Any, dependencies: Sequence[SqlDependency]) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    cursor = conn.cursor()
    # On Postgres the mirror lives in the connection's search_path schema
    # (e.g. sbfb_data), not 'dbo'. The schema is a query PARAMETER here, so the
    # shim's dbo.-stripping cannot rewrite it -- resolve the real schema once.
    pg_schema = None
    if getattr(conn, "backend", "sqlserver") == "postgres":
        cursor.execute("SELECT current_schema()")
        pg_schema = str(cursor.fetchone()[0])
    for dep in dependencies:
        schema, table = _split_table_name(dep.table)
        if pg_schema and schema.lower() == "dbo":
            schema = pg_schema
        status = "ok"
        message = ""
        missing: list[str] = []
        try:
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM INFORMATION_SCHEMA.TABLES
                WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
                """,
                (schema, table),
            )
            exists = int(cursor.fetchone()[0]) > 0
            if not exists:
                status = "missing"
                missing.append(f"table:{dep.table}")
            else:
                cursor.execute(
                    """
                    SELECT COLUMN_NAME
                    FROM INFORMATION_SCHEMA.COLUMNS
                    WHERE TABLE_SCHEMA = ? AND TABLE_NAME = ?
                    """,
                    (schema, table),
                )
                cols = {str(row[0]) for row in cursor.fetchall()}
                miss_cols = [c for c in dep.required_columns if c not in cols]
                if miss_cols:
                    status = "missing"
                    missing.extend([f"column:{dep.table}.{c}" for c in miss_cols])
        except Exception as exc:  # pragma: no cover - defensive path
            status = "error"
            message = f"SQL metadata check failed: {exc}"

        if missing and not message:
            message = "Missing required SQL dependency."
        checks.append(
            {
                "kind": "sql",
                "name": dep.table,
                "required": dep.required,
                "status": status,
                "message": message,
                "missing": missing,
                "details": {"required_columns": list(dep.required_columns)},
            }
        )
    return checks


def _split_table_name(table_name: str) -> tuple[str, str]:
    raw = (table_name or "").strip()
    if "." not in raw:
        return "dbo", raw
    schema, table = raw.split(".", 1)
    return schema.strip("[]"), table.strip("[]")
