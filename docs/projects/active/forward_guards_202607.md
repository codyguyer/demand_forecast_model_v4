# Forward Guards 2026-07 — accuracy guard set (flag-gated, backtest in progress)

**Branch:** `feature/forward-guards-202607` (through `61ce5b8`+)
**Status:** CAMPAIGN COMPLETE 2026-07-03 — guardV validated and set as `adaptive_bucket_guarded`; Codex final review CODEX_FINAL_PASS. Remaining gates: guardW override-retirement confirmation + per-SKU guardrail, then prod promotion on Cody's go.
**Origin:** 2026-07-02 accuracy-opportunity review (top-ranked items 1, 2, 4 of the roadmap + the 2022-bookings data fix).

> **Holdout caveat (per Codex final review):** the recommended-path veto fixes (`480b84a`, `7478138`) were made after observing the 2025-11 blow-up. They close an implementation leak in the pre-declared veto concept — no thresholds were tuned on 2025-11 — but 2025-11 should be described as a *post-bug-fix confirmation*, not a pristine holdout. Run one untouched exact-config as-of check (e.g., a fresh cutoff like 2026-01 once actuals close) before using "held-out" language in the promotion PR.

## What was built (all flag-gated; defaults reproduce `adaptive_bucket` exactly)

| Guard | Flags | Attacks |
|---|---|---|
| Forward-plausibility veto, Stage 1 | `--forward-veto on` (order selector) | Explosive over-differenced orders at the root: refit winner on full history, simulate 12mo, veto absurd paths, fall through ranked candidates then the fixed d=1,D=1 grid; fail-open. Predicate in `src/demand_forecast/forward_plausibility.py` (max 3× trailing-36 max; sum 2.5× trailing-12 sum; 4× monotone compounding growth). |
| Forward-plausibility veto, Stage 3 | `--forward-veto on` (run_forecasts) | Explosive constituent families (SARIMAX/ETS/ML/Prophet refits) excluded from the blend on full-PATH implausibility, weights renormalized; per-horizon fallback keeps every month; fail-open if all families vetoed. |
| Blend-weight robustness | `--blend-weight-shrinkage 0.3 --blend-weight-floor 0.05 --blend-weight-cap 0.60` | The 626-April mechanism: one bad recent holdout point zeroing out a correct family. Bucket weights shrink toward full-window weights; floor/cap bound any family's influence. |
| Bias-streak corrector | `--bias-corrector on` | 3-4 month one-directional streaks (225 Q2 +27%, 250): reconstructs the blend's holdout forecasts (excluding vetoed families), engages on a ≥4-month same-sign streak at trailing-4 \|bias\| ≥ 20%, applies damped factor `1/(1+0.5·bias)` capped ±15%, hysteresis stands down when the last 2 months are inside ±10%. Audited via `bias_corrector_factor` column + `BIAS_CORRECTOR` weight row. |
| Streak-relaxed bias gate | `--bias-window trailing4 --bias-streak-relax` (engine) | Why `trailing4` alone fired 0×: the dual challenger constraint binds. When the BASELINE is on a streak, improvement ratio relaxes 0.70→0.85 and MAE close-tol 0.10→0.20 on the bias-override path only. `bias_gate_relaxed` column audits. |
| Pre-2023 bookings masking | `--mask-stale-bookings` (all 3 stages) | 2022 bookings are ABSENT-not-zero (97-99% of active 2022 SKU-months carry zero bookings vs positive actuals; coverage starts 2023-01 — see `scripts/analysis/bookings_2022_staleness_summary.md`). False zeros teach SARIMAX_Bookings/ML a spurious relationship; masking as NaN trains those families on real data. |
| Long-horizon damping | `--blend-longh-damping <λ>` | h7-12 WAPE band (77-92%): shrink toward seasonal anchor. **Off in the guarded config pending threshold tuning on 2025-05/08.** |

