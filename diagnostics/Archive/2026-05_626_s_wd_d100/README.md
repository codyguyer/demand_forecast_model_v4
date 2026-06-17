# 626_S_WD / D100 — May 2026 Forecast-Miss Investigation

Deep-dive into the largest revenue miss of May 2026 company-wide: SKU **626_S_WD**
(Barrier-Free power table with scale, wide deck, 626-005/-006; list ASP $9,370),
BU **D100 Medical**, family Medical Tables.

## Headline

May 2026 actual was **153 units**. Published stats forecast: **178** (+25 u, +$235K, +16%).
Marketing forecast: **361** (+208 u, +$1.95M, +136%) — #1 on the May revenue-miss
leaderboard on combined absolute revenue error, and the largest single-forecaster
(marketing-side) miss on the board.

The decisive move was the **April-cycle raise**: marketing took May from 261 to 361
(+100 u, +38%) in the last cycle that can set May, chasing a $2.9M March bookings
spike and a stage 4-7 factored pipeline that ratcheted 74 → 226 → 434 → 489 units
across snapshots — both signals over-stated May conversion roughly 3×. Marketing's
own January-cycle value (146) was within 5% of the actual. This extends the
documented Aug Boehnlein Med Tables over-bias into May (11-of-14 SKUs over,
portfolio +28%; April was 9-of-14), concentrated in this SKU. Mix-shift toward the
wired variant explains the wired/wireless split (+100 WD / −30 WS in the same
cycle) but not the size: the combined scale-table call (435) ran +66% over the
combined actual (262).

## Files

| File | What it is |
|---|---|
| `626_s_wd_d100_investigation.html` | Standalone rendered report (Chart.js 4.4.1, 225-investigation template) |
| `build_investigation.py` | Generator — pulls SQL, writes `data/` CSVs, renders the HTML |
| `data/*.csv` | Intermediate pulls for debugging/audit (16 files) |

## How to rebuild

From the v4 repo root (so `.local/sql_connection.json` resolves):

```bash
python diagnostics/2026-05_626_s_wd_d100/build_investigation.py
```

Read-only against Azure PostgreSQL `ODS.sbfb_data` via the backend-switchable
helper `demand_forecast.sql.db.connect` (`PGPASSWORD` from the user environment).
All SQL is PG-first (`jsonb ->>`, `make_date`, boolean `recommended_model`) while
keeping `?` placeholders / `dbo.` prefixes for the cursor wrapper to rewrite.

## Data sources

- `fact_actuals_monthly` — actuals + bookings (bookings are **dollars** for this SKU; verified ≈$8.8K/booked-unit across 2025)
- `fact_forecast_monthly` / `vw_forecast_upload_monthly` — published stats trajectory (one value per run-month cycle, latest `load_dtm` per `(run_month, training_end)`)
- `vw_marketing_forecast_monthly_2026_history` — marketing snapshot evolution (Jan–May cycles; May-cycle point is the April-cycle carryover)
- `fact_salesforce_monthly_summary_raw` — opp counts (SARIMAX exog surface)
- `fact_salesforce_pipeline_snapshot_raw` + `fact_sf_product_reference_raw` — line-level stage 4-7 factored pipeline at (snapshot × close month) grain; 626_S_WD's rows resolve only through the reference JOIN ('626-005/006' / '626 Scale Wired')
- `../2026-05_may_revenue_miss_leaderboard/data/may_revenue_miss_leaderboard.csv` — leaderboard section
- `../2026-05_med_tables_head_to_head/build_head_to_head.py` — pure-pandas grid/scorecard utilities (its pyodbc pulls are PG-ported inside this generator)

## Notes

- SF pipeline interpretive case: **pipeline over-shoots, marketing over-shoots too** for the May close month (489 factored vs 153 shipped), while the same pipeline *under*-shot April (193 max vs 236) — close-date slippage signature; recommendation is conversion-rate discounting + SF close-date hygiene, not ignoring the signal.
- Leaderboard footnotes: D200 casework rows carry the `casework_actuals_stale_at_report_build` artifact (corrected May actuals: Artizan $378K, Synthesis $405K); M11-050 uses the $6,550 proxy price.
- Sibling reports: `2026-04_225_d100/` (template exemplar), `2026-05_225_d100_q2_cumulative_miss/`, `2026-05_med_tables_head_to_head/`.
