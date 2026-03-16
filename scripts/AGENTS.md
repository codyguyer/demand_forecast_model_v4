# Scripts Context

Purpose: operational entrypoints for forecasting, SQL loads, and experiments.

## Subareas
- `forecast/`: core forecast-generation and selection runs.
- `sql/`: database loads, parity checks, and signoff utilities.
- `analysis/` and `salesforce/`: exploratory or validation-oriented scripts that often precede production decisions.

## Change Rules
- Add or update tests when editing production-path scripts.
- Experimental scripts should point back to the governing project doc or promotion gate.
- Keep command-line behavior explicit; avoid hidden side effects.
