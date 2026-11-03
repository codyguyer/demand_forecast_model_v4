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
        forecast_status NVARCHAR(20) NOT NULL CONSTRAINT DF_dim_product_forecast_status DEFAULT (N'active'),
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
IF COL_LENGTH('dbo.dim_product', 'forecast_status') IS NULL
    ALTER TABLE dbo.dim_product ADD forecast_status NVARCHAR(20) NOT NULL CONSTRAINT DF_dim_product_forecast_status_2 DEFAULT (N'active');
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

IF OBJECT_ID(N'dbo.fact_budget_monthly', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_budget_monthly (
        budget_monthly_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        budget_month DATE NOT NULL,
        budget_value DECIMAL(28,10) NULL,
        budget_measure NVARCHAR(20) NOT NULL,
        uom_reference NVARCHAR(50) NULL,
        snapshot_month DATE NOT NULL,
        source_file NVARCHAR(260) NULL,
        source_sheet NVARCHAR(128) NULL,
        raw_product_code NVARCHAR(100) NULL,
        raw_bu_code NVARCHAR(50) NULL,
        raw_month NVARCHAR(20) NULL,
        raw_fiscal_year NVARCHAR(20) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_budget_monthly_load_dtm DEFAULT (SYSUTCDATETIME())
    );
    CREATE INDEX IX_fact_budget_monthly_snapshot ON dbo.fact_budget_monthly(snapshot_month, product_code, bu_code, budget_month, budget_measure);
END
GO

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
    CREATE INDEX IX_fact_forecast_input_monthly_snapshot
        ON dbo.fact_forecast_input_monthly(snapshot_month, product_code, bu_code, forecast_month, forecast_measure);
END
GO

IF COL_LENGTH('dbo.fact_budget_monthly', 'uom_reference') IS NULL
    ALTER TABLE dbo.fact_budget_monthly ADD uom_reference NVARCHAR(50) NULL;
GO

IF OBJECT_ID(N'dbo.fact_shipments_scheduled_monthly', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_shipments_scheduled_monthly (
        shipments_scheduled_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        shipment_month DATE NOT NULL,
        shipment_value DECIMAL(28,10) NULL,
        shipment_measure NVARCHAR(20) NOT NULL,
        warranty_scope NVARCHAR(30) NOT NULL,
        uom_reference NVARCHAR(50) NULL,
        snapshot_month DATE NOT NULL,
        source_file NVARCHAR(260) NULL,
        source_sheet NVARCHAR(128) NULL,
        raw_product_code NVARCHAR(100) NULL,
        raw_bu_code NVARCHAR(50) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_shipments_scheduled_monthly_load_dtm DEFAULT (SYSUTCDATETIME())
    );
    CREATE INDEX IX_fact_shipments_scheduled_monthly_snapshot ON dbo.fact_shipments_scheduled_monthly(snapshot_month, product_code, bu_code, shipment_month, shipment_measure, warranty_scope);
END
GO

IF COL_LENGTH('dbo.fact_shipments_scheduled_monthly', 'uom_reference') IS NULL
    ALTER TABLE dbo.fact_shipments_scheduled_monthly ADD uom_reference NVARCHAR(50) NULL;
GO

IF OBJECT_ID(N'dbo.fact_shipments_unscheduled_snapshot', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_shipments_unscheduled_snapshot (
        shipments_unscheduled_id BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        bucket_name NVARCHAR(50) NOT NULL,
        shipment_value DECIMAL(28,10) NULL,
        shipment_measure NVARCHAR(20) NOT NULL,
        warranty_scope NVARCHAR(30) NOT NULL,
        uom_reference NVARCHAR(50) NULL,
        snapshot_month DATE NOT NULL,
        source_file NVARCHAR(260) NULL,
        source_sheet NVARCHAR(128) NULL,
        raw_product_code NVARCHAR(100) NULL,
        raw_bu_code NVARCHAR(50) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_shipments_unscheduled_snapshot_load_dtm DEFAULT (SYSUTCDATETIME())
    );
    CREATE INDEX IX_fact_shipments_unscheduled_snapshot ON dbo.fact_shipments_unscheduled_snapshot(snapshot_month, product_code, bu_code, bucket_name, shipment_measure, warranty_scope);
END
GO

IF COL_LENGTH('dbo.fact_shipments_unscheduled_snapshot', 'uom_reference') IS NULL
    ALTER TABLE dbo.fact_shipments_unscheduled_snapshot ADD uom_reference NVARCHAR(50) NULL;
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
        training_history_months INT NULL,
        training_history_source NVARCHAR(40) NULL,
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
IF COL_LENGTH('dbo.fact_forecast_monthly', 'training_history_months') IS NULL
    ALTER TABLE dbo.fact_forecast_monthly ADD training_history_months INT NULL;
IF COL_LENGTH('dbo.fact_forecast_monthly', 'training_history_source') IS NULL
    ALTER TABLE dbo.fact_forecast_monthly ADD training_history_source NVARCHAR(40) NULL;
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
        regressor_corr_pearson DECIMAL(28,10) NULL,
        regressor_corr_spearman DECIMAL(28,10) NULL,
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

IF OBJECT_ID(N'dbo.fact_salesforce_monthly_totals_stage_4_7', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_salesforce_monthly_totals_stage_4_7 (
        month_value DATE NOT NULL,
        group_key NVARCHAR(100) NOT NULL,
        bu_code NVARCHAR(20) NOT NULL,
        sum_quantity DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_quantity DEFAULT ((0)),
        sum_total_price DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_total_price DEFAULT ((0)),
        sum_factored_revenue DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_factored_revenue DEFAULT ((0)),
        sum_factored_quantity DECIMAL(28,10) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_sum_factored_quantity DEFAULT ((0)),
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sf_stage_4_7_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_salesforce_monthly_totals_stage_4_7 PRIMARY KEY (month_value, group_key, bu_code)
    );
END
GO

IF NOT EXISTS (
    SELECT 1
    FROM sys.indexes
    WHERE object_id = OBJECT_ID(N'dbo.fact_salesforce_monthly_totals_stage_4_7')
      AND name = N'IX_fact_sf_stage_4_7_bu_month'
)
BEGIN
    CREATE INDEX IX_fact_sf_stage_4_7_bu_month
        ON dbo.fact_salesforce_monthly_totals_stage_4_7 (bu_code, month_value);
END
GO

IF OBJECT_ID(N'dbo.fact_salesforce_closed_opportunities_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_salesforce_closed_opportunities_raw (
        source_file NVARCHAR(260) NOT NULL,
        source_row_number INT NOT NULL,
        close_month DATE NULL,
        opportunity_id NVARCHAR(100) NULL,
        product_code NVARCHAR(100) NULL,
        business_unit NVARCHAR(50) NULL,
        row_payload_json NVARCHAR(MAX) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_sf_closed_opp_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_salesforce_closed_opportunities_raw PRIMARY KEY (source_file, source_row_number)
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

IF OBJECT_ID(N'dbo.fact_marketing_forecast_raw', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_marketing_forecast_raw (
        source_file NVARCHAR(260) NOT NULL,
        source_sheet NVARCHAR(128) NOT NULL,
        snapshot_month DATE NOT NULL,
        source_row_number INT NOT NULL,
        fiscal_year_raw NVARCHAR(20) NULL,
        bu_raw NVARCHAR(50) NULL,
        location_raw NVARCHAR(100) NULL,
        geography_raw NVARCHAR(100) NULL,
        product_raw NVARCHAR(200) NULL,
        period_raw NVARCHAR(20) NULL,
        forecast_dollars_fcst_only DECIMAL(28,10) NULL,
        forecast_qty_fcst_only DECIMAL(28,10) NULL,
        budget_dollars DECIMAL(28,10) NULL,
        budget_qty DECIMAL(28,10) NULL,
        row_payload_json NVARCHAR(MAX) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_marketing_forecast_raw_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_marketing_forecast_raw PRIMARY KEY (source_file, source_sheet, snapshot_month, source_row_number)
    );
END
GO

IF COL_LENGTH('dbo.fact_marketing_forecast_raw', 'snapshot_month') IS NULL
    ALTER TABLE dbo.fact_marketing_forecast_raw ADD snapshot_month DATE NULL;
GO

IF COL_LENGTH('dbo.fact_marketing_forecast_raw', 'snapshot_month') IS NOT NULL
BEGIN
    UPDATE dbo.fact_marketing_forecast_raw
    SET snapshot_month = DATEFROMPARTS(YEAR(load_dtm), MONTH(load_dtm), 1)
    WHERE snapshot_month IS NULL;

    ALTER TABLE dbo.fact_marketing_forecast_raw
        ALTER COLUMN snapshot_month DATE NOT NULL;
END
GO

IF EXISTS (
    SELECT 1
    FROM sys.key_constraints
    WHERE parent_object_id = OBJECT_ID(N'dbo.fact_marketing_forecast_raw')
      AND [type] = 'PK'
      AND [name] = N'PK_fact_marketing_forecast_raw'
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
        WHERE kc.parent_object_id = OBJECT_ID(N'dbo.fact_marketing_forecast_raw')
          AND kc.[type] = 'PK'
          AND c.[name] = N'snapshot_month'
    )
    BEGIN
        PRINT 'PK_fact_marketing_forecast_raw already includes snapshot_month.';
    END
    ELSE
    BEGIN
        ALTER TABLE dbo.fact_marketing_forecast_raw DROP CONSTRAINT PK_fact_marketing_forecast_raw;
        ALTER TABLE dbo.fact_marketing_forecast_raw
            ADD CONSTRAINT PK_fact_marketing_forecast_raw PRIMARY KEY (source_file, source_sheet, snapshot_month, source_row_number);
    END
END
GO

IF OBJECT_ID(N'dbo.dim_product_bu_attributes', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.dim_product_bu_attributes (
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        bu_name NVARCHAR(100) NULL,
        sku_list NVARCHAR(MAX) NULL,
        product_family NVARCHAR(100) NULL,
        marketing_manager NVARCHAR(100) NULL,
        salesforce_feature_mode NVARCHAR(50) NULL,
        forecast_status NVARCHAR(20) NOT NULL CONSTRAINT DF_dim_product_bu_attributes_forecast_status DEFAULT (N'active'),
        source_file NVARCHAR(260) NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_dim_product_bu_attributes_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_dim_product_bu_attributes PRIMARY KEY (product_code, bu_code)
    );
END
GO

IF COL_LENGTH('dbo.dim_product_bu_attributes', 'forecast_status') IS NULL
    ALTER TABLE dbo.dim_product_bu_attributes ADD forecast_status NVARCHAR(20) NOT NULL CONSTRAINT DF_dim_product_bu_attributes_forecast_status_2 DEFAULT (N'active');
GO

CREATE OR ALTER VIEW dbo.vw_marketing_forecast_monthly_2026
AS
WITH parsed AS (
    SELECT
        source_file,
        source_sheet,
        snapshot_month,
        source_row_number,
        CASE UPPER(LTRIM(RTRIM(period_raw)))
            WHEN N'JAN' THEN 1
            WHEN N'FEB' THEN 2
            WHEN N'MAR' THEN 3
            WHEN N'APR' THEN 4
            WHEN N'MAY' THEN 5
            WHEN N'JUN' THEN 6
            WHEN N'JUL' THEN 7
            WHEN N'AUG' THEN 8
            WHEN N'SEP' THEN 9
            WHEN N'OCT' THEN 10
            WHEN N'NOV' THEN 11
            WHEN N'DEC' THEN 12
            ELSE NULL
        END AS period_month_num,
        CASE
            WHEN UPPER(LTRIM(RTRIM(fiscal_year_raw))) LIKE N'FY[0-9][0-9]'
                THEN 2000 + TRY_CONVERT(INT, RIGHT(UPPER(LTRIM(RTRIM(fiscal_year_raw))), 2))
            ELSE 2026
        END AS calendar_year,
        CASE
            WHEN UPPER(LTRIM(RTRIM(bu_raw))) = N'DIVISION' THEN N'D200'
            ELSE UPPER(LTRIM(RTRIM(bu_raw)))
        END AS bu_code,
        UPPER(LTRIM(RTRIM(location_raw))) AS location_code,
        UPPER(LTRIM(RTRIM(geography_raw))) AS geography,
        UPPER(LTRIM(RTRIM(product_raw))) AS product_code_raw,
        forecast_dollars_fcst_only AS forecast_dollars,
        forecast_qty_fcst_only AS forecast_quantity,
        budget_dollars,
        budget_qty,
        fiscal_year_raw,
        period_raw,
        load_batch_id,
        load_dtm
    FROM dbo.fact_marketing_forecast_raw
),
base AS (
    SELECT
        source_file,
        source_sheet,
        snapshot_month,
        source_row_number,
        DATEFROMPARTS(calendar_year, period_month_num, 1) AS forecast_month,
        bu_code,
        location_code,
        geography,
        product_code_raw,
        forecast_dollars,
        forecast_quantity,
        budget_dollars,
        budget_qty,
        fiscal_year_raw,
        period_raw,
        load_batch_id,
        load_dtm
    FROM parsed
    WHERE period_month_num IS NOT NULL
      AND calendar_year = 2026
      AND geography = N'AMERICAS'
),
ranked AS (
    SELECT
        b.*,
        ROW_NUMBER() OVER (
            PARTITION BY b.forecast_month, b.bu_code, b.location_code, b.geography, b.product_code_raw
            ORDER BY b.snapshot_month DESC, b.load_dtm DESC, b.source_row_number DESC
        ) AS rn
    FROM base b
)
SELECT
    source_file,
    source_sheet,
    snapshot_month,
    source_row_number,
    forecast_month,
    bu_code,
    location_code,
    geography,
    product_code_raw,
    forecast_dollars,
    forecast_quantity,
    budget_dollars,
    budget_qty,
    fiscal_year_raw,
    period_raw,
    load_batch_id,
    load_dtm
FROM ranked
WHERE rn = 1;
GO

CREATE OR ALTER VIEW dbo.vw_marketing_forecast_monthly_2026_history
AS
WITH parsed AS (
    SELECT
        source_file,
        source_sheet,
        snapshot_month,
        source_row_number,
        CASE UPPER(LTRIM(RTRIM(period_raw)))
            WHEN N'JAN' THEN 1
            WHEN N'FEB' THEN 2
            WHEN N'MAR' THEN 3
            WHEN N'APR' THEN 4
            WHEN N'MAY' THEN 5
            WHEN N'JUN' THEN 6
            WHEN N'JUL' THEN 7
            WHEN N'AUG' THEN 8
            WHEN N'SEP' THEN 9
            WHEN N'OCT' THEN 10
            WHEN N'NOV' THEN 11
            WHEN N'DEC' THEN 12
            ELSE NULL
        END AS period_month_num,
        CASE
            WHEN UPPER(LTRIM(RTRIM(fiscal_year_raw))) LIKE N'FY[0-9][0-9]'
                THEN 2000 + TRY_CONVERT(INT, RIGHT(UPPER(LTRIM(RTRIM(fiscal_year_raw))), 2))
            ELSE 2026
        END AS calendar_year,
        CASE
            WHEN UPPER(LTRIM(RTRIM(bu_raw))) = N'DIVISION' THEN N'D200'
            ELSE UPPER(LTRIM(RTRIM(bu_raw)))
        END AS bu_code,
        UPPER(LTRIM(RTRIM(location_raw))) AS location_code,
        UPPER(LTRIM(RTRIM(geography_raw))) AS geography,
        UPPER(LTRIM(RTRIM(product_raw))) AS product_code_raw,
        forecast_dollars_fcst_only AS forecast_dollars,
        forecast_qty_fcst_only AS forecast_quantity,
        budget_dollars,
        budget_qty,
        fiscal_year_raw,
        period_raw,
        load_batch_id,
        load_dtm
    FROM dbo.fact_marketing_forecast_raw
),
base AS (
    SELECT
        source_file,
        source_sheet,
        snapshot_month,
        source_row_number,
        DATEFROMPARTS(calendar_year, period_month_num, 1) AS forecast_month,
        bu_code,
        location_code,
        geography,
        product_code_raw,
        forecast_dollars,
        forecast_quantity,
        budget_dollars,
        budget_qty,
        fiscal_year_raw,
        period_raw,
        load_batch_id,
        load_dtm
    FROM parsed
    WHERE period_month_num IS NOT NULL
      AND calendar_year = 2026
      AND geography = N'AMERICAS'
),
latest AS (
    SELECT
        b.*,
        MAX(b.snapshot_month) OVER (
            PARTITION BY b.forecast_month, b.bu_code, b.location_code, b.geography, b.product_code_raw
        ) AS latest_snapshot_month
    FROM base b
)
SELECT
    source_file,
    source_sheet,
    snapshot_month,
    source_row_number,
    forecast_month,
    bu_code,
    location_code,
    geography,
    product_code_raw,
    forecast_dollars,
    forecast_quantity,
    budget_dollars,
    budget_qty,
    fiscal_year_raw,
    period_raw,
    load_batch_id,
    load_dtm,
    CASE WHEN snapshot_month = latest_snapshot_month THEN CAST(1 AS BIT) ELSE CAST(0 AS BIT) END AS is_latest_snapshot
FROM latest;
GO

CREATE OR ALTER VIEW dbo.vw_product_catalog_bu_reporting
AS
SELECT
    product_code AS group_key,
    bu_code AS business_unit_code,
    bu_name AS business_unit_name,
    sku_list,
    product_family,
    marketing_manager,
    salesforce_feature_mode,
    forecast_status
FROM dbo.dim_product_bu_attributes;
GO

CREATE OR ALTER VIEW dbo.vw_salesforce_monthly_totals_stage_4_7
AS
SELECT
    month_value AS [Month],
    group_key,
    bu_code AS BU,
    sum_quantity AS Sum_Quantity,
    sum_total_price AS Sum_Total_Price,
    sum_factored_revenue AS Sum_Factored_Revenue,
    sum_factored_quantity AS Sum_Factored_Quantity
FROM dbo.fact_salesforce_monthly_totals_stage_4_7;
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

IF OBJECT_ID(N'dbo.product_transition_map', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.product_transition_map (
        transition_id          INT            IDENTITY(1,1) NOT NULL,
        legacy_product_code    NVARCHAR(50)   NOT NULL,
        legacy_bu_code         NVARCHAR(10)   NOT NULL,
        new_product_code       NVARCHAR(50)   NOT NULL,
        new_bu_code            NVARCHAR(10)   NOT NULL,
        relationship_type      NVARCHAR(20)   NOT NULL,
        blend_weight           DECIMAL(5,4)   NOT NULL
            CONSTRAINT DF_ptm_blend_weight DEFAULT (1.0),
        blend_start_date       DATE           NULL,
        transition_status      NVARCHAR(20)   NOT NULL
            CONSTRAINT DF_ptm_status DEFAULT (N'blending'),
        graduated_at_utc       DATETIME2(0)   NULL,
        graduated_reason       NVARCHAR(200)  NULL,
        notes                  NVARCHAR(500)  NULL,
        created_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_ptm_created DEFAULT (SYSUTCDATETIME()),
        updated_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_ptm_updated DEFAULT (SYSUTCDATETIME()),

        CONSTRAINT PK_product_transition_map
            PRIMARY KEY CLUSTERED (transition_id),
        CONSTRAINT UQ_product_transition
            UNIQUE (legacy_product_code, legacy_bu_code,
                    new_product_code, new_bu_code),
        CONSTRAINT CK_ptm_relationship_type
            CHECK (relationship_type IN (N'replacement', N'partial_overlap', N'related')),
        CONSTRAINT CK_ptm_transition_status
            CHECK (transition_status IN (N'blending', N'graduated', N'manual_hold')),
        CONSTRAINT CK_ptm_blend_weight_range
            CHECK (blend_weight > 0.0 AND blend_weight <= 1.0)
    );

    CREATE NONCLUSTERED INDEX IX_ptm_new_product
        ON dbo.product_transition_map (new_product_code, new_bu_code, transition_status);

    CREATE NONCLUSTERED INDEX IX_ptm_legacy_product
        ON dbo.product_transition_map (legacy_product_code, legacy_bu_code);
END
GO

CREATE OR ALTER VIEW dbo.vw_sku_to_group_key
AS
SELECT
    dp.product_code AS group_key,
    dp.business_unit_code AS bu_code,
    UPPER(LTRIM(RTRIM(s.[value]))) AS sku_code
FROM dbo.dim_product dp
CROSS APPLY STRING_SPLIT(dp.sku_list, N'|') s
WHERE dp.sku_list IS NOT NULL AND dp.sku_list <> N''
  AND s.[value] IS NOT NULL AND LTRIM(RTRIM(s.[value])) <> N'';
GO

-- Helper view: pre-aggregate transition labels for LEFT JOIN into forecast view
CREATE OR ALTER VIEW dbo.vw_transition_labels
AS
SELECT
    COALESCE(
        sku_map.group_key,
        CASE
            WHEN ptm.new_product_code LIKE N'ITEM[_]%'
                THEN SUBSTRING(ptm.new_product_code, 6, LEN(ptm.new_product_code))
            WHEN ptm.new_product_code LIKE N'PROD[_]%'
                THEN SUBSTRING(ptm.new_product_code, 6, LEN(ptm.new_product_code))
            ELSE ptm.new_product_code
        END
    ) AS group_key,
    ptm.new_bu_code,
    ptm.transition_status,
    CASE
        WHEN ptm.transition_status = N'blending'
            THEN N'Blended with ' + STRING_AGG(ptm.legacy_product_code + N' (' + ptm.legacy_bu_code + N')', N', ')
        WHEN ptm.transition_status = N'manual_hold'
            THEN N'Blended with ' + STRING_AGG(ptm.legacy_product_code + N' (' + ptm.legacy_bu_code + N')', N', ') + N' (manual hold)'
        WHEN ptm.transition_status = N'graduated'
            THEN N'Own history (graduated)'
        ELSE NULL
    END AS transition_label
FROM dbo.product_transition_map ptm
LEFT JOIN dbo.vw_sku_to_group_key sku_map
    ON UPPER(LTRIM(RTRIM(sku_map.sku_code))) = UPPER(LTRIM(RTRIM(ptm.new_product_code)))
   AND sku_map.bu_code = ptm.new_bu_code
GROUP BY
    COALESCE(
        sku_map.group_key,
        CASE
            WHEN ptm.new_product_code LIKE N'ITEM[_]%'
                THEN SUBSTRING(ptm.new_product_code, 6, LEN(ptm.new_product_code))
            WHEN ptm.new_product_code LIKE N'PROD[_]%'
                THEN SUBSTRING(ptm.new_product_code, 6, LEN(ptm.new_product_code))
            ELSE ptm.new_product_code
        END
    ),
    ptm.new_bu_code,
    ptm.transition_status;
GO

-- ============================================================
-- Forecast Value Added (FVA) monthly grading table
-- One row per SKU x closed target month x lag x forecaster
-- (stats | marketing | naive). Loaded by
-- scripts/analysis/build_fva_monthly.py (scoped per-month rebuilds).
-- signed_error = forecast_value - actual (positive = over-forecast).
-- fva_vs_naive = abs_error(naive) - abs_error(forecaster) at the same
-- SKU/month/lag; positive = the forecaster adds value over seasonal naive.
-- source_ref = run_id for stats, snapshot month (YYYY-MM) for marketing,
-- 'sn-12' for the seasonal-naive baseline.
-- ============================================================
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
        CONSTRAINT CK_fact_forecast_fva_monthly_forecaster
            CHECK (forecaster IN (N'stats', N'marketing', N'naive')),
        CONSTRAINT CK_fact_forecast_fva_monthly_measure
            CHECK (measure IN (N'units', N'dollars'))
    );

    CREATE NONCLUSTERED INDEX IX_fact_forecast_fva_monthly_bu
        ON dbo.fact_forecast_fva_monthly (bu_code, forecaster, lag_months, target_month);
END
GO

-- ============================================================
-- fact_forecast_stabilization(+_test): raw-vs-published audit for the whiplash
-- publish stabilizer. T-SQL twin of
-- sql_migrations/20261102_fact_forecast_stabilization.sql.
-- ============================================================
IF OBJECT_ID(N'dbo.fact_forecast_stabilization', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_forecast_stabilization (
        run_id NVARCHAR(50) NOT NULL,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        forecast_month DATE NOT NULL,
        horizon SMALLINT NULL,
        model_type NVARCHAR(50) NULL,
        raw_value FLOAT NULL,
        prior_value FLOAT NULL,
        prior_run_id NVARCHAR(50) NULL,
        d_eff FLOAT NOT NULL,
        published_value FLOAT NULL,
        reason NVARCHAR(30) NOT NULL,
        stabilizer_version NVARCHAR(40) NOT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_forecast_stabilization_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_forecast_stabilization PRIMARY KEY (run_id, product_code, bu_code, forecast_month)
    );
END
GO
IF OBJECT_ID(N'dbo.fact_forecast_stabilization_test', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.fact_forecast_stabilization_test (
        run_id NVARCHAR(50) NOT NULL,
        product_code NVARCHAR(50) NOT NULL,
        bu_code NVARCHAR(10) NOT NULL,
        forecast_month DATE NOT NULL,
        horizon SMALLINT NULL,
        model_type NVARCHAR(50) NULL,
        raw_value FLOAT NULL,
        prior_value FLOAT NULL,
        prior_run_id NVARCHAR(50) NULL,
        d_eff FLOAT NOT NULL,
        published_value FLOAT NULL,
        reason NVARCHAR(30) NOT NULL,
        stabilizer_version NVARCHAR(40) NOT NULL,
        load_batch_id UNIQUEIDENTIFIER NULL,
        load_dtm DATETIME2(0) NOT NULL CONSTRAINT DF_fact_forecast_stabilization_test_load_dtm DEFAULT (SYSUTCDATETIME()),
        CONSTRAINT PK_fact_forecast_stabilization_test PRIMARY KEY (run_id, product_code, bu_code, forecast_month)
    );
END
GO

-- 2026-10-01: measure ('units' | 'dollars') so dollar-mode SKUs can be graded without
-- being added to unit totals. Existing tables get it here; existing rows are units.
-- Postgres twin: db_architecture/sql_migrations/20261001_fva_measure.sql
IF COL_LENGTH(N'dbo.fact_forecast_fva_monthly', N'measure') IS NULL
BEGIN
    ALTER TABLE dbo.fact_forecast_fva_monthly
        ADD measure NVARCHAR(8) NOT NULL
            CONSTRAINT DF_fact_forecast_fva_monthly_measure DEFAULT (N'units')
            CONSTRAINT CK_fact_forecast_fva_monthly_measure CHECK (measure IN (N'units', N'dollars'));
END
GO

-- Recent realized accuracy per SKU: lag-1 stats-forecast WAPE over the 3 months
-- ending at the latest graded target_month in dbo.fact_forecast_fva_monthly.
-- Feeds vw_forecast_upload_monthly.forecast_confidence_note (2026-09-14). The tier
-- bands live ONLY here: High <= 25% < Moderate <= 50% < Low <= 100% < Very low;
-- 'Not graded' when fewer than 2 window months are graded or actuals sum to 0.
-- Postgres twin: db_architecture/sql_migrations/20260914_forecast_confidence_wape.sql
CREATE OR ALTER VIEW dbo.vw_forecast_confidence_recent
AS
WITH graded AS (
    SELECT product_code, bu_code, target_month, actual, abs_error
    FROM dbo.fact_forecast_fva_monthly
    WHERE forecaster = N'stats' AND lag_months = 1
      AND actual IS NOT NULL AND abs_error IS NOT NULL
),
bounds AS (
    SELECT MAX(target_month) AS window_end,
           DATEADD(MONTH, -2, MAX(target_month)) AS window_start
    FROM graded
),
agg AS (
    SELECT g.product_code, g.bu_code,
           COUNT(*)            AS graded_months,
           SUM(g.abs_error)    AS abs_error_sum,
           SUM(ABS(g.actual))  AS actual_abs_sum
    FROM graded g CROSS JOIN bounds b
    WHERE g.target_month BETWEEN b.window_start AND b.window_end
    GROUP BY g.product_code, g.bu_code
)
SELECT a.product_code,
       a.bu_code,
       a.graded_months,
       CASE WHEN a.graded_months >= 2 AND a.actual_abs_sum > 0
            THEN a.abs_error_sum / a.actual_abs_sum END AS wape,
       b.window_start,
       b.window_end,
       1 AS lag_months,
       3 AS window_months,
       CASE
           WHEN a.graded_months < 2 OR a.actual_abs_sum <= 0 THEN N'Not graded'
           WHEN a.abs_error_sum / a.actual_abs_sum <= 0.25 THEN N'High'
           WHEN a.abs_error_sum / a.actual_abs_sum <= 0.50 THEN N'Moderate'
           WHEN a.abs_error_sum / a.actual_abs_sum <= 1.00 THEN N'Low'
           ELSE N'Very low'
       END AS tier
FROM agg a CROSS JOIN bounds b;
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
    WHERE TRY_CONVERT(
            date,
            STUFF(
                STUFF(
                    SUBSTRING(f.run_id, CASE WHEN f.run_id LIKE N'RUN[_]%' THEN 5 ELSE 1 END, 8),
                    5, 0, N'-'
                ),
                8, 0, N'-'
            )
        ) IS NOT NULL
),
anchor AS (
    SELECT MAX(run_month_start) AS current_run_month_start
    FROM with_bucket
),
version_anchor AS (
    SELECT
        N'current' AS version_label,
        current_run_month_start AS anchor_month_start,
        DATEFROMPARTS(YEAR(current_run_month_start), 1, 1) AS fy_start
    FROM anchor
    WHERE current_run_month_start IS NOT NULL
    UNION ALL
    SELECT
        N'prior' AS version_label,
        DATEADD(MONTH, -1, current_run_month_start) AS anchor_month_start,
        DATEFROMPARTS(YEAR(DATEADD(MONTH, -1, current_run_month_start)), 1, 1) AS fy_start
    FROM anchor
    WHERE current_run_month_start IS NOT NULL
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
run_pick AS (
    SELECT
        va.version_label,
        ri.product_code,
        ri.bu_code,
        ri.run_month_start,
        ri.run_id,
        ROW_NUMBER() OVER (
            PARTITION BY va.version_label, ri.product_code, ri.bu_code, ri.run_month_start
            ORDER BY ri.run_load_dtm DESC, ri.run_id DESC
        ) AS rn
    FROM version_anchor va
    INNER JOIN run_inventory ri
        ON ri.run_month_start >= va.fy_start
       AND ri.run_month_start <= va.anchor_month_start
),
scoped AS (
    SELECT
        wb.*,
        rp.version_label,
        rp.run_month_start AS selected_run_month_start,
        UPPER(LTRIM(RTRIM(COALESCE(NULLIF(wb.model_type, N''), NULLIF(wb.model_label, N''), N'')))) AS normalized_model_type,
        COUNT(*) OVER (
            PARTITION BY rp.version_label, wb.product_code, wb.bu_code, wb.forecast_month, wb.run_id
        ) AS model_rows_in_run
    FROM with_bucket wb
    INNER JOIN run_pick rp
        ON rp.run_id = wb.run_id
       AND rp.product_code = wb.product_code
       AND rp.bu_code = wb.bu_code
       AND rp.run_month_start = wb.run_month_start
       AND rp.rn = 1
),
ranked_in_run AS (
    SELECT
        s.*,
        ROW_NUMBER() OVER (
            PARTITION BY s.version_label, s.product_code, s.bu_code, s.selected_run_month_start, s.forecast_month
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
selected_in_run AS (
    SELECT *
    FROM ranked_in_run
    WHERE rn = 1
),
final_rows AS (
    SELECT sir.*
    FROM selected_in_run sir
    INNER JOIN version_anchor va
        ON va.version_label = sir.version_label
    WHERE sir.forecast_month >= va.fy_start
      AND sir.forecast_month <= va.anchor_month_start
      AND sir.selected_run_month_start = sir.forecast_month
    UNION ALL
    SELECT sir.*
    FROM selected_in_run sir
    INNER JOIN version_anchor va
        ON va.version_label = sir.version_label
    WHERE sir.forecast_month > va.anchor_month_start
      AND sir.selected_run_month_start = va.anchor_month_start
),
nonzero_counts AS (
    SELECT
        product_code,
        bu_code,
        COUNT(*) AS nonzero_months
    FROM dbo.fact_actuals_monthly
    WHERE actuals <> 0 AND actuals IS NOT NULL
    GROUP BY product_code, bu_code
),
active_final_rows AS (
    SELECT
        fr.*,
        tl.transition_label,
        COALESCE(fr.training_history_months, nzc.nonzero_months, 0) AS confidence_nonzero_months,
        cr.tier AS confidence_tier,
        cr.wape AS confidence_wape,
        cr.window_start AS confidence_window_start,
        cr.window_end AS confidence_window_end,
        cr.graded_months AS confidence_graded_months
    FROM final_rows fr
    LEFT JOIN dbo.dim_product dp
        ON dp.product_code = fr.product_code
       AND (dp.business_unit_code IS NULL OR dp.business_unit_code = fr.bu_code)
    LEFT JOIN dbo.vw_transition_labels tl
        ON tl.group_key = fr.product_code
       AND tl.new_bu_code = fr.bu_code
    LEFT JOIN nonzero_counts nzc
        ON nzc.product_code = fr.product_code
       AND nzc.bu_code = fr.bu_code
    LEFT JOIN dbo.vw_forecast_confidence_recent cr
        ON cr.product_code = fr.product_code
       AND cr.bu_code = fr.bu_code
    WHERE ISNULL(CAST(dp.is_active AS INT), 1) = 1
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
        load_dtm,
        transition_label,
        confidence_nonzero_months,
        confidence_tier,
        confidence_wape,
        confidence_window_start,
        confidence_window_end,
        confidence_graded_months
    FROM active_final_rows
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
    version_label AS forecast_version,
    transition_label,
    -- Recent realized accuracy (trailing-3-month lag-1 WAPE tier from
    -- vw_forecast_confidence_recent); history-length wording is the fallback for
    -- SKUs with no graded track record. Same text as the Postgres migration
    -- 20260914_forecast_confidence_wape.sql.
    CASE
        WHEN confidence_tier IS NOT NULL AND confidence_tier <> N'Not graded' THEN
            CONCAT(
                N'WAPE ',
                CAST(CAST(ROUND(confidence_wape * 100, 0) AS INT) AS NVARCHAR(10)),
                N'% over last 3 closed months (',
                FORMAT(confidence_window_start, 'MMM'), N'-', FORMAT(confidence_window_end, 'MMM yyyy'),
                N') - ',
                CASE confidence_tier
                    WHEN N'High' THEN N'High confidence'
                    WHEN N'Moderate' THEN N'Moderate confidence'
                    WHEN N'Low' THEN N'Low confidence; use with caution'
                    ELSE N'Very low confidence; treat as directional only'
                END
            )
        ELSE
            CONCAT(
                N'Not yet graded - ',
                CAST(ISNULL(confidence_nonzero_months, 0) AS NVARCHAR(10)),
                N' months history - ',
                CASE
                    WHEN ISNULL(confidence_nonzero_months, 0) >= 36
                        THEN N'High confidence'
                    WHEN ISNULL(confidence_nonzero_months, 0) >= 24
                        THEN N'Moderate confidence'
                    WHEN ISNULL(confidence_nonzero_months, 0) >= 12
                        THEN N'Low confidence; use with caution'
                    ELSE N'Very low confidence; treat as directional only'
                END,
                N' (history-based)'
            )
    END AS forecast_confidence_note,
    ISNULL(confidence_tier, N'Not graded') AS forecast_confidence_tier,
    confidence_wape AS forecast_confidence_wape,
    confidence_window_start AS forecast_confidence_window_start,
    confidence_window_end AS forecast_confidence_window_end,
    ISNULL(confidence_nonzero_months, 0) AS confidence_history_months
FROM selected_output;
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

CREATE OR ALTER PROCEDURE dbo.usp_export_forecast_upload_monthly
    @source_file NVARCHAR(260) = NULL
AS
BEGIN
    SET NOCOUNT ON;

    SELECT
        product_bu_forecast_month_version,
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
        recommended_model
    FROM dbo.vw_forecast_upload_monthly
    WHERE (@source_file IS NULL OR source_file = @source_file)
    ORDER BY
        forecast_version,
        product_id,
        bu_id,
        forecast_month;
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


-- ============================================================
-- Product Transition Map (legacy -> new product relationships)
-- ============================================================
IF OBJECT_ID(N'dbo.product_transition_map', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.product_transition_map (
        transition_id          INT            IDENTITY(1,1) NOT NULL,
        legacy_product_code    NVARCHAR(50)   NOT NULL,
        legacy_bu_code         NVARCHAR(10)   NOT NULL,
        new_product_code       NVARCHAR(50)   NOT NULL,
        new_bu_code            NVARCHAR(10)   NOT NULL,
        relationship_type      NVARCHAR(20)   NOT NULL,
        blend_weight           DECIMAL(5,4)   NOT NULL
            CONSTRAINT DF_ptm_blend_weight DEFAULT (1.0),
        blend_start_date       DATE           NULL,
        transition_status      NVARCHAR(20)   NOT NULL
            CONSTRAINT DF_ptm_status DEFAULT (N'blending'),
        graduated_at_utc       DATETIME2(0)   NULL,
        graduated_reason       NVARCHAR(200)  NULL,
        notes                  NVARCHAR(500)  NULL,
        created_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_ptm_created DEFAULT (SYSUTCDATETIME()),
        updated_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_ptm_updated DEFAULT (SYSUTCDATETIME()),

        CONSTRAINT PK_product_transition_map
            PRIMARY KEY CLUSTERED (transition_id),
        CONSTRAINT UQ_product_transition
            UNIQUE (legacy_product_code, legacy_bu_code,
                    new_product_code, new_bu_code),
        CONSTRAINT CK_ptm_relationship_type
            CHECK (relationship_type IN (N'replacement', N'partial_overlap', N'related')),
        CONSTRAINT CK_ptm_transition_status
            CHECK (transition_status IN (N'blending', N'graduated', N'manual_hold')),
        CONSTRAINT CK_ptm_blend_weight_range
            CHECK (blend_weight > 0.0 AND blend_weight <= 1.0)
    );

    CREATE NONCLUSTERED INDEX IX_ptm_new_product
        ON dbo.product_transition_map (new_product_code, new_bu_code, transition_status);
    CREATE NONCLUSTERED INDEX IX_ptm_legacy_product
        ON dbo.product_transition_map (legacy_product_code, legacy_bu_code);
END
GO

-- ============================================================
-- Product Transition Audit (per-run cutover evaluation log)
-- ============================================================
IF OBJECT_ID(N'dbo.product_transition_audit', N'U') IS NULL
BEGIN
    CREATE TABLE dbo.product_transition_audit (
        audit_id               BIGINT         IDENTITY(1,1) NOT NULL,
        transition_id          INT            NOT NULL,
        run_id                 NVARCHAR(50)   NOT NULL,
        evaluation_date        DATE           NOT NULL,
        own_history_months     INT            NOT NULL,
        own_nonzero_months     INT            NOT NULL,
        own_cv                 DECIMAL(10,4)  NULL,
        blended_mae            DECIMAL(28,10) NULL,
        own_only_mae           DECIMAL(28,10) NULL,
        decision               NVARCHAR(20)   NOT NULL,
        decision_reason        NVARCHAR(500)  NULL,
        created_at_utc         DATETIME2(0)   NOT NULL
            CONSTRAINT DF_pta_created DEFAULT (SYSUTCDATETIME()),

        CONSTRAINT PK_product_transition_audit
            PRIMARY KEY CLUSTERED (audit_id),
        CONSTRAINT FK_pta_transition_id
            FOREIGN KEY (transition_id)
            REFERENCES dbo.product_transition_map (transition_id),
        CONSTRAINT CK_pta_decision
            CHECK (decision IN (N'keep_blending', N'graduate', N'insufficient_data'))
    );

    CREATE NONCLUSTERED INDEX IX_pta_run_id
        ON dbo.product_transition_audit (run_id);
    CREATE NONCLUSTERED INDEX IX_pta_transition_run
        ON dbo.product_transition_audit (transition_id, run_id);
END
GO
