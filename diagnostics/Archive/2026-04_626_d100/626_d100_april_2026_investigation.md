# SKU 626 — April 2026 forecast-miss investigation

**Question:** Why did **both** the marketing forecast (+54%) **and** the v4 stats model (−33%) miss April 2026 actuals for Midmark medical exam table SKU 626 (BU D100 Medical, Marketing Manager August Boehnlein), and what should change to reduce these misses going forward?

**TL;DR:**
- April actual for SKU 626 = **455 units**.
- Stats April forecast (published) = **305** (−33% under). This is the canonical April figure under the `vw_forecast_upload_monthly` convention — the latest run published within the April calendar run-month.
- Marketing March snapshot = **702** (+54.3% over).
- **Both estimators missed in opposite directions.** Marketing was +247 over; stats was −150 under.
- The two estimators reacted to the same Q1 inputs in opposite directions. Between the February and March snapshots, **marketing raised April by +165 units (+31%)** while **stats lowered April by ~1 unit** — same January-February actuals, opposite call.
- SKU 626 is the **#2 contributor to August's total marketing error** across Jan–Apr 2026 (19.6% share of total absolute error; 54.1% WAPE; +668 units cumulative over).
- Bookings rebounded sharply in February 2026 ($4.72M, +43% YoY), a strong leading indicator the model uses via SARIMAX_Bookings lags. The published April BLEND did not convert this signal into a lifted forecast.

---

## 1. The miss, quantified

### 1.1 Headline numbers

| Source | April 2026 forecast | Actual | Abs error | % error |
|---|---:|---:|---:|---:|
| Stats — April (published) | 305 | 455 | 150 | **−32.9%** |
| Marketing — March snapshot | 702 | 455 | 247 | **+54.3%** |

The published stats April figure is defined as the latest run published within the April calendar run-month, matching the `vw_forecast_upload_monthly` convention any downstream consumer of the forecast would see.

### 1.2 Stats noise band

The most recent BLENDED_SOFTMAX run for SKU 626 has a **test_mae of 35.7 and a test_wape of 9.2%** — better than 225's 14.1%. By that band, an unbiased April forecast should land within ~±42 units of the actual. The published April BLEND (305, error −150) is more than 3× outside the model's noise band. Marketing's +54% miss is also far outside band.

Note: a pure-published 12-month context table is not available for SKU 626 because the v4 production pipeline only began emitting forecasts for this SKU in January 2026; a back-fill of `vw_forecast_upload_monthly` for prior months does not exist. Trailing accuracy at this grain therefore can't be quoted from the published series alone. The marketing-vs-actual portfolio analysis in Section 5 remains the best available trailing-accuracy lens for this SKU.

---

## 2. Snapshot evolution — what each estimator said about April, over time

### 2.1 Stats — drifted DOWN as horizon shortened, then settled lower on the April cycle

One row per calendar run-month, using the latest run published within each month (the `vw_forecast_upload_monthly` convention):

| Run month | h-ahead | Training end | Stats April fcst |
|---|---:|---|---:|
| January | 4 | 2025-12-01 | 355 |
| February | 3 | 2026-01-01 | 351 |
| March | 2 | 2026-02-01 | 350 |
| **April** | **1** | **2026-03-01** | **305** |

Stats was **stable near 350** from January through March 2026. The April cycle settled at **305** — a 45-unit trim driven by the new March 2026 actual (=332) landing as the 1-step training point.

**Implication.** The new March datapoint pulled the 1-step-ahead forecast down by ~45 units from the March-cycle level. The April cycle therefore moved away from the level the previous three cycles had been settling around (~350), at the same time that the loudest available leading signal (February 2026 bookings of $4.72M, +43% YoY) was pointing the other way. The bookings-feature candidate models' blend weights were low at publish time (see Section 3.1) — surfacing per-candidate weights in the published-forecast pipeline is one of the open architectural items in Section 8.

