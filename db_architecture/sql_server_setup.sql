/*
Schema setup for SQL Server demand forecasting repository.
Targets existing database: Forecast_Database.
Idempotent: safe to re-run.
*/
DECLARE @DbName SYSNAME = N'Forecast_Database';

IF DB_ID(@DbName) IS NULL
BEGIN
    DECLARE @sql NVARCHAR(MAX) = N'CREATE DATABASE ' + QUOTENAME(@DbName) + N';';
    EXEC(@sql);
END
GO

USE Forecast_Database;
GO

IF OBJECT_ID(N'dbo.etl_load_audit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.etl_load_audit (
        load_batch_id UNIQUEIDENTIFIER NOT NULL PRIMARY KEY,
        load_started_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_etl_load_audit_started DEFAULT (SYSUTCDATETIME()),
        load_finished_at_utc DATETIME2(0) NULL,
        load_status NVARCHAR(20) NOT NULL CONSTRAINT DF_etl_load_audit_status DEFAULT (N'RUNNING'),
        initiated_by NVARCHAR(128) NULL,
        source_manifest NVARCHAR(MAX) NULL,
        notes NVARCHAR(500) NULL,
        rowcount_actuals INT NULL,
        rowcount_forecast_library INT NULL,
        rowcount_order_search INT NULL,
        rowcount_model_summary INT NULL,
        rowcount_recommended_summary INT NULL,
        rowcount_model_rankings INT NULL,
        rowcount_holdout INT NULL,
        error_message NVARCHAR(MAX) NULL
    );
END
GO

IF OBJECT_ID(N'dbo.dim_business_unit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.dim_business_unit (
        bu_code NVARCHAR(10) NOT NULL PRIMARY KEY,
        bu_name NVARCHAR(100) NULL,
        is_active BIT NOT NULL CONSTRAINT DF_dim_business_unit_is_active DEFAULT (1),
        created_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_business_unit_created DEFAULT (SYSUTCDATETIME()),
        updated_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_business_unit_updated DEFAULT (SYSUTCDATETIME())
    );
END
GO

IF COL_LENGTH('dbo.dim_business_unit', 'created_at_utc') IS NULL
    ALTER TABLE dbo.dim_business_unit ADD created_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_business_unit_created_2 DEFAULT (SYSUTCDATETIME());
IF COL_LENGTH('dbo.dim_business_unit', 'updated_at_utc') IS NULL
    ALTER TABLE dbo.dim_business_unit ADD updated_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_business_unit_updated_2 DEFAULT (SYSUTCDATETIME());
GO

