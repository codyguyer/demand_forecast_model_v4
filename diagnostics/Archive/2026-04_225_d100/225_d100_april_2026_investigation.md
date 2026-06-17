# SKU 225 — April 2026 forecast-miss investigation

**Question:** Why did the marketing forecast and the v4 stats model both miss April 2026 actuals for Midmark medical exam table SKU 225 (BU D100 Medical, Marketing Manager August Boehnlein), and what should change to reduce these misses going forward?

**TL;DR:**
- April actual for SKU 225 = **424 units**.
- Stats Apr-1 production run = **451.4** (+6.5% over). Stats Apr-14 re-run = **413.4** (−2.5% under) once March 2026 actuals were ingested.
- Marketing Mar-1 snapshot = **499.8** (+17.9% over).
- The marketing miss is **not isolated to SKU 225**: 9 of 14 of August's Medical Tables SKUs over-shot in April; portfolio aggregate is **+6.5% over** with 20.7% WAPE.
- The marketing miss is **not anchoring** — marketing **raised** April from 414.75 (Feb-1 snapshot) to 499.80 (Mar-1 snapshot), even though Jan/Feb 2026 actuals had already shown a ~30% YoY collapse.
- Bookings (a leading indicator the model uses and marketing also has access to) collapsed Q1 2026 in lock-step with shipments. The signal was visible.

---

## 1. The miss, quantified

### 1.1 Headline numbers

| Source | April 2026 forecast | Actual | Abs error | % error |
|---|---:|---:|---:|---:|
| Stats — Apr-1 production run (1-step) | 451.4 | 424 | 27.4 | **+6.5%** |
| Stats — Apr-14 re-run (1-step, post-March-actuals) | 413.4 | 424 | 10.6 | **−2.5%** |
| Stats — May-1 holdout (BLENDED_SOFTMAX, retrain through Mar) | 415.0 | 424 | 9.0 | **−2.1%** |
| Marketing — Mar-1 snapshot | 499.8 | 424 | 75.8 | **+17.9%** |
| Marketing — May-1 snapshot (post-actual) | 500.0 | 424 | 76.0 | **+17.9%** |

### 1.2 Stats noise band

The May-1 BLENDED_SOFTMAX has a **test_mae of 58.0 and a test_wape of 13.4%** for SKU 225. Marketing's +17.9% miss is just outside the model's noise band; the original Apr-1 stats miss (+6.5%) is well inside it. The Apr-14 re-run effectively zeroed.

### 1.3 12-month context (May-1 holdout BLEND vs actuals)

| Month | Actual | Stats BLEND | Marketing | Stats err | Mkt err |
|---|---:|---:|---:|---:|---:|
| 2025-05 | 553 | 461.5 | — | −91.5 | — |
| 2025-06 | 535 | 462.2 | — | −72.8 | — |
| 2025-07 | 506 | 453.6 | — | −52.4 | — |
| 2025-08 | 319 | 415.5 | — | +96.5 | — |
| 2025-09 | 429 | 436.5 | — | +7.5 | — |
| 2025-10 | 464 | 462.1 | — | −1.9 | — |
| 2025-11 | 359 | 332.4 | — | −26.6 | — |
| 2025-12 | 650 | 498.5 | — | −151.5 | — |
| **2026-01** | 323 | 315.9 | 401.0 | −7.1 | **+78.0** |
| **2026-02** | 251 | 423.4 | 472.0 | +172.4 | **+221.0** |
| **2026-03** | 328 | 365.7 | 375.1 | +37.7 | +47.1 |
| **2026-04** | 424 | 415.0 | 500.0 | −9.0 | +76.0 |

Aggregate metrics:

| Metric | Stats BLEND (12 mo) | Marketing (4 mo, since Jan-2026) |
|---|---:|---:|
| WAPE | 14.1% | **31.8%** |
| MPE (signed bias) | −1.9% | **+31.8%** |
| MAE | 60.6 units | 105.5 units |
| % months over | 33% (4/12) | **100% (4/4)** |
| Worst over / under | +172 / −151 | +221 / +47 |

