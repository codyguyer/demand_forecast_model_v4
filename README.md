# Demand Forecast Prototype v4

Python workflows for selecting SARIMA/SARIMAX orders by SKU, evaluating challengers, and generating monthly forecast outputs.

## Source of Truth Policy

This `README.md` is the consolidated functional source-of-truth for:
- Forecast logic and assumptions.
- Input contracts and required columns.
- Operational run behavior and guardrails.

Additional docs in `docs/reference/` are operator-focused runbooks/SOPs derived from this content.

If this README and implementation code ever differ, implementation code is authoritative for runtime behavior, and README should be updated in the same change set.

## Current Status (Feb 2026)

Current architecture:
- `scripts/forecast/` contains active forecast-stage implementations.
- `scripts/sql/` contains active SQL load/validation implementations.
- `src/demand_forecast/` contains shared modules (config, paths, prep, metrics, exog).
- `tests/` contains scaffold, parity, and wiring tests.

Current execution model:
- Forecast-stage scripts produce run artifacts under `outputs/<timestamp>_<script>/`.
- Canonical handoff artifacts are published to `data/processed/`.
- SQL updates are performed by explicit loader scripts in `scripts/sql/`.

Progress tracking:
- Historical migration checklist: `docs/migration_backlog.md`
- DB-direct output roadmap + checklist: `docs/db_direct_write_roadmap.md`

## Repository contents
- Forecast implementations: `scripts/forecast/run_order_selector.py`, `scripts/forecast/run_multi_sku_engine.py`, `scripts/forecast/run_forecasts.py`.
- SQL implementations: `scripts/sql/*.py`.
- Canonical CLI entrypoints live directly under `scripts/forecast/`, `scripts/sql/`, and `scripts/ingest/`.
- SQL/database docs and setup: `db_architecture/`.
- Runtime outputs and helper automation: `outputs/` and `data/processed/`.
- Historical research and prior experiments: `Archive/` and `*Archive*` folders.
- Canonical runtime artifacts are stored under `data/processed/` (not repo root).

## Expected inputs (not committed)
Place source inputs in `data/raw/` before running:
- `all_products_actuals_and_bookings.xlsx` - historical monthly actuals and exogenous signals per Product/Division.
Generated handoff files are published to `data/processed/`:
- `order_search_summary.xlsx` - produced by `run_order_selector.py`.
- `multi_sku_engine.xlsx` - produced by `run_multi_sku_engine.py`.
- `product_catalog_master.xlsx` and `sf_product_reference_key.csv` are also expected in `data/raw/`.
- `product_catalog_master.xlsx` now supports `forecast_status` at the Product/BU level:
  - `active` or blank: included in forecast runs
  - `archived`: preserved in master/history, excluded from new forecast runs and current-state forecast upload views
- `sarima_order_overrides.xlsx` is expected in `data/raw/` when manual order overrides are used.
If you are sourcing from the raw Essbase exports, generate the combined actuals/bookings file with:
```bash
python -m scripts.ingest.build_actuals_bookings_from_raw
```
Additional Salesforce inputs:
- `data/processed/salesforce/Salesforce Pipeline Monthly Summary.xlsx` - monthly Salesforce summary metrics by `group_key` and `BU` (source for SARIMAX regressors and pipeline ML features).
- `data/raw/salesforce/Merged Salesforce Pipeline *.xlsx` - historical pipeline snapshots used by the pipeline GB model.
- `data/raw/salesforce/Dental Open Pipeline History/*.xlsx`, `data/raw/salesforce/Medical Open Pipeline History/*.xlsx`, `data/raw/salesforce/Vet Open Pipeline History/*.xlsx` - BU open-pipeline history source folders (legacy `Dental/Medical/Vet` folder names are temporarily supported).
- `data/raw/salesforce/closed_opportunities_allBUs.xlsx` - closed-opportunity history used for 24-month win/loss and close-velocity features.

Salesforce script entrypoints (v4 canonical):
- `python -m scripts.salesforce.merge_pipeline --root data/raw/salesforce --output-dir data/raw/salesforce`
- `python -m scripts.salesforce.combine_closed_opportunities --input-dir "data/raw/salesforce/Closed Opportunities" --output-file data/raw/salesforce/closed_opportunities_allBUs.xlsx`
- `python -m scripts.salesforce.build_pipeline_report --data-source sql` (default SQL; add `--fallback-to-excel` for optional fallback)
- `python -m scripts.salesforce.run_train --data-source sql`
- `python -m scripts.salesforce.run_score --data-source sql`
- `python -m scripts.sql.refresh_salesforce_pipeline_to_sql` (auto-combines closed opportunities, rebuilds summary, and loads Salesforce raw tables including `dbo.fact_salesforce_closed_opportunities_raw`)
- `python -m scripts.sql.load_salesforce_closed_opps_to_sql`

Minimum required columns in `all_products_actuals_and_bookings.xlsx`:
- `Product` - SKU or product identifier.
- `Division` - business unit or division key.
- `Month` - monthly date; treated as month-start timestamps.
- `Actuals` - historical demand (target).
- Optional exogenous signals (used when present):
  - `New_Opportunities`
  - `Open_Opportunities`
  - `Bookings`
  - `Median_Months_Since_Last_Activity`
  - `Open_Not_Modified_90_Days`
  - `Pct_Open_Not_Modified_90_Days`
  - `Early_to_Late_Ratio`
  - `New_Quotes` (only used by the ML challenger).

## Setup
1) Install Python 3.10+
2) Install dependencies:
```bash
pip install -r requirements.txt
```

