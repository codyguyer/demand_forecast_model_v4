# Forecast Repo Context

Think of this repo like an intersection for forecast-pipeline work.

## Where You Are

- Forecasting experiments, production pipeline scripts, SQL-backed loads, and supporting documentation

## Start Here

Read [Forecast Model Workflow.md](c:/Users/cguyer/OneDrive - Midmark Corporation/Documents/Sales Ops/Demand Planning Projects/Python Modeling/demand_forecast_prototype_v4/Forecast Model Workflow.md) before deeper work in this repo.

## Which Road To Take

- Forecast accuracy, model selection, validation, or architecture review:
  - Read `Forecast Model Workflow.md`
  - Then use `skills/forecast-architecture-review/SKILL.md`
- Production pipeline behavior, stage contracts, loaders, run commands, or SQL-backed workflow questions:
  - Read `Forecast Model Workflow.md`
  - Then inspect `scripts/`, `src/demand_forecast/`, and `docs/projects/active/`
- Automated planning sheet (Excel generate/refresh) work:
  - Move to `Demand Planning Projects/Automated Planning Sheets/` and read its `README.md`
  - Run `/planning-sheet-generate` (fresh build) or `/planning-sheet-refresh` (in-place patch)
- Forecast webapp (FastAPI): permanently paused, archived at `Demand Planning Projects/Archive/Webapp Planning Sheets/` — reference only

## What Is Authoritative Here

- `scripts/` contains operational entrypoints and experiments
- `src/demand_forecast/` contains reusable package logic
- `docs/projects/active/` contains current implementation plans
- `docs/reference/` contains operating guidance
- `tests/` contains regression coverage

## Change Rules

- Treat production-path forecast, SQL, and Salesforce hazard code as high-risk
- Prefer documenting promotion criteria before broad forecast-policy rewrites
- Keep experiment code, docs, and tests aligned when a workstream becomes durable
- If code, paths, commands, workflow steps, or authoritative docs change in a way that makes this file stale, update it in the same workstream or explicitly flag the stale guidance before finishing
