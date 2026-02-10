# Postgres First-Load Checklist (v1)

## 1) Prep
- Install Postgres + create database (owner: you/IT).
- Run `demand_forecasting_ddl.sql` to create schema/tables/functions.
- Place seed CSVs in a shared folder:
  - `seed_dims/dim_product_seed.csv`
  - `seed_dims/dim_business_unit_seed.csv`
  - `seed_dims/dim_market_seed.csv`

## 2) Load seeds (one-time)
- Load BU and Market first, then Product (so `bu_code` references exist).
- Spot-check counts and a few sample lookups.

## 3) Ingestion smoke test
- Run your offline loaders to produce:
  - `out/clean_forecast.csv`
  - `out_actuals/clean_actuals.csv`
- Load small samples into Postgres facts (50–100 rows) using a simple insert script or copy.

## 4) Governance sanity
- Verify append-only behavior (attempted update/delete on facts should fail).
- Confirm `forecast_version` creation and `cycle_month_key` stamping.
- Ensure `audit_load_run` and `load_rejection` capture the run.

## 5) Tableau switch
- Point Tableau sources from CSVs to Postgres views/tables (same field names).
- Validate 2–3 products and 1–2 months against CSV outputs.

## 6) Cutover plan
- Define cycle cadence, owners, and acceptance criteria (rejection rate threshold, backtest targets).
- Archive process: keep each cycle’s input/output CSVs in a dated folder.