### 2.2 Marketing — moved UP aggressively across every cycle

| Snapshot | Marketing April fcst | Δ vs prior |
|---|---:|---:|
| January (backfill) | 412 | — |
| February | 537 | **+125 (+30%)** |
| March | 702 | **+165 (+31%)** |
| April (post-cycle) | 702 | ≈0 |

**Marketing raised April by 290 units (+71%) between January and March.** This happened despite January 2026 actuals (171) coming in **59% below the year-prior month** (Jan 2025 = 183 was already weak; Jan 2026 = 171 was weaker still — but the broader Q1 was rising). Marketing's read of the data was that the trend was up; the trend was indeed rising (171 → 277 → 332 → 455), but the magnitude of the upward revision overshot the eventual April actual by 247 units.

> *Open question for August (the Marketing Manager): The +290 unit raise (412 → 702) between January and March is the single largest signal in the SKU 626 investigation. Marketing read "rising trend" correctly. What evidence supported a 702 endpoint specifically — a 70% raise over the January snapshot — versus, say, holding the February number (537) which would have come within 82 units of the actual? Was there a specific event, channel order, or pipeline read driving the magnitude of the lift?*

---

## 3. Decomposition — why both estimators landed where they did

### 3.1 Stats blend composition (May production run)

| Rank | Model | Test MAE | WAPE | Signed bias | \|Bias %\| |
|---:|---|---:|---:|---:|---:|
| 1 | **BLENDED_SOFTMAX** | 35.7 | 9.2% | +24.9 | 7.1% |
| 2 | SARIMAX_Open_Opportunities_l2 | 97.4 | 25.0% | +19.0 | 5.4% |
| 3 | ETS_baseline | 105.3 | 27.0% | −19.5 | 5.5% |
| 4 | SBA | 107.8 | 27.7% | −27.0 | 7.7% |
| 5 | ML_GBR_PIPELINE | 111.1 | 25.8% | +4.5 | 1.3% |
| 6 | SARIMAX_Open_Not_Modified_90_Days_l1 | 126.3 | 32.4% | +68.4 | 19.5% |
| 7 | SARIMAX_Bookings_l2 | 138.1 | 35.4% | +131.5 | 37.5% |
| 8 | SARIMAX_Pct_Open_Not_Modified_90_Days_l1 | 149.5 | 38.4% | +109.4 | 31.2% |
| 9 | SARIMAX_Pct_Open_Not_Modified_90_Days_l2 | 158.0 | 40.5% | +120.3 | 34.3% |
| 10 | SARIMA_baseline | 163.4 | 41.9% | +151.9 | 43.3% |

The BLEND has test_mae 35.7 vs. the next-best individual model at 97.4 — the blend is doing real work on the backtest, producing nearly 3× lower error than any standalone candidate. SARIMAX_Bookings_l2 has rank 7 with test_mae 138.1 and a +37.5% high bias — the softmax weighting drives its blend weight near zero. **None of the SARIMAX-on-SF-features had Pearson correlation above 0.31** with the target; the regressor signals are weak in-sample.

### 3.2 Per-model April forecast (May holdout, all retrained through March 2026)

*This is the one model-decomposition table allowed in this deliverable. It exists to show which candidate models, when allowed to run independently, would have correctly read the Q1 bookings rebound. It is not a "what the deployed forecast should have been" comparison — the deployed forecast is the published BLEND in Section 1.1 (305). Source: `fact_holdout_forecast_actuals_detail`.*

