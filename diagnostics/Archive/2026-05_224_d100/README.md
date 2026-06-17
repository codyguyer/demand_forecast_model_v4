# SKU 224 / D100 — May 2026 forecast-miss investigation

Deep-dive into the **#2 combined revenue miss of May 2026** and the cleanest **dual miss** on the
board: published stats (925) and marketing (929) independently landed within 4 units of each other
and both over-shot the 728-unit actual by ~+27/28% (+$905K / +$922K at the $4,585 list price).

## Headline finding

This is not an override story. Both estimators walked their May number up in lock-step
(stats 853 → 847 → 890 → 941 → 925; marketing 854 → 854 → 879 → 929) as the March–April shipment
surge (1,011 / 1,051 units — the only back-to-back months above 1,000 since 2023) entered their
inputs. The trailing-12-month baseline through February was ~840 units and no May in the prior
three years cleared 990, so a ~925 May required the surge to hold as the new level. It did not:
May printed 728 and bookings fell to $2.83M (vs $5.25M/$5.64M in March/April). Every leading
signal both sides could see (factored SF pipeline 22 → 30 → 224 → 237 units for the May close
month; open opportunities 139 → 154; bookings through April) stayed healthy — the SF-pipeline
interpretive case is **strengthening pipeline, weakening actuals**, i.e. the miss reads as
order-timing give-back after the surge, not a demand break. June/July actuals are the test
(give-back vs genuine step-down); June partials are cited in the report as clearly-labeled
partial context only.

## Files

| File | Purpose |
|---|---|
| `build_investigation.py` | Generator — pulls all data (read-only) and renders the HTML. Run from the v4 repo root: `python diagnostics/2026-05_224_d100/build_investigation.py` |
| `224_d100_investigation.html` | Standalone rendered report (Chart.js 4.4.1, 225-investigation template) |
| `data/*.csv` | Intermediate pulls for debugging/audit only — not read by the HTML |

## Data sources

Azure PostgreSQL `ODS.sbfb_data` via `demand_forecast.sql.db.connect()` (post 2026-06-10 cutover;
T-SQL ported by hand — `::jsonb ->>`, `make_date`, regex-guarded casts, boolean `recommended_model`):

- `fact_actuals_monthly` — actuals + bookings 2023+ (224 bookings are **dollars**, ~$4.4K/unit median, verified at build time)
- `vw_forecast_upload_monthly` / `fact_forecast_monthly` — published stats per month and the May-2026 per-cycle trajectory (latest run per run-month)
- `vw_marketing_forecast_monthly_2026_history` — marketing snapshots (PROD_224), May-cycle carryover included
- `fact_salesforce_monthly_summary_raw` + `fact_salesforce_pipeline_snapshot_raw` joined to `fact_sf_product_reference_raw` — opp counts and the snapshot × close-month forward pipeline (stage 4–7, factored quantity)
- `../2026-05_may_revenue_miss_leaderboard/data/may_revenue_miss_leaderboard.csv` — May combined-miss top 10
- `../2026-05_med_tables_head_to_head/build_head_to_head.py` — pure-pandas grid/scorecard utilities (its pyodbc pulls are replicated here against postgres)

## Caveats

- 224's v4 actuals reconcile to ODS GROSS order totals (incl. international) within ~3%; small actuals discrepancies vs other surfaces are expected.
- Leaderboard footnotes: D200 casework rows are a report-build-timing artifact (corrected May actuals: Artizan $378K, Synthesis $405K); M11-050 uses the $6,550 proxy price.
