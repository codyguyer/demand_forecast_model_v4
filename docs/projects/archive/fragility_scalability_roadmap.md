# Fragility and Scalability Roadmap

Last updated: 2026-02-16
Owner: Demand Forecast team

## Purpose
Reduce operational fragility and improve compute/data scalability for the v4 forecasting pipeline, with highest-impact items first.

## Current Assessment
- Fragility: moderate-high
  - Strong validation coverage exists (parity/reconcile checks), but runtime behavior is sensitive to file names, sheet names, manual stage sequencing, and SQL-to-Excel fallback behavior in `--data-source auto`.
  - Large monolithic forecast scripts increase regression risk and change complexity.
- Scalability: moderate
  - SQL + `run_id` improves traceability and downstream scale.
  - Core model compute remains single-process, SKU-loop, and Excel/pandas-centric, which will bottleneck with larger SKU volume and deeper history.

## Prioritized Plan (Highest Impact First)
- [x] Priority 1: Make data-source behavior explicit and fail-fast (remove silent fallback risk in production).
- [x] Priority 2: Add a single orchestrator with strict stage contracts and one pinned `run_id`.
- [x] Priority 3: Replace file/sheet coupling with typed input contracts and schema validation.
- [x] Priority 4: Parallelize per-SKU model execution with controlled worker pools.
- [x] Priority 5: Move internal handoff artifacts to Parquet/SQL; keep Excel as publish/debug output only.
- [x] Priority 6: Decompose monolithic scripts into tested stage modules.
- [x] Priority 7: Add runtime observability, performance budgets, and operational gates.

## Phase Breakdown

## Phase 1: Fail-Fast Data Source Policy
- Goal: prevent accidental mode drift and hidden SQL failures.
- Changes:
  - Add `--fallback-policy {never,manual,auto}` to forecast-stage scripts.
  - Default production mode to `never` (strict SQL or explicit Excel only).
  - Add a preflight validator that checks required SQL tables/files/sheets/columns before stage work starts.
  - Write a machine-readable preflight artifact: `outputs/<timestamp>_<stage>/preflight.json`.
- Acceptance:
  - [x] `--data-source sql` and strict fallback policy fail immediately on missing SQL payload.
  - [x] No implicit SQL->Excel continuation unless explicitly configured.
  - [x] Every run includes preflight status and missing-dependency details.

## Phase 2: Orchestration and Stage Contracts
- Goal: eliminate manual artifact sequencing and `run_id` mismatches.
- Changes:
  - Add `scripts/run_pipeline.py` to orchestrate:
    - `run_order_selector`
    - `run_multi_sku_engine`
    - `run_forecasts`
  - Create one `run_id` at pipeline start and pass it across all stages.
  - Enforce stage input/output contracts between stage boundaries.
  - Persist stage run state (start/end/status/row counts/error text) in a stage-run audit table.
- Acceptance:
  - [x] One-command end-to-end run supported for full and subset runs.
  - [x] Stage failures stop downstream stages.
  - [x] Stage audit records are queryable by `run_id` and stage.

## Phase 3: Typed Input Contracts
- Goal: reduce fragility from hardcoded file/sheet assumptions.
- Changes:
  - Define canonical schema contracts per stage (required columns, types, key uniqueness, date normalization rules).
  - Validate at load-time using a schema framework (for example: Pandera).
  - Add `schema_version` to artifacts/tables for controlled evolution.
- Acceptance:
  - [x] Missing/renamed sheets or columns fail with clear diagnostics.
  - [x] Contracts are versioned and documented.
  - [x] Contract validation runs in CI for representative fixtures.

## Phase 4: Parallel SKU Compute
- Goal: improve runtime scalability for larger SKU and history volumes.
- Changes:
  - Partition by `(Product, Division)` and execute model evaluations in parallel (process pool).
  - Add `--max-workers` with safe defaults and memory-aware limits.
  - Keep output writes serialized and deterministic.
- Implementation progress (in-flight):
  - [x] `run_order_selector` now supports process-pool SKU parallelism with `--max-workers`, worker-failure isolation, and deterministic output ordering.
  - [x] `run_multi_sku_engine` now supports process-pool parallel SARIMAX candidate evaluation with `--max-workers` and worker-failure isolation (full per-SKU loop parallelization still pending).
  - [x] `run_forecasts` now supports process-pool SKU forecast-generation tasks with `--max-workers`, worker-failure isolation, and deterministic merge ordering.
- Benchmark/parity session (completed 2026-02-13):
  - Artifact: `outputs/20260213T180136Z_phase4_parallel_benchmark/phase4_parallel_benchmark_summary.json`
  - `run_forecasts` medium cohort (30 SKU pairs): 261.28s single-worker vs 235.69s with 4 workers (`1.11x` speedup), parity exact within tolerance (`0` key mismatches, `0` float mismatches over `1e-6`).
  - `run_forecasts` large cohort (90 SKU pairs): 392.36s single-worker vs 207.57s with 4 workers (`1.89x` speedup), parity exact within tolerance (`0` key mismatches, `0` float mismatches over `1e-6`).
- Acceptance:
  - [x] Parallel mode produces equivalent outputs to single-process baseline (within tolerance).
  - [x] Runtime improvement is measured and reported for medium and large SKU sets.
  - [x] Failure in one worker is isolated and reported without corrupting run state.