## Typical workflow
Month-close input refresh (run before forecast stages):
```bash
python -m scripts.ingest.refresh_essbase_inputs
python -m scripts.preflight.check_essbase_coverage            # Essbase coverage pre-screen (read-only)
python -m scripts.ingest.build_actuals_bookings_from_raw
python -m scripts.sql.load_actuals_only_to_sql --mode upsert_all --as-of-date 2026-03-02
python -m scripts.sql.load_budget_only_to_sql --snapshot-month 2026-03
python -m scripts.sql.load_shipments_only_to_sql --snapshot-month 2026-03
python -m scripts.sql.load_forecasts_only_to_sql --snapshot-month 2026-03
python -m scripts.sql.refresh_salesforce_pipeline_to_sql --merge-years 2026
```
Notes:
- `refresh_essbase_inputs` refreshes the raw Actuals, Bookings, Budget, Shipments, and Forecasts Essbase workbooks via Smart View automation. It passes `--verify` to the shared driver (`data/raw/essbase/refresh_essbase_workbook.py`) so a sheet that comes back with no numeric cells is re-refreshed once and then raises **without saving** the workbook; `--no-verify` restores the legacy behaviour.
- `scripts.preflight.check_essbase_coverage` is the **Essbase coverage pre-screen** (config `config/essbase_coverage.yaml`, allowlist `config/essbase_coverage_allowlist.csv`). The member list inside a Smart View grid is frozen in the workbook, so a product added to `product_catalog_master.xlsx` but never typed into the grid gets zero rows and silently no forecast. The screen diffs the active catalog against every grid (`member_present`), checks each required fiscal year has all 12 months per member (`fy_complete`; a numeric 0 counts, a missing row does not), requires nonzero data in the last complete month / current FY (`value_presence`, the silent no-op detector), flags duplicate member rows (`duplicate_member_rows`; loaders SUM them) and raw members with value but no catalog mapping (`unmapped_members_with_value`). `--phase post_load` adds `sql_roster_coverage` (active `dim_product` pairs vs the loaded fact tables). It prints `[GATE] essbase_coverage ...` lines and `==== TOTAL: N/M passed; F failed ====`, and writes `outputs/<run_id>_essbase_coverage/{coverage_report.json,coverage_findings.csv,remediation.md,stage_metrics.json}`. It never writes into a workbook: `remediation.md` lists the exact member/sheet/rows to add by hand. `policy_default: warn` today; flip to `fail` once the known gaps are remediated.
- Essbase credentials can live in `.local/essbase_credentials.json` using `config/essbase_credentials.example.json` as the template; `ESSBASE_USERNAME` and `ESSBASE_PASSWORD` remain valid fallbacks.
- `build_actuals_bookings_from_raw` refreshes Essbase workbooks first by default; use `--skip-refresh` when the shared refresh step already ran.
- Use `--mode upsert_all` so corrected values for already-loaded months (for example February close adjustments) are updated in SQL.
- `load_budget_only_to_sql` appends a new budget snapshot version keyed by `snapshot_month`.
- `load_shipments_only_to_sql` appends a new shipments snapshot version keyed by `snapshot_month`; shipments rows carry `warranty_scope` as `without_warranty` or `with_warranty`.
- `load_forecasts_only_to_sql` appends a new forecasts-input snapshot version keyed by `snapshot_month`.
- `--merge-years 2026` limits Salesforce merge work to 2026 files; prior merged years remain untouched.
- `refresh_salesforce_pipeline_to_sql` now rebuilds `closed_opportunities_allBUs.xlsx` from `data/raw/salesforce/Closed Opportunities/` before summary generation and SQL loads.

1) Search SARIMA/SARIMAX orders per SKU:
```bash
python -m scripts.forecast.run_order_selector
```
   - Default `--data-source sql`: SQL only (fails fast if required SQL payload is missing).
   - Default `--write-mode db`: creates run artifacts under `outputs/` and skips publish to `data/processed/`.
   - Uses SQL tables when available:
     - `dbo.fact_actuals_monthly`
     - `dbo.fact_salesforce_monthly_summary_raw`
   - Excel mode reads `all_products_actuals_and_bookings.xlsx`
   - Outputs `order_search_summary.xlsx`

2) Evaluate regressors and pick a model per SKU:
```bash
python -m scripts.forecast.run_multi_sku_engine
```
   - Default `--data-source sql`: SQL only (fails fast if required SQL payload is missing).
   - Default `--write-mode db`: creates run artifacts under `outputs/` and skips publish to `data/processed/`.
   - Uses SQL tables when available:
     - `dbo.fact_actuals_monthly`
     - `dbo.fact_salesforce_monthly_summary_raw`
     - `dbo.fact_order_search_summary` (for selected `run_id`)
     - `dbo.dim_product`
     - `dbo.fact_salesforce_pipeline_snapshot_raw`
     - `dbo.fact_sf_product_reference_raw`
     - `dbo.fact_salesforce_closed_opportunities_raw`
     - `dbo.fact_sarima_order_overrides_raw`
   - Excel mode reads `all_products_actuals_and_bookings.xlsx` and `order_search_summary.xlsx`
   - Outputs `multi_sku_engine.xlsx`
   - Optional: run only a subset of SKUs with `--sku-pairs "204:D100,224:D100"`.
   - Optional: add `--compare-model-selection` to generate old vs. new selection comparison CSVs in `outputs/model_selection_eval/`

3) Generate forecasts:
```bash
python -m scripts.forecast.run_forecasts
```
   - Default `--data-source sql`: SQL only (fails fast if required SQL payload is missing).
   - Default `--write-mode db`: creates run artifacts under `outputs/` and skips publish to `data/processed/`.
   - Uses SQL tables when available:
     - `dbo.fact_actuals_monthly`
     - `dbo.fact_salesforce_monthly_summary_raw`
     - `dbo.fact_order_search_summary` (for selected `run_id`)
     - `dbo.fact_model_summary`
     - `dbo.fact_recommended_model_summary`
     - `dbo.fact_holdout_forecast_actuals`
     - `dbo.dim_product`
     - `dbo.fact_salesforce_pipeline_snapshot_raw`
     - `dbo.fact_sf_product_reference_raw`
     - `dbo.fact_salesforce_closed_opportunities_raw`
     - `dbo.fact_sarima_order_overrides_raw`
   - Excel mode reads `all_products_actuals_and_bookings.xlsx`, `order_search_summary.xlsx`, and `multi_sku_engine.xlsx`
   - Outputs `stats_model_forecasts_YYYY-Mon.xlsx`