IF OBJECT_ID(N'dbo.dim_product', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.dim_product (
        product_code NVARCHAR(50) NOT NULL PRIMARY KEY,
        business_unit_code NVARCHAR(10) NULL,
        product_family NVARCHAR(100) NULL,
        marketing_manager NVARCHAR(100) NULL,
        salesforce_feature_mode NVARCHAR(50) NULL,
        sku_list NVARCHAR(MAX) NULL,
        is_active BIT NOT NULL CONSTRAINT DF_dim_product_is_active DEFAULT (1),
        created_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_product_created DEFAULT (SYSUTCDATETIME()),
        updated_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_product_updated DEFAULT (SYSUTCDATETIME())
    );
END
GO

IF COL_LENGTH('dbo.dim_product', 'created_at_utc') IS NULL
    ALTER TABLE dbo.dim_product ADD created_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_product_created_2 DEFAULT (SYSUTCDATETIME());
IF COL_LENGTH('dbo.dim_product', 'updated_at_utc') IS NULL
    ALTER TABLE dbo.dim_product ADD updated_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_dim_product_updated_2 DEFAULT (SYSUTCDATETIME());
GO

IF OBJECT_ID(N'dbo.product_bu_map', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.product_bu_map (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        is_primary BIT NOT NULL CONSTRAINT DF_product_bu_map_is_primary DEFAULT (0),
        notes NVARCHAR(200) NULL,
        created_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_product_bu_map_created DEFAULT (SYSUTCDATETIME()),
        updated_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_product_bu_map_updated DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_product_bu_map PRIMARY KEY (product_code, bu_code),
        CONSTRAINT FK_product_bu_map_product FOREIGN KEY (product_code) REFERENCES dbo.dim_product(product_code),
        CONSTRAINT FK_product_bu_map_bu FOREIGN KEY (bu_code) REFERENCES dbo.dim_business_unit(bu_code)
    );
END
GO

IF COL_LENGTH('dbo.product_bu_map', 'created_at_utc') IS NULL
    ALTER TABLE dbo.product_bu_map ADD created_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_product_bu_map_created_2 DEFAULT (SYSUTCDATETIME());
IF COL_LENGTH('dbo.product_bu_map', 'updated_at_utc') IS NULL
    ALTER TABLE dbo.product_bu_map ADD updated_at_utc DATETIME2(0) NOT NULL CONSTRAINT DF_product_bu_map_updated_2 DEFAULT (SYSUTCDATETIME());
GO

IF OBJECT_ID(N'dbo.dim_forecast_run', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.dim_forecast_run (
        run_id NVARCHAR(50) NOT NULL PRIMARY KEY,
        run_created_at DATETIME2(0) NOT NULL CONSTRAINT DF_dim_forecast_run_created DEFAULT (SYSUTCDATETIME()),
        source_file NVARCHAR(260) NULL,
        run_label NVARCHAR(20) NULL,
        notes NVARCHAR(500) NULL
    );
END
GO

IF COL_LENGTH('dbo.dim_forecast_run', 'run_label') IS NULL
    ALTER TABLE dbo.dim_forecast_run ADD run_label NVARCHAR(20) NULL;
GO

IF OBJECT_ID(N'dbo.fact_actuals_monthly', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_actuals_monthly (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        month_start DATE NOT NULL,
        actuals DECIMAL(28,10) NULL,
        bookings DECIMAL(28,10) NULL,
        source_system NVARCHAR(50) NULL,
        source_file NVARCHAR(260) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_actuals_monthly_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_actuals_monthly PRIMARY KEY (product_code, bu_code, month_start)
    );
END
GO

IF COL_LENGTH('dbo.fact_actuals_monthly', 'source_file') IS NULL
    ALTER TABLE dbo.fact_actuals_monthly ADD source_file NVARCHAR(260) NULL;
IF COL_LENGTH('dbo.fact_actuals_monthly', 'load_batch_id') IS NULL
    ALTER TABLE dbo.fact_actuals_monthly ADD load_batch_id UNIQUEIDENTIFIER NULL;
GO

IF OBJECT_ID(N'dbo.fact_forecast_monthly', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_forecast_monthly (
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
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_forecast_monthly_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_forecast_monthly PRIMARY KEY (product_code, bu_code, forecast_month, model_type, run_id)
    );
END
GO

IF COL_LENGTH('dbo.fact_forecast_monthly', 'product_bu_forecast_month_model_type') IS NULL
    ALTER TABLE dbo.fact_forecast_monthly ADD product_bu_forecast_month_model_type NVARCHAR(150) NULL;
IF COL_LENGTH('dbo.fact_forecast_monthly', 'source_file') IS NULL
    ALTER TABLE dbo.fact_forecast_monthly ADD source_file NVARCHAR(260) NULL;
IF COL_LENGTH('dbo.fact_forecast_monthly', 'source_row_number') IS NULL
    ALTER TABLE dbo.fact_forecast_monthly ADD source_row_number INT NULL;
IF COL_LENGTH('dbo.fact_forecast_monthly', 'load_batch_id') IS NULL
    ALTER TABLE dbo.fact_forecast_monthly ADD load_batch_id UNIQUEIDENTIFIER NULL;
GO

IF OBJECT_ID(N'dbo.fact_order_search_summary', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_order_search_summary (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        status NVARCHAR(100) NULL,
        chosen_order NVARCHAR(100) NULL,
        chosen_seasonal_order NVARCHAR(100) NULL,
        chosen_rocv_mae DECIMAL(28,10) NULL,
        chosen_insample_mae DECIMAL(28,10) NULL,
        chosen_holdout_mae DECIMAL(28,10) NULL,
        chosen_aic DECIMAL(28,10) NULL,
        chosen_bic DECIMAL(28,10) NULL,
        run_id NVARCHAR(50) NOT NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_order_search_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_order_search_summary PRIMARY KEY (product_code, bu_code, run_id)
    );
END
GO

IF COL_LENGTH('dbo.fact_order_search_summary', 'run_id') IS NULL
    ALTER TABLE dbo.fact_order_search_summary ADD run_id NVARCHAR(50) NULL;
IF COL_LENGTH('dbo.fact_order_search_summary', 'source_file') IS NULL
    ALTER TABLE dbo.fact_order_search_summary ADD source_file NVARCHAR(260) NULL;
IF COL_LENGTH('dbo.fact_order_search_summary', 'source_row_number') IS NULL
    ALTER TABLE dbo.fact_order_search_summary ADD source_row_number INT NULL;
IF COL_LENGTH('dbo.fact_order_search_summary', 'load_batch_id') IS NULL
    ALTER TABLE dbo.fact_order_search_summary ADD load_batch_id UNIQUEIDENTIFIER NULL;
GO

IF EXISTS (
    SELECT 1
    FROM sys.key_constraints
    WHERE parent_object_id = OBJECT_ID(N'dbo.fact_order_search_summary')
      AND [type] = 'PK'
      AND [name] = N'PK_fact_order_search_summary'
)
BEGIN
    IF EXISTS (
        SELECT 1
        FROM sys.index_columns ic
        INNER JOIN sys.columns c
            ON c.object_id = ic.object_id
           AND c.column_id = ic.column_id
        INNER JOIN sys.key_constraints kc
            ON kc.parent_object_id = ic.object_id
           AND kc.unique_index_id = ic.index_id
        WHERE kc.parent_object_id = OBJECT_ID(N'dbo.fact_order_search_summary')
          AND kc.[type] = 'PK'
          AND c.[name] = N'run_id'
    )
    BEGIN
        PRINT 'PK_fact_order_search_summary already includes run_id.';
    END
    ELSE
    BEGIN
        ALTER TABLE dbo.fact_order_search_summary DROP CONSTRAINT PK_fact_order_search_summary;
        ALTER TABLE dbo.fact_order_search_summary
            ALTER COLUMN run_id NVARCHAR(50) NOT NULL;
        ALTER TABLE dbo.fact_order_search_summary
            ADD CONSTRAINT PK_fact_order_search_summary PRIMARY KEY (product_code, bu_code, run_id);
    END
END
GO

IF OBJECT_ID(N'dbo.fact_model_summary', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_model_summary (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        run_id NVARCHAR(50) NOT NULL,
        chosen_model NVARCHAR(100) NULL,
        model_type NVARCHAR(50) NULL,
        best_nonbaseline_model NVARCHAR(100) NULL,
        accepted_by_rules BIT NULL,
        baseline_mae DECIMAL(28,10) NULL,
        baseline_rmse DECIMAL(28,10) NULL,
        baseline_rocv_mae DECIMAL(28,10) NULL,
        baseline_da DECIMAL(28,10) NULL,
        chosen_mae DECIMAL(28,10) NULL,
        chosen_rmse DECIMAL(28,10) NULL,
        chosen_rocv_mae DECIMAL(28,10) NULL,
        chosen_da DECIMAL(28,10) NULL,
        mae_improvement_pct DECIMAL(28,10) NULL,
        regressor_name NVARCHAR(200) NULL,
        regressor_lag INT NULL,
        best_nonbaseline_regressor_name NVARCHAR(200) NULL,
        best_nonbaseline_regressor_lag INT NULL,
        regressor_coef DECIMAL(28,10) NULL,
        regressor_pvalue DECIMAL(28,10) NULL,
        baseline_aic DECIMAL(28,10) NULL,
        baseline_bic DECIMAL(28,10) NULL,
        chosen_aic DECIMAL(28,10) NULL,
        chosen_bic DECIMAL(28,10) NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_model_summary_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_model_summary PRIMARY KEY (product_code, bu_code, run_id)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_recommended_model_summary', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_recommended_model_summary (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        run_id NVARCHAR(50) NOT NULL,
        recommended_model NVARCHAR(100) NULL,
        reason NVARCHAR(500) NULL,
        baseline_model NVARCHAR(100) NULL,
        baseline_mae DECIMAL(28,10) NULL,
        baseline_rmse DECIMAL(28,10) NULL,
        baseline_rocv DECIMAL(28,10) NULL,
        baseline_da DECIMAL(28,10) NULL,
        mae_cutoff DECIMAL(28,10) NULL,
        rmse_cutoff DECIMAL(28,10) NULL,
        rocv_hard_max DECIMAL(28,10) NULL,
        recommended_mae DECIMAL(28,10) NULL,
        recommended_rmse DECIMAL(28,10) NULL,
        recommended_rocv DECIMAL(28,10) NULL,
        recommended_da DECIMAL(28,10) NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_recommended_model_summary_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_recommended_model_summary PRIMARY KEY (product_code, bu_code, run_id)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_model_rankings', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_model_rankings (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        run_id NVARCHAR(50) NOT NULL,
        model NVARCHAR(100) NOT NULL,
        test_mae DECIMAL(28,10) NULL,
        test_rmse DECIMAL(28,10) NULL,
        rocv_mae DECIMAL(28,10) NULL,
        aic DECIMAL(28,10) NULL,
        bic DECIMAL(28,10) NULL,
        regressor_name NVARCHAR(200) NULL,
        regressor_lag INT NULL,
        accepted_by_rules BIT NULL,
        wape DECIMAL(28,10) NULL,
        passes_accuracy BIT NULL,
        passes_rocv_sanity BIT NULL,
        candidate BIT NULL,
        qualifies_mae_close BIT NULL,
        qualifies_bias BIT NULL,
        qualifies_rmse_close BIT NULL,
        used_bias_override BIT NULL,
        da DECIMAL(28,10) NULL,
        da_valid_periods INT NULL,
        bias DECIMAL(28,10) NULL,
        abs_bias DECIMAL(28,10) NULL,
        bias_pct DECIMAL(28,10) NULL,
        abs_bias_pct DECIMAL(28,10) NULL,
        model_type NVARCHAR(50) NULL,
        skip_reason NVARCHAR(500) NULL,
        rank_by_test_mae INT NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_model_rankings_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_model_rankings PRIMARY KEY (product_code, bu_code, run_id, model)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_holdout_forecast_actuals', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_holdout_forecast_actuals (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        run_id NVARCHAR(50) NOT NULL,
        model NVARCHAR(100) NOT NULL,
        forecast_date DATE NOT NULL,
        actual DECIMAL(28,10) NULL,
        forecast DECIMAL(28,10) NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_holdout_forecast_actuals_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_holdout_forecast_actuals PRIMARY KEY (product_code, bu_code, run_id, model, forecast_date)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_holdout_forecast_actuals_detail', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_holdout_forecast_actuals_detail (
        holdout_detail_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        run_id NVARCHAR(50) NOT NULL,
        model NVARCHAR(100) NOT NULL,
        forecast_date DATE NOT NULL,
        snapshot_month DATE NULL,
        months_ahead INT NULL,
        actual DECIMAL(28,10) NULL,
        forecast DECIMAL(28,10) NULL,
        source_file NVARCHAR(260) NULL,
        source_row_number INT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_holdout_forecast_actuals_detail_load_dtm DEFAULT (SYSUTCDATETIME())
    );
END
GO

IF OBJECT_ID(N'dbo.fact_salesforce_monthly_summary_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_salesforce_monthly_summary_raw (
        source_file NVARCHAR(260) NOT NULL,
        source_row_number INT NOT NULL,
        month_value DATE NULL,
        group_key NVARCHAR(100) NULL,
        bu_code NVARCHAR(20) NULL,
        row_payload_json NVARCHAR(MAX) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sf_monthly_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_salesforce_monthly_summary_raw PRIMARY KEY (source_file, source_row_number)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_salesforce_pipeline_snapshot_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_salesforce_pipeline_snapshot_raw (
        source_file NVARCHAR(260) NOT NULL,
        source_row_number INT NOT NULL,
        month_value DATE NULL,
        product_code NVARCHAR(50) NULL,
        business_unit NVARCHAR(50) NULL,
        row_payload_json NVARCHAR(MAX) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sf_pipeline_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_salesforce_pipeline_snapshot_raw PRIMARY KEY (source_file, source_row_number)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_sf_product_reference_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_sf_product_reference_raw (
        source_file NVARCHAR(260) NOT NULL,
        source_row_number INT NOT NULL,
        business_unit_code NVARCHAR(20) NULL,
        salesforce_product_name NVARCHAR(260) NULL,
        group_key NVARCHAR(100) NULL,
        units NVARCHAR(50) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sf_product_ref_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_sf_product_reference_raw PRIMARY KEY (source_file, source_row_number)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_skipped_products_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_skipped_products_raw (
        run_id NVARCHAR(50) NOT NULL,
        source_file NVARCHAR(260) NOT NULL,
        source_row_number INT NOT NULL,
        product_code NVARCHAR(50) NULL,
        bu_code NVARCHAR(10) NULL,
        model_name NVARCHAR(100) NULL,
        reason NVARCHAR(500) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_skipped_products_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_skipped_products_raw PRIMARY KEY (run_id, source_file, source_row_number)
    );
END
GO

IF OBJECT_ID(N'dbo.fact_sarima_order_overrides_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_sarima_order_overrides_raw (
        source_file NVARCHAR(260) NOT NULL,
        sheet_name NVARCHAR(128) NOT NULL,
        source_row_number INT NOT NULL,
        note_date DATE NULL,
        group_key NVARCHAR(100) NULL,
        bu_code NVARCHAR(20) NULL,
        chosen_order NVARCHAR(100) NULL,
        chosen_seasonal_order NVARCHAR(100) NULL,
        notes NVARCHAR(MAX) NULL,
        row_payload_json NVARCHAR(MAX) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sarima_order_overrides_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_sarima_order_overrides_raw PRIMARY KEY (source_file, sheet_name, source_row_number)
    );
END
GO

CREATE OR ALTER VIEW dbo.vw_notes_overrides_raw
AS
SELECT
    source_file,
    sheet_name,
    source_row_number,
    note_date,
    group_key,
    bu_code,
    chosen_order,
    chosen_seasonal_order,
    notes,
    row_payload_json,
    load_batch_id,
    load_dtm
FROM dbo.fact_sarima_order_overrides_raw;
GO

CREATE OR ALTER VIEW dbo.vw_compiled_stats_model_forecasts_export
AS
SELECT
    product_bu_forecast_month_model_type,
    forecast_month,
    forecast_value,
    model_type,
    regressor_names,
    regressor_details,
    model_status,
    model_status_reason,
    product_code AS product_id,
    bu_code AS bu_id,
    run_id,
    training_start,
    training_end,
    horizon_months_ahead,
    recommended_model,
    source_file,
    source_row_number
FROM dbo.fact_forecast_monthly;
GO

CREATE OR ALTER PROCEDURE dbo.usp_export_compiled_stats_model_forecasts
    @source_file NVARCHAR(260) = NULL,
    @run_id NVARCHAR(50) = NULL
AS
BEGIN
    SET NOCOUNT ON;

    SELECT
        product_bu_forecast_month_model_type,
        forecast_month,
        forecast_value,
        model_type,
        regressor_names,
        regressor_details,
        model_status,
        model_status_reason,
        product_id,
        bu_id,
        run_id,
        training_start,
        training_end,
        horizon_months_ahead,
        recommended_model
    FROM dbo.vw_compiled_stats_model_forecasts_export
    WHERE (@source_file IS NULL OR source_file = @source_file)
      AND (@run_id IS NULL OR run_id = @run_id)
    ORDER BY
        CASE WHEN source_row_number IS NULL THEN 1 ELSE 0 END,
        source_row_number,
        product_id,
        bu_id,
        forecast_month,
        model_type,
        run_id;
END;
GO

CREATE OR ALTER VIEW dbo.vw_latest_recommended_model_summary
AS
WITH latest_run AS (
    SELECT product_code, bu_code, MAX(run_id) AS run_id
    FROM dbo.fact_recommended_model_summary
    GROUP BY product_code, bu_code
)
SELECT s.*
FROM dbo.fact_recommended_model_summary s
INNER JOIN latest_run r
    ON r.product_code = s.product_code
   AND r.bu_code = s.bu_code
   AND r.run_id = s.run_id;
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_forecast_monthly')
      AND name = N'IX_fact_forecast_monthly_sourcefile_row'
)
BEGIN
    CREATE INDEX IX_fact_forecast_monthly_sourcefile_row
        ON dbo.fact_forecast_monthly (source_file, source_row_number)
        INCLUDE (run_id, product_code, bu_code, forecast_month, model_type);
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_forecast_monthly')
      AND name = N'IX_fact_forecast_monthly_run'
)
BEGIN
    CREATE INDEX IX_fact_forecast_monthly_run
        ON dbo.fact_forecast_monthly (run_id, forecast_month, product_code, bu_code);
END
GO