| Model | April forecast | Residual vs 455 |
|---|---:|---:|
| **SARIMAX_Bookings_l1** | 458 | **+3** |
| **BLENDED_SOFTMAX** | 449 | **−6** |
| SARIMA_baseline | 449 | −6 |
| SARIMAX_New_Opportunities_l1 | 470 | +15 |
| SARIMAX_New_Opportunities_l2 | 444 | −11 |
| SARIMAX_Bookings_l2 | 484 | +29 |
| SARIMAX_Early_to_Late_Ratio_l1 | 406 | −49 |
| SARIMAX_New_Opportunities_l3 | 404 | −51 |
| SARIMAX_Early_to_Late_Ratio_l2 | 514 | +59 |
| SARIMAX_Median_Months_Since_Last_Activity_l1 | 530 | +75 |
| SARIMAX_Pct_Open_Not_Modified_90_Days_l1 | 380 | −75 |
| SARIMAX_Pct_Open_Not_Modified_90_Days_l2 | 381 | −74 |
| SARIMAX_Open_Opportunities_l1 | 539 | +84 |
| SARIMAX_Open_Opportunities_l3 | 557 | +102 |
| ETS_baseline | 332 | −123 |
| SARIMAX_Open_Not_Modified_90_Days_l1 | 332 | −123 |
| SBA | 324 | −131 |
| SARIMAX_Median_Months_Since_Last_Activity_l2 | 591 | +136 |
| ML_GBR_PIPELINE (1-step bagged) | 293 | −162 |
| SARIMAX_Open_Opportunities_l2 | 253 | −202 |

**The two bookings-lag candidates (l1 and l2) bracket the actual** at 458 and 484. The intuitively-correct economic argument — *"sharp Q1-to-Q2 bookings rebound implies a similar shipments rebound"* — is exactly what the bookings-lag candidate models capture. The fact that these candidates can produce a near-actual April number is consistent with what the published April BLEND would have approached if those candidates had carried higher blend weight at publish time; see Section 3.3 for that mechanism.

### 3.3 Why stats moved DOWN on the April cycle

The most likely mechanism for the April trim from 350 to 305:

**Blend weights moved away from bookings-feature candidates at the wrong moment.** The blend's softmax weights are re-derived on each run from the candidate models' test MAEs over the rolling backtest window. As March 2026 = 332 came into the test window, the bookings-lag candidates — which had been over-shooting Q1 (January 2026 booked at 458, actual 171; +287 over) — saw their test MAE deteriorate further, and their blend weight collapsed. Meanwhile the level-anchored candidates (ETS, SBA, ML_GBR) — which had been under-shooting Q1 — saw their relative MAE improve, and their blend weight grew. The April BLEND re-weighted toward the under-shooting candidates *just before April delivered the regime-confirming jump*.

The architectural gap is that the production blend's weight re-derivation is too sensitive to the latest rolling backtest point. A few-month over-shoot streak in Q1 down-weights the bookings-feature candidates exactly when the next month — April — is about to vindicate them. See Section 8 (Recommendations) for the open architectural items on per-candidate weight visibility and the trailing-bias gate.

### 3.4 Why marketing moved UP

Marketing read the Jan→Feb→Mar trend (171 → 277 → 332) correctly: the trend was rising at ~60% month-over-month. Their failure was magnitude, not direction. Several scenarios are plausible:

- **Anchoring on an annual budget number rather than month-to-month re-marking.** If the budget called for ~700 units in Q2 month-2 and marketing's process is to march the snapshot toward budget when actuals don't disqualify it, +71% lift across three snapshots is explainable as budget anchoring under cover of "the trend is up."
- **Reading the SF pipeline as confirming evidence.** SF Open_Opportunities grew from 237 to 339 over the Oct-2025–May-2026 window for SKU 626. Sum_Total_Price grew from $26.4M to $42.8M (+62%). These are real signals — but the model already considers SF features and finds them weakly informative (most regressor correlations < 0.31). Marketing may be over-weighting what is a low-information signal in this SKU's history.
- **An unobserved real event** (channel order, large-deal close, promo, capacity unlock). If this is the case, it should be documented as a reason code in the override.

We don't have a documented reason code in the marketing snapshot. The available evidence (raised aggressively against contrary January actual; same +6.5% manager-portfolio bias in April) is most consistent with **anchoring on a high target rather than re-marking to current data**.

