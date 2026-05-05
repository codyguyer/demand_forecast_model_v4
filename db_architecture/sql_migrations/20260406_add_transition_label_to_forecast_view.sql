/*
    Migration: Add transition_label column to vw_forecast_upload_monthly
    Date:      2026-04-06  (updated 2026-04-07)
    Purpose:   Surface product transition status (blended/graduated/own)
               as the rightmost column of the forecast upload view.

               The view resolves SKU-level new_product_code values from
               product_transition_map to display-level group_keys via
               vw_sku_to_group_key so the label can be joined to
               fact_forecast_monthly (which uses group_keys).

               Fallback: if the SKU is not found in dim_product.sku_list,
               the ITEM_/PROD_ prefix is stripped as a best-effort match.

               The transition_label TEXT still shows the raw SKU codes
               (legacy_product_code) so users see familiar Essbase names.

    Depends on: dbo.product_transition_map  (20260406_product_transition_map.sql)
                dbo.vw_sku_to_group_key     (20260407_sku_to_group_key_view.sql)
*/

IF OBJECT_ID(N'dbo.vw_transition_labels', N'V') IS NOT NULL
    DROP VIEW dbo.vw_transition_labels;
GO

CREATE VIEW dbo.vw_transition_labels
AS
SELECT
    COALESCE(
        sku_map.group_key,
        -- Fallback: strip ITEM_/PROD_ prefix from new_product_code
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

PRINT 'Created helper view dbo.vw_transition_labels (with SKU-to-group_key resolution)';
GO
