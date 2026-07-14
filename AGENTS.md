# Forecast Repo Context

Think of this repo like an intersection for forecast-pipeline work.

## Where You Are

- Forecasting experiments, production pipeline scripts, SQL-backed loads, and supporting documentation

## Start Here

Read `Forecast Model Workflow.md` (in this repo root) before deeper work in this repo.

## Which Road To Take

- **Run the pipeline (full run, inputs-only, or a forecast phase 1/2/3):**
  - Use ONE orchestrator: `python -u scripts/run_v4.py --mode {full|inputs|phase1|phase2|phase3}`
    (streams live + prints `OPS_STATUS_JSON`; no Monitor tool needed). See
    `.agents/skills/v4-pipeline/SKILL.md` at the Sales Ops root for the runbook + guardrails.
  - Fast smoke (no Excel, no prod write): `run_v4.py --mode full -- --sku-pairs 204:D100,224:D100 --skip-essbase-refresh --forecast-target-table test`.
  - Guardrails: no outer retry; `--actuals-mode replace_all` needs `--yes`; test writes use `--forecast-target-table test`; Excel is asserted-absent only for Essbase stages.
- Forecast accuracy, model selection, validation, or architecture review:
  - Read `Forecast Model Workflow.md`
  - Then use `skills/forecast-architecture-review/SKILL.md`
- Production pipeline behavior, stage contracts, loaders, run commands, or SQL-backed workflow questions:
  - Read `Forecast Model Workflow.md`
  - Then inspect `scripts/run_v4.py`, `scripts/`, `src/demand_forecast/`, and `docs/projects/active/`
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
