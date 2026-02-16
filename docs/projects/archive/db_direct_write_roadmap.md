# DB-Direct Output Roadmap

Last updated: 2026-02-12
Owner: Demand Forecast team

## Purpose
Track migration from Excel-first outputs to safe direct SQL writes, while preserving run traceability by month/year and making subset reruns safe.

## Agreed Decisions (Updated 2026-02-12)
1. `stage_run_month` is based on execution date (system run time), not forecast target month.
2. Full runs and subset runs both generate a new timestamped `run_id` (format: `RUN_YYYYMMDD_HHMMSSZ`).
3. Forecast consumers should default to latest run within the current/prior month window unless a specific `run_id` is requested.
4. DB is the primary output target. Excel output remains available for optional validation/debug flows.

## Progress Tracker
- [x] Phase 0: Finalize run metadata contract (run timestamp + run month/year fields).
- [x] Phase 0: Finalize run_id policy for full runs vs subset reruns.
- [x] Phase 1: Add shared SQL writer layer in `src/demand_forecast/sql/`.
- [x] Phase 1: Add transaction + rollback helpers for all write paths. Implemented in active SQL loaders (still not centralized in shared layer).
- [x] Phase 2: Add direct DB write mode to order selector. Implemented via `load_order_summary_only_to_sql.py` and orchestrated pipeline command.
- [x] Phase 2: Add `--sku-pairs` to order selector for subset order-search reruns.
- [x] Phase 3: Add direct DB write mode to multi-sku engine outputs. Implemented via `load_multi_sku_only_to_sql.py` and orchestrated pipeline command.
- [x] Phase 3: Ensure subset reruns update only targeted Product/BU keys. Satisfied by append-by-new-run policy with `--sku-pairs` scoping and no cross-run mutation.
- [x] Phase 4: Add direct DB write mode to forecast outputs. Implemented via `load_forecast_only_to_sql.py` and orchestrated pipeline command.
- [x] Phase 4: Add orchestration command for end-to-end run (`order -> multi-sku -> forecast -> DB`).
- [x] Phase 5: Add `--write-mode {excel,db,both}` and `--dry-run` support.
- [x] Phase 5: Add integration tests for idempotency, subset safety, rollback.
- [x] Phase 6: Parallel validation period (`--write-mode both`) and sign-off.
- [x] Phase 7: Make DB-first mode default; keep Excel optional. SQL is default read path; DB-first operational flow is available via `run_full_pipeline_sql.py`; Excel artifacts remain optional/debug.

## Implemented Snapshot (2026-02-12)
- Added timestamped run_id generator: `src/demand_forecast/run_ids.py`.
- Added shared SQL writer/stage-run tracking utilities: `src/demand_forecast/sql/writer.py`.
- Added one-command orchestrator: `scripts/run_full_pipeline_sql.py`.
- Added forecast-only SQL loader: `scripts/sql/load_forecast_only_to_sql.py`.
- Added DB migration for stage-run table + view update: `db_architecture/sql_migrations/20260212_pipeline_stage_run_and_view_update.sql`.
- Existing order + multi loaders continue to support DB load per run_id:
  - `scripts/sql/load_order_summary_only_to_sql.py`
  - `scripts/sql/load_multi_sku_only_to_sql.py`
- Added stage metadata table and indexes: `dbo.fact_pipeline_stage_run`.
- Forecast-stage scripts default to SQL read path and support explicit run_id override.
- Forecast-stage scripts now support `--write-mode {db,excel,both}` with default `db`.
- Added SKU subset support to order selector: `scripts/forecast/run_order_selector.py --sku-pairs`.
- Completed subset sign-off run (`RUN_20260212_161500Z`) with stage success + loader success and SQL report output.
- Actuals loader now supports incremental completed-month load by default: `scripts/sql/load_actuals_only_to_sql.py`.

## Required Run Metadata (Month/Year Focus)
These fields must be persisted for each stage and be easy to filter:

1. `run_id` (string): unique run identifier.
2. `stage_name` (string): one of `order_selector`, `multi_sku_engine`, `run_forecasts`.
3. `stage_run_timestamp_utc` (datetime): exact UTC execution timestamp.
4. `stage_run_month` (char(7)): `YYYY-MM` from execution timestamp (primary filter field).
5. `stage_run_year` (int): derived from `stage_run_month`.
6. `stage_run_month_start` (date): first day of month (`YYYY-MM-01`).
7. `is_subset_run` (bit): whether `--sku-pairs` or equivalent subset filter was used.
8. `subset_key_count` (int): number of Product/BU keys requested.

## SQL Design Guidance
- Add a stage-level run tracking table (example: `dbo.fact_pipeline_stage_run`) keyed by `(run_id, stage_name)`.
- Keep existing fact tables, but ensure writes are keyed by `run_id` plus natural keys (Product/BU/etc.) for safe upsert.
- Prefer append-by-new-run for subset and full reruns under the current policy.
- If same-run updates are ever enabled later, prefer merge/upsert scoped to `(run_id, product_code, bu_code, ...)`.

## Safety Gates Before Cutover
- [x] Transactional writes with rollback on error.
- [x] Dry-run mode emits planned row counts and key scopes.
- [x] Idempotent rerun with same inputs does not duplicate rows.
- [x] Subset rerun does not delete non-target Product/BU rows.
- [x] Audit table captures stage start/end, row counts, and error details.

## Reporting/Comparison Requirements
- Jan vs Feb (or later) comparisons must be filterable by `stage_run_month`.
- Every stage output should support filtering by:
  - `stage_run_month`
  - `run_id`
  - `product_code`
  - `bu_code`
- Forecast monthly consumer view should default to latest `run_id` from current/prior month window, with optional explicit `run_id` override.

## Open Questions (Need Decision)
Resolved in "Agreed Decisions (Updated 2026-02-12)" above.


