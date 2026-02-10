# Forecast Database Runbook (SQL Server + Excel)

This runbook sets up and loads `Forecast_Database` from the `demand_forecast_prototype_v3` workbooks, preserves run history, and reproduces the compiled forecast output in SQL for Excel consumption.

## Scope and official sources

Primary production sources loaded by the ETL:
- `all_products_actuals_and_bookings_revised.xlsx` (`Revised Actuals`)
- `product_catalog_master.xlsx`
- `compiled_stats_model_forecasts_YYYY-Mon.xlsx` (`Forecast_Library`)
- `stats_model_forecasts_YYYY-Mon.xlsx` (`Forecast_Library`, run id source for model-detail sheets)
- `order_search_summary.xlsx`
- `multi_sku_engine.xlsx` sheets:
  - `Model_Summary`
  - `recommended_model_summary`
  - `Model_Rankings`
  - `Holdout_Forecast_Actuals`
- `salesforce_data/Salesforce Pipeline Monthly Summary.xlsx`
- `salesforce_data/Merged Salesforce Pipeline *.xlsx`
- `sf_product_reference_key.csv`
- `skipped_products.csv` (if present)
- `sarima_order_overrides.xlsx` (`Sheet1`, `Archive`)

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
  - `dbo.fact_forecast_monthly`
  - `dbo.fact_order_search_summary`
- Model-evaluation detail facts:
  - `dbo.fact_model_summary`
  - `dbo.fact_recommended_model_summary`
  - `dbo.fact_model_rankings`
  - `dbo.fact_holdout_forecast_actuals`
- Load auditing:
  - `dbo.etl_load_audit`
- Export + consumption objects:
  - `dbo.vw_compiled_stats_model_forecasts_export`
  - `dbo.usp_export_compiled_stats_model_forecasts`
  - `dbo.vw_latest_recommended_model_summary`

### Python ETL + validation
- `demand_forecast_prototype_v3/load_to_sql_server.py`
  - Loads all sources into SQL Server.
  - Preserves forecast history by `run_id` (no collapsing across runs).
  - Captures `source_file` + `source_row_number` for exact export ordering.
  - Loads model-evaluation detail from `multi_sku_engine.xlsx` under a run id.
  - Loads Salesforce raw source rows into `dbo.fact_salesforce_monthly_summary_raw`, `dbo.fact_salesforce_pipeline_snapshot_raw`, and `dbo.fact_sf_product_reference_raw` as JSON payloads for full lineage.
  - Loads SARIMA order override rows into `dbo.fact_sarima_order_overrides_raw`.
  - Writes load status + row counts to `dbo.etl_load_audit`.
- `demand_forecast_prototype_v3/reconcile_compiled_forecast.py`
  - Compares SQL export vs compiled Excel benchmark row-by-row and column-by-column.
  - Fails if row counts/values diverge; writes mismatch details CSV.

## Setup

1. Install dependencies:
```powershell
pip install -r demand_forecast_prototype_v3\requirements.txt
```

2. Run schema setup in SSMS:
- Open `sql_server_setup.sql`
- Execute against your SQL Server instance.

## Load process (ad-hoc / monthly / verification runs)

Run from repo root:
```powershell
python load_to_sql_server.py --server "YOUR_SQL_SERVER"
```

Optional overrides:
```powershell
python load_to_sql_server.py `
  --server "YOUR_SQL_SERVER" `
  --database "Forecast_Database" `
  --compiled-forecast-file ".\compiled_stats_model_forecasts_2026-Feb.xlsx" `
  --stats-forecast-file ".\stats_model_forecasts_2026-Feb.xlsx" `
  --model-run-id "20260209T150704342214Z" `
  --manifest ".\db_architecture\source_manifest.json"
```

## Reconciliation (must pass)

```powershell
python reconcile_compiled_forecast.py --server "YOUR_SQL_SERVER"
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

6. Practical security for your stated single-user workflow:
- Integrated auth (Trusted Connection) supported in loader and reconciliation.
- No extra user-role complexity added since execution is under your account.

## Recommended operating cadence

- Use current ad-hoc pattern (5-10 runs/month) with one ETL load per validated workbook drop.
- Re-run reconciliation after each load where workbook outputs are expected to match SQL export exactly.
