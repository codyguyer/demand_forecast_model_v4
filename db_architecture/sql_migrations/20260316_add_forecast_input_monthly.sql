IF OBJECT_ID(N'dbo.fact_forecast_input_monthly', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_forecast_input_monthly (
        forecast_input_monthly_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        product_code NVARCHAR(100) NOT NULL,
        bu_code NVARCHAR(20) NOT NULL,
        forecast_month DATE NOT NULL,
        forecast_value DECIMAL(28,10) NULL,
        forecast_measure NVARCHAR(20) NOT NULL,
        uom_reference NVARCHAR(50) NULL,
        snapshot_month DATE NOT NULL,
        source_file NVARCHAR(260) NOT NULL,
        source_sheet NVARCHAR(128) NULL,
        raw_product_code NVARCHAR(100) NULL,
        raw_bu_code NVARCHAR(20) NULL,
        raw_month NVARCHAR(20) NULL,
        raw_fiscal_year NVARCHAR(20) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_forecast_input_monthly_load_dtm DEFAULT (SYSUTCDATETIME())
    );
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_forecast_input_monthly')
      AND name = N'IX_fact_forecast_input_monthly_snapshot'
)
BEGIN
    CREATE INDEX IX_fact_forecast_input_monthly_snapshot
        ON dbo.fact_forecast_input_monthly(snapshot_month, product_code, bu_code, forecast_month, forecast_measure);
END
GO