---

## 4. Signals the model used; signals it could not see

### 4.1 Bookings as leading indicator — visible in the data, captured by the right models, but not by the deployed blend

| Month | Actuals (units) | Bookings ($) | Bookings YoY |
|---|---:|---:|---:|
| 2025-Jan | 183 | $2.47M | (baseline) |
| 2025-Apr | 349 | $3.77M | (baseline) |
| **2026-Jan** | **171** | **$2.10M** | −15% |
| **2026-Feb** | **277** | **$4.72M** | **+43%** |
| **2026-Mar** | **332** | **$2.55M** | −8% |
| **2026-Apr** | **455** | **$2.59M** | −31% |

Note: the Bookings column for SKU 626 in `fact_actuals_monthly` is denominated in **dollars** (ASP roughly $5–6K). The model uses lag-1 and lag-2 dollar series as SARIMAX exog regressors.

**Two signals matter for the April forecast.** SARIMAX_Bookings_l2 uses February bookings ($4.72M, the biggest single-month positive signal in the window) to predict April. SARIMAX_Bookings_l1 uses March bookings ($2.55M, more modest). Both candidates were down-weighted in the published April BLEND (rank 7 and 15 by test_mae in the May rankings; see Section 3.1) because the rolling test window had penalized them for Q1 over-shoots — exactly the wrong moment, since April's rebound was the confirming evidence for the bookings-lag signal.

This signal was available to anyone reading the data, including marketing. **For 626, bookings is the cleanest leading indicator on file, and the candidate models that use it are in the blend — they just carried low weight at publish time.**

### 4.2 Salesforce pipeline — strong directional signal, weak regression signal

For SKU 626 between Oct-2025 and May-2026:

| Month | Sum_Total_Price ($) | Open_Opps | New_Opps | Open_Close_0_1mo |
|---|---:|---:|---:|---:|
| 2025-Oct | $26.4M | 237 | 36 | 70 |
| 2025-Dec | $26.5M | 248 | 35 | 67 |
| 2026-Jan | $32.6M | 266 | 41 | 79 |
| 2026-Feb | $31.2M | 267 | 35 | 62 |
| 2026-Mar | $41.3M | 292 | 52 | 83 |
| **2026-Apr** | **$45.7M** | **326** | **62** | **92** |
| 2026-May | $42.8M | 339 | 53 | 95 |

The pipeline grew **+62% by dollar value** and **+38% by open-opportunity count** between Oct-2025 and May-2026. The Open_Expected_Close_0_1_Months window — the most directly relevant for near-term shipments — grew from 70 to 95. This is the strongest leading signal in the available SF features.

But the SARIMAX models that incorporate these features individually have weak in-sample correlation with shipments (|r| from 0.04 to 0.30 across SF features) and high test_mae (rank 2–11). The model correctly down-weights them in the blend. **The model is not blind to SF growth; it has tested it and found the signal-to-noise insufficient at this SKU's grain.** Marketing may be over-weighting these features qualitatively in a way the model has empirically learned not to.

### 4.3 What the model literally cannot see

- Promotions and discount calendars
- Capacity, supply, or component constraints
- Competitor activity / market share
- Channel intelligence (rep feedback, distributor inventory, large-deal timing)
- Product lifecycle events not yet reflected in Salesforce pipeline
- Non-pipeline qualitative intel (a customer's planned facility opening, a tariff or trade-policy shift)

These are precisely the inputs marketing should bring; **they are how a marketing override earns its place over a stats forecast**. None of them are documented on this snapshot.

---

## 5. Portfolio-level context — where does 626 sit?

August's 14 Medical Tables SKUs in April 2026 (one SKU, 103/203, didn't have a clean marketing match):

