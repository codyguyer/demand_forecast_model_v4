# Stainless Steel Kennels (D300) — May 2026 forecast-miss investigation

## Headline finding

May 2026 actualized at **$231,469** while the published stats forecast said **$1,309,071**
(+$1,077,603, 5.7x actual — the largest stats-side revenue miss of May company-wide, #3 on the
combined revenue-miss leaderboard, #1 stats-only). The $1.3M is a **model artifact, not a demand
readout**: the May cycle's published curve carries an isolated May spike against $447K–$461K
neighbors plus a twin $1.3M spike at Feb-2027, and the publish-time candidate evaluation shows the
plain-SARIMA constituent with a $1.4M validation MAE and +$1.7M bias — the same explosive-constituent
per-horizon blend failure mode already fixed on 225/255/QC1 via SARIMA order overrides.

Marketing's May number ($725,927, 3.1x actual) was an independent judgment miss: a +$75K April-cycle
raise (its last opportunity to set May) made while the factored pipeline carried for the May close
month was falling across snapshots ($871K Feb-snap → $552K Mar → $352K Apr). The Apr-snapshot
pipeline reading of $352K was closer to the May actual than either forecaster — the cleanest
"weight close-month factored pipeline" finding in the May reports.

## Contents

- `ss_kennels_d300_investigation.html` — standalone reader-facing report (Chart.js 4.4.1, all data inlined)
- `build_investigation.py` — generator; pulls from Azure PostgreSQL via `demand_forecast.sql.db.connect`
- `data/` — intermediate CSVs (debugging only; rebuilt on every run)

## How to rebuild

From the v4 repo root (`PGPASSWORD` must be set in the user environment; backend selected by
`.local/sql_connection.json`):

```
python diagnostics/2026-05_ss_kennels_d300/build_investigation.py
```

All SQL is read-only. Key conventions baked into the generator:

- Product code matched case-insensitively (`UPPER(product_code) = 'STAINLESS STEEL KENNELS'`); the
  SKU is dollar-denominated (actuals/bookings are revenue dollars).
- One published stats value per forecast cycle: latest `load_dtm` per run-month bucket, mirroring
  `vw_forecast_upload_monthly` (dedup lives in the SQL, never in the narrative).
- Marketing history from `vw_marketing_forecast_monthly_2026_history` under raw code `PROD_7309`;
  the May-cycle point is the carryover restatement of the April-cycle commitment and is kept per
  the snapshot-continuity convention. No Jan-2026 cycle exists (D300 was not in the Jan load).
- SF forward pipeline from `fact_salesforce_pipeline_snapshot_raw` joined to
  `fact_sf_product_reference_raw` (rows live under "Stainless Steel Kennels - All Models", so the
  reference JOIN is required); stage 4–7, factored revenue, 4-close-month forward window.
- Leaderboard section reads the sibling
  `diagnostics/2026-05_may_revenue_miss_leaderboard/data/may_revenue_miss_leaderboard.csv`;
  the two casework rows flagged `casework_actuals_stale_at_report_build` and the M11-050 price
  proxy are footnoted as data artifacts.
