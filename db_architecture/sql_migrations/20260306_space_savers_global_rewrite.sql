/*
Global rename migration:
  Replace legacy kennel label values with canonical "Space Savers".
  Handles key collisions by deleting duplicate old-key rows before updating.
*/

USE Forecast_Database;
GO

SET NOCOUNT ON;
SET XACT_ABORT ON;
GO

BEGIN TRY
    BEGIN TRAN;

    DECLARE @old_token NVARCHAR(100) = N'Folding' + N' Kennels';
    DECLARE @new_value NVARCHAR(100) = N'Space Savers';

    /* Ensure canonical dim_product row exists before FK updates */
    IF NOT EXISTS (SELECT 1 FROM dbo.dim_product WHERE product_code = @new_value)
       AND EXISTS (SELECT 1 FROM dbo.dim_product WHERE product_code LIKE N'%' + @old_token + N'%')
    BEGIN
        INSERT INTO dbo.dim_product (
            product_code, business_unit_code, product_family, marketing_manager,
            salesforce_feature_mode, sku_list, is_active, created_at_utc, updated_at_utc
        )
        SELECT TOP (1)
            @new_value,
            business_unit_code,
            product_family,
            marketing_manager,
            salesforce_feature_mode,
            sku_list,
            is_active,
            created_at_utc,
            SYSUTCDATETIME()
        FROM dbo.dim_product
        WHERE product_code LIKE N'%' + @old_token + N'%';
    END

    /* product_bu_map (FK child) */
    DELETE src
    FROM dbo.product_bu_map src
    INNER JOIN dbo.product_bu_map dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
    WHERE src.product_code LIKE N'%' + @old_token + N'%';

    UPDATE dbo.product_bu_map
    SET product_code = @new_value
    WHERE product_code LIKE N'%' + @old_token + N'%';

    /* dim_product_bu_attributes */
    DELETE src
    FROM dbo.dim_product_bu_attributes src
    INNER JOIN dbo.dim_product_bu_attributes dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
    WHERE src.product_code LIKE N'%' + @old_token + N'%';

    UPDATE dbo.dim_product_bu_attributes
    SET product_code = @new_value
    WHERE product_code LIKE N'%' + @old_token + N'%';

    /* Fact tables with product_code in PK */
    DELETE src
    FROM dbo.fact_actuals_monthly src
    INNER JOIN dbo.fact_actuals_monthly dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.month_start = src.month_start
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_actuals_monthly SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    DELETE src
    FROM dbo.fact_order_search_summary src
    INNER JOIN dbo.fact_order_search_summary dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.run_id = src.run_id
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_order_search_summary SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    DELETE src
    FROM dbo.fact_model_summary src
    INNER JOIN dbo.fact_model_summary dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.run_id = src.run_id
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_model_summary SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    DELETE src
    FROM dbo.fact_recommended_model_summary src
    INNER JOIN dbo.fact_recommended_model_summary dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.run_id = src.run_id
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_recommended_model_summary SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    DELETE src
    FROM dbo.fact_model_rankings src
    INNER JOIN dbo.fact_model_rankings dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.run_id = src.run_id
       AND dst.model = src.model
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_model_rankings SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    DELETE src
    FROM dbo.fact_holdout_forecast_actuals src
    INNER JOIN dbo.fact_holdout_forecast_actuals dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.run_id = src.run_id
       AND dst.model = src.model
       AND dst.forecast_date = src.forecast_date
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_holdout_forecast_actuals SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    IF OBJECT_ID(N'dbo.fact_holdout_forecast_actuals_detail', N'U') IS NOT NULL
    BEGIN
        DELETE src
        FROM dbo.fact_holdout_forecast_actuals_detail src
        INNER JOIN dbo.fact_holdout_forecast_actuals_detail dst
            ON dst.product_code = @new_value
           AND dst.bu_code = src.bu_code
           AND dst.run_id = src.run_id
           AND dst.model = src.model
           AND dst.forecast_date = src.forecast_date
           AND ISNULL(dst.snapshot_month, '19000101') = ISNULL(src.snapshot_month, '19000101')
           AND ISNULL(dst.months_ahead, -999999) = ISNULL(src.months_ahead, -999999)
        WHERE src.product_code LIKE N'%' + @old_token + N'%';

        UPDATE dbo.fact_holdout_forecast_actuals_detail
        SET product_code = @new_value
        WHERE product_code LIKE N'%' + @old_token + N'%';
    END

    DELETE src
    FROM dbo.fact_forecast_monthly src
    INNER JOIN dbo.fact_forecast_monthly dst
        ON dst.product_code = @new_value
       AND dst.bu_code = src.bu_code
       AND dst.forecast_month = src.forecast_month
       AND dst.model_type = src.model_type
       AND dst.run_id = src.run_id
    WHERE src.product_code LIKE N'%' + @old_token + N'%';
    UPDATE dbo.fact_forecast_monthly SET product_code = @new_value WHERE product_code LIKE N'%' + @old_token + N'%';

    UPDATE dbo.fact_skipped_products_raw
    SET product_code = @new_value
    WHERE product_code LIKE N'%' + @old_token + N'%';

    /* Remove old dim_product row after child tables are re-pointed */
    DELETE FROM dbo.dim_product
    WHERE product_code LIKE N'%' + @old_token + N'%'
      AND product_code <> @new_value;

    /* Salesforce + overrides key/name fields */
    UPDATE dbo.fact_sarima_order_overrides_raw
    SET group_key = @new_value
    WHERE group_key LIKE N'%' + @old_token + N'%';

    UPDATE dbo.fact_sf_product_reference_raw
    SET
        salesforce_product_name = CASE WHEN salesforce_product_name LIKE N'%' + @old_token + N'%' THEN @new_value ELSE salesforce_product_name END,
        group_key = CASE WHEN group_key LIKE N'%' + @old_token + N'%' THEN @new_value ELSE group_key END;

    UPDATE dbo.fact_salesforce_monthly_summary_raw
    SET group_key = @new_value
    WHERE group_key LIKE N'%' + @old_token + N'%';

    UPDATE dbo.fact_salesforce_pipeline_snapshot_raw
    SET product_code = @new_value
    WHERE product_code LIKE N'%' + @old_token + N'%';

    UPDATE dbo.fact_salesforce_closed_opportunities_raw
    SET product_code = @new_value
    WHERE product_code LIKE N'%' + @old_token + N'%';

    IF OBJECT_ID(N'dbo.fact_marketing_forecast_raw', N'U') IS NOT NULL
    BEGIN
        UPDATE dbo.fact_marketing_forecast_raw
        SET product_raw = @new_value
        WHERE product_raw LIKE N'%' + @old_token + N'%';
    END

    /* Token replacement fallback across all text columns */
    DECLARE @sql NVARCHAR(MAX) = N'';

    SELECT @sql = @sql + N'
