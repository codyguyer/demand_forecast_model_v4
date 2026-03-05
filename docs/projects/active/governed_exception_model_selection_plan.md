# Governed Exception Model Selection Plan

Last updated: 2026-03-04
Scope: Forecast stage governance for edge-case SKU/model outcomes
Status: Planning only (no implementation changes approved)

## Goal
Keep existing model gates intact while adding a controlled, auditable path for edge-case SKUs that otherwise fail or produce unstable forecasts.

## Problem Statement
- Some SKUs fail stage-3 preferred-model validation and drop out (downstream often appears as zeros).
- Some SKUs pass gates but produce implausible volatility for business use.
- Ad hoc overrides can fix short-term outcomes but need governance to preserve trust and repeatability.

## Success Criteria
- Gates remain fail-closed by default for all SKUs.
- Exceptions are explicit, approved, auditable, and run-scoped.
- Exception SKUs still produce forecasts (no silent dropouts where avoidable).
- Monthly process stays operationally lightweight for planners.

## Workstream Checklist

### 1) Governance Design
- [ ] Define exception eligibility reasons (fixed controlled list).
- [ ] Define approval owner(s) and backup approver.
- [ ] Define approval SLA and cutoff date before monthly publish.
- [ ] Define max exception rate guardrail per run (for example, <= 10% SKUs).
- [ ] Define escalation path if exception rate exceeds guardrail.

### 2) Exception Taxonomy
- [ ] Finalize reason codes, such as:
- [ ] `preferred_group_unavailable`
- [ ] `sarima_nonfinite_output`
- [ ] `insufficient_valid_metrics`
- [ ] `forecast_implausible_business_review`
- [ ] `new_product_low_history`
- [ ] Define required evidence per reason code (stage message, plots, holdout stats).

### 3) Decision Policy
- [ ] Define fallback model priority by demand profile:
- [ ] Intermittent demand -> `SBA`
- [ ] Stable/medium volume -> `ETS_baseline`
- [ ] Mature seasonal with stable SARIMA diagnostics -> `SARIMA_baseline`
- [ ] Define when BLEND is allowed/disallowed for exceptions.
- [ ] Define horizon-level plausibility checks (caps/floors/change limits) for exception review.

### 4) Artifact and Audit Design
- [ ] Standardize an exception register artifact per run:
- [ ] Columns: `run_id`, `product`, `division`, `reason_code`, `recommended_fallback_model`, `approver`, `approved_at`, `expiration_run_or_date`, `notes`
- [ ] Add immutable decision log snapshot per run output folder.
- [ ] Define retention policy for exception history.

### 5) Runbook Changes
- [ ] Define two-pass operating model:
- [ ] Pass A: normal gated run
- [ ] Pass B: exceptions-only rerun (approved SKUs only)
- [ ] Define merge rules for final publish set (A + approved B).
- [ ] Define rollback procedure to prior run on exception failure.

### 6) Controls and Risk Limits
- [ ] Add monthly control checks:
- [ ] Exception count and rate
- [ ] Top repeated exception SKUs
- [ ] Forecast delta vs prior run for exception SKUs
- [ ] Add trigger for mandatory root-cause review after repeated exceptions.

### 7) KPI Monitoring
- [ ] Track before/after KPIs for exception SKUs:
- [ ] MAE / WAPE trend
- [ ] Bias trend
- [ ] Forecast continuity (missing rows, zero artifacts)
- [ ] Directional accuracy
- [ ] Track share of exceptions successfully retired each quarter.

### 8) Documentation and Training
- [ ] Publish quick-reference SOP for planners.
- [ ] Publish approver checklist.
- [ ] Publish example cases (good exception vs rejected exception).
- [ ] Define handoff to analytics/engineering when structural fixes are required.

## Draft Monthly Workflow (Target State)
1. Run full pipeline with existing gates.
2. Generate exception candidate list from failed/flagged SKUs.
3. Triage with reason codes and evidence.
4. Approver signs off on exception register for this run.
5. Execute exceptions-only rerun using approved model choices.
6. Publish combined output and archive exception decision log.
7. Review monthly KPI/control dashboard and assign follow-up actions.

## Open Decisions
- [ ] Exact approver role (Demand Planning lead vs cross-functional committee).
- [ ] Max exception rate threshold.
- [ ] Whether exceptions expire every run or can persist for a limited horizon.
- [ ] Whether exception overrides live in SQL only, file only, or dual with precedence.

## Out of Scope (For Now)
- Code changes to gating logic.
- Automatic model override generation.
- Full UI/workflow tooling for approvals.
