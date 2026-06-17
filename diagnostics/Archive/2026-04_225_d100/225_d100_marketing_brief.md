# April 2026 forecast — Medical Tables, brief for the marketing team

**Subject SKU:** 225 (Midmark medical exam table). **Manager:** August Boehnlein. **BU:** D100.

## What happened in April

| Source | April forecast | April actual | Error | % error |
|---|---:|---:|---:|---:|
| Stats — Apr-1 production run | 451 | 424 | +27 | +6.5% |
| Stats — Apr-14 re-run *(same model, after Mar actuals landed)* | 413 | 424 | −11 | −2.5% |
| Marketing — Mar snapshot | 500 | 424 | +76 | **+17.9%** |

Marketing over-shot SKU 225 by ~76 units. **The same pattern shows up across the portfolio**: 9 of August's 14 Medical Tables SKUs over-shot in April; the portfolio aggregate marketing number was +6.5% high.

## The framing matters more than the number

This is not a "stats was right, marketing was wrong" story. Both forecasts are estimators with different blind spots; April happened to be a month where stats was inside its noise band and marketing was outside. **Next month it could flip.**

The durable improvement is to use the two forecasts the way they were designed:

- **Stats is the trend baseline.** It learns from monthly history, bookings, and 7+ Salesforce pipeline features. It picks among 18 candidate models per SKU and blends them. For SKU 225, its 12-month WAPE is 14.1% with no signed bias.
- **Marketing's job is to layer signals stats can't see.** Promotions, capacity holds, competitor activity, channel intel, large-deal timing, product lifecycle events not yet reflected in pipeline. *That's* where marketing's value lives.

When marketing's number only restates the trend (or moves opposite to data), it adds noise on top of the model. When marketing's number encodes something the model literally cannot see, it adds signal.

## What the data shows about April specifically

1. **The Q1 collapse was real and visible in bookings before April started.** January 2026 bookings for SKU 225 were $1.18M — about half the typical month. February bookings were still 22% below year-prior. The model uses bookings as a leading indicator (lag-2 in SARIMAX) and it captured the weakness. **Marketing has access to the same bookings data.**

2. **Marketing raised April between snapshots, against the data.**

   | Snapshot | Marketing's April number |
   |---|---:|
   | Feb-1 snapshot | 414.75 |
   | Mar-1 snapshot | **499.80** *(+85 vs Feb)* |
   | May-1 snapshot | 500.01 *(post-actual)* |

   Between Feb-1 and Mar-1, January 2026 actuals (323) had landed and showed a ~30% YoY decline. Yet marketing raised April by 85 units. **What event supported that increase?** If it was a known promo, channel order, or large deal, that's exactly the kind of signal the model can't see and that marketing should encode (with a reason code). If there was no specific event, the lift was anchoring against contrary data.

3. **Stats moved the other direction over the same window:** 460 → 462 → 454 → 451 → 413 (after March actuals were ingested). The model was tracking the deteriorating Q1 reality.

4. **The portfolio-level pattern is consistent over-bias.** 9 of 14 SKUs over-shot. Aggregate +6.5% high, 20.7% WAPE. The over/under offset partially in the rollup, but at SKU level the variance is large.

## What we'd like to change going forward

1. **Snapshot freshness flag.** Any marketing forecast snapshot used for reporting that's >30 days old gets flagged. Stale snapshots should never be the basis for a published forecast.
2. **Reason codes on overrides.** When marketing's number deviates from the latest stats forecast by more than the model's published WAPE, attach a one-line reason: *promo / capacity / competitive / channel intel / large-deal timing*. Reasons let us measure over time which override classes actually add accuracy.
3. **Mark-to-data discipline.** Before raising or lowering a forecast in a new snapshot, check whether the change is consistent with the actuals that have landed since the prior snapshot. A direction-of-change opposite to recent actuals should require a documented reason.
4. **Implicit framing change.** Treat the stats forecast as the "all-other-things-equal" baseline, and the marketing number as "baseline ± events I know about that the model doesn't."

## What the model owes you in return

We are also working on a structural fix on the model side: the current model-selection logic uses a 12-month rolling MAE, which can smooth over a 4-month over- or under-forecast streak. We are looking at a trailing-4-month bias check that would flag SKUs like 225 (and 250 from a separate diagnosis) earlier.

We will also start tracking marketing snapshot age in the Forecast Accuracy Dashboard so that any consumption of stale snapshots is visible.

## What this brief is not

A single month does not prove marketing is systematically biased high. The 12-month view is what we should use to track whether marketing's overrides are adding signal or noise across the portfolio over time. April 2026 is one strong data point; let's revisit the same metrics in 60 and 90 days to see whether the pattern holds.

---

**For the conversation, the one-question version:**

> *On Mar-1, the bookings + actuals data for SKU 225 was telling us "Q1 is collapsing — Q2 will rebound to normal levels but not above." Marketing raised April from 414.75 to 499.80 in that same snapshot. **What signal drove that decision?** If we can name it, we can decide whether to encode it for next time. If we can't, we should expect to anchor closer to the model's number going forward.*