UPDATE ' + QUOTENAME(s.name) + N'.' + QUOTENAME(t.name) + N'
SET ' + QUOTENAME(c.name) + N' = REPLACE(' + QUOTENAME(c.name) + N', @old_token, @new_value)
WHERE ' + QUOTENAME(c.name) + N' LIKE N''%'' + @old_token + N''%'';'
    FROM sys.tables AS t
    INNER JOIN sys.schemas AS s ON s.schema_id = t.schema_id
    INNER JOIN sys.columns AS c ON c.object_id = t.object_id
    INNER JOIN sys.types AS ty ON ty.user_type_id = c.user_type_id
    WHERE t.is_ms_shipped = 0
      AND ty.name IN (N'varchar', N'nvarchar', N'char', N'nchar')
      AND c.is_computed = 0;

    EXEC sp_executesql
        @sql,
        N'@old_token NVARCHAR(100), @new_value NVARCHAR(100)',
        @old_token = @old_token,
        @new_value = @new_value;

    /* Verify zero remaining instances in all text columns */
    DECLARE @remaining BIGINT = 0;
    DECLARE @scan_sql NVARCHAR(MAX) = N'';

    SELECT @scan_sql = @scan_sql + N'
SELECT @remaining_out = @remaining_out + COUNT_BIG(1)
FROM ' + QUOTENAME(s.name) + N'.' + QUOTENAME(t.name) + N'
WHERE ' + QUOTENAME(c.name) + N' LIKE N''%'' + @old_token + N''%'';'
    FROM sys.tables AS t
    INNER JOIN sys.schemas AS s ON s.schema_id = t.schema_id
    INNER JOIN sys.columns AS c ON c.object_id = t.object_id
    INNER JOIN sys.types AS ty ON ty.user_type_id = c.user_type_id
    WHERE t.is_ms_shipped = 0
      AND ty.name IN (N'varchar', N'nvarchar', N'char', N'nchar')
      AND c.is_computed = 0;

    EXEC sp_executesql
        @scan_sql,
        N'@old_token NVARCHAR(100), @remaining_out BIGINT OUTPUT',
        @old_token = @old_token,
        @remaining_out = @remaining OUTPUT;

    IF @remaining > 0
        THROW 50012, 'Migration verification failed: legacy kennel token still exists in text columns.', 1;

    COMMIT TRAN;
END TRY
BEGIN CATCH
    IF @@TRANCOUNT > 0
        ROLLBACK TRAN;
    THROW;
END CATCH;
GO