## Phase 5: DB/Parquet Internal Handoffs
- Goal: reduce Excel-centric bottlenecks and brittle workbook dependencies.
- Changes:
  - Use SQL/Parquet as canonical internal handoff artifacts between stages.
  - Keep Excel output as optional publish/debug mode (`excel` or `both` write modes).
  - Align with `docs/projects/archive/db_direct_write_roadmap.md` write-mode and idempotency goals.
- Implementation progress (in-flight):
  - [x] Forecast stages now emit Parquet handoff artifacts in run directories:
    - `run_order_selector`: `order_search_summary.parquet`
    - `run_multi_sku_engine`: `multi_sku_parquet/*.parquet` + `manifest.json`
    - `run_forecasts`: `forecast_library.parquet`
  - [x] SQL loaders now support Parquet inputs:
    - `scripts.sql.load_order_summary_only_to_sql --order-parquet-file`
    - `scripts.sql.load_multi_sku_only_to_sql --multi-parquet-dir`
    - `scripts.sql.load_forecast_only_to_sql --forecast-parquet-file`
  - [x] Orchestrator now passes Parquet handoff paths between stages in `scripts/run_full_pipeline_sql.py`.
  - [x] Dry-run validation completed on 2-SKU subset with Parquet-only loader inputs:
    - `outputs/20260213T182655Z_run_order_selector/order_search_summary.parquet`
    - `outputs/20260213T182820Z_run_multi_sku_engine/multi_sku_parquet/`
    - `outputs/20260213T183033Z_run_forecasts/forecast_library.parquet`
  - [x] Added deterministic Excel regeneration from canonical parquet handoffs:
    - `python -m scripts.sql.rebuild_stage_excels_from_parquet`
    - Rebuilt outputs validated in `data/processed/` (2026-02-16).
  - [x] Added throughput benchmark for parquet-vs-workbook loader dry-runs:
    - `python -m scripts.phase5_handoff_benchmark`
    - Artifact: `outputs/20260216T190142Z_phase5_handoff_benchmark/phase5_handoff_benchmark_summary.json`
- Acceptance:
- [x] Stage-to-stage dependencies can run with zero Excel reads.
- [x] Excel outputs are reproducible from canonical DB/Parquet artifacts.
- [x] Internal load/write throughput improves vs workbook path.

## Phase 6: Script Decomposition and Test Hardening
- Goal: reduce change risk from large monolithic scripts.
- Changes:
  - Refactor each forecast-stage script into modules (`io`, `modeling`, `selection`, `writers`, `cli`).
  - Keep canonical entry points stable under `scripts/forecast/` and `scripts/sql/`.
  - Add focused unit tests for model selection gates, SQL loaders, and fallback policy behavior.
- Implementation progress:
  - [x] Shared stage writer module added: `src/demand_forecast/stage_outputs.py`.
  - [x] Forecast-stage scripts now delegate workbook writes to shared writer helpers:
    - `scripts/forecast/run_order_selector.py`
    - `scripts/forecast/run_multi_sku_engine.py`
    - `scripts/forecast/run_forecasts.py`
  - [x] Added focused tests for refactor and failure-path behavior:
    - `tests/test_stage_outputs.py`
    - `tests/test_observability.py`
    - `tests/test_forecast_loader_input_precedence.py`
- Recent fragility fixes (2026-02-16):
  - [x] `run_forecasts` pipeline-ML path now includes local `baseline_forecast_for_snapshot` helper wiring, preventing runtime `NameError` failures in forecast stage.
  - [x] Blended forecast horizon logic now re-normalizes weights across available families so a single-family NaN does not drop the month from blended output.
- Acceptance:
- [x] Major forecast scripts no longer contain mixed IO/model/write concerns in one file.
- [x] Unit and integration coverage includes failure-path behavior.
- [x] Refactor does not change business outputs for baseline test cohorts.

## Phase 7: Observability and Operational Gates
- Goal: detect performance and quality regressions early.
- Changes:
  - Capture per-stage telemetry: runtime, SKU counts, skip reasons, model-family utilization, row counts.
  - Add operational thresholds: max skip rate, runtime budget, data freshness checks.
  - Surface health summary per run in JSON and dashboard-ready table.
- Implementation progress:
  - [x] Added per-stage telemetry artifacts for all forecast stages:
    - `outputs/<timestamp>_run_order_selector/stage_metrics.json`
    - `outputs/<timestamp>_run_multi_sku_engine/stage_metrics.json`
    - `outputs/<timestamp>_run_forecasts/stage_metrics.json`
  - [x] Added pipeline health aggregation + dashboard-ready table in orchestrator:
    - `scripts/run_full_pipeline_sql.py` now emits
      - `outputs/<RUN_ID>_pipeline_health/health_summary.json`
      - `outputs/<RUN_ID>_pipeline_health/health_stage_table.csv`
  - [x] Added gate policy and thresholds to orchestrator:
    - `--gate-policy {off,warn,fail}`
    - `--max-skip-rate`
    - `--max-stage-runtime-seconds`
- Acceptance:
- [x] Every run emits a structured health summary.
- [x] Gate breaches fail or warn based on environment policy.
- [x] Historical trend analysis is possible by month/run/stage.

## Implementation Notes
- This roadmap is intentionally aligned with `docs/projects/archive/db_direct_write_roadmap.md` and should be executed in parallel where dependencies overlap.
- Recommended immediate start sequence:
  1. Phase 1 (fail-fast policy + preflight)
  2. Phase 2 (orchestrator + pinned `run_id`)
  3. Phase 4 (parallel SKU compute)

