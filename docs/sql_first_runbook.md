# SQL-First Forecast Runbook

This runbook is for running the forecasting pipeline with SQL as the primary data source while keeping Excel fallback safety.

## Prerequisites
- SQL connection is set in `.local/sql_connection.json` (git-ignored).
- Required SQL tables are loaded for the target run.
- Raw files that are still file-based remain in place (product catalog, pipeline snapshots, reference keys, overrides).

## Data Source Modes
- `auto` (default): try SQL first, then fallback to Excel on SQL load failure.
- `sql`: SQL only, fail fast if required SQL payload is missing.
- `excel`: Excel only.

## Recommended Execution (SQL-First Safe Mode)
1. Run order selector:
```bash
python scripts/run_order_selector.py --data-source auto
```
2. Run multi-sku engine:
```bash
python scripts/run_multi_sku_engine.py --data-source auto --model-run-id "<RUN_ID>"
```
3. Run forecasts:
```bash
python scripts/run_forecasts.py --data-source auto --model-run-id "<RUN_ID>"
```

Notes:
- `--model-run-id` is strongly recommended for multi-sku + forecasts so all SQL reads are pinned to one known run.
- If `auto` falls back, the script prints a warning and continues on Excel.

## Strict SQL Mode (cutover / production confidence)
Use only after parity sign-off:
```bash
python scripts/run_order_selector.py --data-source sql
python scripts/run_multi_sku_engine.py --data-source sql --model-run-id "<RUN_ID>"
python scripts/run_forecasts.py --data-source sql --model-run-id "<RUN_ID>"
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