**One-command config:** `--model-config adaptive_bucket_guarded` injects the VALIDATED subset only (forward veto stages 1+3 incl. the recommended-model path, blend-weight shrinkage/floor/cap). Corrector, streak-relax, mask, and damping stay available as stage flags but are NOT injected (campaign-rejected / untuned). `adaptive_bucket` and `legacy` are untouched; the flag contract is pinned by `tests/test_forward_guards.py::TestGuardedConfigContract`. Note the veto is fail-open by design: if every family (or every horizon's surviving family) is vetoed, the blend falls back rather than publishing nothing — vetoed families CAN contribute in that narrow fallback, they just cannot be the recommended series.

**Run-B levers (backtest only, never production):** `--no-fixed-diff-pins` (stage 1) bypasses `FIXED_DIFF_POLICY_SKUS`; `--ignore-manual-overrides` (stage 3) skips the override workbook/table.

## Validation protocol (running)

As-of harness at cutoffs 2025-05/08/11, scored through 2026-05 (same as the 2026-06 campaign):
- **Run A (`guardA`)**: guarded config, overrides + pins intact. Accept: pooled WAPE non-regression vs `cand_adapt_bucket`, spike metric strictly better, signed bias by band improved at 2025-11.
- **Run B (`guardB`)**: guarded config, 26 dev overrides ignored + 4 diff-policy pins disabled. Accept: pooled WAPE ≥ `cand_adapt_bucket` AND every previously-overridden SKU within a 5pp per-SKU guardrail at all 3 cutoffs. **Passing Run B is the license to retire the manual-override treadmill.**
- `cand_adapt_bucket` re-scored into `cand_adapt_bucket_rescored` with today's actuals workbook so all variants share identical scoring truth.
- Canary (guardA_canary, 2025-05, 4 SKUs): 225 ≈ 450-468 flat (no Sep/Nov spike), 255 ≈ 131-138 (no dip), QC1 ≈ 11-13, 626 corrector engaged +15% — with NO overrides for 225/255/QC1 in the dev workbook.

## Related analyses

- **Backlog near-horizon floor: NO-GO for now** — only 5 snapshots of `fact_shipments_scheduled_monthly` exist (2026-03..07); h=1 coverage 57-68% with median realization ratio ~2.5-2.7 and IQR wider than the median. Re-run `scripts/analysis/backlog_realization_study.py` after ~3 more monthly snapshots. A snapshot's own month realizes ≈1.0× (it is a landing estimate, not a floor); predictive alignment is `target = snapshot + h`.
- **2022 bookings staleness: CONFIRMED** — remedied by the masking flag above.

## Codex HIL review (2026-07-02)

PASS with 3 MAJOR + 1 MINOR findings; 1-3 fixed in `0235cfb` (corrector uses post-veto family set; per-horizon veto fallback; config help-text claim). Finding 4 (weight rows persist pre-veto weights) accepted as audit noise — veto exclusions are separately logged with weight 0 and reason.

## Results (2026-07-03, all cells at commit ≥7478138, scored through 2026-05)

| Variant | 2025-05 WAPE/bias | 2025-08 | 2025-11 (held out) |
|---|---|---|---|
| baseline `cand_adapt_bucket` | 46.80% / +10.7% | 55.00% / −0.5% | 79.78% / +41.5% |
| **guardV** = veto + weight robustness | **45.03% / +10.6%** | 55.89% / −1.0% | **78.12% / +42.8%** |
| guardA = full bundle (+corrector/relax/mask) | 44.74% / +9.0% | 57.00% / +4.2% | 81.77% / +50.3% |
| guardB = guardA, overrides+pins removed | 44.74% | 57.00% | 81.77% |

Spike metric (median): guardV better than baseline at ALL cutoffs (0.100/0.107/0.079 vs 0.119/0.160/0.119); guardA-05 max spike 4.0 vs baseline 12.0.

**Findings:**
1. **guardV PASSES**: wins 05 (−1.8pp) and the held-out 11 (−1.7pp, D200 −15pp), parity at 08 (+0.9pp), spike profile strictly better everywhere.
2. **Override treadmill retirable — workbook only** (guardW confirmation, 2025-11, guardV flags + no overrides + no pins): pooled 78.13% vs guardV 78.12% (nil), and ALL 26 workbook overrides show zero per-SKU delta — the veto fully replaces the spike class, including the 3 prod-only hotfixes (225/255/QC1, already spike-free in every guard cell without them). BUT 3 of the 4 `FIXED_DIFF_POLICY_SKUS` pins breach the 5pp guardrail when removed (253 +30.8pp, 250 +11.5pp, 626 +8.7pp): their unpinned adaptive orders are wrong-but-not-explosive, invisible to a plausibility veto. **Plan: retire all 29 workbook overrides; KEEP the 4 code pins** (A-832's pin looks counterproductive, −13.2pp without it — unpin as a separate validated follow-up).
3. **Bias corrector REJECTED as designed**: helps mid-regime (05: bias +9.0 vs +10.7) but amplifies misses at the Nov-2025 demand turning point (11: bias +50.3 vs +41.5, D100 70.4% vs 55.8%) — a trailing-streak corrector extrapolates momentum exactly when the regime changes. Candidate redesign: shrink-only (never raise), or gate off high-CV² lumpy series; re-test before adoption. Streak-relaxed stage-2 gate travels with it (untested in isolation).
4. **Bookings mask REJECTED as implemented**: guardM (= guardV + mask) at 2025-08 = 56.83% (+0.94pp over guardV) with D200 67.5% (+10.9pp) and worse spikes — the mask is the main culprit in the 08 bundle damage, not the corrector (+0.17pp residual). Mechanism: NaN bookings make `_clean_series_and_exog` drop entire pre-2023 rows, amputating a year of training history from every exog-using fit. The data finding stands (2022 bookings ARE false zeros); the remedy must be column-scoped (e.g., exclude the Bookings exog family pre-2023 without dropping rows) — future arm.
5. Two REAL bugs found by the harness and fixed en route: the recommended-model path published unscreened explosive families (task-level fallback `480b84a`; the aggregate reflag that undid it `7478138` — 626_S_WS/D100 published 2.5e11 at the 11 cutoff).

## Recommendation

Promote **guardV** as the guarded config (`adaptive_bucket_guarded` = adaptive + bucket + forward veto stages 1+3+recommended-path + blend-weight shrinkage 0.3/floor 0.05/cap 0.60), delete the 29 prod WORKBOOK overrides (keep the 4 `FIXED_DIFF_POLICY_SKUS` code pins), hold corrector/relax/mask as flagged-off experiments. Codex final review: CODEX_FINAL_PASS.

## Next steps

1. guardM/2025-08 result → mask in/out decision.
2. Update `adaptive_bucket_guarded` injection to the guardV flag set (drop corrector/relax/mask from it).
3. Tune `--blend-longh-damping` (0.2/0.3/0.4) on 2025-05/08, holdout 2025-11 — separate arm, not blocking.
4. Promotion to prod mirrors the cand_adapt_bucket playbook (feature branch on prod, golden verification, phase-6 signoff) and requires Cody's go.

## Prod promotion record (2026-07-05)

- Branch `feature/promote-forward-guards-202607` (47333a3) on top of the operating branch; default `--model-config` = `adaptive_bucket_guarded` in prod AND dev; characterization tests updated.
- Override table backed up (32 rows, `data/processed/analysis/sarima_overrides_backup_2026-07-05.csv`). Deletion deferred until the first guarded LIVE cycle run passes; overrides are inert under the veto (guardW).
- Shadow verification run `RUN_20260706_002154Z` (existing SQL inputs, forecast load to fact_forecast_monthly_test): 3,288 rows / 261 SKUs; watch-list paths all sane (225 ≈ 383-463, 255 ≈ 92-129, QC1 ≈ 11-16, 626_S_WS ≈ 54-123, SS Kennels ≈ $355-488K vs the old $1.31M artifact). Stage-1 veto checked 268/270 SKUs and replaced 9 explosive winners (incl. 9A698001/D200 at 3e27x and G7/D200 at 1.2e18x history — SKUs with NO manual overrides), 1 fail-open. VERIFICATION PASS.
- Remaining: first live cycle run under the guarded default, then delete the 29 workbook overrides + archive the workbook; GitHub push per repo convention; fresh-cutoff holdout check (2026-01) when actuals close.
