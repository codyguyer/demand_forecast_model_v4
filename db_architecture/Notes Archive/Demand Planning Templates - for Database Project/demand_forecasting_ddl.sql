
-- Demand Planning / Forecasting Warehouse DDL (v1, 2025-09-29)
-- Schema
CREATE SCHEMA IF NOT EXISTS dp;

-- Reusable DOMAIN for YYYYMM month keys
DO $$ BEGIN
    CREATE DOMAIN dp.month_key AS INTEGER
        CHECK (VALUE BETWEEN 200001 AND 209912);
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Utility function to convert month_key -> date (first day of month)
CREATE OR REPLACE FUNCTION dp.month_key_to_date(m dp.month_key)
RETURNS DATE LANGUAGE sql IMMUTABLE AS $$
SELECT make_date(m / 100, m % 100, 1);
$$;

-- =========================
-- Governance / Audit
-- =========================
CREATE TABLE IF NOT EXISTS dp.audit_load_run (
    load_run_id      BIGSERIAL PRIMARY KEY,
    source_filename  TEXT NOT NULL,
    source_table     TEXT NOT NULL,
    started_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at      TIMESTAMPTZ,
    status           TEXT CHECK (status IN ('running','succeeded','failed')) DEFAULT 'running',
    records_loaded   INTEGER DEFAULT 0,
    records_rejected INTEGER DEFAULT 0,
    cycle_code       TEXT,
    cycle_month_key  dp.month_key
);

