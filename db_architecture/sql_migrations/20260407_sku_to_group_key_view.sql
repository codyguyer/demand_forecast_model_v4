/*
    Migration: Create vw_sku_to_group_key helper view
    Date:      2026-04-07
    Purpose:   Splits the pipe-delimited sku_list in dim_product so each
               individual SKU can be resolved to the display-level
               product_code (group_key).  Used by vw_transition_labels
               and the Python pipeline to resolve SKU-level transition
               codes to forecast-level group keys.

    Depends on: dbo.dim_product (from sql_server_setup.sql)
*/

IF OBJECT_ID(N'dbo.vw_sku_to_group_key', N'V') IS NOT NULL
    DROP VIEW dbo.vw_sku_to_group_key;
GO

CREATE VIEW dbo.vw_sku_to_group_key
AS
SELECT
    dp.product_code  AS group_key,
    dp.business_unit_code AS bu_code,
    UPPER(LTRIM(RTRIM(s.[value]))) AS sku_code
FROM dbo.dim_product dp
CROSS APPLY STRING_SPLIT(dp.sku_list, N'|') s
WHERE dp.sku_list IS NOT NULL
  AND dp.sku_list <> N''
  AND s.[value] IS NOT NULL
  AND LTRIM(RTRIM(s.[value])) <> N'';
GO

PRINT 'Created helper view dbo.vw_sku_to_group_key';
GO
