# Backlog Realization Study -- summary

Generated: 2026-07-02 08:21. Read-only study; no SQL writes.

## Snapshot history

- Snapshots present in `fact_shipments_scheduled_monthly`: 2026-03, 2026-04, 2026-05, 2026-06 (4 total; table loading began ~2026-03).
- Actuals are complete through **2026-06** (later months all-zero).
- Usable (snapshot, target) pairs by offset: offset 0: 4 snapshot(s); offset 1: 3 snapshot(s); offset 2: 2 snapshot(s); offset 3: 1 snapshot(s)

## Offset semantics (empirical)

A snapshot taken in month M DOES include scheduled rows for month M itself, and the offset-0 ratio comes out ~1.00 with a tight IQR: the current month's scheduled figure already reflects shipped-to-date plus remaining backlog (loads land mid-to-late month M), so it behaves as a landing estimate, not a predictive floor. The first genuinely predictive alignment is `target_month = snapshot_month + h` with h >= 1 (offset 1 = next month); the go/no-go below is judged on offsets 1-3.

Denomination note: 41 SKUs flagged as probable unit/dollar mismatches (per-SKU median ratio outside [0.02, 10.0] at offsets >= 1; actuals denomination varies by SKU). They stay in the CSV but are EXCLUDED from the pooled BU stats below.

## Per BU x offset (pooled, denomination-clean SKUs only)

Coverage = among SKU-target-months with actuals > 0, the share where the snapshot had scheduled > 0 (i.e. how often a backlog floor would even engage).

| BU | offset (h) | snapshots | ratio obs | coverage | median ratio | IQR | median per-SKU IQR | alpha (shrunk) |
|---|---|---|---|---|---|---|---|---|
| D100 | 0 | 4 | 151 | 98% | 1.00 | 0.11 | 0.14 | 1.15 |
| D100 | 1 | 3 | 65 | 57% | 2.67 | 2.95 | 1.63 | 2.72 |
| D100 | 2 | 2 | 24 | 32% | 7.31 | 33.65 | 26.75 | 5.87 |
| D100 | 3 | 1 | 3 | 8% | 27.62 | 27.25 | nan | 7.92 |
| D200 | 0 | 4 | 221 | 98% | 1.00 | 0.15 | 0.21 | 1.10 |
| D200 | 1 | 3 | 97 | 60% | 2.67 | 3.29 | 0.94 | 2.70 |
| D200 | 2 | 2 | 20 | 18% | 4.17 | 12.54 | 18.73 | 3.73 |
| D200 | 3 | 1 | 2 | 4% | 48.50 | 30.50 | nan | 9.50 |
| D300 | 0 | 4 | 205 | 99% | 1.00 | 0.13 | 0.14 | 1.11 |
| D300 | 1 | 3 | 103 | 68% | 2.53 | 2.62 | 1.50 | 2.58 |
| D300 | 2 | 2 | 38 | 38% | 5.95 | 6.00 | 4.15 | 5.24 |
| D300 | 3 | 1 | 2 | 4% | 89.00 | 84.00 | nan | 15.29 |

## GO / NO-GO read per BU (floor = alpha_h x scheduled)

- **D100: NO-GO (insufficient snapshot history)** -- h1: n_snap=3, cov=57%, med=2.67, IQR=2.95, h2: n_snap=2, cov=32%, med=7.31, IQR=33.65, h3: n_snap=1, cov=8%, med=27.62, IQR=27.25
- **D200: NO-GO (insufficient snapshot history)** -- h1: n_snap=3, cov=60%, med=2.67, IQR=3.29, h2: n_snap=2, cov=18%, med=4.17, IQR=12.54, h3: n_snap=1, cov=4%, med=48.50, IQR=30.50
- **D300: NO-GO (insufficient snapshot history)** -- h1: n_snap=3, cov=68%, med=2.53, IQR=2.62, h2: n_snap=2, cov=38%, med=5.95, IQR=6.00, h3: n_snap=1, cov=4%, med=89.00, IQR=84.00

**Honest caveat:** only 4 snapshots exist and at most 3 / 2 / 1 of them have realized actuals at h=1/2/3. That is NOT enough history to certify a stable floor multiplier; treat any GO as provisional and rerun this study after 3+ more monthly snapshots accumulate.
