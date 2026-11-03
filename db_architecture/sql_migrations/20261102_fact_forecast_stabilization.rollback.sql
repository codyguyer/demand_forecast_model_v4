-- Rollback for 20261102_fact_forecast_stabilization.sql
-- Drops the audit tables only; published forecasts in fact_forecast_monthly are
-- untouched (turning the stabilizer off is --stabilizer off, not this script).
BEGIN;
DROP TABLE IF EXISTS fact_forecast_stabilization_test;
DROP TABLE IF EXISTS fact_forecast_stabilization;
COMMIT;
