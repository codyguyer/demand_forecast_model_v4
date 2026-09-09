# Forecast Model Workflow v4 (Default Production, DB-First)

## When To Read This

Read this first for any work inside the v4 forecast repo. Treat it as the main traffic sign for the default production flow, core run logic, and where to go next.

## Where You Are

- DB-first production workflow for the v4 forecast pipeline
- Single-run lineage across order selection, model evaluation, forecast generation, and SQL loads

## Which Road To Take

- Forecast accuracy, model routing, feature quality, validation design, or architecture review:
  - Next read `skills/forecast-architecture-review/SKILL.md`
- Stage behavior, run commands, SQL loaders, run lineage, or contract checks:
  - Next inspect `scripts/run_full_pipeline_sql.py`, `scripts/forecast/`, `scripts/sql/`, and the repo `AGENTS.md`
- Active implementation planning or rollout context:
  - Next read `docs/projects/active/`
- Reference guidance and operating notes:
  - Next read `docs/reference/`
- Automated planning sheet (Excel generate/refresh) work:
  - Move to `Demand Planning Projects/Automated Planning Sheets/` and read its `README.md`
- Forecast webapp (FastAPI): permanently paused, archived at `Demand Planning Projects/Archive/Webapp Planning Sheets/` — reference only

## Purpose

This document defines the default production workflow for the v4 forecast pipeline. The goal is to produce a single, lineage-safe `run_id` across order selection, model selection, and forecast generation, then load each stage to SQL.

## Scope

- In scope: DB-first production path using `scripts/run_full_pipeline_sql.py`
- Out of scope: legacy compile and reconcile reporting flow as part of the core production run

## What Is Authoritative

- Runtime behavior: implementation code
- Default production run flow: this document plus `scripts/run_full_pipeline_sql.py`
- Repo routing and task boundaries: `AGENTS.md`
- Active project plans: `docs/projects/active/`

## Primary Command

```bash
python scripts/run_full_pipeline_sql.py
```

## What Each Step Accomplishes

1. Pipeline bootstrap plus run identity
- Creates or accepts a canonical run key: `RUN_YYYYMMDD_HHMMSSZ`
- Establishes one run context so all stage outputs can be traced end-to-end

1b. Input refresh + Essbase coverage screens (before stage 1)
- `input_refresh_essbase` refreshes the five Smart View grids (`scripts/ingest/refresh_essbase_inputs`, driver `--verify`: an empty retrieve is re-refreshed once, then fails without saving)
- `input_coverage_screen` (`scripts.preflight.check_essbase_coverage --phase pre_load`) diffs the active product catalog against every grid: missing members, incomplete fiscal years, an empty last complete month (silent no-op), duplicate member rows, unmapped members with value. The member list inside a grid is frozen in the workbook, so this is the only place a catalog product that was never typed into the grid becomes visible -- downstream it would simply produce no forecast
- Input loads follow (`input_refresh_actuals` .. `input_refresh_salesforce`), then `input_coverage_sql` (`--phase post_load`) confirms every active `dim_product` pair landed in the fact tables
- Both coverage stages obey `--coverage-policy warn|fail` (default `warn`: `[GATE] essbase_coverage ...` lines, run continues; `fail`: stop before any SQL load). Artifacts: `outputs/<run_id>_input_coverage_screen/remediation.md`

2. Stage 1: order selection (`run_order_selector`)
- Reads actuals and Salesforce summary inputs, SQL-first by default
- Searches SARIMA and SARIMAX orders by SKU and BU
- Writes stage artifacts under `outputs/<timestamp>_run_order_selector/`
- Produces `order_search_summary.parquet` for downstream loading

3. Stage 1 SQL load (`load_order_summary_only_to_sql`)
- Loads stage-1 parquet into `dbo.fact_order_search_summary` for the same `run_id`
- Enforces a minimal stage contract so expected rows exist for the run

4. Stage 2: model evaluation (`run_multi_sku_engine`)
- Evaluates candidate models per SKU and BU using selected orders
- Applies selection logic and quality gating to pick recommended models
- Writes run artifacts under `outputs/<timestamp>_run_multi_sku_engine/`
- Produces parquet handoff outputs in `multi_sku_parquet/`

5. Stage 2 SQL load (`load_multi_sku_only_to_sql`)
- Loads stage-2 parquet artifacts into SQL fact tables for the same `run_id`
- Validates required output presence such as model summary and holdout coverage

6. Stage 3: forecast generation (`run_forecasts`)
- Uses prior-stage outputs for the same `run_id` to generate forecast variants
- Emits final forecast parquet `forecast_library.parquet` plus run artifacts under `outputs/<timestamp>_run_forecasts/`

7. Stage 3 SQL load (`load_forecast_only_to_sql`)
- Loads `forecast_library.parquet` into forecast fact tables for the same `run_id`
- Confirms run-level forecast rows exist after load

8. Pipeline observability and run health
- Writes stage status rows to `dbo.fact_pipeline_stage_run`
- Builds pipeline health outputs under `outputs/<RUN_ID>_pipeline_health/`

## Core Logic And Constraints

- Single run lineage:
  - All three stages and loaders must use the same `run_id`
  - Prevents mixed-run contamination across order, model, and forecast tables
- Data-source policy:
  - Default is strict SQL with `--data-source sql`
  - Default fallback policy is `--fallback-policy never`
- Write-mode policy:
  - Default is `--write-mode db`
  - Use `excel` or `both` only when publish or debug artifacts are explicitly required
- Contract checks between stages:
  - After each load, the pipeline verifies minimum row contracts for that stage and run
  - Contract failure stops progression to avoid propagating bad state
- Operational gates:
  - Skip-rate and stage-runtime thresholds can be evaluated in warn or fail mode
- Subset validation support:
  - `--sku-pairs` limits scope for test and canary runs while preserving run lineage behavior
- Parallel execution support:
  - Forecast stages support `--max-workers`

## Default Production Settings

- `--data-source sql`
- `--fallback-policy never`
- `--write-mode db`
- `--coverage-policy warn` (Essbase coverage screens report but do not block; flip to `fail` once the known grid gaps are remediated -- see `config/essbase_coverage.yaml`)

## Optional Operational Checks

- Essbase coverage pre-screen on demand (read-only; no Excel):

```bash
python -m scripts.preflight.check_essbase_coverage                       # five v4 grids vs product catalog
python -m scripts.preflight.check_essbase_coverage --phase post_load --snapshot-month 2026-09
```

- Verify stage status in SQL:

```sql
SELECT run_id, stage_name, stage_status, stage_finished_at_utc
FROM dbo.fact_pipeline_stage_run
WHERE run_id = '<RUN_ID>'
ORDER BY stage_name;
```

- Verify core row counts:

```sql
SELECT 'order' AS t, COUNT(*) AS c FROM dbo.fact_order_search_summary WHERE run_id='<RUN_ID>'
UNION ALL
SELECT 'model_summary', COUNT(*) FROM dbo.fact_model_summary WHERE run_id='<RUN_ID>'
UNION ALL
SELECT 'recommended', COUNT(*) FROM dbo.fact_recommended_model_summary WHERE run_id='<RUN_ID>'
UNION ALL
SELECT 'forecast', COUNT(*) FROM dbo.fact_forecast_monthly WHERE run_id='<RUN_ID>';
```

## Maintenance Rule

If stage names, commands, run flow, loader behavior, authoritative docs, or repo paths change in a way that makes this file stale, update this document in the same workstream or explicitly flag the stale guidance before finishing.
