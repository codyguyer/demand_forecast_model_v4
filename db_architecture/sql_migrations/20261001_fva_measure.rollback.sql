-- ROLLBACK for 20261001_fva_measure.sql.
-- Deletes the dollar-graded rows FIRST (they would otherwise be read as units by
-- readers that no longer filter), then drops the constraint and the column.
-- Roll back the readers (build_fva_monthly.py, build_trust_dashboard.py,
-- build_trust_explainer.py) to their pre-2026-10-01 versions in the same change:
-- they select/insert the measure column and fail once it is gone.
-- Postgres (sbfb_data). Apply with run_sql_migration --engine pyodbc.

DELETE FROM fact_forecast_fva_monthly WHERE measure = 'dollars';

ALTER TABLE fact_forecast_fva_monthly
    DROP CONSTRAINT IF EXISTS ck_fact_forecast_fva_monthly_measure;

ALTER TABLE fact_forecast_fva_monthly
    DROP COLUMN IF EXISTS measure;
