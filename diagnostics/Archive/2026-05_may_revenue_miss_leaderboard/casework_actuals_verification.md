# Casework May-2026 Actuals Verification — D200 $0s are a stale-data artifact

**Date:** 2026-06-11
**Question:** The May Forecast Accuracy Report shows $0 May actuals for Artizan Casework (D200) and Synthesis Casework (D200), ranking them #6 and #8 on the May revenue-miss leaderboard (~$1.1–1.3M combined "miss" each). Are these real forecast misses?

**Answer: No.** Both products had normal May usage. The report was built before the casework actuals reload landed.

## Evidence

`fact_actuals_monthly` (live Azure PG `ODS.sbfb_data`, queried 2026-06-11):

| product_code | bu | May-2026 actuals | May-2026 bookings | load_dtm |
|---|---|---|---|---|
| Artizan Casework | D200 | $377,648 | $702,371 | 2026-06-08 12:21 |
| SYNTHESIS CASEWORK | D200 | $405,493 | $679,767 | 2026-06-08 12:21 |
| CASEWORK | D300 | $1,524,261 | $979,613 | 2026-06-08 12:21 |
| CASEWORK | D100 | $2,234,741 | $1,651,730 | 2026-06-08 12:21 |

- The May Forecast Accuracy Report workbook was built **2026-06-01 07:44**.
- The casework actuals rows now in the table were loaded **2026-06-08** — after the report build, and after the D200 casework location-split loader fix of 2026-06-04 (`_resolve_split_product`: Essbase changed the D200 casework grain in May to per-location rows, Loc1020 = Artizan / Loc1080 = Synthesis).
- At report-build time the D200 per-location codes had no May actuals loaded yet, so the report joined to $0. This is the same class of issue we hit with the planning sheets in early June: D200 casework uses more granular product codes than the other BUs' casework, so grain changes hit it first and hardest.

## Corrected D200 casework misses (against current actuals)

| product | actual | stats fc | stats err | marketing fc | marketing err |
|---|---|---|---|---|---|
| Artizan Casework D200 | $377,648 | $579,336 | +$201,688 | $537,164 | +$159,516 |
| Synthesis Casework D200 | $405,493 | $619,269 | +$213,776 | $673,523 | +$268,030 |

Both drop from ~$1.1–1.3M combined to ~$360–480K combined — modest over-forecasts, well outside the major-impact tier. **Correctly excluded as investigation targets.**

## D300 Casework sanity check

The report's D300 Casework May actual ($1,524,261.25) matches the current table to the cent, so the −$996K stats / −$432K marketing **under**-forecast there is real, not a feed artifact. Context: April D300 casework bookings spiked to $1.57M (vs ~$400–600K typical), and May actuals followed — a booked-in-April, shipped-in-May surge. Not selected as a target this cycle; worth watching if it repeats.

## Follow-up (out of scope here)

The published May Forecast Accuracy workbook/dashboard still carries the $0 D200 casework actuals. A re-run of `/forecast-accuracy-refresh` (with `-MarketingSnapshotMonth 2026-05`) would pick up the corrected actuals now in the database.

**Verification lineage:** queried `dbo.fact_actuals_monthly` via `demand_forecast.sql.db.connect()` (postgres backend) filtering `UPPER(product_code) LIKE '%CASEWORK%'`, months ≥ 2026-01-01; report build time from workbook file mtime.