4) One-command SQL pipeline (recommended for DB-first operations):
```bash
python scripts/run_full_pipeline_sql.py
```
   - Generates a canonical run id like `RUN_YYYYMMDD_HHMMSSZ` unless `--run-id` is passed.
   - Runs pre-refresh by default (fail-fast):
     - `python -m scripts.ingest.refresh_essbase_inputs`
     - `python -m scripts.ingest.build_actuals_bookings_from_raw --skip-refresh`
     - `python -m scripts.sql.load_actuals_only_to_sql --mode upsert_all`
     - `python -m scripts.sql.load_budget_only_to_sql`
     - `python -m scripts.sql.load_shipments_only_to_sql`
     - `python -m scripts.sql.refresh_salesforce_pipeline_to_sql`
   - If either refresh step or its SQL row contracts fail, the pipeline stops before stage 1.
   - Runs all 3 forecast stages and then loads stage outputs to SQL for that run id.
   - Use `--sku-pairs "204:D100,224:D100"` for subset validation in stages 2/3.
   - Refresh controls:
     - `--skip-input-refresh` skips both pre-refresh steps.
     - `--skip-essbase-refresh` skips Essbase workbook refresh only.
     - `--skip-coverage-screen` skips the Essbase coverage pre-screen (`input_coverage_screen`, right after the Essbase refresh) and the post-load SQL roster check (`input_coverage_sql`, before stage 1); `--coverage-policy warn|fail` (default `warn`) decides whether a failing check blocks the run before any SQL load; `--coverage-config PATH` overrides `config/essbase_coverage.yaml`; `--max-missing-sku-pairs N` is an optional health gate on the screen's `missing_sku_pairs` metric.
     - `--skip-actuals-refresh` skips actuals refresh only.
     - `--skip-budget-refresh` skips budget refresh only.
     - `--skip-shipments-refresh` skips shipments refresh only.
     - `--skip-salesforce-refresh` skips Salesforce refresh only.
     - `--actuals-mode {append_new_completed_months,upsert_all,replace_all}` and optional `--actuals-as-of-date YYYY-MM-DD`.
     - Budget passthroughs: `--budget-file` and `--budget-snapshot-month YYYY-MM`.
     - Shipments passthroughs: `--shipments-file` and `--shipments-snapshot-month YYYY-MM`.
     - Salesforce passthroughs: `--salesforce-merge-years`, `--salesforce-skip-merge`, `--salesforce-skip-summary`, `--salesforce-skip-closed-opps-combine`.
   - Pipeline gate defaults:
     - `--gate-policy warn` (default): writes gate breaches but does not fail the run.
     - `--gate-policy fail`: fails run when stage gates are breached.
     - `--gate-policy off`: disables gate evaluation.
   - Optional per-stage gates:
     - `--max-skip-rate <0..1>` checks stage skip ratio.
     - `--max-stage-runtime-seconds <float>` checks stage runtime.
   - Health artifacts are written to:
     - `outputs/<RUN_ID>_pipeline_health/health_summary.json`
     - `outputs/<RUN_ID>_pipeline_health/health_stage_table.csv`

Data source options for all forecast-stage scripts:
- `--data-source sql` (default): SQL only (fails fast if SQL payload is missing).
- `--data-source auto`: SQL-first; implicit Excel fallback only when `--fallback-policy auto`.
- `--data-source excel`: Excel only.
- `--fallback-policy {never,manual,auto}` (default `never`): controls whether SQL->Excel fallback is allowed in `auto` mode.

Write mode options for all forecast-stage scripts:
- `--write-mode db` (default): keep artifacts in `outputs/`, do not publish canonical files to `data/processed/`.
- `--write-mode excel`: publish canonical files to `data/processed/`.
- `--write-mode both`: publish canonical files and keep run artifacts.

When SQL has multiple `run_id` values, pin the run explicitly:
```bash
python -m scripts.forecast.run_multi_sku_engine --data-source sql --model-run-id "<RUN_ID>"
python -m scripts.forecast.run_forecasts --data-source sql --model-run-id "<RUN_ID>"
```
If `--model-run-id` is omitted, scripts resolve the latest available SQL run by default.

Stage-run tracking:
- Stage execution status is tracked in `dbo.fact_pipeline_stage_run` (run/stage/status/timestamp/subset metadata).

Parquet-first internal handoff tracking:
- Stage 1: `order_search_summary.parquet`
- Stage 2: `multi_sku_parquet/*.parquet`
- Stage 3: `forecast_library.parquet`
- These Parquet artifacts are the primary internal handoff format for DB-first execution.
- Canonical Excel publish to `data/processed/` remains optional (`--write-mode excel`/`both`).

Rebuild/benchmark utilities for handoff workflow:
```bash
python -m scripts.sql.rebuild_stage_excels_from_parquet
python -m scripts.phase5_handoff_benchmark
```

Detailed execution + validation runbook:
- `docs/reference/sql_first_runbook.md`
- Short production SOP (recommended day-to-day): `docs/reference/production_sop.md`
- Default production workflow (DB-first core path): `docs/reference/forecast_model_workflow_v4.md`

## Input Contracts (Authoritative Summary)

Schema version:
- `CONTRACT_SCHEMA_VERSION = "2026-02-12.v1"`

Authoritative implementation:
- `src/demand_forecast/contracts.py`

Contract definitions:
- `order_selector_input`
  - Required: `Product`, `Division`, `Month`, `Actuals`
  - Date normalization: `Month` -> month-start timestamp
  - Unique key: `(Product, Division, Month)`
- `multi_sku_input`
  - Required: `Product`, `Division`, `Month`, `Actuals`, `Bookings`
  - Date normalization: `Month` -> month-start timestamp
  - Unique key: `(Product, Division, Month)`
- `forecast_input`
  - Required: `Product`, `Division`, `Month`, `Actuals`, `Bookings`
  - Date normalization: `Month` -> month-start timestamp
  - Unique key: `(Product, Division, Month)`
