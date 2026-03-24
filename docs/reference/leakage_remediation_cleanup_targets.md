# Leakage Remediation Cleanup Targets

Created: 2026-03-24

The leakage-remediation code was promoted to `main` in commit `4a6337a`.

The following artifacts were intentionally left in place for later archival or deletion:

- `C:\Temp\stage23_snapshot_stitched_refresh`
- `C:\Temp\stage23_compare_results`
- `C:\Users\cguyer\OneDrive - Midmark Corporation\Documents\Sales Ops\Demand Planning Projects\Python Modeling\demand_forecast_prototype_v4_leakage_fix`

The following temporary git worktree registrations may also need a later cleanup pass because Windows file locking prevented automatic removal during compare runs:

- `C:\Temp\stage23_prod_debug2`
- `C:\Users\cguyer\AppData\Local\Temp\stage23_prod_cnti9fx1`
- `C:\Users\cguyer\AppData\Local\Temp\stage23_prod_rbau3oqn`
- `C:\Users\cguyer\AppData\Local\Temp\stage23_fix_gyqysifu`
- `C:\Users\cguyer\AppData\Local\Temp\stage23_fix_oopvlue6`

No cleanup was performed as part of the promotion commit.
