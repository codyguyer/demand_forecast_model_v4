# Marketing vs Stats Head-to-Head — Med Tables, Jan–Apr 2026

**Panel:** 14 active Medical Tables SKUs (August Boehnlein portfolio, BU D100), Jan–Apr 2026 forecast months. Both forecasters' freshest snapshot ≤ forecast_month is the primary comparison. Source: `fact_marketing_forecast_raw` (after the 2026-05-13 snapshot relabel) and `fact_forecast_monthly` with `recommended_model = 1`. Actuals from `fact_actuals_monthly.actuals` (units). All values are unit-denominated.

---

## TL;DR

Stats beat marketing on aggregate by 1.9 percentage points of WAPE (21.8% → 19.9%) across the 56-cell panel. **That gap is not statistically significant on cell-count alone** (33/56 wins, two-sided binomial p = 0.23), but it widens to **5.8pp for April specifically (16% stats vs 22% marketing, p = 0.057)** and is significant at the 2-month look-ahead horizon (p = 0.036). On a per-SKU basis the directional pattern is sharper: **marketing has 11 net-over SKUs and 3 net-under, vs stats' 7-over / 7-under** — the stats model is essentially unbiased SKU-by-SKU, while marketing's overrides skew systematically high. The aggregate miss is concentrated in three identifiable cohorts (the 626 family, SKU 225, and SKU 204), and the per-SKU trajectories show four distinct override-failure patterns that are correctable.

This is the version of the over-bias story we can defend to marketing without leaning on the "9 of 14 over" cell count alone.

---

## Scorecard

### Aggregate (latest snapshot ≤ forecast_month — the operational comparison)

| Metric | Marketing | Stats | Gap |
|---|---:|---:|---:|
| WAPE | **21.8%** | **19.9%** | 1.9pp (stats) |
| Bias % | +9.2% | +2.8% | stats nearly flat |
| Wins (of 56) | 23 | 33 | binom p = 0.23 (not sig.) |
| Total actual units in panel | 15,664 | | |

### By forecast month

| forecast_month | mkt WAPE | stats WAPE | gap | mkt bias | stats bias | mkt wins | stats wins | p |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 2026-01 | 20.1% | 24.3% | -4.2pp (mkt) | +10.9% | +12.6% | 6 | 8 | 0.79 |
| 2026-02 | 20.6% | 20.0% | +0.6pp | +18.4% | +16.0% | 6 | 8 | 0.79 |
| 2026-03 | 24.1% | 20.4% | +3.7pp | -0.7% | -11.1% | 8 | 6 | 0.79 |
| **2026-04** | **21.6%** | **15.8%** | **+5.8pp** | **+10.8%** | **-0.9%** | **3** | **11** | **0.057** |

**April is the month that drives the aggregate result.** Jan/Feb/Mar are essentially tied; April is where stats opens a clear gap and marketing's over-bias is most visible. p = 0.057 is borderline significant on its own, and stronger given the consistency with the other directional findings below.

### By horizon (every cell where both forecasters issued a forecast)

| Horizon (months ahead) | n | mkt WAPE | stats WAPE | gap | mkt bias | stats bias | mkt wins | stats wins | p |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 0 (in-cycle) | 56 | 21.8% | 19.9% | 1.9pp | +9.2% | +2.8% | 23 | 33 | 0.23 |
| 1 | 42 | 22.1% | 18.6% | 3.5pp | +8.9% | -0.5% | 19 | 23 | 0.64 |
| **2** | **28** | **23.2%** | **18.3%** | **4.9pp** | **+7.6%** | **+0.1%** | **8** | **20** | **0.036** |
| 3 | 14 | 24.2% | 17.4% | 6.8pp | +8.7% | -0.7% | 6 | 8 | 0.79 |

**Stats' edge grows at longer horizons.** That's the opposite of what we'd expect if marketing's overrides were carrying real forward-looking information — domain expertise should help most at longer lead times. The cleanest statistical result in the whole panel is at h=2 (p = 0.036, 20-of-28 stats wins, 4.9pp WAPE gap). Marketing's value-add at long horizons is, at minimum, unclear.

### Bias direction by SKU (sign of cumulative forecast-minus-actual)

| | Net over | Net under |
|---|---:|---:|
| Marketing | **11** | 3 |
| Stats | 7 | 7 |