- `model_summary`
  - Required: `Product`, `Division`, `Chosen_Model`
  - Unique key: `(Product, Division)`
- `order_summary`
  - Required: `Product`, `Division`, `Chosen_Order`, `Chosen_Seasonal_Order`
  - Unique key: `(Product, Division)`

Enforcement locations:
- `scripts/forecast/run_order_selector.py`
- `scripts/forecast/run_multi_sku_engine.py`
- `scripts/forecast/run_forecasts.py`

Contract metadata emitted per stage:
- `outputs/<timestamp>_<stage>/preflight.json`
- key: `contract_schema_version`

## Baseline freeze (Phase 1 for SQL migration)
Before swapping any script inputs to SQL, freeze the current Excel-based run state so comparisons are reproducible.

Create a baseline manifest:
```bash
python -m scripts.sql.freeze_baseline_run --label "baseline_excel_before_sql"
```

Optional strict mode (fails if optional files are missing):
```bash
python -m scripts.sql.freeze_baseline_run --label "baseline_excel_before_sql" --strict
```

Recommended when you want to block capture until the full-product engine rerun is done:
```bash
python -m scripts.sql.freeze_baseline_run --label "baseline_excel_before_sql" --min-order-rows 250 --min-recommended-rows 250
```

Output:
- `data/processed/baseline_run_manifest.json`

The manifest captures:
- Hashes, sizes, and timestamps for required inputs and available outputs.
- Salesforce pipeline file list used by the run.
- Row-count profiles for captured Excel/CSV files.
- Basic run metadata (actuals month range, stats run_id coverage).

## Order-selector parity test (Excel vs SQL on SKU subset)
Use this while migrating to SQL to verify that a subset produces equivalent input data and order-selection outcomes.

Example:
```bash
python -m scripts.sql.order_selector_parity_test --server "YOUR_SQL_SERVER" --sku-pairs "224:D100,842:D200"
```

To avoid passing server/database each run, create a local git-ignored file:
- `.local/sql_connection.json`

Example contents:
```json
{
  "server": "(localdb)\\MSSQLLocalDB",
  "database": "Forecast_Database",
  "driver": "ODBC Driver 17 for SQL Server"
}
```

Or sample the first N pairs from `order_search_summary.xlsx`:
```bash
python -m scripts.sql.order_selector_parity_test --server "YOUR_SQL_SERVER" --sample-from-order-summary 5
```

Outputs are written under:
- `outputs/parity_tests/<timestamp>/`

Artifacts:
- `input_compare_summary.json`
- `input_mismatches.csv`
- `order_selector_excel_subset.xlsx`
- `order_selector_sql_subset.xlsx`
- `order_selector_result_compare.csv`

## Actuals-only SQL refresh
If `all_products_actuals_and_bookings.xlsx` is updated and you want only actuals refreshed in SQL:

```bash
python -m scripts.sql.load_actuals_only_to_sql
```

This updates only:
- `dbo.fact_actuals_monthly`

Modes:
- Default `append_new_completed_months`: only writes months newer than the latest completed month already loaded in SQL.
- `--mode upsert_all`: upserts all workbook rows by Product/BU/Month.
- `--mode replace_all`: truncates and reloads all rows (equivalent to legacy `--replace`).

## Budget-only SQL refresh
If `Budget_raw_data.xlsx` is updated and you want only budget refreshed in SQL:

```bash
python -m scripts.sql.load_budget_only_to_sql --snapshot-month 2026-03
```

This appends or replaces only the matching snapshot slice in:
- `dbo.fact_budget_monthly`

## Shipments-only SQL refresh
If `Shipments (scheduled and unscheduled).xlsx` is updated and you want only shipments refreshed in SQL:

```bash
python -m scripts.sql.load_shipments_only_to_sql --snapshot-month 2026-03
```

This appends or replaces only the matching snapshot slice in:
- `dbo.fact_shipments_scheduled_monthly`
- `dbo.fact_shipments_unscheduled_snapshot`

Warranty scope values:
- `without_warranty`: rows sourced from `Scheduled Shipments` and `Unscheduled Shipments`
- `with_warranty`: rows sourced from `Scheduled w Warranty` and `Unscheduled w Warranty`

## Multi-SKU-only SQL refresh
If `multi_sku_engine.xlsx` is updated and you want to refresh only multi-sku result tables:

```bash
python -m scripts.sql.load_multi_sku_only_to_sql
```

This updates only the target `run_id` rows in:
- `dbo.fact_model_summary`
- `dbo.fact_recommended_model_summary`
- `dbo.fact_model_rankings`
- `dbo.fact_holdout_forecast_actuals`
- `dbo.fact_holdout_forecast_actuals_detail`
- `dbo.fact_skipped_products_raw`

## Order-summary-only SQL refresh
If `order_search_summary.xlsx` is updated and you want to refresh only order selections for a specific run:

```bash
python -m scripts.sql.load_order_summary_only_to_sql --run-id "<RUN_ID>"
```

This updates only:
- `dbo.fact_order_search_summary`

Loader guardrails:
- `load_order_summary_only_to_sql` normalizes SARIMA order tuple formats (for example parquet list-like values) into canonical tuple strings before writing SQL.

## Forecast-stage input parity test
Validate `run_forecasts` stage inputs (actuals/regressors, orders, model choices, holdout scoreboard)
between Excel and SQL for a SKU subset:

```bash
python -m scripts.sql.run_forecasts_input_parity_test --run-id "<RUN_ID>" --sku-pairs "204:D100,224:D100"
```

Outputs are written to:
- `data/processed/parity_tests/<timestamp>_run_forecasts_inputs/`

Forecast SQL lineage guardrails:
- `load_forecast_only_to_sql` now fails closed by default when forecast rows for a `run_id` do not have matching SKU lineage in:
  - `dbo.fact_order_search_summary`
  - `dbo.fact_model_summary`
  - `dbo.fact_holdout_forecast_actuals`
- Use `--allow-missing-lineage` only for deliberate break-glass backfills.
- `load_to_sql_server` enforces the same lineage checks for compiled forecast writes and also blocks mixed non-target `run_id` rows by default.

