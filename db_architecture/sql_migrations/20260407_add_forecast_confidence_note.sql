/*
    Migration: Add forecast_confidence_note column to vw_forecast_upload_monthly
    Date:      2026-04-07
    Purpose:   Give marketing a human-readable signal combining training history
               length with a confidence tier so they know how much data backs
               each product's forecast.

    Training months = COUNT of non-zero actual rows in fact_actuals_monthly.
    This matches the transition audit's own_nonzero_months logic exactly:
    only months where actuals > 0 are counted (leading zeros and mid-series
    zeros are excluded).

    Tiers:
      >= 36 months  -> High confidence
      24-35 months  -> Moderate confidence
      12-23 months  -> Low confidence; use with caution
      < 12 months   -> Very low confidence; treat as directional only

    Depends on: 20260406_add_transition_label_to_forecast_view.sql
                20260407_sku_to_group_key_view.sql
*/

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
    SELECT fr.*, tl.transition_label, nzc.nonzero_months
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
        nonzero_months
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
    CONCAT(
        CAST(ISNULL(nonzero_months, 0) AS NVARCHAR(10)),
        N' months - ',
        CASE
            WHEN ISNULL(nonzero_months, 0) >= 36
                THEN N'High confidence'
            WHEN ISNULL(nonzero_months, 0) >= 24
                THEN N'Moderate confidence'
            WHEN ISNULL(nonzero_months, 0) >= 12
                THEN N'Low confidence; use with caution'
            ELSE N'Very low confidence; treat as directional only'
        END
    ) AS forecast_confidence_note
FROM selected_output;
GO

PRINT 'Added forecast_confidence_note column to dbo.vw_forecast_upload_monthly (non-zero month count from fact_actuals_monthly)';
GO