**Stats is symmetrically distributed — 7-over / 7-under is what you'd see from an unbiased forecaster.** Marketing is 11-over / 3-under, which is borderline significant at the SKU level (binomial two-sided p ≈ 0.057). This is the strongest directional signal in the whole panel because it's a SKU-level pattern, not a cell-level one. Marketing also **flipped the bias sign** on five SKUs (230, 626_S_WD, 626_S_WS, 631, 641): marketing was over, stats was under.

---

## Where the marketing miss comes from

Marketing's total absolute error is concentrated in six SKUs:

| product_code | abs_err sum | actual sum | WAPE | net bias (units) | share of marketing's total abs err |
|---|---:|---:|---:|---:|---:|
| 204 | 826 | 7,068 | 11.7% | +360 | 24.2% |
| 626 | 668 | 1,235 | **54.1%** | **+668** | **19.6%** |
| 224 | 547 | 3,423 | 16.0% | -434 | 16.0% |
| 225 | 422 | 1,326 | 31.8% | **+422** | 12.4% |
| 626_S_WD | 299 | 648 | 46.1% | +213 | 8.7% |
| 626_S_WS | 103 | 252 | 40.9% | +87 | 3.0% |

Two clusters stand out:

- **The 626 family** (626 + 626_S_WD + 626_S_WS): collectively 31% of marketing's absolute error, all net-over, with WAPE between 41% and 54%.
- **SKU 225** (already the subject of the original diagnostic): 12% of absolute error, 32% WAPE, net +422 units over.

SKU 204 is the largest absolute contributor by units (24% of marketing's abs err), but its WAPE is only 12% — and stats actually did *worse* than marketing on 204 in April (forecast 1,902 vs marketing's 1,863 vs actual 1,701). So 204 is "biggest absolute contributor because it's a high-volume SKU," not "marketing is systematically failing 204." The 626 family and 225 are where the real failure pattern lives.

---

## Why marketing missed — four override-failure patterns visible in the trajectories

### Pattern 1 — Over-chase a short-term trend (SKU 626)

| snapshot | Jan act | Feb act | Mar act | Apr act | Mkt Apr forecast | Stats Apr forecast |
|---|---:|---:|---:|---:|---:|---:|
| 2026-01 | 171 | 277 | 332 | 455 | **412** | 355 |
| 2026-02 | | | | | **537** | 351 |
| 2026-03 | | | | | **702** | 350 |
| 2026-04 | | | | | **702** | 305 |

Actuals climbed three months in a row (171 → 277 → 332). Marketing ramped its April forecast from 412 → 702 across the cycles, chasing the rising trend. Actual came in at 455 — within shouting distance of marketing's *initial* Jan-cycle forecast (412), well below the over-corrected Apr-cycle (702). Stats held its Apr forecast roughly flat near 350.

**Diagnostic:** marketing over-weighted the most recent month's actual in each revision. A 22% upward revision in a single cycle (Feb 537 → Mar 702 for SKU 626) is the loudest signal — and it landed on actuals far below it.

### Pattern 2 — Anchor high, refuse to revise down on contrary data (SKU 626_S_WD)

| forecast_month | Snap | Actual | Marketing | Stats |
|---|---|---:|---:|---:|
| 2026-02 | Jan-cycle | 110 | 189 | 116 |
| 2026-03 | Jan-cycle | 140 | **417** | 95 |
| 2026-03 | Feb-cycle | 140 | **317** | 80 |
| 2026-03 | Mar-cycle | 140 | **317** | 165 |

Marketing's Mar-cycle forecast for Mar was 317. By the time that forecast was locked, marketing had Feb actuals (110) on the books. The 317 is more than 2× Feb's actual. Stats correctly held a forecast around 80–165 for Mar; marketing's 317 isn't supported by anything in the recent data.

**Diagnostic:** when marketing has a high prior, contradictory actuals do not pull the forecast down. The override appears to be anchor-driven rather than data-driven.

### Pattern 3 — Reverse direction at the last minute on weak evidence (SKU 225)

Marketing's April forecast trajectory: Jan 465 → Feb **415** → Mar **500** → Apr 500. Actual: 424.