## Model logic and assumptions (new analyst guide)

This section explains how each script makes decisions, along with thresholds, assumptions, and fallbacks.

### Shared data handling
- Duplicate Product/Division/Month rows are collapsed by summing additive series (Actuals, Bookings) and keeping the first value for other fields.
- Month fields are coerced to datetime and treated as month-start dates.
- Pre-launch zeros in `Actuals` are treated as missing: for each Product/Division, any zero before the first positive actual is replaced with NaN. A revised file `all_products_actuals_and_bookings_revised.xlsx` is written by the engine/forecast scripts.
- If a series has no positive actuals, all actuals are set to NaN and the SKU is effectively skipped downstream.
- SARIMAX regressors are sourced from `data/processed/salesforce/Salesforce Pipeline Monthly Summary.xlsx` (by `group_key`, `BU`, and Month) instead of the actuals file.

### 1) SARIMA/SARIMAX order search (`run_order_selector.py`)
Purpose: choose a stable (p,d,q)(P,D,Q,s) order per SKU using SARIMAX with optional exogenous regressors.

Order grid and seasonality:
- Seasonal period `s = 12` (monthly data).
- Non-seasonal orders: `p = 0..2`, `d = 1`, `q = 0..2`.
- Seasonal orders: `P = 0..1`, `D = 1`, `Q = 0..1`.
- The all-zero order is skipped.

Evaluation logic:
- Rolling-origin CV uses `ROCV_HORIZON = 6` months and `ROCV_SPLITS = 3`. If history is short, splits are reduced to fit available data.
- Candidate orders are ranked by `rocv_MAE` then `in_sample_MAE`.
- The top `TOP_N_CANDIDATES = 5` are evaluated on a holdout block (`HOLDOUT_HORIZON = 12`), with a minimum training length of 24 months.
- If at least one candidate has a valid holdout MAE, the best holdout MAE wins; otherwise the best ROCV MAE wins.
 - NaNs are dropped before fitting or scoring, and MAE is computed with a NaN-safe helper.

Guardrails:
- SKUs with fewer than `MIN_SERIES_LENGTH = 30` observations are skipped.
- Any order that fails to converge is treated as invalid.

Exogenous regressors in order search:
- If present, these Salesforce summary signals are passed into SARIMAX:
  - `Open_Opportunities`
  - `New_Opportunities`
  - `Bookings`
  - `Median_Months_Since_Last_Activity`
  - `Open_Not_Modified_90_Days`
  - `Pct_Open_Not_Modified_90_Days`
  - `Early_to_Late_Ratio`
- Regressor lagging is not handled here; raw columns are used.

### 2) Multi-SKU model evaluation (`run_multi_sku_engine.py`)
Purpose: compare baseline SARIMA and ETS against SARIMAX regressor candidates, plus optional ML and Prophet challengers, then choose a model per SKU.

Data requirements and skips:
- Minimum total observations: `MIN_OBS_TOTAL = 30`.
- If a SKU is missing an order in `order_search_summary.xlsx`, it is skipped.
 - SARIMA baseline is only evaluated when there are at least 12 non-null months and at least 12 months since first non-zero actual.
 - SARIMAX regressors are only evaluated when there are at least 36 non-null months and SARIMA prerequisites are met.
- A `skipped_products.csv` file is written with reasons for skips (no order, insufficient history, or pipeline ML prerequisites).

Baseline models:
- SARIMA baseline uses the chosen order from the order search and no exogenous regressors.
- ETS baseline uses a small grid of ETS candidates:
  - Error: additive or multiplicative (multiplicative only if series is nonnegative).
  - Trend: none or additive, with optional damping.
  - Seasonal: none or additive (multiplicative only if series is nonnegative).
  - Seasonal period is 12 when seasonal is enabled.
  - Best ETS candidate is chosen by AICc (falls back to AIC).
  - If ETSModel cannot fit any candidate, it falls back to `ExponentialSmoothing` with additive error.
- ETS fitting and scoring use non-null history only.

SBA challenger:
- SBA (Syntetos-Boylan Approximation) is evaluated for intermittent demand.
- SBA metrics use the same 12-month holdout and ROCV scheme as other models.

Regressor candidates (SARIMAX):
- Only lagged regressors are considered; lag 0 is intentionally excluded.
- Lags tested:
  - `New_Opportunities` lag 1-3
  - `Open_Opportunities` lag 1-3
  - `Bookings` lag 1-2
  - `Median_Months_Since_Last_Activity` lag 1-2
  - `Open_Not_Modified_90_Days` lag 1
  - `Pct_Open_Not_Modified_90_Days` lag 1-2
  - `Early_to_Late_Ratio` lag 1-2
- Regressor series are forward/back filled for ROCV, and a regressor is considered invalid if it is all-NaN or constant.

Metrics and evaluation windows:
- Test metrics always use a final holdout block of `TEST_HORIZON = 12` months for all models.
- Rolling-origin CV (ROCV) uses `ROCV_HORIZON = 1` and `ROCV_MIN_OBS = 24`.
- Baseline MAE values at or below `BASELINE_MAE_ZERO_EPS = 1e-9` are treated as effectively perfect.
 - Holdout accuracy metrics (MAE/RMSE/Bias) are weighted toward recent months:
   - Most recent 3 months = 55%
   - Months 4-6 = 30%
   - Months 7-12 = 15%

ML challenger (optional):
- `ML_GBR_PIPELINE` is evaluated when Salesforce pipeline history and summary data are available for the SKU:
  - Baseline GBR on lagged actuals + calendar/trend.
  - Adjustment GBR on residuals using pipeline + summary features.
  - Baseline snapshot forecasts used by pipeline-ML are generated inside `run_forecasts.py` via an in-script helper (`baseline_forecast_for_snapshot`) to keep forecast-stage execution self-contained.
  - Metrics use the same 12-month holdout as other models.
