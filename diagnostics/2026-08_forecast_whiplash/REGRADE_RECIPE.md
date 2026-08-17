# Whiplash frozen-candidate RE-GRADE — scheduled 2026-09-02

Run the day after the Sept-1 production forecast run (which refreshes prod's
combined actuals with August closed). Decision context: the frozen whiplash
candidate (τ=0.30 chain + lin4 output damper d=0.6 + trig50) passed G1
(−35.3% revision) and G3′ on the clean holdout, but **G2 failed on exactly one
cell**: cutoff 2026-06, pooled WAPE +2.49pp on a 1-month (July-only) actuals
window, driven by D200 (+12.85pp — dollars-denominated Synthesis/Artizan
casework). Cody chose option (c): re-grade once August actuals close so the
2026-06 cutoff is judged on a 2-month (Jul+Aug) window. **No re-tuning. No
other changes.**

All work happens in **v4_dev** on branch `feature/whiplash-stabilization-202608`.

## Steps

1. Copy prod's `data/raw/all_products_actuals_and_bookings.xlsx` into v4_dev
   `data/raw/` (overwrite). Verify August is actually closed via the monthly
   nonzero-SKU/dollar-volume check; `resolve_score_through()` will clamp if
   it is not (both SKU-count AND dollar-volume must be ≥50% of the
   trailing-6-month median).
   - Do NOT leave a backup copy of the old file inside `data/raw/` or
     `data/processed/` — snapshot globs sweep them. Backups go in
     `data/backups/`.
2. Rerun EXACTLY (from the v4_dev repo root):

   ```
   python -m scripts.analysis.whiplash_offline_followup --v2 --variant wl_tau030 --profiles lin4 --damping 0.6 --triggers 0.5 --cutoffs 2025-09,2025-10,2025-11,2025-12,2026-01,2026-02,2026-03,2026-04,2026-05,2026-06 --out-dir outputs\backtests\report\whiplash_202608\offline_followup\holdout_aug_regrade
   ```

3. Verdict:
   - G2: the 2026-06 cutoff's pooled WAPE delta on the now-2-month (Jul+Aug)
     window vs the declared +0.5pp tolerance.
   - G3′: that cutoff's spike delta (now evaluable) vs +0.03.
   - Re-check the D200 slice (the `d200_slice.py` pattern is in the campaign
     doc trail: `docs/projects/active/whiplash_stabilization_202608.md`).

## Outcomes

- **Breach dissolves** → full holdout pass → proceed to production design
  (persist published series state, as-of actuals trigger, lineage flip stat)
  + Codex review + promotion proposal.
- **Breach confirms** → option (d): D200-casework damping exemption. That is
  a scope change — re-declare gates and run fresh validation.

## Gotchas (from the campaign)

- Backtest worktrees build from COMMITTED code only — uncommitted changes are
  silently invisible.
- In-session background jobs get killed after ~2–50 min; long stages need a
  Windows scheduled task (see `run_whiplash_holdout.ps1` for the pattern).
- The `--score-through` window: revision metrics (G1) never touch actuals and
  are unaffected by the actuals window; WAPE/spike gates are.
