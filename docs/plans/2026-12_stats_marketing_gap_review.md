# Plan: stats-vs-marketing gap review at the end of /v4-full (v4_dev first)

Requested by Cody 2026-12-14. Marketing source decided 2026-12-15: **A = ODS marketing forecast**
(Marketing Forecast Data.xlsx -> `fact_marketing_forecast_raw` -> `vw_marketing_forecast_monthly_2026_history`).
Purpose: after a new stats run, list products where the stats forecast and the latest marketing forecast are far
apart, to start "is the model off, or should marketing readjust?" conversations in the cycle.
Separate from `forecast_spike_screen` (that compares this run with the prior run, and can hold the publish).

## Hard rules
- Flag only. Never holds or blocks the publish; never changes a forecast; read-only on the DB.
- A failure inside the stage logs a WARN and the run continues (it is not a gate).
- Built and committed in `demand_forecast_model_v4_dev` first, ported to prod after (dev-first hook).

## Prerequisite found during design (blocks useful output in January)
- Marketing Forecast Data.xlsx (`Reporting/Ad Hoc Reports/Forecast Reports/`) has sheets 2021..2026 Data only.
  ODS `fact_marketing_forecast_raw` holds FY26 only (clone ODSDEV20261213_045712; ODS sbfb_data itself is
  currently missing, IT restore pending). The January 2027 run forecasts Jan-Dec 2027, so there is nothing to compare
  against until a `2027 Data` Smart View sheet exists (Cody adds grids by hand) and is loaded with
  `load_marketing_forecast_2026_to_sql --sheet "2027 Data"`. The history view already derives calendar_year
  from `FYnn`, so FY27 rows flow through without a view change (name stays `_2026_` - cosmetic, leave it).
- Until then the stage reports "no marketing coverage for forecast months X..Y" and writes no findings.

## Pieces
1. `src/demand_forecast/stats_marketing_gap.py` - pure logic, no I/O. Input frames: stats path for the run
   (product, bu, month, value, measure), marketing path (same grain, quantity + dollars), optional context
   (confidence tier from `vw_forecast_confidence_recent`, trailing lag-1 WAPE stats vs marketing from
   `fact_forecast_fva_monthly`). Output: findings list + coverage summary.
2. `scripts/preflight/check_stats_marketing_gap.py` - CLI that loads those frames (read-only) and writes
   `outputs/<run_id>_stats_marketing_gap/review.md` + `gaps.xlsx`; prints `[gap-review] N flagged` summary.
   Exit 0 always on success (findings are not failure); exit 2 on its own error.
3. Stage `stats_marketing_gap_review` in `scripts/run_full_pipeline_sql.py`, after `forecast_spike_screen` and the
   publish step (it does not need to precede the publish since it never holds), sql/auto data source only,
   `--skip-gap-review` flag. Wrapped so an exception = WARN. Path to review.md added to the end-of-run banner
   and `OPS_STATUS_JSON` (`gap_review`: {flagged, review_path}) via `scripts/run_v4.py`.

## Data rules
- Stats: the run's published BLEND rows in `fact_forecast_monthly` (prod target) or the test table (test target),
  months = first forecast month .. +11.
- Marketing: latest `snapshot_month <= run month` in the history view. Raw-code -> (group_key, bu) mapping REUSES
  `build_fva_monthly` helpers (alias map from catalog, canonical casing, D200 TOTAL CASEWORK location split,
  `drop_location_child_duplicates`) - move them to a shared module `src/demand_forecast/marketing_map.py` rather than
  copy (FVA imports from there; behaviour unchanged, FVA tests must still pass).
- Measure: dollar-mode products (catalog `salesforce_feature_mode = dollars`, e.g. casework, kennels, Services) compare
  stats dollars vs marketing `forecast_dollars`; unit products compare units vs `forecast_quantity`.
  Dollar impact for unit products = unit gap x marketing implied price (marketing $ / marketing units for that
  product over the window); if no price, rank by units and say so.
- Windows: next 3 months (sum) and next 12 months (sum). Gap = stats - marketing; gap % = gap / marketing
  (marketing 0 and stats > 0 = "marketing has none").
- Flag when, on the 3-month OR 12-month window, |gap %| >= 25% AND |gap $| >= $50K (12-mo) / $25K (3-mo).
  Thresholds are constants at the top of the module and printed in review.md (Cody tunes).
- Each finding shows: direction (stats above/below marketing), both numbers per window, confidence tier,
  and a track-record line - trailing 3 graded months lag-1 WAPE stats vs marketing ("stats has been closer 3/3" etc.),
  which is what answers "model off vs marketing readjust".
- Products only on one side: listed in a coverage section, not flagged (new products, marketing rollups).
- Scope: all active catalog products (not just the 46-product watch list). Sort by |gap $|.

## Tests (unittest, v4_dev `tests/test_stats_marketing_gap.py`)
- unit vs dollar measure selection; casework location split via shared mapping; marketing 0 / stats 0 cases;
  thresholds edge (exactly 25%, exactly floor); no-coverage months reported, not flagged; stage error -> WARN not fail.
- Existing FVA tests after the helper move.

## Open questions for review
- Run it after or before the publish? (plan: after; it never holds)
- Snapshot choice: latest snapshot <= run month, or the snapshot that matches the cycle the stats feeds?
- Is a units-x-marketing-price dollar impact sound enough for ranking unit products?

## Changes after Codex review (2026-12-15, verdict "go with changes")
- Stage runs OUTSIDE the main pipeline try, in its own guarded block after the publish attempt, so it still
  runs (and still never changes the outcome) when the forecast loaded but the publish failed/held. It does not
  run if the forecast load itself failed.
- `run_v4.py`: extend the scraped-signal contract with a `[gap-review]` line -> `gap_review` {flagged, review_path,
  coverage} in OPS_STATUS_JSON; publish-held handling untouched.
- Snapshot: the marketing plan currently in force = newest snapshot_month BEFORE the cycle this run feeds
  (marketing's plan for the new cycle does not exist yet when the run lands). Named in review.md; no silent fallback.
- Unit products: dollar impact uses month-level marketing $/unit; missing/unstable price -> ranked by units, labelled.
- Reuse: move the FVA mapping helpers intact; borrow snapshot selection/forward comparison from scripts/persistent_misses.py.

## Placement changed 2026-12-15 (Cody)
Runs right after `forecast_spike_screen` and BEFORE the Stats_Model_Forecast.xlsx publish (inside the
main stage chain, only once the forecast loaded; also when the spike screen holds the publish), so the
gap list prints while there is still time to act. Still flag only: errors print [WARN], never fatal,
never holds.
