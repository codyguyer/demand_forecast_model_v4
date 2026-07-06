# 2022 bookings staleness scan -- verdict

Generated: 2026-07-02 08:22. Read-only scan; no SQL writes.

NOTE: the requested window starts 2021-01-01 but `fact_actuals_monthly` only begins 2022-01 -- there is no 2021 data to compare against.

## Per BU x year (bookings vs actuals)

| BU | year | bookings total | actuals total | book/act ratio | avg SKUs w/ bookings | share copy-through | share zero-bookings-active |
|---|---|---|---|---|---|---|---|
| D100 | 2022 | 973,984 | 18,638,021 | 0.05 | 1 | 0.0% | 97.5% |
| D100 | 2023 | 267,232,296 | 23,475,714 | 11.38 | 47 | 0.0% | 1.9% |
| D100 | 2024 | 302,393,291 | 21,232,824 | 14.24 | 48 | 0.0% | 3.5% |
| D100 | 2025 | 338,473,696 | 25,164,673 | 13.45 | 55 | 0.0% | 3.2% |
| D200 | 2022 | 16,665 | 18,080,289 | 0.00 | 0 | 0.0% | 99.2% |
| D200 | 2023 | 74,347,577 | 18,265,627 | 4.07 | 59 | 0.0% | 4.5% |
| D200 | 2024 | 90,370,836 | 18,114,028 | 4.99 | 62 | 0.0% | 4.5% |
| D200 | 2025 | 102,321,393 | 17,276,763 | 5.92 | 68 | 0.0% | 4.1% |
| D300 | 2022 | 77,321 | 14,060,879 | 0.01 | 1 | 0.0% | 97.6% |
| D300 | 2023 | 41,272,366 | 11,988,389 | 3.44 | 37 | 0.4% | 4.1% |
| D300 | 2024 | 75,845,463 | 23,802,002 | 3.19 | 50 | 0.3% | 4.8% |
| D300 | 2025 | 138,446,157 | 58,845,575 | 2.35 | 72 | 0.4% | 3.6% |
| DIVISION | 2022 | 0 | 1,988 | 0.00 | 0 | 0.0% | 100.0% |
| DIVISION | 2023 | 776,543 | 1,658 | 468.36 | 2 | 0.0% | 0.0% |
| DIVISION | 2024 | 696,141 | 1,465 | 475.18 | 2 | 0.0% | 0.0% |
| DIVISION | 2025 | 675,570 | 1,230 | 549.24 | 2 | 0.0% | 0.0% |

## Per-SKU 2022 degeneracy flags

- SKUs scanned: 272; flagged with any 2022 degeneracy: 187 (69%).
- all-zero 2022 bookings but active 2023-2024: **167** SKUs {'D100': 44, 'D200': 64, 'D300': 57, 'DIVISION': 2}
- constant repeated non-zero 2022 bookings: **0** SKUs 
- bookings == actuals in 2022 but not later: **0** SKUs 
- 2022 book/act ratio <0.2x or >5x the SKU's own 2023-24 ratio: **20** SKUs {'D100': 9, 'D200': 5, 'D300': 6}

## Actuals continuity sanity check (totals by BU x year)

| BU | 2022 | 2023 | 2024 | 2025 |
|---|---|---|---|---|
| D100 | 18,638,021 | 23,475,714 | 21,232,824 | 25,164,673 |
| D200 | 18,080,289 | 18,265,627 | 18,114,028 | 17,276,763 |
| D300 | 14,060,879 | 11,988,389 | 23,802,002 | 58,845,575 |
| DIVISION | 1,988 | 1,658 | 1,465 | 1,230 |

## Verdict

Bookings coverage effectively BEGINS 2023-01: before that, 9 SKUs/month at most carry a non-zero booking vs a typical 199/month afterward.

**2022 bookings ARE systematically degenerate.** Zero-bookings-while-active share is 99% in 2022 vs 3% in 2023, and 69% of SKUs trip at least one 2022 degeneracy flag (167 have all-zero 2022 bookings despite active 2023+).

**Recommended remedy:** mask pre-2023 bookings out of the SARIMAX_Bookings exogenous series and out of ML bookings-lag features (treat as missing, not zero), rather than leaving them in place -- degenerate zeros/copies teach the models a false bookings-demand relationship.

