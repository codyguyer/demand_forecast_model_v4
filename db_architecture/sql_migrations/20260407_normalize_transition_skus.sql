/*
    Migration: Normalize product_transition_map codes to SKU format
    Date:      2026-04-07
    Purpose:   Convert existing sterilizer rows (M9-042, M9-050, etc.)
               to their ITEM_ SKU format to match the convention used
               by D200 products.  All transition codes should be
               Essbase-level SKU codes; the system resolves to group
               keys via dim_product.sku_list at query/pipeline time.

    Idempotent: only updates rows that do NOT already have ITEM_ or PROD_ prefix.
*/

-- Add ITEM_ prefix to legacy_product_code where missing
UPDATE dbo.product_transition_map
SET legacy_product_code = N'ITEM_' + legacy_product_code,
    updated_at_utc = SYSUTCDATETIME()
WHERE legacy_product_code NOT LIKE N'ITEM[_]%'
  AND legacy_product_code NOT LIKE N'PROD[_]%';

PRINT 'Updated legacy_product_code rows to ITEM_ prefix';

-- Add ITEM_ prefix to new_product_code where missing
UPDATE dbo.product_transition_map
SET new_product_code = N'ITEM_' + new_product_code,
    updated_at_utc = SYSUTCDATETIME()
WHERE new_product_code NOT LIKE N'ITEM[_]%'
  AND new_product_code NOT LIKE N'PROD[_]%';

PRINT 'Updated new_product_code rows to ITEM_ prefix';
GO
