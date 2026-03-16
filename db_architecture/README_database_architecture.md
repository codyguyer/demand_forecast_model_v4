# Forecast Database Runbook (SQL Server + Excel)

This runbook sets up and loads `Forecast_Database` from the `demand_forecast_prototype_v4` workbooks, preserves run history, and reproduces the compiled forecast output in SQL for Excel consumption.

## Scope and official sources

Primary production sources loaded by the ETL:
- `data/processed/all_products_actuals_and_bookings_revised.xlsx` (`Revised Actuals`)
- `data/raw/product_catalog_master.xlsx`
- `data/processed/compiled_stats_model_forecasts_YYYY-Mon.xlsx` (`Forecast_Library`)
- `data/processed/stats_model_forecasts_YYYY-Mon.xlsx` (`Forecast_Library`, run id source for model-detail sheets)
- `data/processed/order_search_summary.xlsx`
- `data/processed/multi_sku_engine.xlsx` sheets:
  - `Model_Summary`
  - `recommended_model_summary`
  - `Model_Rankings`
  - `Holdout_Forecast_Actuals`
- `data/interim/salesforce/Salesforce Pipeline Monthly Summary.xlsx`
- `data/raw/salesforce/Merged Salesforce Pipeline *.xlsx`
- `data/raw/sf_product_reference_key.csv`
- `data/processed/skipped_products.csv` (if present)
- `data/raw/sarima_order_overrides.xlsx` (`Sheet1`, `Archive`)

Acceptance benchmark for first reconciliation:
- `compiled_stats_model_forecasts_2026-Feb.xlsx`

## What was implemented

### SQL objects (`sql_server_setup.sql`)
- Uses database `Forecast_Database` (idempotent create/use).
- Core dimensions/facts:
  - `dbo.dim_business_unit`
  - `dbo.dim_product`
  - `dbo.product_bu_map`
  - `dbo.dim_forecast_run`
  - `dbo.fact_actuals_monthly`
  - `dbo.fact_forecast_input_monthly`
  - `dbo.fact_forecast_monthly`
  - `dbo.fact_order_search_summary`
- Model-evaluation detail facts:
  - `dbo.fact_model_summary`
  - `dbo.fact_recommended_model_summary`
  - `dbo.fact_model_rankings`
    - Includes nullable `regressor_corr_pearson` and `regressor_corr_spearman` from `Model_Rankings` SARIMAX rows.
  - `dbo.fact_holdout_forecast_actuals`
- Load auditing:
  - `dbo.etl_load_audit`
- Export + consumption objects:
  - `dbo.vw_compiled_stats_model_forecasts_export`
  - `dbo.usp_export_compiled_stats_model_forecasts`
  - `dbo.vw_forecast_upload_monthly`
  - `dbo.usp_export_forecast_upload_monthly`
  - `dbo.vw_latest_recommended_model_summary`
  - `dbo.fact_salesforce_monthly_totals_stage_4_7`
  - `dbo.vw_salesforce_monthly_totals_stage_4_7`

### Python ETL + validation
- `scripts/sql/load_to_sql_server.py`
  - Loads all sources into SQL Server.
  - Preserves forecast history by `run_id` (no collapsing across runs).
  - Captures `source_file` + `source_row_number` for exact export ordering.
  - Loads model-evaluation detail from `multi_sku_engine.xlsx` under a run id.
  - Enforces forecast lineage guardrails by default: compiled forecast rows must align to the target run's order/model/holdout lineage; mixed non-target run ids are blocked unless `--allow-missing-lineage` is explicitly passed.
  - Loads Salesforce raw source rows into `dbo.fact_salesforce_monthly_summary_raw`, `dbo.fact_salesforce_pipeline_snapshot_raw`, `dbo.fact_sf_product_reference_raw`, and `dbo.fact_salesforce_closed_opportunities_raw` as JSON payloads for full lineage.
  - Materializes `dbo.fact_salesforce_monthly_totals_stage_4_7` as the latest `Month` + `group_key` + `BU` stage-4-to-7 pipeline totals across Quantity, Total Price, Factored Revenue, and Factored Quantity.
  - Exposes `dbo.vw_salesforce_monthly_totals_stage_4_7` as a thin compatibility view over that table.
  - Loads `Forecasts_raw_data.xlsx` into `dbo.fact_forecast_input_monthly` with `snapshot_month` versioning.
  - Loads SARIMA order override rows into `dbo.fact_sarima_order_overrides_raw`.
  - Writes load status + row counts to `dbo.etl_load_audit`.
- `scripts/sql/reconcile_compiled_forecast.py`
  - Compares SQL export vs compiled Excel benchmark row-by-row and column-by-column.
  - Fails if row counts/values diverge; writes mismatch details CSV.

## Setup

1. Install dependencies:
```powershell
pip install -r requirements.txt
```

2. Run schema setup in SSMS:
- Open `sql_server_setup.sql`
- Execute against your SQL Server instance.

## Load process (ad-hoc / monthly / verification runs)

Run from repo root:
```powershell
python -m scripts.sql.load_to_sql_server --server "YOUR_SQL_SERVER"
```

Optional overrides:
```powershell
python -m scripts.sql.load_to_sql_server `
  --server "YOUR_SQL_SERVER" `
  --database "Forecast_Database" `
  --compiled-forecast-file ".\compiled_stats_model_forecasts_2026-Feb.xlsx" `
  --stats-forecast-file ".\stats_model_forecasts_2026-Feb.xlsx" `
  --model-run-id "20260209T150704342214Z" `
  --manifest ".\db_architecture\source_manifest.json"
```

