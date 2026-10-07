-- 20261007_forecast_upload_history_view.sql
-- Additive: vw_forecast_upload_monthly_history = vw_forecast_upload_monthly WITHOUT the
-- "COALESCE(dp.is_active, 1) = 1" filter, so ARCHIVED products keep their historical forecasts
-- for accuracy reporting. Built for the 2026-12-01 224/225 -> 228/229 cutover: archiving 224/225
-- must not erase the forecasts they were graded against (Codex review finding #6).
-- Generated from pg_get_viewdef('vw_forecast_upload_monthly') on 2026-10-07; the ONLY textual change
-- is that WHERE clause. vw_forecast_upload_monthly itself is untouched (it still feeds the
-- Stats_Model_Forecast.xlsx export and the planning sheets, which must exclude archived products).
-- Owner must be sbfb_data_owner (same as the other forecast views).
-- Rollback: 20261007_forecast_upload_history_view.rollback.sql
BEGIN;
CREATE OR REPLACE VIEW vw_forecast_upload_monthly_history AS
 WITH with_bucket AS (
         SELECT rd.product_code,
            rd.bu_code,
            rd.forecast_month,
            rd.model_type,
            rd.model_label,
            rd.model_group,
            rd.forecast_value,
            rd.lower_ci,
            rd.upper_ci,
            rd.p_order,
            rd.d_order,
            rd.q_order,
            rd.sp_order,
            rd.sd_order,
            rd.sq_order,
            rd.season_period,
            rd.regressor_names,
            rd.regressor_details,
            rd.model_status,
            rd.model_status_reason,
            rd.run_id,
            rd.training_start,
            rd.training_end,
            rd.horizon_months_ahead,
            rd.recommended_model,
            rd.product_bu_forecast_month_model_type,
            rd.source_file,
            rd.source_row_number,
            rd.load_batch_id,
            rd.load_dtm,
            rd.training_history_months,
            rd.training_history_source,
            rd.run_date,
            make_date(EXTRACT(year FROM rd.run_date)::integer, EXTRACT(month FROM rd.run_date)::integer, 1) AS run_month_start
           FROM ( SELECT f.product_code,
                    f.bu_code,
                    f.forecast_month,
                    f.model_type,
                    f.model_label,
                    f.model_group,
                    f.forecast_value,
                    f.lower_ci,
                    f.upper_ci,
                    f.p_order,
                    f.d_order,
                    f.q_order,
                    f.sp_order,
                    f.sd_order,
                    f.sq_order,
                    f.season_period,
                    f.regressor_names,
                    f.regressor_details,
                    f.model_status,
                    f.model_status_reason,
                    f.run_id,
                    f.training_start,
                    f.training_end,
                    f.horizon_months_ahead,
                    f.recommended_model,
                    f.product_bu_forecast_month_model_type,
                    f.source_file,
                    f.source_row_number,
                    f.load_batch_id,
                    f.load_dtm,
                    f.training_history_months,
                    f.training_history_source,
                        CASE
                            WHEN
                            CASE
                                WHEN f.run_id::text ~~ 'RUN\_%%'::text THEN SUBSTRING(f.run_id FROM 5 FOR 8)
                                ELSE SUBSTRING(f.run_id FROM 1 FOR 8)
                            END ~ '^[0-9]{8}$'::text THEN to_date(
                            CASE
                                WHEN f.run_id::text ~~ 'RUN\_%%'::text THEN SUBSTRING(f.run_id FROM 5 FOR 8)
                                ELSE SUBSTRING(f.run_id FROM 1 FOR 8)
                            END, 'YYYYMMDD'::text)
                            ELSE f.load_dtm::date
                        END AS run_date
                   FROM fact_forecast_monthly f) rd
          WHERE
                CASE
                    WHEN rd.run_id::text ~~ 'RUN\_%%'::text THEN SUBSTRING(rd.run_id FROM 5 FOR 8)
                    ELSE SUBSTRING(rd.run_id FROM 1 FOR 8)
                END ~ '^[0-9]{8}$'::text
        ), anchor AS (
         SELECT max(with_bucket.run_month_start) AS current_run_month_start
           FROM with_bucket
        ), version_anchor AS (
         SELECT 'current'::text AS version_label,
            anchor.current_run_month_start AS anchor_month_start,
            make_date(EXTRACT(year FROM anchor.current_run_month_start)::integer, 1, 1) AS fy_start
           FROM anchor
          WHERE anchor.current_run_month_start IS NOT NULL
        UNION ALL
         SELECT 'prior'::text AS version_label,
            (anchor.current_run_month_start - '1 mon'::interval)::date AS anchor_month_start,
            make_date(EXTRACT(year FROM (anchor.current_run_month_start - '1 mon'::interval)::date)::integer, 1, 1) AS fy_start
           FROM anchor
          WHERE anchor.current_run_month_start IS NOT NULL
        ), run_inventory AS (
         SELECT lower(btrim(wb.product_code::text)) AS product_code,
            lower(btrim(wb.bu_code::text)) AS bu_code,
            wb.run_id,
            wb.run_month_start,
            max(wb.load_dtm) AS run_load_dtm
           FROM with_bucket wb
          GROUP BY (lower(btrim(wb.product_code::text))), (lower(btrim(wb.bu_code::text))), wb.run_id, wb.run_month_start
        ), run_pick AS (
         SELECT va.version_label,
            ri.product_code,
            ri.bu_code,
            ri.run_month_start,
            ri.run_id,
            row_number() OVER (PARTITION BY va.version_label, ri.product_code, ri.bu_code, ri.run_month_start ORDER BY ri.run_load_dtm DESC, ri.run_id DESC) AS rn
           FROM version_anchor va
             JOIN run_inventory ri ON ri.run_month_start >= va.fy_start AND ri.run_month_start <= va.anchor_month_start
        ), scoped AS (
         SELECT wb.product_code,
            wb.bu_code,
            wb.forecast_month,
            wb.model_type,
            wb.model_label,
            wb.model_group,
            wb.forecast_value,
            wb.lower_ci,
            wb.upper_ci,
            wb.p_order,
            wb.d_order,
            wb.q_order,
            wb.sp_order,
            wb.sd_order,
            wb.sq_order,
            wb.season_period,
            wb.regressor_names,
            wb.regressor_details,
            wb.model_status,
            wb.model_status_reason,
            wb.run_id,
            wb.training_start,
            wb.training_end,
            wb.horizon_months_ahead,
            wb.recommended_model,
            wb.product_bu_forecast_month_model_type,
            wb.source_file,
            wb.source_row_number,
            wb.load_batch_id,
            wb.load_dtm,
            wb.training_history_months,
            wb.training_history_source,
            wb.run_date,
            wb.run_month_start,
            rp.version_label,
            rp.run_month_start AS selected_run_month_start,
            upper(btrim(COALESCE(NULLIF(wb.model_type::text, ''::text), NULLIF(wb.model_label::text, ''::text), ''::text))) AS normalized_model_type,
            count(*) OVER (PARTITION BY rp.version_label, wb.product_code, wb.bu_code, wb.forecast_month, wb.run_id) AS model_rows_in_run
           FROM with_bucket wb
             JOIN run_pick rp ON rp.run_id::text = wb.run_id::text AND rp.product_code = lower(btrim(wb.product_code::text)) AND rp.bu_code = lower(btrim(wb.bu_code::text)) AND rp.run_month_start = wb.run_month_start AND rp.rn = 1
        ), ranked_in_run AS (
         SELECT s.product_code,
            s.bu_code,
            s.forecast_month,
            s.model_type,
            s.model_label,
            s.model_group,
            s.forecast_value,
            s.lower_ci,
            s.upper_ci,
            s.p_order,
            s.d_order,
            s.q_order,
            s.sp_order,
            s.sd_order,
            s.sq_order,
            s.season_period,
            s.regressor_names,
            s.regressor_details,
            s.model_status,
            s.model_status_reason,
            s.run_id,
            s.training_start,
            s.training_end,
            s.horizon_months_ahead,
            s.recommended_model,
            s.product_bu_forecast_month_model_type,
            s.source_file,
            s.source_row_number,
            s.load_batch_id,
            s.load_dtm,
            s.training_history_months,
            s.training_history_source,
            s.run_date,
            s.run_month_start,
            s.version_label,
            s.selected_run_month_start,
            s.normalized_model_type,
            s.model_rows_in_run,
            row_number() OVER (PARTITION BY s.version_label, s.product_code, s.bu_code, s.selected_run_month_start, s.forecast_month ORDER BY (
                CASE
                    WHEN s.model_rows_in_run > 1 AND s.normalized_model_type ~~ '%%BLEND%%'::text THEN 0
                    WHEN s.model_rows_in_run > 1 AND COALESCE(s.recommended_model::integer, 0) = 1 THEN 1
                    ELSE 2
                END), (COALESCE(s.source_row_number, 0)) DESC, s.model_type) AS rn
           FROM scoped s
        ), selected_in_run AS (
         SELECT ranked_in_run.product_code,
            ranked_in_run.bu_code,
            ranked_in_run.forecast_month,
            ranked_in_run.model_type,
            ranked_in_run.model_label,
            ranked_in_run.model_group,
            ranked_in_run.forecast_value,
            ranked_in_run.lower_ci,
            ranked_in_run.upper_ci,
            ranked_in_run.p_order,
            ranked_in_run.d_order,
            ranked_in_run.q_order,
            ranked_in_run.sp_order,
            ranked_in_run.sd_order,
            ranked_in_run.sq_order,
            ranked_in_run.season_period,
            ranked_in_run.regressor_names,
            ranked_in_run.regressor_details,
            ranked_in_run.model_status,
            ranked_in_run.model_status_reason,
            ranked_in_run.run_id,
            ranked_in_run.training_start,
            ranked_in_run.training_end,
            ranked_in_run.horizon_months_ahead,
            ranked_in_run.recommended_model,
            ranked_in_run.product_bu_forecast_month_model_type,
            ranked_in_run.source_file,
            ranked_in_run.source_row_number,
            ranked_in_run.load_batch_id,
            ranked_in_run.load_dtm,
            ranked_in_run.training_history_months,
            ranked_in_run.training_history_source,
            ranked_in_run.run_date,
            ranked_in_run.run_month_start,
            ranked_in_run.version_label,
            ranked_in_run.selected_run_month_start,
            ranked_in_run.normalized_model_type,
            ranked_in_run.model_rows_in_run,
            ranked_in_run.rn
           FROM ranked_in_run
          WHERE ranked_in_run.rn = 1
        ), final_rows AS (
         SELECT sir.product_code,
            sir.bu_code,
            sir.forecast_month,
            sir.model_type,
            sir.model_label,
            sir.model_group,
            sir.forecast_value,
            sir.lower_ci,
            sir.upper_ci,
            sir.p_order,
            sir.d_order,
            sir.q_order,
            sir.sp_order,
            sir.sd_order,
            sir.sq_order,
            sir.season_period,
            sir.regressor_names,
            sir.regressor_details,
            sir.model_status,
            sir.model_status_reason,
            sir.run_id,
            sir.training_start,
            sir.training_end,
            sir.horizon_months_ahead,
            sir.recommended_model,
            sir.product_bu_forecast_month_model_type,
            sir.source_file,
            sir.source_row_number,
            sir.load_batch_id,
            sir.load_dtm,
            sir.training_history_months,
            sir.training_history_source,
            sir.run_date,
            sir.run_month_start,
            sir.version_label,
            sir.selected_run_month_start,
            sir.normalized_model_type,
            sir.model_rows_in_run,
            sir.rn
           FROM selected_in_run sir
             JOIN version_anchor va ON va.version_label = sir.version_label
          WHERE sir.forecast_month >= va.fy_start AND sir.forecast_month <= va.anchor_month_start AND sir.selected_run_month_start = sir.forecast_month
        UNION ALL
         SELECT sir.product_code,
            sir.bu_code,
            sir.forecast_month,
            sir.model_type,
            sir.model_label,
            sir.model_group,
            sir.forecast_value,
            sir.lower_ci,
            sir.upper_ci,
            sir.p_order,
            sir.d_order,
            sir.q_order,
            sir.sp_order,
            sir.sd_order,
            sir.sq_order,
            sir.season_period,
            sir.regressor_names,
            sir.regressor_details,
            sir.model_status,
            sir.model_status_reason,
            sir.run_id,
            sir.training_start,
            sir.training_end,
            sir.horizon_months_ahead,
            sir.recommended_model,
            sir.product_bu_forecast_month_model_type,
            sir.source_file,
            sir.source_row_number,
            sir.load_batch_id,
            sir.load_dtm,
            sir.training_history_months,
            sir.training_history_source,
            sir.run_date,
            sir.run_month_start,
            sir.version_label,
            sir.selected_run_month_start,
            sir.normalized_model_type,
            sir.model_rows_in_run,
            sir.rn
           FROM selected_in_run sir
             JOIN version_anchor va ON va.version_label = sir.version_label
          WHERE sir.forecast_month > va.anchor_month_start AND sir.selected_run_month_start = va.anchor_month_start
        ), nonzero_counts AS (
         SELECT fact_actuals_monthly.product_code,
            fact_actuals_monthly.bu_code,
            count(*) AS nonzero_months
           FROM fact_actuals_monthly
          WHERE fact_actuals_monthly.actuals <> 0::numeric AND fact_actuals_monthly.actuals IS NOT NULL
          GROUP BY fact_actuals_monthly.product_code, fact_actuals_monthly.bu_code
        ), active_final_rows AS (
         SELECT fr.product_code,
            fr.bu_code,
            fr.forecast_month,
            fr.model_type,
            fr.model_label,
            fr.model_group,
            fr.forecast_value,
            fr.lower_ci,
            fr.upper_ci,
            fr.p_order,
            fr.d_order,
            fr.q_order,
            fr.sp_order,
            fr.sd_order,
            fr.sq_order,
            fr.season_period,
            fr.regressor_names,
            fr.regressor_details,
            fr.model_status,
            fr.model_status_reason,
            fr.run_id,
            fr.training_start,
            fr.training_end,
            fr.horizon_months_ahead,
            fr.recommended_model,
            fr.product_bu_forecast_month_model_type,
            fr.source_file,
            fr.source_row_number,
            fr.load_batch_id,
            fr.load_dtm,
            fr.training_history_months,
            fr.training_history_source,
            fr.run_date,
            fr.run_month_start,
            fr.version_label,
            fr.selected_run_month_start,
            fr.normalized_model_type,
            fr.model_rows_in_run,
            fr.rn,
            tl.transition_label,
            COALESCE(fr.training_history_months::bigint, nzc.nonzero_months, 0::bigint) AS confidence_nonzero_months,
            cr.tier AS confidence_tier,
            cr.wape AS confidence_wape,
            cr.window_start AS confidence_window_start,
            cr.window_end AS confidence_window_end,
            cr.graded_months AS confidence_graded_months
           FROM final_rows fr
             LEFT JOIN dim_product dp ON lower(btrim(dp.product_code::text)) = lower(btrim(fr.product_code::text)) AND (dp.business_unit_code IS NULL OR lower(btrim(dp.business_unit_code::text)) = lower(btrim(fr.bu_code::text)))
             LEFT JOIN vw_transition_labels tl ON lower(btrim(tl.group_key::text)) = lower(btrim(fr.product_code::text)) AND lower(btrim(tl.new_bu_code::text)) = lower(btrim(fr.bu_code::text))
             LEFT JOIN nonzero_counts nzc ON lower(btrim(nzc.product_code::text)) = lower(btrim(fr.product_code::text)) AND lower(btrim(nzc.bu_code::text)) = lower(btrim(fr.bu_code::text))
             LEFT JOIN vw_forecast_confidence_recent cr ON lower(btrim(cr.product_code::text)) = lower(btrim(fr.product_code::text)) AND lower(btrim(cr.bu_code::text)) = lower(btrim(fr.bu_code::text))
          WHERE true  -- history view: archived products kept (only change vs vw_forecast_upload_monthly)
        ), selected_output AS (
         SELECT active_final_rows.version_label,
            active_final_rows.product_code,
            active_final_rows.bu_code,
            active_final_rows.forecast_month,
            active_final_rows.model_type,
            active_final_rows.model_label,
            active_final_rows.model_group,
            active_final_rows.forecast_value,
            active_final_rows.lower_ci,
            active_final_rows.upper_ci,
            active_final_rows.p_order,
            active_final_rows.d_order,
            active_final_rows.q_order,
            active_final_rows.sp_order,
            active_final_rows.sd_order,
            active_final_rows.sq_order,
            active_final_rows.regressor_names,
            active_final_rows.regressor_details,
            active_final_rows.model_status,
            active_final_rows.model_status_reason,
            active_final_rows.run_id,
            active_final_rows.training_start,
            active_final_rows.training_end,
            active_final_rows.horizon_months_ahead,
            active_final_rows.recommended_model,
            active_final_rows.product_bu_forecast_month_model_type,
            active_final_rows.source_file,
            active_final_rows.source_row_number,
            active_final_rows.load_batch_id,
            active_final_rows.load_dtm,
            active_final_rows.transition_label,
            active_final_rows.confidence_nonzero_months,
            active_final_rows.confidence_tier,
            active_final_rows.confidence_wape,
            active_final_rows.confidence_window_start,
            active_final_rows.confidence_window_end,
            active_final_rows.confidence_graded_months
           FROM active_final_rows
        )
 SELECT concat(
        CASE
            WHEN product_bu_forecast_month_model_type IS NULL THEN NULL::text
            WHEN POSITION(('|'::text) IN (product_bu_forecast_month_model_type)) = 0 THEN product_bu_forecast_month_model_type::text
            ELSE "left"(product_bu_forecast_month_model_type::text, length(product_bu_forecast_month_model_type::text) - POSITION(('|'::text) IN (reverse(product_bu_forecast_month_model_type::text))))
        END, '|', version_label) AS product_bu_forecast_month_version,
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
        CASE
            WHEN confidence_tier IS NOT NULL AND confidence_tier <> 'Not graded'::text THEN concat('WAPE ', round(confidence_wape * 100::double precision)::integer::text, chr(37), ' over last 3 closed months (', to_char(confidence_window_start::timestamp with time zone, 'Mon'::text), '-', to_char(confidence_window_end::timestamp with time zone, 'Mon YYYY'::text), ') - ',
            CASE confidence_tier
                WHEN 'High'::text THEN 'High confidence'::text
                WHEN 'Moderate'::text THEN 'Moderate confidence'::text
                WHEN 'Low'::text THEN 'Low confidence; use with caution'::text
                ELSE 'Very low confidence; treat as directional only'::text
            END)
            ELSE concat('Not yet graded - ', COALESCE(confidence_nonzero_months, 0::bigint)::text, ' months history - ',
            CASE
                WHEN COALESCE(confidence_nonzero_months, 0::bigint) >= 36 THEN 'High confidence'::text
                WHEN COALESCE(confidence_nonzero_months, 0::bigint) >= 24 THEN 'Moderate confidence'::text
                WHEN COALESCE(confidence_nonzero_months, 0::bigint) >= 12 THEN 'Low confidence; use with caution'::text
                ELSE 'Very low confidence; treat as directional only'::text
            END, ' (history-based)')
        END AS forecast_confidence_note,
    COALESCE(confidence_tier, 'Not graded'::text) AS forecast_confidence_tier,
    confidence_wape AS forecast_confidence_wape,
    confidence_window_start AS forecast_confidence_window_start,
    confidence_window_end AS forecast_confidence_window_end,
    COALESCE(confidence_nonzero_months, 0::bigint)::integer AS confidence_history_months
   FROM selected_output;
ALTER VIEW vw_forecast_upload_monthly_history OWNER TO sbfb_data_owner;
COMMIT;