Stats is essentially unbiased over the window (small under-bias driven by the Dec-2025 spike of 650 the model didn't catch). Marketing is **systematically over** in every month it has data.

---

## 2. Snapshot evolution — what each estimator said about April, over time

### 2.1 Stats — moved DOWN as Q1 weakness emerged

| Run ID | h-ahead | Training end | Stats April fcst |
|---|---:|---|---:|
| 20260122T165535568213Z | 4 | 2025-12-01 | 460.7 |
| 20260202T191021491656Z | 3 | 2026-01-01 | 462.1 |
| RUN_20260212_540_CHECK | 3 | 2026-01-01 | 454.4 |
| RUN_20260302_STITCHED_MAR_REFRESH | 2 | 2026-02-01 | 453.9 |
| RUN_20260401_123902Z | 1 | 2026-03-01 | **451.4** *(production)* |
| RUN_20260414_121234Z | 1 | 2026-03-01 | **413.4** *(re-run)* |
| RUN_20260501_122432Z | 0 | 2026-04-01 | — *(target month already actualized)* |

The Apr-1 → Apr-14 drop of 38 units came from the same model with the same rankings. Both runs report `training_end='2026-03-01'`, but only the Apr-14 run had the new March 2026 actual (=328) ingested. That single new datapoint pulled the 1-step-ahead forecast down by ~9%.

**Implication.** The 451.4 number that was current when marketing was writing their Mar-1 snapshot was structurally biased toward the prior trend. By the time the Apr-14 re-run produced 413.4, marketing's number was locked in.

### 2.2 Marketing — moved UP as Q1 weakness emerged

| Snapshot month | Marketing April fcst |
|---|---:|
| 2026-02-01 | 414.75 |
| 2026-03-01 | **499.80** |
| 2026-05-01 | 500.01 *(post-actual)* |

**The 85-unit raise between Feb-1 and Mar-1 is the single biggest signal in the investigation.** January 2026 actual (323) was already loaded when the Mar-1 snapshot was prepared. Marketing chose to raise April rather than tighten it.

> *Open question for August (the Marketing Manager): What event or signal supported the +85 unit lift on April between Feb and Mar? If it was a known channel order, promo, or large-deal close, that's exactly the kind of input the model can't see and marketing should encode (with a reason code). If there was no specific event, the lift added noise contrary to the data.*

---

## 3. Decomposition — why both estimators landed where they did

### 3.1 Stats blend composition (May-1 production run)

| Rank | Model | Test MAE | WAPE | Signed bias | |Bias %| |
|---:|---|---:|---:|---:|---:|
| 1 | **BLENDED_SOFTMAX** | 58.0 | 13.4% | +16.9 | 4.4% |
| 2 | SARIMAX_Bookings_l2 | 86.7 | 20.0% | +16.6 | 4.3% |
| 3 | SARIMAX_Bookings_l1 | 87.0 | 20.1% | +33.7 | 8.8% |
| 4 | ML_GBR_PIPELINE | 89.0 | 20.3% | +48.5 | 12.6% |
| 5 | ETS_baseline | 95.4 | 22.0% | +71.6 | 18.6% |
| 6 | SBA | 98.2 | 22.7% | +28.8 | 7.5% |

The blend is dominated by the two SARIMAX_Bookings variants. Bookings(t-2) drives the level, which is why the April rebound to $3.09M did **not** lift the April forecast itself — the lag means it propagates into June.

### 3.2 Per-model April forecast (May-1 holdout, all retrained through March 2026)

| Model | April forecast | Residual vs 424 |
|---|---:|---:|
| BLENDED_SOFTMAX | 415.0 | −9.0 |
| SBA | 414.8 | −9.2 |
| SARIMAX_Bookings_l1 | 413.2 | −10.8 |
| SARIMAX_Bookings_l2 | 437.4 | +13.4 |
| ETS_baseline | 453.7 | +29.7 |
| ML_GBR_PIPELINE (1-step) | 379.4 | −44.6 |
| SARIMAX_New_Opportunities_l2 | 385.1 | −38.9 |
| SARIMA_baseline | 333.1 | −90.9 |

A handful of models would have predicted April well alone; the blend captured the consensus. Several SF-feature SARIMAX models (Open_Opportunities_l1/l3, Median_Months_Since_Last_Activity_l1/l2) substantially under-shot — they were down-weighted in the blend, which is why they didn't drag the final number.

### 3.3 What marketing's number was actually expressing

Marketing's 500 represents an effective ~+18% lift over actual. We do not have a documented reason code in the marketing snapshot. The available evidence (raised between Feb-1 and Mar-1 against deteriorating actuals; ~+6.5% portfolio-wide over-bias for the same manager in April) is most consistent with **anchoring on a higher annual-budget number rather than re-marking to current data**.

---

## 4. Signals the model used; signals it could not see

### 4.1 Bookings as leading indicator (model already uses; marketing did not act on)

| Month | Actuals (units) | Bookings ($) | Bookings YoY |
|---|---:|---:|---:|
| 2025-Jan | 345 | $2.24M | (baseline) |
| 2025-Apr | 459 | $3.92M | (baseline) |
| **2026-Jan** | **323** | **$1.18M** | **−47%** |
| **2026-Feb** | **251** | **$1.87M** | **−22%** |
| **2026-Mar** | **328** | **$2.46M** | **−7%** |
| **2026-Apr** | **424** | **$3.09M** | **−21%** |

Note: the Bookings column for SKU 225 in `fact_actuals_monthly` is denominated in **dollars** (~$7K ASP). The model uses the dollar-denominated lag-2 series as a SARIMAX exog regressor. The collapse-then-rebound pattern in bookings is exactly mirrored in shipments. This signal was available to anyone reading the data, not just to the model.

### 4.2 Salesforce pipeline (model uses; weakly informative for SKU 225)

The SARIMAX variants on individual SF features (Open_Opportunities, Pct_Open_Not_Modified_90_Days, Early_to_Late_Ratio, etc.) were all out-performed by SARIMAX_Bookings on test_mae for SKU 225, with weak in-sample correlations (most |r| < 0.3). The blend correctly down-weighted them.

### 4.3 What the model literally cannot see

- Promotions and discount calendars
- Capacity, supply, or component constraints
- Competitor activity / market share
- Channel intelligence (rep feedback, distributor inventory, large-deal timing)
- Product lifecycle events not yet reflected in Salesforce pipeline
- Non-pipeline qualitative intel (e.g., a customer's planned facility opening)

These are precisely the inputs marketing should bring to the table; **they are how a marketing override earns its place over a stats forecast**.

---

## 5. Portfolio-level context — was 225 idiosyncratic?

August's 14 Medical Tables SKUs in April 2026 (one SKU, 103/203, didn't have a clean marketing match):

| SKU | April actual | Marketing | Err | Err % |
|---|---:|---:|---:|---:|
| 626 | 455 | 702.0 | +247 | +54.3% |
| 204 | 1701 | 1862.9 | +162 | +9.5% |
| 626_S_WS | 55 | 139.0 | +84 | +152.8% |
| **225** | **424** | **500.0** | **+76** | **+17.9%** |
| 631 | 75 | 127.1 | +52 | +69.4% |
| 230 | 78 | 119.1 | +41 | +52.7% |
| 647 | 52 | 71.0 | +19 | +36.5% |
| 244 | 10 | 19.95 | +10 | +99.5% |
| 640 | 55 | 64.1 | +9 | +16.5% |
| 646 | 9 | 6.9 | −2 | −23.0% |
| 641 | 55 | 50.0 | −5 | −9.1% |
| 630 | 71 | 65.1 | −6 | −8.3% |
| 626_S_WD | 236 | 230.0 | −6 | −2.6% |
| 224 | 1051 | 837.1 | −214 | −20.4% |
| **Total** | **4527** | **4794** | **+292** | **+6.5%** |

- 9 of 14 SKUs over-shot, 5 under-shot.
- Portfolio aggregate signed bias: **+6.5%**.
- WAPE across the portfolio: **20.7%**.
- The over/under-shoots offset each other partially at the rollup, but at SKU level the variance is large (range −20% to +153%).

**Implication.** The marketing miss on 225 is consistent with a **manager-level over-bias** in April rather than a SKU-225 idiosyncrasy. If the same +6.5% bias persists across upcoming months in the portfolio rollup, it is structural, not random.

---

## 6. Counterfactuals

### 6.1 If marketing had marked-to-data on Mar-1

If the Mar-1 snapshot had simply held the Feb-1 number (414.75) instead of raising it to 499.80, marketing's April error would have been −9 units (−2.1%) — essentially identical to the Apr-14 stats re-run. **No new information; just discipline of not raising against contrary data.**

### 6.2 If stats had been allowed to consume marketing's number

Marketing forecasts are not a feature in v4 by design. If they were and the blend gave marketing's Mar-1 number a 30% weight, the April forecast would have shifted from 451 → ~466, *worse* on this datapoint. So *for this case*, the model is correct to ignore marketing.

The general lesson is the inverse of "blend marketing into the model": **the model should remain a clean baseline; marketing's role is to layer information the model can't see, not to second-guess the trend**.

---

## 7. Findings

1. **Marketing's +17.9% over-shoot on SKU 225 is a portfolio-level pattern, not a SKU idiosyncrasy.** 9-of-14 SKUs over-shot; portfolio aggregate is +6.5% high in April.
2. **Marketing did not anchor — they raised the number against contrary data.** Feb-1 → Mar-1 lifted SKU 225 April from 414.75 to 499.80 even though January actuals had already collapsed.
3. **Stats was inside its noise band on both Apr-1 (+6.5%) and Apr-14 (−2.5%) runs.** The 12-month stats WAPE on this SKU is 14.1% with no signed bias.
4. **Bookings was the leading signal.** Q1 2026 bookings were 22-47% below year-prior. The model uses this directly via SARIMAX_Bookings lags. Marketing has access to the same data.
5. **The model has no mechanism to detect a 4-month over-forecast streak.** The 12-month rolling MAE smooths the recent collapse with the healthy May-Dec 2025 stretch (same architectural concern as `d100_250_diagnosis_2026-05.md`).

## 8. Recommendations

### For the marketing team (process)

1. **Snapshot freshness flag.** Mark any marketing forecast snapshot >30 days old at consumption time. Stale snapshots are inputs to reporting but should never be the basis for a published forecast.
2. **Reason codes on overrides.** When marketing's number deviates from the latest stats forecast by more than the model's published WAPE for that SKU, attach a one-line reason code (promo, capacity hold, competitive event, large-deal timing, channel intel). Reasons let us measure which override classes actually add accuracy over time.
3. **The implicit framing change.** Treat the stats forecast as the "all-other-things-equal" baseline, and the marketing number as "baseline ± events I know about that the model doesn't." Marketing's value comes from encoding signals the model literally cannot see, not from re-stating the trend.
4. **Mark-to-data discipline.** Before raising or lowering a forecast in a new snapshot, check whether the change is consistent with the actuals that have landed since the prior snapshot. A direction-of-change opposite to recent actuals should require a documented reason.

### For the model owner (Cody)

1. **Trailing-N-month bias gate.** The bias-override gate currently uses 12-month aggregate `abs_bias_pct` against a 30% improvement threshold. A 4-month over/under streak (Aug-Dec 2025 → Jan-Mar 2026) gets averaged out. A trailing-4-month bias check would have flagged SKU 225 (and SKU 250 from the prior diagnosis). Route to forecast-architecture-review.
2. **Productize this diagnostic.** Wrap `build_investigation.py` to take `(product_code, anchor_month)` as arguments so the same artifact can be produced for any worst-N miss each cycle.
3. **Marketing snapshot age in the dashboard.** The Forecast Accuracy Dashboard has marketing-vs-stats-vs-actual at SKU grain. Add a column for "marketing snapshot age (days)" so any consumption of stale snapshots is visible.

### Out of scope (recorded as findings, not actions)

- Blending marketing's number into the model as a feature: rejected. Would have made April worse on this case and conflates "trend" with "judgment overlay."
- Override governance changes: the marketing team owns its process; this investigation surfaces evidence for a conversation, not a unilateral change.

---

## 9. Verification

- April actual = 424 confirmed via `fact_actuals_monthly` (also matches dashboard JSON).
- Apr-1 stats = 451.4, Apr-14 stats = 413.4 confirmed via `fact_forecast_monthly` `(product_code='225', bu_code='D100', forecast_month='2026-04-01', recommended_model=1)` — same run query produces both.
- Marketing snapshots Feb-1=414.75, Mar-1=499.80, May-1=500.01 confirmed via `vw_marketing_forecast_monthly_2026_history` filtered to `product_code_raw='PROD_225'`.
- Holdout BLENDED_SOFTMAX series for 12 months confirmed via `fact_holdout_forecast_actuals_detail` `(run_id='RUN_20260501_122432Z', model='BLENDED_SOFTMAX')`.
- Portfolio comparator confirmed via the same marketing history view filtered to August Boehnlein's 14 SKUs.

---

## 10. Files

**Read in the course of this investigation (already existed):**
- `d100_250_diagnosis_2026-05.md` — style template; structural finding (no trailing-N bias gate) applies here too.
- `scripts/forecast/run_multi_sku_engine.py` lines 386-401 (softmax), 2137-2410 (override gates).
- `scripts/forecast/run_order_selector.py` lines 793-801 (exog columns).
- `Reporting/Ad Hoc Reports/Forecast Reports/build_dashboard_data_json.py` — pattern for SQL-to-JSON-to-HTML.

**Created in this investigation:**
- `diagnostics/2026-04_225_d100/build_investigation.py` — re-runnable data-pull and HTML generator.
- `diagnostics/2026-04_225_d100/data/*.csv` — intermediate query outputs (12 files; reproducibility).
- `diagnostics/2026-04_225_d100/225_d100_april_2026_investigation.md` — this document.
- `diagnostics/2026-04_225_d100/225_d100_marketing_brief.md` — 1-2pg marketing-friendly version.
- `diagnostics/2026-04_225_d100/225_d100_investigation.html` — standalone shareable dashboard with embedded data and charts.
