/* 2026-05-01
   Create dbo.fact_forecast_monthly_test as a safe sink for non-canonical
   (test/dev) forecast runs. Mirrors the production fact_forecast_monthly
   schema and indexes so test rows can be moved off prod without losing
   them. Idempotent.
*/

SET NOCOUNT ON;
GO

IF OBJECT_ID(N'dbo.fact_forecast_monthly_test', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_forecast_monthly_test (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        forecast_month DATE NOT NULL,
        model_type NVARCHAR(50) NOT NULL,
        model_label NVARCHAR(100) NULL,
        model_group NVARCHAR(50) NULL,
        forecast_value DECIMAL(28,10) NULL,
        lower_ci DECIMAL(28,10) NULL,
        upper_ci DECIMAL(28,10) NULL,
        p_order INT NULL,
        d_order INT NULL,
        q_order INT NULL,
        sp_order INT NULL,
        sd_order INT NULL,
        sq_order INT NULL,
        season_period INT NULL,
        regressor_names NVARCHAR(200) NULL,
        regressor_details NVARCHAR(200) NULL,
        model_status NVARCHAR(50) NULL,
        model_status_reason NVARCHAR(200) NULL,
        run_id NVARCHAR(50) NOT NULL,
        training_start DATE NULL,
        training_end DATE NULL,
        horizon_months_ahead INT NULL,
        recommended_model BIT NULL,
        product_bu_forecast_month_model_type NVARCHAR(150) NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_forecast_monthly_test_load_dtm DEFAULT (SYSUTCDATETIME()),
        moved_from_prod_at_utc DATETIME2(0) NULL,
        moved_from_prod_batch_id UNIQUEIDENTIFIER NULL,
        CONSTRAINT PK_fact_forecast_monthly_test PRIMARY KEY (product_code, bu_code, forecast_month, model_type, run_id)
    );
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_forecast_monthly_test')
      AND name = N'IX_fact_forecast_monthly_test_sourcefile_row'
)
BEGIN
    CREATE INDEX IX_fact_forecast_monthly_test_sourcefile_row
        ON dbo.fact_forecast_monthly_test (source_file, source_row_number)
        INCLUDE (run_id, product_code, bu_code, forecast_month, model_type);
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_forecast_monthly_test')
      AND name = N'IX_fact_forecast_monthly_test_run'
)
BEGIN
    CREATE INDEX IX_fact_forecast_monthly_test_run
        ON dbo.fact_forecast_monthly_test (run_id, forecast_month, product_code, bu_code);
END
GO
