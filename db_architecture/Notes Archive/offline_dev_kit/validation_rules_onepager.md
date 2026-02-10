# Forecast & Actuals — Validation Rules (v1, approved)

## Columns (exact)
**Forecast:** cycle_code, plan_month_key, market_code, bu_code, product_nk, forecast_type, qty, dollars_usd, is_override, note_text  
**Actuals:** month_key, market_code, bu_code, product_nk, qty, dollars_usd

## Required
Forecast: cycle_code, plan_month_key, product_nk, and (qty or dollars_usd).  
Actuals: month_key, product_nk, and (qty or dollars_usd).

## Types & Values
- Month keys: YYYYMM in [200001..209912]
- forecast_type: units|dollars (case-insensitive)
- qty, dollars_usd: numeric (commas allowed)
- is_override: true/false/1/0/yes/no (default false)
- note_text: ≤ 2000 chars

## Business Rules
- When forecast_type=units → qty required; when dollars → dollars_usd required.
- **Negatives:** Forecast = REJECTED; Actuals = ALLOWED (returns/credits).
- **Duplicates (within file): Last-wins.**
  - Forecast key: (product_nk, bu_code, market_code, plan_month_key, forecast_type)
  - Actuals key: (product_nk, bu_code, market_code, month_key)

## Date window
±5 years from today (configurable).

## Outputs
- clean_*.csv (validated rows), rejections_*.csv (row_number, reason, raw_row).