CREATE TABLE IF NOT EXISTS dp.load_rejection (
    load_run_id BIGINT REFERENCES dp.audit_load_run(load_run_id) ON DELETE CASCADE,
    row_number  INTEGER,
    column_name TEXT,
    reason      TEXT NOT NULL,
    raw_row     JSONB NOT NULL,
    rejected_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =========================
-- Versioning
-- =========================
CREATE TABLE IF NOT EXISTS dp.forecast_version (
    forecast_version_id BIGSERIAL PRIMARY KEY,
    cycle_code          TEXT UNIQUE NOT NULL,
    cycle_month_key     dp.month_key NOT NULL,
    submitted_by        TEXT,
    notes               TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =========================
-- SCD2 Dimensions
-- =========================
CREATE TABLE IF NOT EXISTS dp.dim_business_unit (
    bu_sk        BIGSERIAL PRIMARY KEY,
    bu_code      TEXT NOT NULL,
    bu_name      TEXT,
    effective_from TIMESTAMPTZ NOT NULL,
    effective_to   TIMESTAMPTZ,
    is_current     BOOLEAN NOT NULL,
    hashdiff       BYTEA,
    UNIQUE (bu_code, effective_from)
);

CREATE INDEX IF NOT EXISTS ix_dim_bu_current ON dp.dim_business_unit (bu_code) WHERE is_current;

CREATE TABLE IF NOT EXISTS dp.dim_market (
    market_sk      BIGSERIAL PRIMARY KEY,
    market_code    TEXT NOT NULL,
    market_name    TEXT,
    effective_from TIMESTAMPTZ NOT NULL,
    effective_to   TIMESTAMPTZ,
    is_current     BOOLEAN NOT NULL,
    hashdiff       BYTEA,
    UNIQUE (market_code, effective_from)
);
CREATE INDEX IF NOT EXISTS ix_dim_market_current ON dp.dim_market (market_code) WHERE is_current;

CREATE TABLE IF NOT EXISTS dp.dim_product (
    product_sk     BIGSERIAL PRIMARY KEY,
    product_nk     TEXT NOT NULL,  -- natural key from ERP
    product_name   TEXT,
    bu_code        TEXT,           -- optional denorm for stewardship
    uom            TEXT,
    status_code    TEXT,
    effective_from TIMESTAMPTZ NOT NULL,
    effective_to   TIMESTAMPTZ,
    is_current     BOOLEAN NOT NULL,
    hashdiff       BYTEA,
    UNIQUE (product_nk, effective_from)
);
CREATE INDEX IF NOT EXISTS ix_dim_product_current ON dp.dim_product (product_nk) WHERE is_current;

-- (Optional) lookup for forecast types (e.g., 'units','dollars')
CREATE TABLE IF NOT EXISTS dp.dim_forecast_type (
    forecast_type_code TEXT PRIMARY KEY,
    description        TEXT
);
INSERT INTO dp.dim_forecast_type (forecast_type_code, description)
    VALUES ('units','Unit quantity'), ('dollars','US Dollars')
ON CONFLICT DO NOTHING;

-- =========================
-- Facts (Append-only)
-- =========================
CREATE TABLE IF NOT EXISTS dp.fact_forecast_monthly (
    forecast_fact_id     BIGSERIAL PRIMARY KEY,
    product_sk           BIGINT NOT NULL REFERENCES dp.dim_product(product_sk),
    bu_sk                BIGINT REFERENCES dp.dim_business_unit(bu_sk),
    market_sk            BIGINT REFERENCES dp.dim_market(market_sk),
    forecast_version_id  BIGINT NOT NULL REFERENCES dp.forecast_version(forecast_version_id),
    plan_month_key       dp.month_key NOT NULL,
    forecast_type_code   TEXT REFERENCES dp.dim_forecast_type(forecast_type_code),
    qty                  NUMERIC(18,2),
    dollars_usd          NUMERIC(18,2),
    is_override          BOOLEAN NOT NULL DEFAULT false,
    note_text            TEXT,
    loaded_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_qty_or_dollars CHECK (qty IS NOT NULL OR dollars_usd IS NOT NULL),
    CONSTRAINT uq_forecast UNIQUE (product_sk, COALESCE(bu_sk,0), COALESCE(market_sk,0), plan_month_key, forecast_version_id)
);

CREATE INDEX IF NOT EXISTS ix_fact_forecast_plan_month ON dp.fact_forecast_monthly (plan_month_key);
CREATE INDEX IF NOT EXISTS ix_fact_forecast_version ON dp.fact_forecast_monthly (forecast_version_id);
CREATE INDEX IF NOT EXISTS ix_fact_forecast_product ON dp.fact_forecast_monthly (product_sk);

-- Prevent updates/deletes (append-only)
CREATE OR REPLACE FUNCTION dp.prevent_modify_fact() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Facts are append-only; % not allowed on %', TG_OP, TG_TABLE_NAME;
END $$;

DO $$ BEGIN
    CREATE TRIGGER tg_no_update_delete_fact_forecast
    BEFORE UPDATE OR DELETE ON dp.fact_forecast_monthly
    FOR EACH ROW EXECUTE FUNCTION dp.prevent_modify_fact();
EXCEPTION WHEN duplicate_object THEN NULL; END $$;

-- Actuals (monthly)
CREATE TABLE IF NOT EXISTS dp.fact_actuals_monthly (
    actual_fact_id  BIGSERIAL PRIMARY KEY,
    product_sk      BIGINT NOT NULL REFERENCES dp.dim_product(product_sk),
    bu_sk           BIGINT REFERENCES dp.dim_business_unit(bu_sk),
    market_sk       BIGINT REFERENCES dp.dim_market(market_sk),
    month_key       dp.month_key NOT NULL,
    qty             NUMERIC(18,2),
    dollars_usd     NUMERIC(18,2),
    loaded_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_actuals_qty_or_dollars CHECK (qty IS NOT NULL OR dollars_usd IS NOT NULL),
    CONSTRAINT uq_actuals UNIQUE (product_sk, COALESCE(bu_sk,0), COALESCE(market_sk,0), month_key)
);

-- Backlog / Bookings (monthly snapshot tied to cycle month)
CREATE TABLE IF NOT EXISTS dp.fact_backlog_monthly (
    backlog_fact_id  BIGSERIAL PRIMARY KEY,
    product_sk       BIGINT NOT NULL REFERENCES dp.dim_product(product_sk),
    bu_sk            BIGINT REFERENCES dp.dim_business_unit(bu_sk),
    market_sk        BIGINT REFERENCES dp.dim_market(market_sk),
    cycle_month_key  dp.month_key NOT NULL,  -- the month forecast is being loaded
    booked_month_key dp.month_key,           -- the month bookings are for (if applicable)
    booked_qty       NUMERIC(18,2),
    unbooked_qty     NUMERIC(18,2),
    booked_dollars   NUMERIC(18,2),
    unbooked_dollars NUMERIC(18,2),
    loaded_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT uq_backlog UNIQUE (product_sk, COALESCE(bu_sk,0), COALESCE(market_sk,0), cycle_month_key)
);

-- =========================
-- Staging for file uploads
-- =========================
CREATE TABLE IF NOT EXISTS dp.stg_forecast_upload_raw (
    load_run_id    BIGINT REFERENCES dp.audit_load_run(load_run_id) ON DELETE CASCADE,
    cycle_code     TEXT,
    plan_month_key dp.month_key,
    market_code    TEXT,
    bu_code        TEXT,
    product_nk     TEXT,
    forecast_type  TEXT,  -- expected to map to dp.dim_forecast_type
    qty            TEXT,
    dollars_usd    TEXT,
    is_override    TEXT,
    note_text      TEXT,
    raw_row        JSONB,
    arrived_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- =========================
-- Certified Views
-- =========================
-- Convenience view to get current dimension SKs by natural keys
CREATE OR REPLACE VIEW dp.v_dim_keys_current AS
SELECT
    p.product_nk,
    p.product_sk,
    b.bu_code,
    b.bu_sk,
    m.market_code,
    m.market_sk
FROM dp.dim_product p
LEFT JOIN dp.dim_business_unit b ON b.bu_code IS NOT DISTINCT FROM p.bu_code AND b.is_current
LEFT JOIN dp.dim_market m ON m.is_current;

-- Variance (Actuals vs Forecast) at monthly grain, last version per cycle-month
CREATE OR REPLACE VIEW dp.v_variance_monthly AS
WITH last_versions AS (
    SELECT fv.cycle_month_key, MAX(fv.created_at) AS max_created
    FROM dp.forecast_version fv
    GROUP BY fv.cycle_month_key
),
latest_fv AS (
    SELECT fv.*
    FROM dp.forecast_version fv
    JOIN last_versions lv
      ON lv.cycle_month_key = fv.cycle_month_key
     AND lv.max_created = fv.created_at
)
SELECT
    a.month_key,
    a.product_sk,
    a.bu_sk,
    a.market_sk,
    SUM(a.qty) AS actual_qty,
    SUM(a.dollars_usd) AS actual_dollars,
    SUM(f.qty) AS fc_qty,
    SUM(f.dollars_usd) AS fc_dollars,
    (SUM(a.qty) - SUM(f.qty)) AS var_qty,
    (SUM(a.dollars_usd) - SUM(f.dollars_usd)) AS var_dollars
FROM dp.fact_actuals_monthly a
LEFT JOIN dp.fact_forecast_monthly f
  ON f.product_sk = a.product_sk
 AND COALESCE(f.bu_sk,0) = COALESCE(a.bu_sk,0)
 AND COALESCE(f.market_sk,0) = COALESCE(a.market_sk,0)
 AND f.plan_month_key = a.month_key
 AND f.forecast_version_id IN (SELECT forecast_version_id FROM latest_fv)
GROUP BY 1,2,3,4;

-- =========================
-- SCD2 Upsert helpers (simplified: close current row and insert new)
-- =========================
CREATE OR REPLACE FUNCTION dp.scd2_upsert_dim_business_unit(p_bu_code TEXT, p_bu_name TEXT)
RETURNS BIGINT LANGUAGE plpgsql AS $$
DECLARE v_sk BIGINT; v_now TIMESTAMPTZ := now(); v_hash BYTEA;
BEGIN
    v_hash := digest(coalesce(p_bu_name,''), 'sha256');
    -- find current
    IF EXISTS (SELECT 1 FROM dp.dim_business_unit WHERE bu_code = p_bu_code AND is_current) THEN
        IF NOT EXISTS (
            SELECT 1 FROM dp.dim_business_unit
             WHERE bu_code = p_bu_code AND is_current AND hashdiff = v_hash
        ) THEN
            -- close current
            UPDATE dp.dim_business_unit
               SET is_current = false, effective_to = v_now
             WHERE bu_code = p_bu_code AND is_current;
            -- insert new
            INSERT INTO dp.dim_business_unit (bu_code, bu_name, effective_from, is_current, hashdiff)
            VALUES (p_bu_code, p_bu_name, v_now, true, v_hash)
            RETURNING bu_sk INTO v_sk;
        ELSE
            SELECT bu_sk INTO v_sk FROM dp.dim_business_unit WHERE bu_code = p_bu_code AND is_current;
        END IF;
    ELSE
        INSERT INTO dp.dim_business_unit (bu_code, bu_name, effective_from, is_current, hashdiff)
        VALUES (p_bu_code, p_bu_name, v_now, true, v_hash)
        RETURNING bu_sk INTO v_sk;
    END IF;
    RETURN v_sk;
END $$;

-- Similar helpers for market and product (names only for brevity)
CREATE OR REPLACE FUNCTION dp.scd2_upsert_dim_market(p_market_code TEXT, p_market_name TEXT)
RETURNS BIGINT LANGUAGE plpgsql AS $$
DECLARE v_sk BIGINT; v_now TIMESTAMPTZ := now(); v_hash BYTEA;
BEGIN
    v_hash := digest(coalesce(p_market_name,''), 'sha256');
    IF EXISTS (SELECT 1 FROM dp.dim_market WHERE market_code = p_market_code AND is_current) THEN
        IF NOT EXISTS (
            SELECT 1 FROM dp.dim_market WHERE market_code = p_market_code AND is_current AND hashdiff = v_hash
        ) THEN
            UPDATE dp.dim_market SET is_current = false, effective_to = v_now
             WHERE market_code = p_market_code AND is_current;
            INSERT INTO dp.dim_market (market_code, market_name, effective_from, is_current, hashdiff)
            VALUES (p_market_code, p_market_name, v_now, true, v_hash)
            RETURNING market_sk INTO v_sk;
        ELSE
            SELECT market_sk INTO v_sk FROM dp.dim_market WHERE market_code = p_market_code AND is_current;
        END IF;
    ELSE
        INSERT INTO dp.dim_market (market_code, market_name, effective_from, is_current, hashdiff)
        VALUES (p_market_code, p_market_name, v_now, true, v_hash)
        RETURNING market_sk INTO v_sk;
    END IF;
    RETURN v_sk;
END $$;

CREATE OR REPLACE FUNCTION dp.scd2_upsert_dim_product(p_product_nk TEXT, p_product_name TEXT, p_bu_code TEXT, p_uom TEXT, p_status_code TEXT)
RETURNS BIGINT LANGUAGE plpgsql AS $$
DECLARE v_sk BIGINT; v_now TIMESTAMPTZ := now(); v_hash BYTEA;
BEGIN
    v_hash := digest(coalesce(p_product_name,'') || '|' || coalesce(p_bu_code,'') || '|' || coalesce(p_uom,'') || '|' || coalesce(p_status_code,''), 'sha256');
    IF EXISTS (SELECT 1 FROM dp.dim_product WHERE product_nk = p_product_nk AND is_current) THEN
        IF NOT EXISTS (
            SELECT 1 FROM dp.dim_product WHERE product_nk = p_product_nk AND is_current AND hashdiff = v_hash
        ) THEN
            UPDATE dp.dim_product SET is_current = false, effective_to = v_now
             WHERE product_nk = p_product_nk AND is_current;
            INSERT INTO dp.dim_product (product_nk, product_name, bu_code, uom, status_code, effective_from, is_current, hashdiff)
            VALUES (p_product_nk, p_product_name, p_bu_code, p_uom, p_status_code, v_now, true, v_hash)
            RETURNING product_sk INTO v_sk;
        ELSE
            SELECT product_sk INTO v_sk FROM dp.dim_product WHERE product_nk = p_product_nk AND is_current;
        END IF;
    ELSE
        INSERT INTO dp.dim_product (product_nk, product_name, bu_code, uom, status_code, effective_from, is_current, hashdiff)
        VALUES (p_product_nk, p_product_name, p_bu_code, p_uom, p_status_code, v_now, true, v_hash)
        RETURNING product_sk INTO v_sk;
    END IF;
    RETURN v_sk;
END $$;

-- =========================
-- End of DDL
-- =========================
