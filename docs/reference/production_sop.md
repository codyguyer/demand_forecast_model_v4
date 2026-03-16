# Production SOP (DB-First)

> Derived document notice: This document is an operator-focused guide derived from `README.md`.
> Canonical assumptions, model logic, contracts, and operational guardrails are maintained in `README.md`.
> If this document and `README.md` differ, follow `README.md`.

## Goal
Run the 3-stage forecast pipeline in DB-first mode with timestamped run IDs and SQL-backed outputs.

## Default Command
```bash
python scripts/run_full_pipeline_sql.py
```

Behavior:
- Generates `RUN_YYYYMMDD_HHMMSSZ` if `--run-id` is not provided.
- Runs pre-refresh input steps first (fail-fast):
  1. `scripts.ingest.refresh_essbase_inputs`
  2. `scripts.ingest.build_actuals_bookings_from_raw --skip-refresh`
  3. `scripts.sql.load_actuals_only_to_sql` (default `--mode upsert_all`)
  4. `scripts.sql.load_budget_only_to_sql`
  5. `scripts.sql.load_shipments_only_to_sql`
  6. `scripts.sql.load_forecasts_only_to_sql`
  7. `scripts.sql.refresh_salesforce_pipeline_to_sql`
- Applies SQL integrity row contracts after refresh and stops before stage 1 if required input tables are empty.
- Runs:
  1. `run_order_selector.py`
  2. `run_multi_sku_engine.py`
  3. `run_forecasts.py`
- Loads each stage output to SQL using the same `run_id`.
- Logs stage status in `dbo.fact_pipeline_stage_run`.

Refresh overrides:
- `--skip-input-refresh`
- `--skip-essbase-refresh`
- `--skip-actuals-refresh`
- `--skip-budget-refresh`
- `--skip-shipments-refresh`
- `--skip-forecasts-refresh`
- `--skip-salesforce-refresh`

## Subset Validation Command
```bash
python scripts/run_full_pipeline_sql.py --run-id "RUN_YYYYMMDD_HHMMSSZ" --sku-pairs "204:D100,224:D100"
```

## Write Mode
- Forecast-stage scripts default to `--write-mode db`:
  - Keep run artifacts in `outputs/`
  - Do not publish canonical files to `data/processed/`
- Use `--write-mode excel` or `--write-mode both` only when explicitly needed.

## Required Post-Run Checks
1. Stage status:
```sql
SELECT run_id, stage_name, stage_status, stage_finished_at_utc
FROM dbo.fact_pipeline_stage_run
WHERE run_id = '<RUN_ID>'
ORDER BY stage_name;
```

2. Loader audit:
```sql
SELECT load_batch_id, load_status, load_started_at_utc, load_finished_at_utc
FROM dbo.etl_load_audit
WHERE source_manifest LIKE '%<RUN_ID>%'
ORDER BY load_started_at_utc DESC;
```

3. Core row counts:
```sql
SELECT 'order' AS t, COUNT(*) AS c FROM dbo.fact_order_search_summary WHERE run_id='<RUN_ID>'
UNION ALL
SELECT 'model_summary', COUNT(*) FROM dbo.fact_model_summary WHERE run_id='<RUN_ID>'
UNION ALL
SELECT 'recommended', COUNT(*) FROM dbo.fact_recommended_model_summary WHERE run_id='<RUN_ID>'
UNION ALL
SELECT 'forecast', COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id='<RUN_ID>';
```

4. Upload view sanity:
```sql
SELECT forecast_version, COUNT(*) AS row_count
FROM dbo.vw_forecast_upload_monthly
GROUP BY forecast_version;
```

Archive policy:
- Set `forecast_status = archived` in `product_catalog_master.xlsx` to retire a Product/BU from forecasting.
- Archived Product/BU rows remain in master/history tables, but are excluded from new forecast runs and from `dbo.vw_forecast_upload_monthly`.
- Set `forecast_status` back to `active` (or blank) and rerun the catalog load + forecast pipeline to unarchive.

## Optional Sign-off Report
```bash
python -m scripts.sql.phase6_signoff_report --run-id "<RUN_ID>" --sku-pairs "204:D100,224:D100"
```
