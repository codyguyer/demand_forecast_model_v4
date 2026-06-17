# SKU 225 (D100) — Feb–May 2026 cumulative forecast-miss investigation (deep dive)

**Audience:** Demand Planning / Sales Ops (internal) · **Window:** Feb–May 2026 ·
**Companion to:** the single-month `2026-04_225_d100` report and the interactive
`225_d100_q2_cumulative_investigation.html`.

## Why this report exists

225 was originally investigated for its April miss. But the reason it stands out in the portfolio
is the **cumulative** quarter, not April alone: it carries one of the largest Feb–May misses among
Med Tables SKUs. The single-month report under-states the issue because April happened to be the
one month the stats model nearly nailed (413 vs 424). Read across the quarter, both estimators ran
systematically high.

## Headline numbers (units, SKU 225 / D100)

| Month | Actual | Stats | Stats err | Marketing | Mkt err |
|------:|------:|------:|----------:|----------:|--------:|
| Feb | 251 | 458 | +207 | 472 | +221 |
| Mar | 328 | 407 | +79 | 375 | +47 |
| Apr | 424 | 413 | −11 | 500 | +76 |
| May | 357 | 452 | +95 | 408 | +51 |
| **Σ** | **1,360** | **1,730** | **+370** | **1,755** | **+395** |

- **Cumulative WAPE:** stats 28.8%, marketing 29.0%.
- **Cumulative signed bias:** stats +27.2%, marketing +29.0%.
- **Months over-forecast:** marketing 4/4, stats 3/4 (April is stats' only non-over month).

Source of truth: the head-to-head **primary grid** (`build_head_to_head` in the
`2026-05_med_tables_head_to_head` sibling), so these figures and the head-to-head section agree by
construction. Stats = latest run ≤ each target month; marketing = latest snapshot ≤ each target
month (the value committed in that month's final cycle).

## The finding: consistency, not a single decision

The April report's spine was one inflection (the March-cycle raise). That framing does not survive
the quarter. The Feb–May spine is **repetition**: 225 was over-forecast in the same direction four
months running, each month locked in its own final cycle, by both estimators. A one-directional
error that recurs every cycle is a calibration signal — the baseline run-rate, not any single
month's call.

Per-month direction:
- **Feb / Mar / May** — both stats and marketing over.
- **Apr** — stats slightly under (−11), marketing over (+76). Even here the quarter nets to a
  consistent over-bias for both.

## Signals (Salesforce pipeline — required review)

Across Feb–May the leading indicators did not strengthen enough to justify forecasts ~28–29% above
actuals:
- **Open / new opportunities** drifted rather than ramped.
- **Factored pipeline vs actual shipments** (per-snapshot, by close month) tended to sit *above*
  the realized markers — the same over-direction as the forecasts.
- **Bookings / shipments ratio** drifted but did not invert: a volume story, not a mix shift.

Interpretation (which of the four pipeline/actual cases): **weakening-to-flat pipeline alongside
soft actuals** — demand genuinely softer than committed, not a fulfillment/install-timing artifact.

## Portfolio context

225 sits inside a portfolio-wide over-bias, not apart from it. Cumulative Feb–May, the Med Tables
panel's committed marketing ran **+13.7% over** at the rollup (16.2% WAPE), with **12 of 14 SKUs**
over cumulatively and a majority over in every month. 225's miss is sharper than the portfolio
average but directionally identical.

## Head-to-head (Jan–May panel, 14 SKUs × 5 months = 70 cells)

- Panel WAPE: marketing 23.9%, stats 18.9% (stats milder, both over).
- Per-SKU bias direction: marketing 11-over / 3-under vs stats 8-over / 6-under.
- WAPE-by-lead-time holds **May** constant (the cohort-composition rule) — pooling across forecast
  months would confound horizon with month mix.

## Architecture note (reference level)

The model's bias-override gate compares a **full-12-month** abs_bias_pct against an improvement
threshold. A four-month one-directional streak averages out inside a 12-month window and never
trips the gate — which is exactly why a quarter-length view is needed to surface 225's pattern.
Worth routing to forecast-architecture-review as a structural observation (not a per-run finding).

## Recommendations

1. **Treat a persistent same-direction miss as a baseline-calibration trigger** for both
   estimators, not a per-month event.
2. **Reason-code large overrides** so override classes can be measured for added accuracy over time.
3. **Track the per-SKU over/under split each cycle**; drift away from the roughly even stats
   baseline is evidence of anchor bias rather than information advantage.
4. **Keep recommendations SKU-specific** — some panel SKUs are genuine marketing wins where stats
   is structurally weak.

## Reproduce

```
python diagnostics/2026-05_225_d100_q2_cumulative_miss/build_investigation.py
```

Reads `.local/sql_connection.json`; writes intermediate CSVs to `./data/` and renders
`225_d100_q2_cumulative_investigation.html`. Pre-flight data checks:
`python diagnostics/2026-05_225_d100_q2_cumulative_miss/preflight_checks.py`.
