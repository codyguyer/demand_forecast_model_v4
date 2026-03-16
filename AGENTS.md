# Forecast Repo Context

Purpose: forecasting experiments, production pipeline scripts, SQL-backed loads, and supporting documentation.

## What Is Authoritative Here
- `scripts/` contains operational entrypoints and experiments.
- `src/demand_forecast/` contains reusable package logic.
- `docs/projects/active/` contains current implementation plans.
- `docs/reference/` contains operating guidance.
- `tests/` contains regression coverage.

## Change Rules
- Treat production-path forecast, SQL, and Salesforce hazard code as high-risk.
- Prefer documenting promotion criteria before broad forecast-policy rewrites.
- Keep experiment code, docs, and tests aligned when a workstream becomes durable.
