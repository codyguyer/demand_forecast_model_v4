# SARIMA Order Selection Hybrid Policy Implementation Plan

Last updated: 2026-02-16
Scope: `scripts/forecast/run_order_selector.py`
Related research brief: `Mission_Control/05_Research_Agent/03_Options_Analysis/2026-02-16_sarima_order_selection_deep_research.md`
Related project dossier: `Mission_Control/02_Projects/Dossiers/Active/Current/forecast_model_improvements.md`

## Goal
Implement a hybrid selection policy:
1. Narrow candidates by IC and CV quality.
2. Rank finalists by rolling-origin CV (primary signal).
3. Apply final holdout as a veto/check, not as the default winner rule.

## Current Baseline (As-Is)
- File: `Demand Planning Projects/Python Modeling/demand_forecast_prototype_v4/scripts/forecast/run_order_selector.py`
- Current behavior:
  - Rank candidates by `rocv_MAE` then `in_sample_MAE`.
  - Evaluate `TOP_N_CANDIDATES` on holdout.
  - If any valid holdout exists, best holdout wins.
- Current relevant anchors:
  - Constants: `ROCV_HORIZON` (`:72`), `TOP_N_CANDIDATES` (`:76`), `HOLDOUT_HORIZON` (`:77`)
  - Candidate eval: `evaluate_sarimax_order` (`:303`)
  - Holdout eval: `evaluate_holdout_horizon` (`:388`)
  - Selection policy: `select_best_model_for_sku` (`:427`)

## Implementation Changes (Concrete)

## 1) Add Hybrid Policy Config (CLI + constants)
- Edit `_parse_args()` (`:82`) to add:
  - `--selection-policy {holdout_first,hybrid_cv_primary}` default `hybrid_cv_primary`
  - `--candidate-top-n` default `5`
  - `--ic-filter-quantile` default `0.35`
  - `--holdout-veto-threshold-pct` default `0.08` (8%)
  - `--holdout-veto-min-abs-mae` default `0.50`
- Add constants near existing config block (`:63-79`) for defaults.

## 2) Add Candidate Narrowing Stage
- In `select_best_model_for_sku()` (`:427`):
  - Build `df_valid` as today.
  - Apply IC filter: keep rows with `AIC` <= quantile(`ic_filter_quantile`) when `AIC` finite.
  - If filter returns too few rows (<3), back off to top rows by ROCV.
  - Keep at most `candidate_top_n` for holdout evaluation.

## 3) Make ROCV Primary Rank
- In `select_best_model_for_sku()`:
  - Rank by `rocv_MAE`, then `in_sample_MAE`, then `AIC`.
  - Set provisional winner = best ROCV candidate.
  - Continue holdout evaluation for all finalists.

## 4) Convert Holdout To Veto Logic
- Add helper function:
  - `apply_holdout_veto(provisional, alternatives, threshold_pct, min_abs_mae)`
- Rule:
  - If provisional holdout is finite and at least one alternative has finite holdout:
    - Compute relative degradation: `(prov_holdout - alt_holdout) / max(alt_holdout, 1e-9)`.
    - Veto if:
      - relative degradation > `holdout_veto_threshold_pct`, and
      - absolute degradation > `holdout_veto_min_abs_mae`.
  - If veto triggers, choose best non-vetoed candidate by ROCV from alternatives with valid holdout.
  - If holdout is unavailable for all finalists, keep provisional winner.

## 5) Expand Output Fields For Auditability
- Add output columns in `_evaluate_sku_group()` (`:547+`) summary row:
  - `Selection_Policy`
  - `Provisional_Order`
  - `Provisional_ROCV_MAE`
  - `Provisional_Holdout_MAE`
  - `Holdout_Veto_Applied` (bool)
  - `Holdout_Veto_Reason`
  - `Final_Order`
  - `Final_ROCV_MAE`
  - `Final_Holdout_MAE`
- Ensure existing `Chosen_*` fields remain for backward compatibility.

## 6) Preserve Backward Compatibility Toggle
- Keep legacy mode:
  - `--selection-policy holdout_first` reproduces current behavior for safe rollback.

## 7) Add Tests
- Add unit tests for policy helper:
  - No veto when holdout delta below thresholds.
  - Veto when both relative and absolute thresholds exceeded.
  - Fallback when holdout unavailable.
- Add integration test on fixed fixture cohort:
  - Verify output schema includes new audit columns.
  - Verify deterministic winner for seeded synthetic data.

## Exact Acceptance Metrics (Pass/Fail)
Use two cohorts for evaluation:
- Medium cohort: 30 SKU pairs
- Large cohort: 90 SKU pairs

Baseline comparator: current `holdout_first` policy.

1. Accuracy Non-Regression
- Metric: holdout weighted MAE per SKU (`wMAE`).
- Pass criteria:
  - Median ratio `(hybrid_wMAE / baseline_wMAE) <= 1.00`
  - 90th percentile ratio `<= 1.05`
  - Share of SKUs with >10% degradation `<= 5%`

2. Selection Stability Improvement
- Method: run 3 rolling backtest anchor windows per cohort.
- Metric: SKU instability rate = `% SKUs with different selected order across windows`.
- Pass criteria:
  - Hybrid instability rate `<= baseline instability rate - 10 percentage points`
  - Absolute hybrid instability rate `<= 25%`

3. Coverage
- Metric: `% SKU pairs with valid final selected order`.
- Pass criteria:
  - `>= 98%` on both cohorts.

4. Runtime Guardrail
- Metric: wall-clock runtime per cohort.
- Pass criteria:
  - Hybrid runtime `<= 1.25x` baseline runtime.

5. Veto Diagnostics Sanity
- Metric: holdout veto rate across evaluated SKUs.
- Pass criteria:
  - Veto rate between `3%` and `35%`.
  - If outside range, retune thresholds before promotion.

## Rollout Plan
1. Implement under feature toggle (`hybrid_cv_primary`).
2. Run benchmark + acceptance metrics on both cohorts.
3. Publish results in Research Agent options brief + project dossier.
4. If all pass, set default policy to `hybrid_cv_primary`.
5. Keep `holdout_first` available for one release cycle.