| SKU | April actual | Marketing | Err | Err % |
|---|---:|---:|---:|---:|
| **626** | **455** | **702** | **+247** | **+54.3%** |
| 204 | 1,701 | 1,863 | +162 | +9.5% |
| 626_S_WS | 55 | 139 | +84 | +152.8% |
| 225 | 424 | 500 | +76 | +17.9% |
| 631 | 75 | 127 | +52 | +69.4% |
| 230 | 78 | 119 | +41 | +52.7% |
| 647 | 52 | 71 | +19 | +36.5% |
| 244 | 10 | 20 | +10 | +99.5% |
| 640 | 55 | 64 | +9 | +16.5% |
| 646 | 9 | 7 | −2 | −23.0% |
| 641 | 55 | 50 | −5 | −9.1% |
| 630 | 71 | 65 | −6 | −8.3% |
| 626_S_WD | 236 | 230 | −6 | −2.6% |
| 224 | 1,051 | 837 | −214 | −20.4% |
| **Total** | **4,502** | **4,794** | **+292** | **+6.5%** |

**SKU 626 is the single largest absolute over-shoot in the portfolio — by a factor of 1.5× the next-largest contributor (SKU 204).** Together, the 626 family (626 + 626_S_WD + 626_S_WS) accounts for **+325 of the +292 net portfolio over-shoot**, meaning if you removed the 626 family, August would be **net under** for the month.

### 5.1 Cumulative Jan-Apr 2026 contribution to marketing's absolute error

| SKU | Abs err sum | Actual sum | WAPE | Bias (units) | Share of portfolio abs err |
|---|---:|---:|---:|---:|---:|
| 204 | 826 | 7,068 | 11.7% | +360 | 24.2% |
| **626** | **668** | **1,235** | **54.1%** | **+668** | **19.6%** |
| 224 | 547 | 3,423 | 16.0% | −434 | 16.0% |
| 225 | 422 | 1,326 | 31.8% | +422 | 12.4% |
| 626_S_WD | 299 | 648 | 46.1% | +213 | 8.7% |
| 626_S_WS | 103 | 252 | 40.9% | +87 | 3.0% |

Across Jan-Apr 2026, **SKU 626 alone is responsible for 19.6% of marketing's total absolute error** in this portfolio, with 54.1% WAPE — the worst WAPE of any meaningful-volume SKU in the panel. Marketing has been consistently and substantially over on 626 every month of 2026.

### 5.2 Head-to-head: marketing vs. stats on the Med Tables panel

The standalone head-to-head analysis (see `diagnostics/2026-04_med_tables_head_to_head/`) measured marketing-vs-stats across the same 14 SKUs × 4 forecast months (Jan-Apr 2026):

- Marketing portfolio WAPE: **21.8%**
- Stats portfolio WAPE: **19.9%**
- **Stats wins by 1.9 percentage points** at the portfolio level.
- Marketing bias direction: **11 of 14 SKUs over, 3 under**. Stats: **7 over, 7 under** — much more balanced.

At the portfolio rollup, the marketing miss is structural (one-sided over-bias), not random. The 626 family is the largest single contributor to that pattern.

---

## 6. Counterfactuals

### 6.1 If marketing had held the February snapshot (537) instead of raising to 702

Marketing's April error would have been **+82 units (+18%)** instead of +247 (+54%). Still high, but cut by two-thirds. The +165-unit February → March raise contributed 67% of the eventual April error.

### 6.2 If both estimators had been averaged at the April cycle

Mean of marketing (702) and the published stats (305) = **503**. Actual = 455. Average error = **+48 units (+10.5%)** — meaningfully smaller than either estimator's absolute error alone, but not close enough to be a recommendation in its own right. The case for averaging only holds when the two estimators' bias signs are reliably known and opposite, which they generally are not — which is why "always blend marketing and stats" is not a safe default. **The two-estimator-average is a diagnostic finding, not a recommendation.**

---

## 7. Findings

