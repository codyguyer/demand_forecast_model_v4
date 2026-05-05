# Forecast Pipeline Production Reliability and Capacity Hardening

Last updated: 2026-02-16
Owner: Demand Forecast team
Depends on: `docs/projects/archive/fragility_scalability_roadmap.md` (Phase 1 complete)

## Purpose
Extend the first-pass hardening work into production-grade reliability, higher throughput, lower operational effort, and safer recovery for monthly forecasting cycles.

## Current Assessment (After Phase 1 Completion)
- Fragility: improved, now moderate
  - Stage contracts, preflight, and observability are in place.
  - Remaining risk is mostly around environment drift, runtime regressions, and manual tuning overhead.
- Scalability: improved, now moderate-good
  - Parallelism and Parquet handoffs are working.
  - Remaining bottlenecks are pandas/Excel-heavy transforms, single-host execution limits, and growing SQL load windows.

## Prioritized Plan (Highest Impact First)
- [ ] Priority 8: Productionize operational gates with environment-specific thresholds.
- [ ] Priority 9: Add automated regression/parity harness for release sign-off.
- [ ] Priority 10: Expand performance engineering and capacity planning.
- [ ] Priority 11: Move pipeline health and run metadata into SQL analytics tables.
- [ ] Priority 12: Continue modular decomposition of modeling and IO internals.
- [ ] Priority 13: Improve failure recovery and resumable execution.

## Phase Breakdown

## Phase 8: Gate Calibration and Policy Hardening
- Goal: make gate behavior trusted and actionable in production.
- Changes:
  - Define default thresholds per environment (`dev`, `qa`, `prod`) for:
    - max skip rate
    - max stage runtime
    - minimum expected row counts
  - Add documented override policy and incident response actions.
  - Add gate reason codes in health output for easier triage.
- Acceptance:
  - [ ] Gate thresholds are defined and versioned by environment.
  - [ ] `--gate-policy fail` is validated in at least one full production-like run.
  - [ ] Gate failures produce deterministic, actionable diagnostics.

## Phase 9: Automated Release Regression Harness
- Goal: prevent silent quality regressions before deployment.
- Changes:
  - Add a release-candidate harness that runs:
    - subset pipeline E2E
    - output parity checks vs pinned baseline run
    - gate checks with strict policy
  - Produce one machine-readable sign-off artifact per candidate.
  - Add CI job for non-SQL unit/integration set and optional SQL integration job.
- Acceptance:
  - [ ] Every release candidate has a generated sign-off report.
  - [ ] Parity drift thresholds are codified and enforced.
  - [ ] Failed sign-off blocks release promotion.

## Phase 10: Performance and Capacity Engineering
- Goal: keep runtime predictable as SKU/history volume grows.
- Changes:
  - Add representative benchmark cohorts (small, medium, large, peak).
  - Track runtime by stage, memory usage, and SQL load timing.
  - Add tuning playbook for `--max-workers`, data partitioning, and loader batch sizes.
- Acceptance:
  - [ ] Benchmark suite runs on demand with archived results.
  - [ ] Capacity envelope is documented (safe SKU counts / runtime budgets).
  - [ ] Monthly runtime variance stays within defined tolerance.

## Phase 11: SQL-Native Health and Trend Reporting
- Goal: remove manual artifact inspection and support dashboarding.
- Changes:
  - Persist pipeline health summary rows to SQL (`fact_pipeline_health_stage` or equivalent).
  - Persist gate breach records to SQL (`fact_pipeline_gate_breach` or equivalent).
  - Add query/view layer for month-over-month trend analysis by stage.
- Acceptance:
  - [ ] Health and gate data is queryable by `run_id`, `stage`, and `stage_run_month`.
  - [ ] Dashboard-ready views exist for runtime/skip trend monitoring.
  - [ ] Historical trend analysis is available without parsing JSON artifacts.

## Phase 12: Deep Script Decomposition
- Goal: finish moving monolithic stage internals to maintainable modules.
- Changes:
  - Split forecasting internals into focused packages:
    - `io`
    - `feature_engineering`
    - `model_training`
    - `model_selection`
    - `forecast_generation`
    - `writers`
  - Establish stable internal interfaces with typed payloads.
  - Expand targeted tests around selection logic and failure-path fallbacks.
- Acceptance:
  - [ ] Core stage files become thin orchestration layers.
  - [ ] New modules have focused unit tests and coverage for error paths.
  - [ ] Business outputs remain parity-consistent on baseline cohorts.

## Phase 13: Resumability and Recovery
- Goal: reduce rerun cost and improve reliability after partial failures.
- Changes:
  - Add resumable orchestration (`--resume-from-stage`, `--resume-run-id`).
  - Validate required upstream artifacts before stage resume.
  - Add safe retry semantics for SQL loaders and stage execution wrappers.
- Acceptance:
  - [ ] Failed runs can resume from a chosen stage with validated contracts.
  - [ ] Resume flow does not duplicate or corrupt SQL rows.
  - [ ] Recovery runbooks are documented and operator-tested.

## Implementation Notes
- Align SQL health tables and views with `docs/projects/archive/db_direct_write_roadmap.md` conventions.
- Prefer additive changes to orchestration flags to preserve backward compatibility.
- Keep benchmark and sign-off artifacts in `outputs/<timestamp>_*` for traceability.

## Recommended Immediate Start Sequence
1. Phase 8 (gate calibration + policy hardening)
2. Phase 9 (automated release regression harness)
3. Phase 11 (SQL-native health trend reporting)
4. Phase 13 (resumability and recovery)
5. Phase 10 and 12 in parallel (performance + deeper decomposition)
