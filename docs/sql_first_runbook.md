# SQL-First Forecast Runbook

This runbook is for running the forecasting pipeline in SQL mode by default, with optional Excel fallback when explicitly requested.
For day-to-day production operation, use the shorter checklist in `docs/production_sop.md`.

## Prerequisites
- SQL connection is set in `.local/sql_connection.json` (git-ignored).
- Required SQL tables are loaded for the target run.

## Data Source Modes
- `sql` (default): SQL only, fail fast if required SQL payload is missing.
- `auto`: try SQL first, then fallback to Excel on SQL load failure.
- `excel`: Excel only.

## Write Modes
- `db` (default): write run artifacts to `outputs/` and skip canonical publish to `data/processed/`.
- `excel`: publish canonical artifacts to `data/processed/`.
- `both`: do both.

## Recommended Execution (Default Strict SQL)
Preferred (single command):
```bash
python scripts/run_full_pipeline_sql.py
```

Manual staged execution:
1. Run order selector:
```bash
python scripts/run_order_selector.py --write-mode db
```
2. Run multi-sku engine:
```bash
python scripts/run_multi_sku_engine.py --model-run-id "<RUN_ID>" --write-mode db
```
3. Run forecasts:
```bash
python scripts/run_forecasts.py --model-run-id "<RUN_ID>" --write-mode db
```

Notes:
- `--model-run-id` is strongly recommended for multi-sku + forecasts so all SQL reads are pinned to one known run.
- Pipeline run ids use timestamped format `RUN_YYYYMMDD_HHMMSSZ`.
- Stage status/audit rows are tracked in `dbo.fact_pipeline_stage_run`.

## Auto Fallback Mode (Troubleshooting)
Use when you want SQL-first behavior but tolerate fallback to Excel:
```bash
python scripts/run_order_selector.py --data-source auto
python scripts/run_multi_sku_engine.py --data-source auto --model-run-id "<RUN_ID>"
python scripts/run_forecasts.py --data-source auto --model-run-id "<RUN_ID>"
```

## Verification Steps
1. Input parity check for forecast stage:
```bash
python scripts/run_forecasts_input_parity_test.py --run-id "<RUN_ID>" --sku-pairs "204:D100,224:D100"
```
2. Output parity check:
- Run `run_forecasts.py` once with `--data-source excel` and once with `--data-source sql`.
- Compare `stats_model_forecasts_*.xlsx` outputs using the parity utilities under `data/processed/parity_tests/`.

Acceptance guidance:
- No key mismatches (same SKU/BU/month/model keys).
- Small numeric drift is acceptable if absolute errors are low and business decisions are unchanged.

## Rollback
- Force Excel path immediately with `--data-source excel`.
- Keep SQL load scripts unchanged; rerun parity after SQL refresh.
