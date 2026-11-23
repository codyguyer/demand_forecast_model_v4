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
- `input_catalog_sync` (`scripts.sql.sync_product_catalog_to_sql`, since 2026-10-22) publishes `data/raw/product_catalog_master.xlsx` to `dim_product_bu_attributes`, the official catalog IT's Essbase -> ODS job reads. Scoped: updates changed fields, inserts new pairs, never deletes; keeps applied scheduled archives archived and the 9 marketing-only `sku_list` aliases in `config/catalog_sync.yaml`. Only a `--forecast-target-table prod` run writes (`--apply`), and only from the checkout named in that config; a test-target run prints the plan. A change that is due but unapplied, or more than 25 changes / under 90% key overlap, refuses and stops the run (`--allow-large` overrides the size brake only). Skip with `--skip-catalog-sync` (also skipped by `--skip-input-refresh`); `/v4-inputs` runs it as stage `catalog_sync`. The old truncate-reload `load_product_catalog_bu_to_sql.py` was deleted in 2026-11 (ADO #210920)
- Input loads follow (`input_refresh_actuals` .. `input_refresh_salesforce`), then `input_coverage_sql` (`--phase post_load`) confirms every active `dim_product` pair landed in the fact tables
- Both coverage stages obey `--coverage-policy warn|fail` (default `warn`: `[GATE] essbase_coverage ...` lines, run continues; `fail`: stop before any SQL load). **Exception (2026-10-05):** `member_present` on the actuals and bookings grids carries `hard_fail_missing_share: 0.5` -- if half or more of the roster has no grid member (a shifted/broken grid, as on 2026-10-01), it is a hard fail that `warn` and the allowlist cannot soften, and the run stops before any SQL load. The combined-actuals builder also refuses to write when a grid sheet has no member rows, a blank product column or no parseable month, and missing Bookings load as NULL, not 0. Artifacts: `outputs/<run_id>_input_coverage_screen/remediation.md`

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

8. Upload-view export + Stats_Model_Forecast.xlsx publish (`export_forecast_upload_csv`, prod-target runs only)
- Dumps `dbo.vw_forecast_upload_monthly` (current + prior versions, all BUs) to the stable-named `data/processed/forecast_upload_monthly.csv`
- Rewrites `Stats_Model_Forecast.xlsx` in place -- the workbook every S&OP planning file links to (`[Stats_Model_Forecast.xlsx]Forecast_Data!$A:$A` / `$H:$H` ...). Path comes from the git-ignored `.local/forecast_publish.json` (`stats_model_forecast_xlsx`; template `config/forecast_publish.example.json`); when it is absent the workbook publish is skipped with a notice and only the CSV is written; a loud `[WARN]` fires when the path's year folder is not the current year (January rollover)
- Layout contract: sheet `Forecast_Data`, Excel Table `vw_forecast_upload_monthly`, header row 1, the first 32 columns in the fixed `PLANNING_LINK_COLUMNS` order (the planning files address it by column letter); newer view columns are appended after AF. Column drift fails the stage before anything is overwritten
- Atomic: tmp file + replace, one rolling backup at `data/processed/Stats_Model_Forecast.prev.xlsx`; a workbook Excel holds open fails the stage after 3 retries ("close it in Excel and re-run"). Forecast rows are already loaded by then, so the remedy is the standalone re-run: `python -m scripts.sql.export_forecast_upload_csv`
- Flags: `--skip-upload-csv-export` (neither file), `--skip-xlsx-publish` (CSV only), `--publish-xlsx PATH` (one-off destination). Test-target runs never reach this stage
- Refreshing the planning workbooks themselves (Edit Links > Update Values) stays a manual step

9. Pipeline observability and run health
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
- `--coverage-policy warn` (Essbase coverage screens report but do not block, except the actuals/bookings `hard_fail_missing_share` hard fail; flip to `fail` once the known grid gaps are remediated -- see `config/essbase_coverage.yaml`)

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
