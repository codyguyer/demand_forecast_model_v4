# Configuration (Phase 4)

This folder now backs the active typed/layered config loader in `src/demand_forecast/config.py`.

## Layering order
1. `config/base.yaml` (required)
2. `config/<environment>.yaml` (optional, default environment is `dev`)
3. Environment variables (optional)
4. `.local/sql_connection.json` (optional local override for `server`, `database`, `driver`)
5. `.local/essbase_credentials.json` (optional local override for Smart View refresh `username` and `password`)

## Files
- `base.yaml`: shared defaults for SQL + path policy.
- `dev.yaml`: local/dev overlay defaults.
- `pipeline_defaults.yaml`: pipeline threshold defaults (typed into `PipelineDefaultsConfig`).
- `sql_connection.example.json`: local override template (copy to `.local/sql_connection.json`).
- `essbase_credentials.example.json`: local Essbase credential template (copy to `.local/essbase_credentials.json`).

## Environment variables
- `DEMAND_FORECAST_ENV`
- `DEMAND_FORECAST_SQL_SERVER`
- `DEMAND_FORECAST_SQL_DATABASE`
- `DEMAND_FORECAST_SQL_DRIVER`
- `DEMAND_FORECAST_SQL_MANIFEST`
- `DEMAND_FORECAST_DATA_ROOT`
- `DEMAND_FORECAST_DATA_RAW`
- `DEMAND_FORECAST_DATA_INTERIM`
- `DEMAND_FORECAST_DATA_PROCESSED`
- `DEMAND_FORECAST_OUTPUTS_ROOT`
- `ESSBASE_USERNAME`
- `ESSBASE_PASSWORD`
