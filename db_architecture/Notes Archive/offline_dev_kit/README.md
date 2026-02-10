# Offline Dev Kit — Demand Forecasting (No Postgres Needed)

This kit lets you keep moving **without Postgres**. You can validate files, create a lightweight SQLite dev DB, and run end-to-end loads that later switch to Postgres with minimal changes.

## What's inside
- `validation_rules.md` — one-page rules for the Forecast upload (derived from your current template).
- `data_dictionary.md` — column definitions for dims/facts + staging.
- `loader_skeleton.py` — validates your `Forecast Upload Template.csv`, writes `clean/` and `rejections/` outputs.
- `sqlite_bootstrap.py` — creates a `dp_dev.sqlite` with tables that mirror Postgres (SQLite syntax).
- `tests/test_validation.py` — unit tests for the validation layer.
- `sample_config.yaml` — knobs for file paths and options.

## Quick start
1. Put your latest **Forecast Upload Template.csv** in the same folder as these scripts.
2. Run validation + clean output:
   ```bash
   python loader_skeleton.py --input "Forecast Upload Template.csv" --outdir ./out
   ```
3. (Optional) Create a local SQLite DB and load the cleaned data:
   ```bash
   python sqlite_bootstrap.py --clean ./out/clean_forecast.csv --db ./out/dp_dev.sqlite
   ```
4. Point Tableau (or Excel/PowerBI) at `./out/clean_forecast.csv` **or** `./out/dp_dev.sqlite` to mock downstream work.

## When Postgres arrives
- Replace the sink in `loader_skeleton.py` with real inserts using `psycopg` (we left TODOs).
- Run the full DDL we already generated.