## Salesforce-only refresh (BU pipeline drops)

Use this when you receive new BU pipeline workbooks and want to refresh only the Salesforce pipeline datasets in SQL (without reloading forecast/model tables).

Expected layout under `data/raw/salesforce/`:
- `Dental Open Pipeline History/*.xlsx` (files like `YYMM Dental Pipeline.xlsx`)
- `Medical Open Pipeline History/*.xlsx` (files like `YYMM Medical Pipeline.xlsx`)
- `Vet Open Pipeline History/*.xlsx` (files like `YYMM Pipeline.xlsx`)
- `Closed Opportunities/*.xls` (BU exports: Dental/Medical/Vet)
- `closed_opportunities_allBUs.xlsx` (consolidated output rebuilt by refresh step)

Legacy folders `Dental/Medical/Vet` are temporarily supported by script fallback.

Run from repo root:
```powershell
python -m scripts.sql.refresh_salesforce_pipeline_to_sql --server "YOUR_SQL_SERVER"
```

What this does:
- Merges BU files into `data/raw/salesforce/Merged Salesforce Pipeline YYYY.xlsx` (when BU files are present).
- Rebuilds `data/raw/salesforce/closed_opportunities_allBUs.xlsx` from BU files in `data/raw/salesforce/Closed Opportunities/`.
- Rebuilds `data/interim/salesforce/Salesforce Pipeline Monthly Summary.xlsx`.
- Replaces raw Salesforce rows in:
  - `dbo.fact_salesforce_pipeline_snapshot_raw`
  - `dbo.fact_salesforce_monthly_summary_raw`
  - `dbo.fact_sf_product_reference_raw`
  - `dbo.fact_salesforce_closed_opportunities_raw` (loaded from the freshly rebuilt consolidated closed-opportunities workbook)
- Writes run status to `dbo.etl_load_audit` with `notes='salesforce_pipeline_only'`.

Useful options:
```powershell
# Validate files/row counts only (no DB writes)
python -m scripts.sql.refresh_salesforce_pipeline_to_sql --dry-run --skip-summary

# If you already rebuilt summary and only want DB refresh
python -m scripts.sql.refresh_salesforce_pipeline_to_sql --server "YOUR_SQL_SERVER" --skip-merge --skip-summary
```

## Reconciliation (must pass)

```powershell
python -m scripts.sql.reconcile_compiled_forecast --server "YOUR_SQL_SERVER"
```

Pass condition:
- `RECONCILIATION PASSED`

Fail condition:
- `reconciliation_mismatches.csv` is generated with exact row/column differences.

## Excel connection (replace manual stitching)

Use SQL Server connection in Excel and query:
```sql
EXEC dbo.usp_export_compiled_stats_model_forecasts
    @source_file = 'compiled_stats_model_forecasts_2026-Feb.xlsx';
```

Notes:
- This returns the same 15 output columns used by the compiled workbook.
- Ordering is preserved using captured source row position.

For upload-ready monthly outputs (one row per Product/BU/forecast month with model priority logic), use:
```sql
EXEC dbo.usp_export_forecast_upload_monthly
    @source_file = 'compiled_stats_model_forecasts_2026-Feb.xlsx';
```

Selection logic in `dbo.vw_forecast_upload_monthly`:
- If multiple model rows exist in a run for the same Product/BU/month, prefer model type containing `BLEND`.
- If no blend row is present, prefer `recommended_model = 1`.
- If still tied, keep the most recent row by `load_dtm` then `run_id`.
- `forecast_version` remains `current` and `prior`.
- `current` and `prior` are month-stitched snapshots:
  - For closed months in the anchor FY, use the run from that same month (`run_month_start = forecast_month`) when available.
  - For future months beyond the anchor month, use the anchor-month run values.
  - No carry-forward fill is applied when a month-specific snapshot is missing for a SKU/BU/month.

## Version history behavior

- Forecast history is preserved by `run_id` in `dbo.fact_forecast_monthly`.
- You can compare forecasts for the same Product/BU/forecast month across run ids.
- Example query skeleton:
```sql
SELECT product_code, bu_code, forecast_month, run_id, model_type, forecast_value
FROM dbo.fact_forecast_monthly
WHERE product_code = '224'
  AND bu_code = 'D100'
  AND forecast_month = '2026-09-01'
ORDER BY run_id;
```

## Data governance controls implemented

1. Auditability:
- Every ETL run is tracked in `dbo.etl_load_audit` with status, timestamps, source manifest, row counts, and errors.

2. Lineage:
- Forecast/model rows store `source_file` and `source_row_number`.
- Forecast and model outputs store `run_id` to support historical comparison and reproducibility.

3. Data quality safeguards:
- Primary keys on core grain columns to prevent duplicate business keys.
- Typed date normalization to month start where required.
- Boolean normalization for model flags.

4. Idempotent deployment:
- `sql_server_setup.sql` can be re-run safely (create-if-missing / alter-if-missing patterns).

5. Controlled overwrite behavior:
- Run-scoped tables are replaced by run (`run_id`) on reload to avoid stale rows for that run.
- Forecast history across different run ids is preserved.
- Forecast-load lineage is fail-closed by default (order/model/holdout lineage must exist per SKU for the run id).

6. Practical security for your stated single-user workflow:
- Integrated auth (Trusted Connection) supported in loader and reconciliation.
- No extra user-role complexity added since execution is under your account.

## Recommended operating cadence

- Use current ad-hoc pattern (5-10 runs/month) with one ETL load per validated workbook drop.
- Re-run reconciliation after each load where workbook outputs are expected to match SQL export exactly.


