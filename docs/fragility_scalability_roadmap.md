# Fragility and Scalability Roadmap

Last updated: 2026-02-11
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
- [ ] Priority 1: Make data-source behavior explicit and fail-fast (remove silent fallback risk in production).
- [ ] Priority 2: Add a single orchestrator with strict stage contracts and one pinned `run_id`.
- [ ] Priority 3: Replace file/sheet coupling with typed input contracts and schema validation.
- [ ] Priority 4: Parallelize per-SKU model execution with controlled worker pools.
- [ ] Priority 5: Move internal handoff artifacts to Parquet/SQL; keep Excel as publish/debug output only.
- [ ] Priority 6: Decompose monolithic scripts into tested stage modules.
- [ ] Priority 7: Add runtime observability, performance budgets, and operational gates.

## Phase Breakdown

## Phase 1: Fail-Fast Data Source Policy
- Goal: prevent accidental mode drift and hidden SQL failures.
- Changes:
  - Add `--fallback-policy {never,manual,auto}` to forecast-stage scripts.
  - Default production mode to `never` (strict SQL or explicit Excel only).
  - Add a preflight validator that checks required SQL tables/files/sheets/columns before stage work starts.
  - Write a machine-readable preflight artifact: `outputs/<timestamp>_<stage>/preflight.json`.
- Acceptance:
  - [ ] `--data-source sql` and strict fallback policy fail immediately on missing SQL payload.
  - [ ] No implicit SQL->Excel continuation unless explicitly configured.
  - [ ] Every run includes preflight status and missing-dependency details.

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
  - [ ] One-command end-to-end run supported for full and subset runs.
  - [ ] Stage failures stop downstream stages.
  - [ ] Stage audit records are queryable by `run_id` and stage.

## Phase 3: Typed Input Contracts
- Goal: reduce fragility from hardcoded file/sheet assumptions.
- Changes:
  - Define canonical schema contracts per stage (required columns, types, key uniqueness, date normalization rules).
  - Validate at load-time using a schema framework (for example: Pandera).
  - Add `schema_version` to artifacts/tables for controlled evolution.
- Acceptance:
  - [ ] Missing/renamed sheets or columns fail with clear diagnostics.
  - [ ] Contracts are versioned and documented.
  - [ ] Contract validation runs in CI for representative fixtures.

## Phase 4: Parallel SKU Compute
- Goal: improve runtime scalability for larger SKU and history volumes.
- Changes:
  - Partition by `(Product, Division)` and execute model evaluations in parallel (process pool).
  - Add `--max-workers` with safe defaults and memory-aware limits.
  - Keep output writes serialized and deterministic.
- Acceptance:
  - [ ] Parallel mode produces equivalent outputs to single-process baseline (within tolerance).
  - [ ] Runtime improvement is measured and reported for medium and large SKU sets.
  - [ ] Failure in one worker is isolated and reported without corrupting run state.

## Phase 5: DB/Parquet Internal Handoffs
- Goal: reduce Excel-centric bottlenecks and brittle workbook dependencies.
- Changes:
  - Use SQL/Parquet as canonical internal handoff artifacts between stages.
  - Keep Excel output as optional publish/debug mode (`excel` or `both` write modes).
  - Align with `docs/db_direct_write_roadmap.md` write-mode and idempotency goals.
- Acceptance:
  - [ ] Stage-to-stage dependencies can run with zero Excel reads.
  - [ ] Excel outputs are reproducible from canonical DB/Parquet artifacts.
  - [ ] Internal load/write throughput improves vs workbook path.

## Phase 6: Script Decomposition and Test Hardening
- Goal: reduce change risk from large monolithic scripts.
- Changes:
  - Refactor each forecast-stage script into modules (`io`, `modeling`, `selection`, `writers`, `cli`).
  - Keep wrapper entry points stable under `scripts/`.
  - Add focused unit tests for model selection gates, SQL loaders, and fallback policy behavior.
- Acceptance:
  - [ ] Major forecast scripts no longer contain mixed IO/model/write concerns in one file.
  - [ ] Unit and integration coverage includes failure-path behavior.
  - [ ] Refactor does not change business outputs for baseline test cohorts.

## Phase 7: Observability and Operational Gates
- Goal: detect performance and quality regressions early.
- Changes:
  - Capture per-stage telemetry: runtime, SKU counts, skip reasons, model-family utilization, row counts.
  - Add operational thresholds: max skip rate, runtime budget, data freshness checks.
  - Surface health summary per run in JSON and dashboard-ready table.
- Acceptance:
  - [ ] Every run emits a structured health summary.
  - [ ] Gate breaches fail or warn based on environment policy.
  - [ ] Historical trend analysis is possible by month/run/stage.

## Implementation Notes
- This roadmap is intentionally aligned with `docs/db_direct_write_roadmap.md` and should be executed in parallel where dependencies overlap.
- Recommended immediate start sequence:
  1. Phase 1 (fail-fast policy + preflight)
  2. Phase 2 (orchestrator + pinned `run_id`)
  3. Phase 4 (parallel SKU compute)

