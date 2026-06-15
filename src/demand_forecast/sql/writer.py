from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from .db import connect as _db_connect
from .db import ensure_table, upsert

# DDL for the stage-run tracking table (SQL Server). On Postgres the table is
# provisioned by the migrator, so ensure_table() makes this a no-op.
_STAGE_RUN_DDL = """
IF OBJECT_ID(N'dbo.fact_pipeline_stage_run', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_pipeline_stage_run (
        pipeline_stage_run_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        run_id NVARCHAR(50) NOT NULL,
        stage_name NVARCHAR(50) NOT NULL,
        stage_run_timestamp_utc DATETIME2(0) NOT NULL,
        stage_run_month CHAR(7) NOT NULL,
        stage_run_year INT NOT NULL,
        stage_run_month_start DATE NOT NULL,
        is_subset_run BIT NOT NULL CONSTRAINT DF_fact_pipeline_stage_run_is_subset DEFAULT (0),
        subset_key_count INT NOT NULL CONSTRAINT DF_fact_pipeline_stage_run_subset_count DEFAULT (0),
        stage_status NVARCHAR(20) NOT NULL,
        stage_started_at_utc DATETIME2(0) NULL,
        stage_finished_at_utc DATETIME2(0) NULL,
        error_message NVARCHAR(2000) NULL,
        notes NVARCHAR(2000) NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_pipeline_stage_run_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT UQ_fact_pipeline_stage_run UNIQUE (run_id, stage_name)
    );
    CREATE INDEX IX_fact_pipeline_stage_run_stage_status ON dbo.fact_pipeline_stage_run(stage_name, stage_status, stage_finished_at_utc DESC);
    CREATE INDEX IX_fact_pipeline_stage_run_month ON dbo.fact_pipeline_stage_run(stage_run_month_start, stage_name);
END
"""


def connect_sql(server: str, database: str, driver: str):
    """Open a DB connection for the configured backend.

    Backward-compatible signature: the positional args are honored only for the
    SQL Server backend; for Postgres they are ignored in favor of the resolved
    Postgres config. Returns a wrapped connection that transparently translates
    SQL for Postgres.
    """
    return _db_connect(server, database, driver, autocommit=False)


def ensure_pipeline_stage_run_table(cur) -> None:
    ensure_table(cur, _STAGE_RUN_DDL)


def parse_sku_pairs_count(raw: str) -> int:
    if not raw:
        return 0
    tokens = [tok.strip() for tok in raw.split(",")]
    return len([tok for tok in tokens if tok])


def record_stage_run(
    conn,
    run_id: str,
    stage_name: str,
    stage_status: str,
    subset_key_count: int = 0,
    error_message: Optional[str] = None,
    notes: Optional[str] = None,
) -> None:
    """Upsert one stage tracking row keyed by (run_id, stage_name).

    The original SQL Server MERGE resolved a couple of fields against the existing
    row (keep first start time; only stamp finish on terminal status; preserve
    prior notes when none supplied). We resolve that logic in Python so the write
    is a plain backend-agnostic upsert.
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    stage_run_month = month_start.strftime("%Y-%m")
    stage_run_year = month_start.year
    is_subset = bool(subset_key_count > 0)  # BIT (SQL Server) / boolean (Postgres)

    cur = conn.cursor()
    ensure_pipeline_stage_run_table(cur)

    # Read the existing row to replicate the MERGE's COALESCE/CASE semantics.
    cur.execute(
        "SELECT stage_started_at_utc, notes FROM dbo.fact_pipeline_stage_run "
        "WHERE run_id=? AND stage_name=?",
        run_id,
        stage_name,
    )
    existing = cur.fetchone()
    existing_started = existing[0] if existing else None
    existing_notes = existing[1] if existing else None

    # keep first start time; set to now only when newly RUNNING with no prior start
    started_at = existing_started
    if started_at is None and stage_status == "RUNNING":
        started_at = now
    # stamp finish only on terminal status
    finished_at = now if stage_status in ("SUCCESS", "FAILED") else None
    # preserve prior notes when none supplied
    notes_final = notes if notes is not None else existing_notes

    upsert(
        cur,
        "fact_pipeline_stage_run",
        key_cols=["run_id", "stage_name"],
        value_cols=[
            "stage_run_timestamp_utc",
            "stage_run_month",
            "stage_run_year",
            "stage_run_month_start",
            "is_subset_run",
            "subset_key_count",
            "stage_status",
            "stage_started_at_utc",
            "stage_finished_at_utc",
            "error_message",
            "notes",
            "load_dtm",
        ],
        rows=[
            (
                run_id,
                stage_name,
                now,
                stage_run_month,
                stage_run_year,
                month_start.date(),
                is_subset,
                subset_key_count,
                stage_status,
                started_at,
                finished_at,
                error_message,
                notes_final,
                now,
            )
        ],
    )
    conn.commit()
