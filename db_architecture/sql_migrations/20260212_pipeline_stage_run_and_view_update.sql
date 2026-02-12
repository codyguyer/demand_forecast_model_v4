/* 2026-02-12
   Adds stage-run metadata table and updates forecast upload view to handle RUN_YYYYMMDD_HHMMSSZ run_id format.
*/

SET NOCOUNT ON;
GO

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
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE name = N'IX_fact_pipeline_stage_run_stage_status'
      AND object_id = OBJECT_ID(N'dbo.fact_pipeline_stage_run')
)
    CREATE INDEX IX_fact_pipeline_stage_run_stage_status
        ON dbo.fact_pipeline_stage_run(stage_name, stage_status, stage_finished_at_utc DESC);
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE name = N'IX_fact_pipeline_stage_run_month'
      AND object_id = OBJECT_ID(N'dbo.fact_pipeline_stage_run')
)
    CREATE INDEX IX_fact_pipeline_stage_run_month
        ON dbo.fact_pipeline_stage_run(stage_run_month_start, stage_name);
GO

CREATE OR ALTER VIEW dbo.vw_forecast_upload_monthly
AS
WITH with_bucket AS (
    SELECT
        f.*,
        DATEFROMPARTS(
            YEAR(
                COALESCE(
                    TRY_CONVERT(
                        date,
                        STUFF(
                            STUFF(
                                SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8),
                                5, 0, N'-'
                            ),
                            8, 0, N'-'
                        )
                    ),
                    CAST(f.load_dtm AS date)
                )
            ),
            MONTH(
                COALESCE(
                    TRY_CONVERT(
                        date,
                        STUFF(
                            STUFF(
                                SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8),
                                5, 0, N'-'
                            ),
                            8, 0, N'-'
                        )
                    ),
                    CAST(f.load_dtm AS date)
                )
            ),
            1
        ) AS run_month_start
    FROM dbo.fact_forecast_monthly f
),
anchor AS (
    SELECT MAX(run_month_start) AS current_run_month_start
    FROM with_bucket
),
target_months AS (
    SELECT N'current' AS version_label, current_run_month_start AS run_month_start
    FROM anchor
    UNION ALL
    SELECT N'prior' AS version_label, DATEADD(MONTH, -1, current_run_month_start) AS run_month_start
    FROM anchor
),
run_inventory AS (
    SELECT
        wb.product_code,
        wb.bu_code,
        wb.run_id,
        wb.run_month_start,
        MAX(wb.load_dtm) AS run_load_dtm
    FROM with_bucket wb
    GROUP BY wb.product_code, wb.bu_code, wb.run_id, wb.run_month_start
),
selected_runs AS (
    SELECT
        tm.version_label,
        ri.product_code,
        ri.bu_code,
        ri.run_id,
        ROW_NUMBER() OVER (
            PARTITION BY tm.version_label, ri.product_code, ri.bu_code
            ORDER BY ri.run_load_dtm DESC, ri.run_id DESC
        ) AS rn
    FROM target_months tm
    INNER JOIN run_inventory ri
        ON ri.run_month_start = tm.run_month_start
),
scoped AS (
    SELECT
        wb.*,
        sr.version_label,
        UPPER(LTRIM(RTRIM(COALESCE(NULLIF(wb.model_type, N''), NULLIF(wb.model_label, N''), N'')))) AS normalized_model_type,
        COUNT(*) OVER (
            PARTITION BY wb.product_code, wb.bu_code, wb.forecast_month, wb.run_id
        ) AS model_rows_in_run
    FROM with_bucket wb
    INNER JOIN selected_runs sr
        ON sr.run_id = wb.run_id
       AND sr.product_code = wb.product_code
       AND sr.bu_code = wb.bu_code
       AND sr.rn = 1
),
ranked AS (
    SELECT
        s.*,
        ROW_NUMBER() OVER (
            PARTITION BY s.version_label, s.product_code, s.bu_code, s.forecast_month
            ORDER BY
                CASE
                    WHEN s.model_rows_in_run > 1 AND s.normalized_model_type LIKE N'%BLEND%' THEN 0
                    WHEN s.model_rows_in_run > 1 AND ISNULL(s.recommended_model, 0) = 1 THEN 1
                    ELSE 2
                END,
                ISNULL(s.source_row_number, 0) DESC,
                s.model_type ASC
        ) AS rn
    FROM scoped s
),
selected AS (
    SELECT *
    FROM ranked
    WHERE rn = 1
),
selected_output AS (
    SELECT
        version_label,
        product_code,
        bu_code,
        forecast_month,
        model_type,
        model_label,
        model_group,
        forecast_value,
        lower_ci,
        upper_ci,
        p_order,
        d_order,
        q_order,
        sp_order,
        sd_order,
        sq_order,
        regressor_names,
        regressor_details,
        model_status,
        model_status_reason,
        run_id,
        training_start,
        training_end,
        horizon_months_ahead,
        recommended_model,
        product_bu_forecast_month_model_type,
        source_file,
        source_row_number,
        load_batch_id,
        load_dtm
    FROM selected
),
current_base AS (
    SELECT *
    FROM selected_output
    WHERE version_label = N'current'
),
prior_base AS (
    SELECT *
    FROM selected_output
    WHERE version_label = N'prior'
),
current_with_backfill AS (
    SELECT cb.*
    FROM current_base cb
    UNION ALL
    SELECT
        N'current' AS version_label,
        pb.product_code,
        pb.bu_code,
        pb.forecast_month,
        pb.model_type,
        pb.model_label,
        pb.model_group,
        pb.forecast_value,
        pb.lower_ci,
        pb.upper_ci,
        pb.p_order,
        pb.d_order,
        pb.q_order,
        pb.sp_order,
        pb.sd_order,
        pb.sq_order,
        pb.regressor_names,
        pb.regressor_details,
        pb.model_status,
        pb.model_status_reason,
        pb.run_id,
        pb.training_start,
        pb.training_end,
        pb.horizon_months_ahead,
        pb.recommended_model,
        pb.product_bu_forecast_month_model_type,
        pb.source_file,
        pb.source_row_number,
        pb.load_batch_id,
        pb.load_dtm
    FROM prior_base pb
    CROSS JOIN anchor a
    WHERE pb.forecast_month < a.current_run_month_start
      AND YEAR(pb.forecast_month) = YEAR(a.current_run_month_start)
      AND NOT EXISTS (
          SELECT 1
          FROM current_base cb
          WHERE cb.product_code = pb.product_code
            AND cb.bu_code = pb.bu_code
            AND cb.forecast_month = pb.forecast_month
      )
),
final_rows AS (
    SELECT * FROM current_with_backfill
    UNION ALL
    SELECT * FROM prior_base
)
SELECT
    CONCAT(
        CASE
            WHEN product_bu_forecast_month_model_type IS NULL THEN NULL
            WHEN CHARINDEX(N'|', product_bu_forecast_month_model_type) = 0 THEN product_bu_forecast_month_model_type
            ELSE LEFT(
                product_bu_forecast_month_model_type,
                LEN(product_bu_forecast_month_model_type) - CHARINDEX(N'|', REVERSE(product_bu_forecast_month_model_type))
            )
        END,
        N'|',
        version_label
    ) AS product_bu_forecast_month_version,
    product_code,
    bu_code,
    forecast_month,
    model_type,
    model_label,
    model_group,
    forecast_value,
    lower_ci,
    upper_ci,
    p_order,
    d_order,
    q_order,
    sp_order,
    sd_order,
    sq_order,
    regressor_names,
    regressor_details,
    model_status,
    model_status_reason,
    run_id,
    training_start,
    training_end,
    horizon_months_ahead,
    recommended_model,
    source_file,
    source_row_number,
    load_batch_id,
    load_dtm,
    version_label AS forecast_version
FROM final_rows;
GO