- If pipeline data is missing or incomplete, the engine falls back to legacy `ML_GBR`:
  - GradientBoostingRegressor using lagged target features and calendar/trend.
  - Target lags: 1, 2, 3; lag 12 if 24+ observations.
  - Calendar: month-of-year; trend: index position.
  - Optional exogenous features if present: `New_Quotes`, `Open_Opportunities`, `Bookings` (with lags).
  - Requires enough rows after dropping NaNs; otherwise the model is skipped.
  - ROCV for ML rebuilds features at each origin and averages MAE.

Prophet challenger (optional):
- Requires `prophet` to be installed and at least 24 months of usable history.
- ROCV uses 1-step horizons with a minimum training length of 24.

Recommended model selection (updated logic):
We anchor on accuracy, keep ROCV as a sanity check only, and allow a directional-accuracy override when it materially improves decision usefulness without sacrificing accuracy.

Inputs per candidate row:
- `Product`, `Division`, `Model`
- `Test_MAE`, `Test_RMSE`
- `ROCV_MAE` (sanity-only; higher = more volatile)
- Holdout forecast-vs-actual table to compute directional accuracy (DA)

Step 0: Baseline model (most accurate)
- `baseline_model` = model with lowest `Test_MAE`
- Capture `baseline_mae`, `baseline_rmse`, `baseline_rocv`, and `baseline_DA`
- Baseline always passes gates

Step 1: Accuracy gate (relative to baseline)
- `mae_cutoff = baseline_mae * (1 + mae_tolerance)`
- `rmse_cutoff = baseline_rmse * (1 + rmse_tolerance)`
- Defaults: `mae_tolerance = 0.20`, `rmse_tolerance = 0.20`
- `passes_accuracy = (Test_MAE <= mae_cutoff) AND (Test_RMSE <= rmse_cutoff)`

Step 2: ROCV sanity check (non-preferential)
- `rocv_hard_max = baseline_rocv * rocv_hard_multiplier`
- Default: `rocv_hard_multiplier = 1.50`
- If baseline ROCV is missing or <=0, ROCV checks are disabled for the group
- Otherwise, `passes_rocv_sanity = (ROCV_MAE <= rocv_hard_max)`; missing ROCV fails for non-baselines

Step 3: Candidate set and primary selection
- `candidates = passes_accuracy AND passes_rocv_sanity`
- `tentative_winner` = lowest `Test_MAE` in candidates
- Tie-breakers: lower `Test_RMSE`, then alphabetical `Model`

Step 4: Directional accuracy override
- DA = mean of sign(Actual[t] - Actual[t-1]) == sign(Forecast[t] - Forecast[t-1])
- Require at least `DA_MIN_PERIODS = 6` valid deltas
- Override challenger must satisfy:
  - DA improves by >= `DA_IMPROVEMENT_PP = 0.10` (10pp)
  - `Test_MAE <= baseline_mae * (1 + DA_CLOSE_MAE_TOL)` with default 0.05
  - passes accuracy + ROCV sanity
- If any challenger qualifies: pick highest DA; tie-break by MAE, RMSE, Model

Step 5: Bias override (new)
- Bias is computed on the same holdout block as MAE/RMSE:
  - `bias = sum(Forecast - Actual)`
  - `abs_bias = abs(bias)`
  - `bias_pct = bias / sum(Actual)` with epsilon guard
  - `abs_bias_pct = abs(bias_pct)`
- Challenger must already be accuracy-qualified and also meet:
  - `Test_MAE <= baseline_mae * (1 + mae_close_tol)` (default 0.10)
  - `abs_bias_pct <= baseline_abs_bias_pct * bias_improvement_ratio` (default 0.70)
  - optional RMSE-close check if enabled
- If any bias challenger qualifies: pick lowest abs bias (pct), tie-break by MAE, RMSE, Model.
- Bias override never special-cases ML; it can only select challengers already passing accuracy + ROCV sanity.

Outputs (summary and debug):
- `Product`, `Division`, `Recommended_Model`, `Reason`
- `baseline_model`, `baseline_mae`, `baseline_rmse`, `baseline_rocv`, `baseline_DA`
- `baseline_abs_bias`, `baseline_abs_bias_pct`
- `mae_cutoff`, `rmse_cutoff`, `rocv_hard_max`
- `recommended_mae`, `recommended_rmse`, `recommended_rocv`, `recommended_DA`
- `recommended_bias`, `recommended_abs_bias`, `recommended_bias_pct`, `recommended_abs_bias_pct`
- Per-model flags: `passes_accuracy`, `passes_rocv_sanity`, `candidate`, `DA`, `DA_Valid_Periods`,
  `qualifies_mae_close`, `qualifies_bias`, `qualifies_rmse_close`, `used_bias_override`

Outputs:
- `multi_sku_engine.xlsx` contains the chosen model, baseline metrics, improvement %, and selected regressor name/lag.
- `Model_Rankings` sheet includes all candidates and whether each passed the accuracy and ROCV gates.
- `Model_Rankings` also includes `Regressor_Corr_Pearson` and `Regressor_Corr_Spearman` for SARIMAX rows, computed on the training window using raw lagged regressor values aligned to actuals; non-regressor rows are blank.
- `recommended_model_summary` sheet includes the recommended model, reason, and threshold fields used by the new selection logic.
- `Holdout_Forecast_Actuals` is the monthly canonical scoreboard (1 row per Product/BU/Model/Month).
- `Holdout_Forecast_Actuals_Detail` preserves detailed holdout rows (including pipeline ML snapshot-level rows when available).
- If `--compare-model-selection` is used, CSVs are written to `outputs/model_selection_eval/`:
  - `model_selection_comparison_summary.csv`
  - `model_selection_flips_bias_best.csv`
  - `model_selection_flips_mae_worst.csv`
  - `model_selection_detail_all.csv`

### 3) Forecast generation (`run_forecasts.py`)
Purpose: generate forecast variants for each SKU and flag the recommended model from the summary file.

History thresholds:
- SARIMA baseline is allowed if:
  - `history_months >= 12`, and
  - the first nonzero actual is at least 12 months in the past (>= 11 months difference).
