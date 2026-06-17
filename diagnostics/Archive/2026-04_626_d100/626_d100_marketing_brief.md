# April 2026 forecast — Medical Tables SKU 626, brief for the marketing team

**Subject SKU:** 626 (Midmark medical exam table). **Manager:** August Boehnlein. **BU:** D100.

## What happened in April

| Source | April forecast | April actual | Error | % error |
|---|---:|---:|---:|---:|
| Stats — April (published) | 305 | 455 | −150 | −32.9% |
| Marketing — March snapshot | 702 | 455 | +247 | **+54.3%** |

**This time, both estimators missed — in opposite directions.** Marketing was 54% high; stats was 33% low. Neither side alone was close.

This is a different pattern than the SKU 225 investigation from earlier in the cycle, where stats was inside its noise band and marketing was the dominant miss. The recommendations are similar on the marketing side.

## The pattern across the portfolio

- **SKU 626 is the largest absolute over-shoot in August's April portfolio (+247 units).**
- Across Jan-Apr 2026, **SKU 626 is responsible for 19.6% of marketing's total absolute error in this portfolio** — 54% WAPE, +668 units cumulative over.
- Marketing has been over on 626 in every month of 2026 (+130, +47, +244, +247 in Jan/Feb/Mar/Apr).
- At the portfolio level: stats WAPE 19.9% vs marketing 21.8% across the 14-SKU × 4-month panel. **Stats wins the portfolio by 1.9 pp.** Marketing is 11-over / 3-under across the panel; stats is 7-over / 7-under.

## What the data shows about April specifically

1. **The trend was rising, fast.** SKU 626 actuals went 171 → 277 → 332 → 455 across Jan–Apr 2026. That's a ~95% rise from January to March, then another 37% in April. **Marketing read the direction correctly.** The issue was magnitude.

2. **Marketing raised April aggressively across every cycle.**

   | Snapshot | Marketing's April number | Change |
   |---|---:|---:|
   | January | 412 | — |
   | February | 537 | +125 (+30%) |
   | March | **702** | +165 (+31%) |
   | April (post-cycle) | 702 | ≈0 |

   Total raise from January to March: **+290 units (+71%)**. The actual trend rate (January-March actuals: 171 → 332, +95%) was real, but the marketing forecast rate of change exceeded it. **Holding the February number (537) instead of raising would have cut April error from +247 to +82.**

3. **Bookings was the leading indicator for this SKU in February.** February 2026 bookings were $4.72M — 43% above year-prior, the strongest single-month positive signal in the window. The model uses bookings as a SARIMAX lag regressor, so February bookings feed directly into the April forecast. **The bookings signal was visible to anyone reading the data, including marketing.**

4. **The Salesforce pipeline grew significantly but is a weaker signal than it looks.** Sum_Total_Price grew from $26.4M to $45.7M between Oct-2025 and Apr-2026, and Open_Expected_Close_0_1_Months grew from 70 to 92. These are real signals, but the model has tested them across many months and finds the correlation with shipments is weak (most |r| < 0.3 for this SKU). Marketing may be putting more weight on these qualitatively than the data supports.

## What we'd like to change going forward

1. **Reason codes on overrides over a threshold.** The published April stats number was 305 and marketing's was 702 — a 397-unit divergence. For divergences that large, a one-line documented reason (promo / capacity / competitive / channel intel / large-deal timing) lets us measure over time which override classes actually add accuracy. Without it, we cannot tell signal from anchoring.
2. **Magnitude discipline on rising trends.** When the actuals trend is rising, the lift in the marketing snapshot should be bounded by the rate of change observed in the data, unless a specific event is documented. For 626, the actuals grew ~95% Jan→Mar; the marketing forecast grew ~70% Jan→Apr — the *forecast* moved faster than the *trend*, which usually overshoots.
3. **Snapshot freshness flag.** Any marketing forecast snapshot >30 days old at consumption time gets flagged. (Same recommendation as the 225 brief.)
4. **Implicit framing change.** Treat the stats forecast as the "all-other-things-equal" baseline, and the marketing number as "baseline ± events I know about that the model doesn't." Marketing's value lives in encoding signals the model literally cannot see, not in re-stating or amplifying the trend.

## The stats side also missed — in the other direction

The published April stats forecast was 305 against an actual of 455 — a 33% miss to the low side. The stats team is reviewing why the bookings signal (which was loud in February 2026) did not flow through into the April publish more strongly. This is on the stats team to investigate; surfacing it here so you know it's not an unaddressed gap.

## What this brief is not

A single month does not prove marketing is systematically biased high on 626, but Jan-Apr 2026 is now four consecutive months of substantial over-shoot. That is enough to call a pattern. The 12-month view will tell us whether marketing's overrides are adding signal or noise across the portfolio across cycles. **April 2026 plus the cumulative Jan–Apr WAPE of 54% on SKU 626 are the strong data points; let's revisit at 60 and 90 days to see whether the pattern persists or breaks.**

---

**For the conversation, the one-question version:**

> *The published stats forecast for SKU 626 April was 305 and marketing's March snapshot was 702 — a 397-unit divergence. The actual landed at 455, between the two. **What signal supported marketing's 702 number specifically — versus, say, the February number of 537 which would have come within 82 units of actual?** If we can name it, we can encode it. If we can't, we should expect the +71% Jan→Apr-forecast lift on a +60-something% Jan→Apr-actuals trend to overshoot again going forward.*
