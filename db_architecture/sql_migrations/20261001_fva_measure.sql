-- FVA grading table: record each row's measure, so dollar-mode SKUs can be graded (2026-10-01).
--
-- Purpose
--   fact_forecast_fva_monthly v1 graded quantity-mode SKUs only. Dollar-mode SKUs
--   (dim_product_bu_attributes.salesforce_feature_mode = 'dollars': casework, kennels, ...)
--   had no rows, so their planning-sheet confidence note always fell back to
--   'Not yet graded - N months history ...' even with 50+ months of history.
--   For those SKUs the stats forecast and fact_actuals_monthly.actuals are both already
--   in dollars, and the marketing forecast lives in forecast_dollars, so they grade
--   directly in dollars. build_fva_monthly.py now writes them with measure = 'dollars'.
--
-- Why a column
--   Readers that add abs_error/actual across SKUs (build_trust_dashboard.py BU WAPE,
--   build_trust_explainer.py revenue pricing) would otherwise add dollars to units.
--   They now filter measure = 'units'. vw_forecast_confidence_recent works per SKU and
--   needs no change: a dollar SKU's WAPE is dollars over dollars.
--
-- Order (prod): apply this migration -> promote build_fva_monthly.py +
-- build_trust_dashboard.py + build_trust_explainer.py -> backfill with
--   python -m scripts.analysis.build_fva_monthly --months 2026-01..2026-09 --lags 1,3 --rebuild
-- Existing rows default to 'units', which is correct for everything graded so far.
-- The builder refuses to write until this column exists.
--
-- Requires the table owner (sbfb_data_owner) for ALTER TABLE.
-- Rollback: 20261001_fva_measure.rollback.sql
-- Apply:    python -m scripts.sql.run_sql_migration db_architecture/sql_migrations/20261001_fva_measure.sql --engine pyodbc
-- Postgres (sbfb_data).

-- Idempotent: the CHECK is part of the column definition, so a re-run that skips
-- the column (IF NOT EXISTS) skips the constraint too.
ALTER TABLE fact_forecast_fva_monthly
    ADD COLUMN IF NOT EXISTS measure varchar(8) NOT NULL DEFAULT 'units'
        CONSTRAINT ck_fact_forecast_fva_monthly_measure CHECK (measure IN ('units', 'dollars'));