- SARIMAX (with regressor) is allowed if:
  - `history_months >= 36`, and
  - SARIMA prerequisites are met.
- ETS baseline is always allowed; seasonal ETS requires 24+ months.
- ML and Prophet are controlled by `ENABLE_ML_CHALLENGER` / `ENABLE_PROPHET_CHALLENGER` and package availability.
 - ML forecasting uses `ML_GBR_PIPELINE` when pipeline data is available; otherwise it falls back to the legacy `ML_GBR` model.

Internal validation metrics used in this stage:
- `ROCV_HORIZON = 12`
- `ROCV_MAX_ORIGINS = 12`
- `ROCV_TOLERANCE_PCT = 0.10`
- These ROCV settings are used in forecast-stage model-group recommendation logic and diagnostics.

Regressor selection for forecasting:
- Uses the regressor name/lag in `multi_sku_engine.xlsx` if present.
- If the chosen model was not SARIMAX and a regressor is missing, the engine selects a default regressor with the most usable history among:
  - `New_Opportunities` lag 1-3
  - `Open_Opportunities` lag 1-3
  - `Bookings` lag 1-2
  - `Median_Months_Since_Last_Activity` lag 1-2
  - `Open_Not_Modified_90_Days` lag 1
  - `Pct_Open_Not_Modified_90_Days` lag 1-2
  - `Early_to_Late_Ratio` lag 1-2
- Any lag-0 regressor is dropped and the SARIMAX variant is skipped.

Future exogenous handling:
- The regressor series is reindexed to the forecast horizon.
- Missing future values are forward-filled.
- If `FILL_MISSING_FUTURE_EXOG_WITH_LAST = True`, remaining gaps are filled with the last observed value.
- If future exog is still missing after these steps, the SARIMAX variant is skipped and the model falls back to baselines/others.

Forecast variants:
- Baseline SARIMA (seasonal) using the selected order.
- ETS baseline using the same AICc/AIC selection logic as the engine.
- SARIMAX with the chosen regressor if allowed and future exog is available.
- SBA (intermittent-demand baseline).
- ML and Prophet challengers (if enabled).
- Blended softmax forecast (if holdout history is available), which blends the best-performing model family per horizon.
  - If a family has a missing/non-finite forecast at a horizon, blend weights are re-normalized across the remaining available families.
  - A horizon row is kept as long as at least one family has a finite forecast (the row is only skipped when no family is usable).

Stability and post-processing:
- Forecast horizon is 12 months (`FORECAST_HORIZON = 12`).
- Forecast values and lower bounds are clipped at `FORECAST_FLOOR = 0.0`.
- ETS forecasts are validated for stability to avoid extreme or negative values for nonnegative series.
- The output adds a `recommended_model` boolean based on the chosen model in `multi_sku_engine.xlsx`.
- The final output keeps only the recommended model and the blended softmax forecast.
  - Because blend now re-normalizes over available families, month-level gaps from a single failed family should not be dropped from recommended output.
- Columns `lower_ci`, `upper_ci`, `model_group`, and `model_label` are removed.
- A `forecast_description` column is appended for business-facing context.
- The `regressor_names` column remains for traceability.
- The blended softmax weights sheet is not written in the forecast output.

### Manual SARIMA order overrides (`sarima_order_overrides.xlsx`)
If `sarima_order_overrides.xlsx` is present, the scripts will override SARIMA orders per SKU.
Required columns:
- `Product`, `Division` (or `group_key`, `BU`)
- `Chosen_Order` (tuple-like, length 3)
- `Chosen_Seasonal_Order` (tuple-like, length 4)

### Configuration summary (quick reference)
Edit these at the top of each script to change behavior:
- `run_order_selector.py`: order grid ranges, ROCV horizon/splits, holdout horizon, minimum series length.
- `run_multi_sku_engine.py`: test horizon, ROCV horizon/min obs, acceptance thresholds, ETS seasonal period, ML/Prophet toggles, quiet output flags.
- `run_forecasts.py`: forecast horizon, history thresholds for SARIMA/SARIMAX, ETS stability limits, exogenous filling behavior, ML/Prophet toggles, quiet output flags, output filtering.

## Additional Operational Assumptions and Overrides

`run_forecasts.py` supports an explicit model-summary override source:
- `--model-summary-file <path_to_xlsx_or_parquet>`
- When provided, this source is used instead of SQL `fact_model_summary` for chosen-model lookup.

`dbo.vw_forecast_upload_monthly` snapshot behavior:
- `forecast_version` labels stay `current` and `prior`.
- For closed months in the anchor fiscal year, each version uses month-specific run snapshots (`run_month_start = forecast_month`) when present.
- For future months beyond the anchor month, each version uses its anchor-month run values.
- Missing month-specific snapshots are left missing (no carry-forward substitution).
- Archived Product/BU rows (`forecast_status = archived`, loaded into `dbo.dim_product.is_active = 0`) are excluded from this current-state view.

Product archive behavior:
- Maintain archive state in `product_catalog_master.xlsx` via `forecast_status`.
- Archived Product/BU rows remain in master data and historical fact tables.
- Archived Product/BU rows are excluded from new order selection, model evaluation, forecast generation, and current-state forecast upload views.
- To unarchive, change `forecast_status` back to `active` (or blank) and rerun the relevant loaders/pipeline.

`run_full_pipeline_sql.py` includes SQL row-count contracts after each stage load:
- Stage 1 requires rows in `dbo.fact_order_search_summary` for `run_id`.
- Stage 2 requires rows in:
  - `dbo.fact_model_summary`
  - `dbo.fact_holdout_forecast_actuals`
- Stage 3 requires rows in `dbo.fact_forecast_monthly`.

A run fails when any stage load contract has fewer than required rows.

