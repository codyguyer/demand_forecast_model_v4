"""IO helpers for loading Salesforce hazard datasets (SQL-first, Excel-optional)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Iterable, Optional, Tuple

import pandas as pd
from src.demand_forecast.config import load_sql_defaults
from src.demand_forecast.paths import REPO_ROOT

LOGGER = logging.getLogger(__name__)

MERGED_PATTERN = "Merged Salesforce Pipeline *.xlsx"
CLOSED_OPPS_NAME = "closed_opportunities_allBUs.xlsx"
UOM_NAME = "sf_product_reference_key.csv"
DEFAULT_SF_ROOT = REPO_ROOT / "data" / "raw" / "salesforce"


def _connect_sql(server: str, database: str, driver: str):
    import pyodbc

    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def _parse_yy_m(series: pd.Series) -> pd.Series:
    if series.empty:
        return pd.to_datetime(series, errors="coerce")
    text = series.astype(str).str.strip()
    text = text.where(~series.isna(), None)
    text = text.replace({"": None})
    text = text.str.replace(r"^(\d{2})/(\d{1})$", r"\1/0\2", regex=True)
    return pd.to_datetime(text, format="%y/%m", errors="coerce")


def _parse_columns(df: pd.DataFrame, columns: Iterable[str]) -> pd.DataFrame:
    for col in columns:
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce")
    return df


def _filter_snapshot_files(
    root: Path,
    max_files: int | None = None,
    years: Iterable[int] | None = None,
) -> list[Path]:
    files = sorted(root.glob(MERGED_PATTERN))
    if years:
        years_str = {str(year) for year in years}
        files = [path for path in files if any(year in path.name for year in years_str)]
    files = sorted(files, reverse=True)
    if max_files:
        files = files[:max_files]
    return files


def _parse_row_payload_json(frame: pd.DataFrame) -> pd.DataFrame:
    if frame.empty:
        return pd.DataFrame()
    rows = []
    for payload in frame["row_payload_json"].tolist():
        if payload is None:
            continue
        if isinstance(payload, (dict, list)):
            rows.append(payload if isinstance(payload, dict) else {})
            continue
        try:
            parsed = json.loads(payload)
        except Exception:
            parsed = {}
        rows.append(parsed if isinstance(parsed, dict) else {})
    return pd.DataFrame(rows)


def _check_required_tables(conn) -> None:
    required = {
        "fact_salesforce_pipeline_snapshot_raw",
        "fact_salesforce_closed_opportunities_raw",
        "fact_sf_product_reference_raw",
    }
    sql = """
    SELECT t.name
    FROM sys.tables t
    JOIN sys.schemas s ON s.schema_id = t.schema_id
    WHERE s.name = 'dbo'
    """
    with conn.cursor() as cur:
        cur.execute(sql)
        present = {row[0] for row in cur.fetchall()}
    missing = sorted(required - present)
    if missing:
        raise RuntimeError(
            "Missing required SQL tables for Salesforce hazard data: "
            + ", ".join(f"dbo.{m}" for m in missing)
        )


def _load_snapshots_sql(conn, years: Optional[Iterable[int]] = None, max_files: Optional[int] = None) -> pd.DataFrame:
    sql = """
    SELECT source_file, row_payload_json
    FROM dbo.fact_salesforce_pipeline_snapshot_raw
    """
    df = pd.read_sql_query(sql, conn)
    if df.empty:
        return pd.DataFrame()

    source_files = sorted(df["source_file"].dropna().astype(str).unique(), reverse=True)
    if years:
        years_str = {str(y) for y in years}
        source_files = [s for s in source_files if any(y in s for y in years_str)]
    if max_files:
        source_files = source_files[:max_files]
    df = df[df["source_file"].isin(source_files)].copy()
    out = _parse_row_payload_json(df)
    return out


def _load_closed_sql(conn) -> pd.DataFrame:
    sql = """
    SELECT row_payload_json
    FROM dbo.fact_salesforce_closed_opportunities_raw
    """
    df = pd.read_sql_query(sql, conn)
    return _parse_row_payload_json(df)


def _load_uom_sql(conn) -> pd.DataFrame:
    sql = """
    SELECT business_unit_code, salesforce_product_name, group_key, units
    FROM dbo.fact_sf_product_reference_raw
    """
    df = pd.read_sql_query(sql, conn)
    if df.empty:
        return pd.DataFrame()
    rename = {"units": "Units"}
    return df.rename(columns=rename)


def load_snapshots(
    root: Path | str,
    max_files: int | None = None,
    years: Iterable[int] | None = None,
    usecols: list[str] | None = None,
) -> pd.DataFrame:
    root_path = Path(root)
    files = _filter_snapshot_files(root_path, max_files=max_files, years=years)
    if not files:
        LOGGER.warning("No snapshot files found in %s matching %s", root_path, MERGED_PATTERN)
        return pd.DataFrame()

    LOGGER.info("Loading %d snapshot file(s) from %s", len(files), root_path)
    frames = []
    for path in files:
        df = pd.read_excel(path, engine="openpyxl", usecols=usecols)
        df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
        if "Demand Planning Created Date" in df.columns:
            df["Demand Planning Created Date"] = _parse_yy_m(df["Demand Planning Created Date"])
        if "Demand Planning Last Modified" in df.columns:
            df["Demand Planning Last Modified"] = _parse_yy_m(df["Demand Planning Last Modified"])
        if "Demand Planning Need By Date" in df.columns:
            df["Demand Planning Need By Date"] = _parse_yy_m(df["Demand Planning Need By Date"])
        df = _parse_columns(df, ["Month", "Close Date", "Last Modified Date"])
        frames.append(df)

    combined = pd.concat(frames, ignore_index=True)
    LOGGER.info("Snapshot rows loaded: %d", len(combined))
    return combined


def load_closed_opportunities(path: Path | str) -> pd.DataFrame:
    file_path = Path(path)
    if not file_path.exists():
        LOGGER.warning("Closed opportunities file not found: %s", file_path)
        return pd.DataFrame()

    df = pd.read_excel(file_path, engine="openpyxl")
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    df = _parse_columns(df, ["Created Date", "Close Date", "Last Modified Date"])
    LOGGER.info("Closed opportunity rows loaded: %d", len(df))
    return df


def load_uom_reference(path: Path | str) -> pd.DataFrame:
    file_path = Path(path)
    if not file_path.exists():
        LOGGER.warning("UOM reference file not found: %s", file_path)
        return pd.DataFrame()

    df = pd.read_csv(file_path, dtype=str)
    df = df.rename(columns=lambda col: col.strip() if isinstance(col, str) else col)
    LOGGER.info("UOM reference rows loaded: %d", len(df))
    return df


def load_all(
    root: Path | str = DEFAULT_SF_ROOT,
    max_files: int | None = None,
    years: Iterable[int] | None = None,
    use_cache: bool = True,
    force_refresh: bool = False,
    usecols: list[str] | None = None,
    data_source: str = "sql",
    fallback_to_excel: bool = False,
    sql_server: Optional[str] = None,
    sql_database: Optional[str] = None,
    sql_driver: Optional[str] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    root_path = Path(root)
    cfg = load_sql_defaults()
    server = sql_server or cfg.server
    database = sql_database or cfg.database
    driver = sql_driver or cfg.driver

    if data_source not in {"sql", "excel"}:
        raise ValueError(f"Unsupported data_source: {data_source}")

    if data_source == "sql":
        if not server:
            if not fallback_to_excel:
                raise ValueError("SQL server not configured and fallback_to_excel is disabled.")
            LOGGER.warning("SQL server not configured. Falling back to Excel.")
        else:
            try:
                with _connect_sql(server, database, driver) as conn:
                    _check_required_tables(conn)
                    df_snapshots = _load_snapshots_sql(conn, years=years, max_files=max_files)
                    df_closed = _load_closed_sql(conn)
                    df_uom = _load_uom_sql(conn)
                LOGGER.info(
                    "Loaded SQL Salesforce hazard inputs: snapshots=%d closed=%d uom=%d",
                    len(df_snapshots),
                    len(df_closed),
                    len(df_uom),
                )
                return df_snapshots, df_closed, df_uom
            except Exception:
                if not fallback_to_excel:
                    raise
                LOGGER.exception("SQL load failed; falling back to Excel.")

    cache_path = root_path / ".cache" / "merged_snapshots.parquet"
    df_snapshots = pd.DataFrame()
    if use_cache and cache_path.exists() and not force_refresh:
        try:
            df_snapshots = pd.read_parquet(cache_path)
            LOGGER.info("Loaded snapshots from cache: %s", cache_path)
        except Exception as exc:
            LOGGER.warning("Failed reading cache (%s), rebuilding: %s", cache_path, exc)

    if df_snapshots.empty:
        files = _filter_snapshot_files(root_path, max_files=max_files, years=years)
        if not files:
            LOGGER.warning("No snapshot files found in %s matching %s", root_path, MERGED_PATTERN)
        else:
            LOGGER.info("Read %d snapshot files: %s", len(files), [f.name for f in files])
        df_snapshots = load_snapshots(root_path, max_files=max_files, years=years, usecols=usecols)
        if not df_snapshots.empty:
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                df_snapshots.to_parquet(cache_path, engine="pyarrow", index=False)
                LOGGER.info("Wrote snapshots cache to %s", cache_path)
            except Exception as exc:
                LOGGER.warning("Failed to write cache %s: %s", cache_path, exc)

    df_closed = load_closed_opportunities(root_path / CLOSED_OPPS_NAME)
    df_uom = load_uom_reference(root_path / UOM_NAME)
    return df_snapshots, df_closed, df_uom
