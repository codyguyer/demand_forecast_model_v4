-- Rollback for 20261007_forecast_upload_history_view.sql
BEGIN;
DROP VIEW IF EXISTS vw_forecast_upload_monthly_history;
COMMIT;