## Upload-view export and Stats_Model_Forecast.xlsx publish
The last stage of `scripts/run_full_pipeline_sql.py` (prod target only) is `scripts/sql/export_forecast_upload_csv.py`:
```bash
python -m scripts.sql.export_forecast_upload_csv                       # CSV + workbook (path from .local/forecast_publish.json)
python -m scripts.sql.export_forecast_upload_csv --no-publish-xlsx     # CSV only
python -m scripts.sql.export_forecast_upload_csv --publish-xlsx "<path>\Stats_Model_Forecast.xlsx"
```
- `data/processed/forecast_upload_monthly.csv` -- stable name, utf-8-sig, atomic replace; repo-internal Excel workbooks refresh from it.
- `Stats_Model_Forecast.xlsx` -- the S&OP Demand Planning "Support Files" workbook that every planning file on the X: share links to by sheet + column letter. The path is machine-specific, so it lives in the git-ignored `.local/forecast_publish.json` (`stats_model_forecast_xlsx`; copy `config/forecast_publish.example.json`; bump the year folder each January). No config = publish skipped with a notice.
- Layout contract enforced before overwrite: sheet `Forecast_Data`, Excel Table `vw_forecast_upload_monthly`, first 32 columns in `PLANNING_LINK_COLUMNS` order (drift raises), extra view columns appended after AF, real datetimes for date columns.
- Safety: tmp + `os.replace` (OneDrive does not sync `*.tmp`), rolling backup `data/processed/Stats_Model_Forecast.prev.xlsx`, 3 retries then a clear "close it in Excel" failure, never creates the sync folder. Tests: `tests/test_export_forecast_upload_csv.py`.

## 24-month planning run (Stats_Model_Forecast_24mo.xlsx for the next year's 0+12 sheets)
Until the monthly 12-month publish reaches December of the plan year (the January run), the next year's 0+12 planning sheets link straight to `Stats_Model_Forecast_24mo.xlsx` in the SharePoint `<year>\Support Files` folder, by its URL `https://midmark.sharepoint.com/teams/SOPDP/Shared Documents/<year>/Support Files/Stats_Model_Forecast_24mo.xlsx` so it resolves for every user's sync copy (external references like the current-year sheets: `XLOOKUP("prod|bu|Mon YY", '[Stats_Model_Forecast_24mo.xlsx]vw_forecast_upload_24mo'!$A:$A, ...!$H:$H)`; $AF prior, $AE caption, $AD transition label; the exporter refuses to move those columns). An identical copy goes to `X:\S&OP\<year>\Support Files\`. Regenerate it with production model logic but a 24-month horizon, never touching `fact_forecast_monthly` or `Stats_Model_Forecast.xlsx`:
```bash
# 1) Stages 1-3 on the TEST target (a non-12 horizon is refused for --forecast-target-table prod).
#    run_id must be <= 20 characters (dim_forecast_run.run_id is varchar(20)).
python -u scripts/run_full_pipeline_sql.py --forecast-target-table test --forecast-horizon 24 \
    --run-id RUN_YYYYMMDD_PLAN24 --skip-input-refresh --skip-catalog-sync --skip-fva-refresh --skip-upload-csv-export
# 2) Copy the run into fact_forecast_monthly_24mo (read by vw_forecast_upload_24mo) and write the workbook(s).
python -m scripts.sql.export_forecast_upload_24mo --load-run-id RUN_YYYYMMDD_PLAN24 --fill-no-history \
    --out "X:\S&OP\<year>\Support Files\Stats_Model_Forecast_24mo.xlsx" \
    --also-out "<SharePoint>\S&OP Demand Planning - Documents\<year>\Support Files\Stats_Model_Forecast_24mo.xlsx"
```
- No refresh step: the sheets pick the new numbers up when their links update on open (or Data > Edit Links > Update Values). To re-check after a rerun, open each sheet with its BU password to modify (DPC `.local/workbook_passwords.json`) and compare every Stats cell with the file.
- `--forecast-horizon N` (1-36, default 12) on `run_forecasts` carries the horizon into every spawned worker. Horizons past the production horizon (h13+) reuse each SKU's longest-horizon blend weights; falling back to the all-horizon mix stepped the level at h13. Inside h1-12 a short holdout window keeps the legacy overall-weight fallback, so production output is unchanged (`tests/test_run_forecasts_horizon.py`).
- The workbook keeps the view's 31 columns in query order, then `prior_forecast_value` (the previous file's value for the same key; the sheets' Previous Month Forecast row). `forecast_confidence_note` is taken from the monthly upload view (trailing-3-month WAPE wording). `--fill-no-history` adds labelled 0 rows (`model_type = NO_HISTORY`) for active catalog products with zero lifetime sales; products with history that failed to forecast are NOT filled, so their sheets still show CHECK.
- Lookup keys must be unique ignoring case (XLOOKUP is case-insensitive); the exporter refuses duplicates. Earlier runs stay in `fact_forecast_monthly_24mo` (rollback = `DELETE ... WHERE run_id = '<new run>'` and re-export); previous workbooks are copied to `data/processed/stats_model_24mo_backups/`.
- Validate before export: months 1-12 vs the latest prod run, `python -m scripts.preflight.check_forecast_spikes --run-id <id> --forecast-table test --policy warn --hold-file <scratch>` (never the prod hold file), and the h12->h13 step.
- First used 2026-10-28 (`RUN_20261028_PLAN24`): 264 products, Oct 2026 - Sep 2028, months 1-12 within 1% of the 10/5 prod run for 231/264 products.

## Notes
- Exogenous candidates include lagged Salesforce signals (`New_Opportunities`, `Open_Opportunities`, `Bookings`, `Median_Months_Since_Last_Activity`, `Open_Not_Modified_90_Days`, `Pct_Open_Not_Modified_90_Days`, `Early_to_Late_Ratio`); lag logic is explicitly defined in each script.
- Rolling-origin CV and holdout windows are configured at the top of the scripts; adjust there for different horizons or minimum history.
- Data files are ignored by Git; share them separately if collaborators need to reproduce runs.
 - Phase 1 scaffold tests can be run with:
```bash
python -m unittest discover -s tests -p "test_*.py"
```

## CI Gate

GitHub Actions CI is defined in `.github/workflows/ci.yml` and enforces:
- `ruff check .`
- `python -m unittest discover -s tests -p "test_*.py"` (includes parity tests)