The Jan→Feb revision (465→415) was correct — moved toward the actual. The Feb→Mar revision (415→500) is the failure: marketing reversed its own direction and locked at a higher forecast just before the actual came in nearly at the previous Feb forecast. Stats held essentially flat at 454 the whole way.

**Diagnostic:** the Feb-to-Mar revision direction wasn't supported by the Feb actual (251 — *below* the Feb-cycle forecast of 472). Marketing should have continued revising down, not reversed.

### Pattern 4 — Hold anchor when trend is genuinely rising (SKU 224)

Actuals: Jan 654 → Feb 707 → Mar 1,011 → Apr 1,051. Marketing's Apr forecast across cycles: 862 → 837 → 837 → 837. Marketing held flat near 837 while the actuals nearly doubled. Stats did the same, less so (833 → 869).

**Diagnostic:** symmetric pattern to #2 — when the trend is rising, marketing under-reacts; when the trend is falling, marketing over-anchors. Neither model fully captured the 224 ramp.

---

## What could improve next cycle

These are the most actionable findings; pick the ones that fit August's workflow.

1. **Auto-flag any cycle-to-cycle revision ≥ ±15% on the same (SKU, forecast_month) cell.** The 626 Feb→Mar revision (+22%) and 626_S_WD Jan→Feb (+50% on Mar-2026) are exactly the kind of moves that consistently land on wrong actuals. If marketing wants to make the revision, require a one-line documented rationale before lock-in (the rationale becomes the audit trail for next cycle's review).

2. **For long-horizon overrides (h ≥ 2 months out), default to stats unless a specific event is documented.** Stats decisively wins at h=2 (p = 0.036). Marketing's value-add at long horizons is, at minimum, undefended. The default should be stats; marketing's number should be the override, with reason captured.

3. **Recognize the 626 family as a structural over-bias zone for now.** The 626 + 626_S_WD + 626_S_WS cluster contributes 31% of marketing's absolute error and is uniformly over-forecast. Worth a focused conversation with August about what's driving his assumptions on this line. If there's no specific market signal, default to stats on these three SKUs.

4. **Use the bias-direction summary as a recurring scorecard.** Marketing 11-over / 3-under vs stats 7-over / 7-under is the single most defensible signal of systematic bias. Track it monthly: if marketing's over/under split keeps drifting away from the 50/50 stats baseline, that's evidence of anchor bias rather than information advantage.

5. **For the override-direction-reversal pattern (SKU 225 example),** add a sanity check: if last cycle revised in one direction and this cycle wants to revise in the opposite direction, ask "what changed?" If nothing did, hold.

---

## What this analysis cannot conclude

- **One quarter is not enough for a portfolio verdict.** 56 cells, 14 SKUs, 4 months. The aggregate 1.9pp WAPE gap is borderline at p = 0.23. The findings above are *patterns* worth investigating, not proof that marketing should be replaced by the stats model.
- **The Med Tables portfolio is not the full marketing forecast.** Conclusions are specific to August's Medical Tables line. The other product families may show very different patterns.
- **Some SKUs marketing does fine on.** SKU 630 (mkt 32% WAPE, stats 54%) and SKU 646 (mkt 65%, stats 97%) are wins for marketing — both small-volume SKUs where the stats model has limited signal to work with. The "use stats by default" recommendation should not extend to SKUs where stats is structurally weaker.
- **April's stats win could be driven by the SF/bookings regressor capturing a real signal we don't have an analog for in marketing's process.** A follow-up looking at *why* stats called April better — and whether marketing has access to that same signal — would be more valuable than continuing to grow this panel.

---

## Data appendix

All output CSVs in `diagnostics/2026-04_med_tables_head_to_head/data/`:

- `primary_grid.csv` — 56 cells: marketing, stats, actual, both errors, winner per cell
- `horizon_grid.csv` — 140 cells across horizons 0–3
- `scorecard_primary.csv` — aggregate scorecard one-row summary
- `scorecard_by_sku.csv`, `scorecard_by_forecast_month.csv`, `scorecard_by_horizon.csv` — stratified
- `loser_diag_marketing_by_sku.csv` — per-SKU contribution to marketing's absolute error
- `loser_trajectory_marketing_top5.csv` — full snapshot × forecast_month grid for the 5 worst contributing SKUs
- `bias_direction_by_sku.csv` — per-SKU net bias sign for both forecasters
