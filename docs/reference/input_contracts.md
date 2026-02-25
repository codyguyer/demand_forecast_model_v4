# Input Contracts (Schema Version: 2026-02-12.v1)

> Derived document notice: This document is an operator-focused guide derived from `README.md`.
> Canonical assumptions, model logic, contracts, and operational guardrails are maintained in `README.md`.
> If this document and `README.md` differ, follow `README.md`.

This document defines load-time input contracts used by the forecast stages.

## Purpose
- Fail early on missing/renamed columns or malformed dates.
- Normalize date keys to month start (`YYYY-MM-01`) before stage logic.
- Enforce key uniqueness where required.

## Contract Definitions
- Module: `src/demand_forecast/contracts.py`
- Version constant: `CONTRACT_SCHEMA_VERSION = "2026-02-12.v1"`

### `order_selector_input`
- Required columns: `Product`, `Division`, `Month`, `Actuals`
- Date normalization: `Month` -> month start timestamp
- Unique key: `(Product, Division, Month)`

### `multi_sku_input`
- Required columns: `Product`, `Division`, `Month`, `Actuals`, `Bookings`
- Date normalization: `Month` -> month start timestamp
- Unique key: `(Product, Division, Month)`

### `forecast_input`
- Required columns: `Product`, `Division`, `Month`, `Actuals`, `Bookings`
- Date normalization: `Month` -> month start timestamp
- Unique key: `(Product, Division, Month)`

### `model_summary`
- Required columns: `Product`, `Division`, `Chosen_Model`
- Unique key: `(Product, Division)`

### `order_summary`
- Required columns: `Product`, `Division`, `Chosen_Order`, `Chosen_Seasonal_Order`
- Unique key: `(Product, Division)`

## Where Enforced
- `scripts/forecast/run_order_selector.py`
- `scripts/forecast/run_multi_sku_engine.py`
- `scripts/forecast/run_forecasts.py`

Each stage also writes contract version metadata into:
- `outputs/<timestamp>_<stage>/preflight.json`

Field name:
- `contract_schema_version`
