# Migration Backlog

This checklist tracks the incremental migration into `scripts/` and shared modules under `src/demand_forecast/`.
This backlog is archived and retained for implementation history.
For current forward roadmap work, see:
- `docs/projects/active/fragility_scalability_roadmap_phase2.md`
- `Mission_Control/02_Projects/Dossiers/Active/Current/forecast_model_improvements.md`

## Completed
- Phase 1 scaffold:
  - `src/`, `scripts/`, `tests/`, `config/` structure in place.
  - Script wrappers added in `scripts/`.
- Phase 2 step 1:
  - Shared `data_prep` module created: `src/demand_forecast/data_prep.py`.
  - `run_order_selector.py` and `run_multi_sku_engine.py` now import shared data prep helpers.
  - Added parity tests in `tests/test_data_prep_parity.py`.
- Phase 2 step 2:
  - Shared `metrics` module created: `src/demand_forecast/metrics.py`.
  - `run_order_selector.py` and `run_multi_sku_engine.py` now import shared metric helpers.
  - Added parity tests in `tests/test_metrics_parity.py`.
- Phase 2 step 3:
  - Shared exogenous helper module created: `src/demand_forecast/exog.py`.
  - `run_forecasts.py` now imports shared exogenous prep helpers (with compatibility wrapper for pipeline source inputs).
  - `run_multi_sku_engine.py` now imports shared exogenous prep helpers; duplicate local exog helper blocks removed.
  - Added parity tests in `tests/test_exog_parity.py`.
  - Added wiring coverage in `tests/test_multi_exog_wiring.py`.
- Phase 2 step 4:
  - `run_forecasts.py` summary loading/merge now delegates to shared `data_prep` helpers.
  - Added wiring/parity coverage in `tests/test_forecasts_data_prep_wiring.py`.
- Phase 3 step 1:
  - Core scripts now separate runtime artifacts from source paths:
    - run artifacts written to `outputs/<timestamp>_<script>/`
    - canonical handoff artifacts published to `data/processed/`
  - Implemented shared runtime path utilities in `src/demand_forecast/runtime_paths.py`.
  - Added runtime path tests in `tests/test_runtime_paths.py`.
- Phase 3 step 2:
  - SQL-side scripts aligned to runtime artifact policy:
    - `load_to_sql_server.py`
    - `reconcile_compiled_forecast.py`
    - `compile_stats_model_forecasts.py`
    - `freeze_baseline_run.py`
- Phase 4 step 1:
  - Introduced typed layered config in `src/demand_forecast/config.py`:
    - base + environment YAML merge
    - env var overrides
    - `.local/sql_connection.json` local SQL overrides
  - Wired SQL-related scripts to shared config defaults.
  - Added config layering tests in `tests/test_config_layering.py`.
- Phase 5 step 1:
  - Ran end-to-end subset validation (2 SKU pairs) across:
    - `run_order_selector.py`
    - `run_multi_sku_engine.py`
    - `run_forecasts.py`
    - `compile_stats_model_forecasts.py`
    - `freeze_baseline_run.py`
    - `load_to_sql_server.py --dry-run`
    - `refresh_salesforce_pipeline_to_sql.py --dry-run`
- Phase 5 step 2:
  - Enforced root artifact cleanup by moving generated forecast artifacts to `data/processed/`.
  - Added policy test `tests/test_root_artifact_policy.py` to prevent root regression.
- Phase 5 step 3:
  - Added CI gate at `.github/workflows/ci.yml`:
    - `ruff check .`
    - `python -m unittest discover -s tests -p "test_*.py"`
- Phase 6 step 1:
  - Moved SQL implementations into `scripts/sql/`.
  - Converted root SQL files to backward-compatible shims.
- Phase 6 step 2:
  - Consolidated runtime data folders:
    - Salesforce raw snapshots moved to `data/raw/salesforce/`
    - Salesforce monthly summary moved to `data/interim/salesforce/`
    - Essbase raw files moved to `data/raw/essbase/`
    - Legacy `data_storage/` artifacts moved under `docs/archive/data_storage_legacy/`
    - Parity outputs moved to `outputs/parity_tests/`
- Phase 7:
  - Removed root Python script entrypoints after wrapper/module migration.
  - Forecast + SQL implementations are fully housed under `scripts/`.
- Phase 8:
  - Retired remaining root wrapper shims (`scripts/run_*.py`, SQL utility shims, and ingest shim).
  - Updated orchestration/docs to use canonical script paths under `scripts/forecast/`, `scripts/sql/`, and `scripts/ingest/`.

## Next (recommended order)
1. Add script-level parity tests for:
   - `run_order_selector.py` key helper outputs
   - `run_multi_sku_engine.py` candidate/prep intermediate frames
2. Extend typed config usage into forecasting scripts (`run_order_selector.py`, `run_multi_sku_engine.py`, `run_forecasts.py`) and remove top-level duplicated constants.
3. Add optional type-check stage (mypy or pyright) after baseline lint/test signal stays green.

## Guardrails
- Keep canonical entrypoints under `scripts/forecast/`, `scripts/sql/`, and `scripts/ingest/` stable.
- Require parity test coverage for each helper move.
- Prefer behavior-preserving refactors before redesign.

