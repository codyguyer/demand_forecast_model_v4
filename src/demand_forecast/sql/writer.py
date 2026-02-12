from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional


def connect_sql(server: str, database: str, driver: str):
    import pyodbc

    if not server:
        raise ValueError("SQL server is required.")
    conn_str = (
        f"Driver={{{driver}}};"
        f"Server={server};"
        f"Database={database};"
        "Trusted_Connection=yes;TrustServerCertificate=yes;"
    )
    return pyodbc.connect(conn_str, autocommit=False)


def ensure_pipeline_stage_run_table(cur) -> None:
    cur.execute(
        """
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
    )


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
    """
    Upsert one stage tracking row keyed by (run_id, stage_name).
    """
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    stage_run_month = month_start.strftime("%Y-%m")
    stage_run_year = month_start.year
    is_subset = 1 if subset_key_count > 0 else 0

    cur = conn.cursor()
    ensure_pipeline_stage_run_table(cur)
    cur.execute(
        """
        MERGE dbo.fact_pipeline_stage_run AS tgt
        USING (SELECT ? AS run_id, ? AS stage_name) AS src
        ON tgt.run_id = src.run_id AND tgt.stage_name = src.stage_name
        WHEN MATCHED THEN
            UPDATE SET
                stage_status = ?,
                stage_run_timestamp_utc = ?,
                stage_run_month = ?,
                stage_run_year = ?,
                stage_run_month_start = ?,
                is_subset_run = ?,
                subset_key_count = ?,
                stage_started_at_utc = COALESCE(tgt.stage_started_at_utc, CASE WHEN ? = 'RUNNING' THEN ? ELSE tgt.stage_started_at_utc END),
                stage_finished_at_utc = CASE WHEN ? IN ('SUCCESS','FAILED') THEN ? ELSE NULL END,
                error_message = ?,
                notes = COALESCE(?, tgt.notes)
        WHEN NOT MATCHED THEN
            INSERT (
                run_id, stage_name, stage_run_timestamp_utc, stage_run_month, stage_run_year, stage_run_month_start,
                is_subset_run, subset_key_count, stage_status, stage_started_at_utc, stage_finished_at_utc,
                error_message, notes
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? = 'RUNNING' THEN ? ELSE NULL END, CASE WHEN ? IN ('SUCCESS','FAILED') THEN ? ELSE NULL END, ?, ?);
        """,
        run_id,
        stage_name,
        stage_status,
        now,
        stage_run_month,
        stage_run_year,
        month_start.date(),
        is_subset,
        subset_key_count,
        stage_status,
        now,
        stage_status,
        now,
        error_message,
        notes,
        run_id,
        stage_name,
        now,
        stage_run_month,
        stage_run_year,
        month_start.date(),
        is_subset,
        subset_key_count,
        stage_status,
        stage_status,
        now,
        stage_status,
        now,
        error_message,
        notes,
    )
    conn.commit()

