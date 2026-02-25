# SQL-First Forecast Runbook

> Derived document notice: This document is an operator-focused guide derived from `README.md`.
> Canonical assumptions, model logic, contracts, and operational guardrails are maintained in `README.md`.
> If this document and `README.md` differ, follow `README.md`.

This runbook is for running the forecasting pipeline in SQL mode by default, with optional Excel fallback when explicitly requested.
For day-to-day production operation, use the shorter checklist in `docs/reference/production_sop.md`.

## Prerequisites
- SQL connection is set in `.local/sql_connection.json` (git-ignored).
- Required SQL tables are loaded for the target run.

## Data Source Modes
- `sql` (default): SQL only, fail fast if required SQL payload is missing.
- `auto`: try SQL first; implicit Excel fallback only when `--fallback-policy auto`.
- `excel`: Excel only.
- `--fallback-policy {never,manual,auto}` (default `never`):
  - `never`: no implicit fallback; fail-fast on SQL load errors.
  - `manual`: same fail-fast behavior, with explicit operator intent to rerun in Excel mode.
  - `auto`: allow SQL->Excel continuation only with `--data-source auto`.

## Write Modes
- `db` (default): write run artifacts to `outputs/` and skip canonical publish to `data/processed/`.
- `excel`: publish canonical artifacts to `data/processed/`.
- `both`: do both.

## Recommended Execution (Default Strict SQL)
Preferred (single command):
```bash
python scripts/run_full_pipeline_sql.py
```

With operational gates:
```bash
python scripts/run_full_pipeline_sql.py --gate-policy fail --max-skip-rate 0.20 --max-stage-runtime-seconds 1800
```

Manual staged execution:
1. Run order selector:
```bash
python -m scripts.forecast.run_order_selector --write-mode db --max-workers 4
```
2. Run multi-sku engine:
```bash
python -m scripts.forecast.run_multi_sku_engine --model-run-id "<RUN_ID>" --write-mode db --max-workers 4
```
3. Run forecasts:
```bash
python -m scripts.forecast.run_forecasts --model-run-id "<RUN_ID>" --write-mode db --max-workers 4
```

Notes:
- `--model-run-id` is strongly recommended for multi-sku + forecasts so all SQL reads are pinned to one known run.
- Pipeline run ids use timestamped format `RUN_YYYYMMDD_HHMMSSZ`.
- Stage status/audit rows are tracked in `dbo.fact_pipeline_stage_run`.
- Pipeline health artifacts are emitted to `outputs/<RUN_ID>_pipeline_health/`:
  - `health_summary.json`
  - `health_stage_table.csv`
- Internal stage handoffs are now Parquet-first in `run_full_pipeline_sql.py`:
  - `order_search_summary.parquet`
  - `multi_sku_parquet/*.parquet`
  - `forecast_library.parquet`
  Excel remains available for publish/debug outputs.

## Rebuild Canonical Excel From Parquet
Use this when publish/debug workbooks need to be regenerated from canonical parquet handoffs:
```bash
python -m scripts.sql.rebuild_stage_excels_from_parquet
```

## Handoff Throughput Benchmark
Compare loader dry-run throughput between parquet and workbook handoffs:
```bash
python -m scripts.phase5_handoff_benchmark
```
The benchmark writes `outputs/<timestamp>_phase5_handoff_benchmark/phase5_handoff_benchmark_summary.json`.

## Auto Fallback Mode (Troubleshooting)
Use when you want SQL-first behavior but tolerate fallback to Excel:
```bash
python -m scripts.forecast.run_order_selector --data-source auto --fallback-policy auto
python -m scripts.forecast.run_multi_sku_engine --data-source auto --fallback-policy auto --model-run-id "<RUN_ID>"
python -m scripts.forecast.run_forecasts --data-source auto --fallback-policy auto --model-run-id "<RUN_ID>"
```

## Verification Steps
1. Input parity check for forecast stage:
```bash
python -m scripts.sql.run_forecasts_input_parity_test --run-id "<RUN_ID>" --sku-pairs "204:D100,224:D100"
```
2. Output parity check:
- Run `run_forecasts.py` once with `--data-source excel` and once with `--data-source sql`.
- Compare `stats_model_forecasts_*.xlsx` outputs using the parity utilities under `data/processed/parity_tests/`.

Acceptance guidance:
- No key mismatches (same SKU/BU/month/model keys).
- Small numeric drift is acceptable if absolute errors are low and business decisions are unchanged.

## Blend Horizon Resilience (2026-02-16 update)
- `run_forecasts.py` blend generation now re-normalizes horizon weights across families that have finite forecasts.
- A blend month is emitted whenever at least one family has a usable forecast for that horizon.
- This prevents single-family failures (for example ML at one horizon) from dropping blend months that can later appear as `0` in downstream tools.

## Rollback
- Force Excel path immediately with `--data-source excel`.
- Keep SQL load scripts unchanged; rerun parity after SQL refresh.