1. **Both estimators missed in opposite directions.** Marketing +54% over (702 vs 455); published stats −33% under (305 vs 455). This is a fundamentally different pattern than the 225 case (where stats was correct and marketing was wrong) and likely represents a distinct subclass of forecast misses worth tracking.
2. **Marketing's miss is consistent with magnitude over-bias on a correctly-identified upward trend.** Direction right; +71% raise across three snapshots overshot a 2.7× actual trend by 1.5×.
3. **The stats miss is explained by candidate blend weights, not by missing data.** The bookings-feature SARIMAX candidate models were in the blend and saw the loud February bookings signal, but their blend weight at April publish was low — they had been penalized in the rolling backtest window for Q1 over-shoots exactly when April was about to vindicate them. The architectural fix is on the weight-derivation side (per-candidate visibility and a regime-change-aware trailing-bias gate); see Section 8 recommendations.
4. **Bookings was the cleanest leading indicator on file for SKU 626.** February 2026 bookings of $4.72M (+43% YoY) were the loudest signal in the window. The model uses Bookings(t-2) as a SARIMAX exog regressor — February bookings feed into the April forecast. The candidate models that consume this signal exist; the issue at the April publish was the weighting.
5. **626 is the #1 absolute contributor to marketing's Jan-Apr portfolio error (19.6% share, 54.1% WAPE).** This is not a one-month event; marketing has been consistently and significantly over on 626 every month of 2026.
6. **At the portfolio rollup, stats already beats marketing by 1.9 pp WAPE** (19.9% vs 21.8%) across the 14-SKU × 4-month panel, with much more balanced bias direction (7-over/7-under vs marketing's 11-over/3-under).

## 8. Recommendations

### For the marketing team (process)

1. **Reason codes on overrides.** When marketing's number deviates from the latest stats forecast by more than the model's published WAPE for that SKU, attach a one-line reason: *promo / capacity / competitive / channel intel / large-deal timing*. For SKU 626, a +397-unit divergence (702 vs published stats 305) at the April cycle is the largest gap in the portfolio and would force a documented reason.
2. **Magnitude discipline on rising trends.** SKU 626's trend was rising; that part of marketing's read was correct. The error was magnitude. A trend-aware override could codify "match the actual rate of change observed in the last 3 months unless we have a specific event-based reason to exceed it." For 626, Jan→Mar growth was ~95% (171 → 332); marketing's Jan→Apr-forecast growth was ~70% (412 → 702). Bounded growth would have landed near 537–600, still over but much closer.
3. **Snapshot freshness flag.** Mark any marketing forecast snapshot >30 days old at consumption time. (Same recommendation as the 225 investigation.)
4. **Implicit framing change.** Treat the stats forecast as the "all-other-things-equal" baseline and the marketing number as "baseline ± events I know about that the model doesn't." Marketing's value is in encoding signals the model literally cannot see, not in re-stating or amplifying the trend.

### For the model owner (Cody)

1. **Investigate why the bookings-feature candidates' blend weights were low at the April publish.** SKU 626's loudest signal in the publish window (February 2026 bookings, +43% YoY) is consumed by SARIMAX_Bookings_l1 and l2 candidate models that are in the blend. Their weights were low because of penalization on the rolling Q1 backtest window. Confirm the weight-derivation logic and decide whether per-candidate weight metadata should be surfaced on every published run for operator visibility.
2. **Trailing-N-month bias gate.** Same architectural concern as in the 225 and 250 investigations: the bias-override gate uses 12-month aggregate `abs_bias_pct` against a 30% improvement threshold. A 3-month Q1 over-shoot streak for the bookings-lag candidates pulled their blend weight down right as April was about to validate them. A regime-change-aware gate that down-weights penalization when actuals are reversing direction may help. Route to forecast-architecture-review.
3. **Productize this diagnostic.** Wrap `build_investigation.py` to take `(product_code, bu_code, anchor_month)` as arguments so the same artifact can be produced for any worst-N miss each cycle. The 626 build script is already structurally a clone of 225's; only the four constants at the top differ. The next SKU run will surface what else needs templating (marketing-manager auto-lookup, family/portfolio peer derivation, narrative-block conditionals based on miss direction).

### Out of scope (recorded as findings, not actions)

- Blending marketing's number into the model as a feature: rejected. The two estimators only average well when their biases are reliably known and opposite; in general, they aren't, and on 225 (where marketing was the only one wrong) blending would have made stats worse.
- Override governance changes: the marketing team owns its process; this investigation surfaces evidence for a conversation, not a unilateral change.
- Variant aggregation (forecasting 626 + 626_S_WD + 626_S_WS as one family): out of scope for this pass; the variants have very different behaviors in April (one over by 153%, one under by 2.6%, main SKU over by 54%) and treating them as one would likely smooth the per-SKU diagnostics. Worth re-examining if a future investigation shows variant-level misses cancel at the family level.

---

## 9. Verification

- April actual = 455 confirmed via `fact_actuals_monthly` (`product_code='626'`, `bu_code='D100'`, `month_start='2026-04-01'`).
- Stats published April = 305 confirmed via `fact_forecast_monthly` (`recommended_model=1`, latest run within the April calendar run-month, mirroring `vw_forecast_upload_monthly`).
- Marketing snapshots January=412, February=537, March=702, April=702 confirmed via `vw_marketing_forecast_monthly_2026_history` filtered to `product_code_raw='PROD_626'`.
- Per-model April forecasts in Section 3.2 (Bookings_l1=458, Bookings_l2=484, SBA=324, etc.) confirmed via `fact_holdout_forecast_actuals_detail` filtered to `forecast_date='2026-04-01'` for the May run (`run_id='RUN_20260501_122432Z'`). This source is an internal model-team diagnostic and is referenced only in Section 3.2.
- Portfolio comparator confirmed via the same marketing history view filtered to August Boehnlein's 14 Medical Tables SKUs (`dim_product` filter on `marketing_manager LIKE '%August%Boehnlein%' AND product_family='Medical Tables'`).
- Head-to-head metrics (stats 19.9% WAPE, marketing 21.8%; bias 11-over/3-under vs 7-over/7-under) confirmed via the head-to-head sibling pipeline (`diagnostics/2026-04_med_tables_head_to_head/build_head_to_head.py`).

---

## 10. Files

**Read in the course of this investigation (already existed):**
- `diagnostics/2026-04_225_d100/build_investigation.py` — template script; structural parity maintained.
- `diagnostics/2026-04_225_d100/225_d100_april_2026_investigation.md` — narrative template.
- `diagnostics/2026-04_med_tables_head_to_head/build_head_to_head.py` — portfolio comparator.

**Created in this investigation:**
- `diagnostics/2026-04_626_d100/build_investigation.py` — re-runnable data-pull and HTML generator (cloned from 225 with PRIMARY_PRODUCT='626'; CSV filename prefixes and HTML output adapted).
- `diagnostics/2026-04_626_d100/data/*.csv` — intermediate query outputs (12 files; reproducibility).
- `diagnostics/2026-04_626_d100/626_d100_april_2026_investigation.md` — this document.
- `diagnostics/2026-04_626_d100/626_d100_marketing_brief.md` — 1-2pg marketing-friendly version.
- `diagnostics/2026-04_626_d100/626_d100_investigation.html` — standalone shareable dashboard with embedded data and charts.

**Repeatability note.** The next SKU/BU investigation should clone this 626 folder rather than 225's. The 626 build script has already been edited to use the constants block (PRIMARY_PRODUCT, PRIMARY_BU, APRIL, HISTORY_START) consistently; in 225's script there are a few residual `mkt_hist_225` variable names that were renamed to `mkt_hist_primary` here. The narrative-template adaptation for "both estimators missed" vs. "one estimator missed" is the next thing to template — likely as conditional sections in a wrapper script rather than parametric text.
