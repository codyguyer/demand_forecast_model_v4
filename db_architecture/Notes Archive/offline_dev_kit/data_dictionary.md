# Data Dictionary (offline mirror)

## Forecast Upload (input file)
- `cycle_code` (text): Period code for the submission cycle.
- `plan_month_key` (int `YYYYMM`): Forecast month.
- `market_code` (text): Optional market identifier.
- `bu_code` (text): Optional business unit.
- `product_nk` (text): Natural key for product.
- `forecast_type` (text): `units` or `dollars`.
- `qty` (numeric): Forecasted quantity.
- `dollars_usd` (numeric): Forecasted dollars.
- `is_override` (bool): Manual override flag.
- `note_text` (text): Free-form note.

## Clean Forecast (output)
- `cycle_code` (text)
- `plan_month_key` (int)
- `market_code` (text)
- `bu_code` (text)
- `product_nk` (text)
- `forecast_type` (text): normalized lowercase.
- `qty` (numeric or null)
- `dollars_usd` (numeric or null)
- `is_override` (bool)
- `note_text` (text)

## SQLite Tables (subset)
- `fact_forecast_monthly`:
  - `id` (integer, PK)
  - `product_nk` (text)
  - `bu_code` (text)
  - `market_code` (text)
  - `plan_month_key` (int)
  - `forecast_type` (text)
  - `qty` (real)
  - `dollars_usd` (real)
  - `is_override` (integer as boolean)
  - `cycle_code` (text)
