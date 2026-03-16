# Forecast Model Workflow v4 (Default Production Path)

> Derived document notice: This document is an operator-focused guide derived from `README.md`.
> Canonical assumptions, model logic, contracts, and operational guardrails are maintained in `README.md`.
> If this document and `README.md` differ, follow `README.md`.

## Scope
This is the default production workflow for v4 in DB-first mode.  
Core flow excludes legacy compile/reconcile reporting steps.

## Core Production Flow
1. Run the full pipeline:
```bash
python scripts/run_full_pipeline_sql.py
```
2. Input refresh runs first (fail-fast):
   - `scripts/ingest/refresh_essbase_inputs.py`
   - `scripts/ingest/build_actuals_bookings_from_raw.py --skip-refresh`
   - `scripts/sql/load_actuals_only_to_sql.py` (default mode `upsert_all`)
   - `scripts/sql/load_budget_only_to_sql.py`
   - `scripts/sql/load_shipments_only_to_sql.py`
   - `scripts/sql/load_forecasts_only_to_sql.py`
   - `scripts/sql/refresh_salesforce_pipeline_to_sql.py`
3. SQL row contracts validate refreshed inputs. If required tables are empty, pipeline stops before forecast stages.
4. Stage 1 runs `scripts/forecast/run_order_selector.py` with SQL-first inputs and writes stage artifacts under `outputs/`.
5. Stage 1 parquet handoff (`order_search_summary.parquet`) is loaded to SQL (`dbo.fact_order_search_summary`) for the current `run_id`.
6. Stage 2 runs `scripts/forecast/run_multi_sku_engine.py`, evaluates candidates, writes stage artifacts under `outputs/`, and emits parquet handoffs in `multi_sku_parquet/`.
7. Stage 2 parquet handoffs are loaded to SQL model/holdout tables for the same `run_id`.
8. Stage 3 runs `scripts/forecast/run_forecasts.py`, writes `forecast_library.parquet` and forecast artifacts under `outputs/`.
9. Stage 3 parquet handoff is loaded to SQL forecast tables for the same `run_id`.
10. Stage status is recorded in `dbo.fact_pipeline_stage_run` and pipeline health artifacts are written to `outputs/<RUN_ID>_pipeline_health/`.

## Operational Defaults
- `--data-source sql`
- `--fallback-policy never`
- `--write-mode db`

## Notes
- Canonical publish to `data/processed/` is optional and only occurs when `--write-mode excel` or `--write-mode both`.
- Use `--sku-pairs` for subset validation runs.
- Use `--run-id` to force an explicit run key; otherwise the pipeline generates `RUN_YYYYMMDD_HHMMSSZ`.
