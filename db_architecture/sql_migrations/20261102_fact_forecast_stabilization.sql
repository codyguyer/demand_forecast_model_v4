-- fact_forecast_stabilization(+_test): raw-vs-published audit for the whiplash
-- publish stabilizer (stage publish_stabilizer, scripts/forecast/run_publish_stabilizer.py).
-- One row per published (run, product, bu, month): the raw stage-3 value, the
-- previous cycle's published value it was pulled toward, the weight used, and
-- why (damped / trigger / exempt / no_prior / bad_prior / ...). Damping is
-- reversible from this table: raw_value is what the run would have published.
-- Test-target runs write the _test twin, never the prod table.
-- Postgres (sbfb_data). SQL Server DDL: db_architecture/sql_server_setup.sql.
-- Rollback: 20261102_fact_forecast_stabilization.rollback.sql

BEGIN;

CREATE TABLE IF NOT EXISTS fact_forecast_stabilization (
    run_id varchar(50) NOT NULL,
    product_code varchar(50) NOT NULL,
    bu_code varchar(10) NOT NULL,
    forecast_month date NOT NULL,
    horizon smallint NULL,
    model_type varchar(50) NULL,
    raw_value double precision NULL,
    prior_value double precision NULL,
    prior_run_id varchar(50) NULL,
    d_eff double precision NOT NULL,
    published_value double precision NULL,
    reason varchar(30) NOT NULL,
    stabilizer_version varchar(40) NOT NULL,
    load_batch_id uuid NULL,
    load_dtm timestamp NOT NULL DEFAULT (now() at time zone 'utc'),
    CONSTRAINT pk_fact_forecast_stabilization PRIMARY KEY (run_id, product_code, bu_code, forecast_month)
);
CREATE INDEX IF NOT EXISTS ix_fact_forecast_stabilization_sku
    ON fact_forecast_stabilization (product_code, bu_code, run_id);
ALTER TABLE fact_forecast_stabilization OWNER TO sbfb_data_owner;

CREATE TABLE IF NOT EXISTS fact_forecast_stabilization_test
    (LIKE fact_forecast_stabilization INCLUDING ALL);
ALTER TABLE fact_forecast_stabilization_test OWNER TO sbfb_data_owner;

COMMIT;
