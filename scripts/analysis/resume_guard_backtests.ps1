# Resume the forward-guards 202607 validation campaign from any checkpoint.
# Safe to re-run any number of times: completed stages are skipped, killed
# stages rerun, scoring/compare are idempotent. Fully local (Excel mode).
# Context: docs/projects/active/forward_guards_202607.md
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot\..\..

$s1A = "--diff-policy adaptive --forward-veto on --mask-stale-bookings"
$s2A = "--bias-window trailing4 --bias-streak-relax --mask-stale-bookings"
$s3A = "--blend-weight-mode bucket --forward-veto on --blend-weight-shrinkage 0.3 --blend-weight-floor 0.05 --blend-weight-cap 0.60 --bias-corrector on --mask-stale-bookings"
$s1B = "$s1A --no-fixed-diff-pins"
$s3B = "$s3A --ignore-manual-overrides"
$s1V = "--diff-policy adaptive --forward-veto on"
$s3V = "--blend-weight-mode bucket --forward-veto on --blend-weight-shrinkage 0.3 --blend-weight-floor 0.05 --blend-weight-cap 0.60"

# 1) Complete any unfinished cells (all stages; done stages skip automatically).
$cells = @(
    @{v = "guardA"; c = "2025-05"; s1 = $s1A; s2 = $s2A; s3 = $s3A },
    @{v = "guardB"; c = "2025-05"; s1 = $s1B; s2 = $s2A; s3 = $s3B },
    @{v = "guardA"; c = "2025-08"; s1 = $s1A; s2 = $s2A; s3 = $s3A },
    @{v = "guardB"; c = "2025-08"; s1 = $s1B; s2 = $s2A; s3 = $s3B },
    @{v = "guardA"; c = "2025-11"; s1 = $s1A; s2 = $s2A; s3 = $s3A },
    @{v = "guardB"; c = "2025-11"; s1 = $s1B; s2 = $s2A; s3 = $s3B },
    @{v = "guardV"; c = "2025-05"; s1 = $s1V; s2 = ""; s3 = $s3V },
    @{v = "guardV"; c = "2025-08"; s1 = $s1V; s2 = ""; s3 = $s3V }
)
foreach ($cell in $cells) {
    Write-Output "=== ENSURE $($cell.v)/$($cell.c) complete $(Get-Date -Format s) ==="
    if ($cell.s2) {
        python -m scripts.analysis.run_asof_backtest --cutoff $cell.c --variant $cell.v `
            --flags-stage1 $cell.s1 --flags-stage2 $cell.s2 --flags-stage3 $cell.s3
    } else {
        python -m scripts.analysis.run_asof_backtest --cutoff $cell.c --variant $cell.v `
            --flags-stage1 $cell.s1 --flags-stage3 $cell.s3
    }
    if ($LASTEXITCODE -ne 0) { throw "cell $($cell.v)/$($cell.c) failed" }
}

# 2) Uniform stage-3 redo at the current commit (recommended-path veto fixes,
#    commits 480b84a + 7478138) so every cell publishes with the same code.
$reset = @"
import json, sys
p = sys.argv[1]
d = json.load(open(p, encoding='utf-8-sig'))
d['stages'].pop('3', None)
open(p, 'w', encoding='utf-8').write(json.dumps(d, indent=2))
"@
$resetFile = Join-Path $env:TEMP "reset_stage3_guard202607.py"
Set-Content -Path $resetFile -Value $reset -Encoding ascii
foreach ($cell in $cells) {
    python $resetFile "outputs\backtests\$($cell.v)\$($cell.c)\state.json"
    Write-Output "=== FINAL stage3 $($cell.v)/$($cell.c) $(Get-Date -Format s) ==="
    if ($cell.s2) {
        python -m scripts.analysis.run_asof_backtest --cutoff $cell.c --variant $cell.v --stages 3 `
            --flags-stage1 $cell.s1 --flags-stage2 $cell.s2 --flags-stage3 $cell.s3
    } else {
        python -m scripts.analysis.run_asof_backtest --cutoff $cell.c --variant $cell.v --stages 3 `
            --flags-stage1 $cell.s1 --flags-stage3 $cell.s3
    }
    if ($LASTEXITCODE -ne 0) { throw "final stage3 $($cell.v)/$($cell.c) failed" }
    python -m scripts.analysis.score_asof_backtest score --variant $cell.v --cutoff $cell.c --score-through 2026-05
    if ($LASTEXITCODE -ne 0) { throw "scoring $($cell.v)/$($cell.c) failed" }
}

# 3) Baseline rescore with identical scoring truth + final compare.
foreach ($c in @("2025-05", "2025-08", "2025-11")) {
    $src = "outputs\backtests\cand_adapt_bucket\$c"
    $dst = "outputs\backtests\cand_adapt_bucket_rescored\$c"
    New-Item -ItemType Directory -Force $dst | Out-Null
    Copy-Item "$src\forecast_library.parquet" $dst -Force
    Copy-Item "$src\state.json" $dst -Force
    python -m scripts.analysis.score_asof_backtest score --variant cand_adapt_bucket_rescored --cutoff $c --score-through 2026-05
    if ($LASTEXITCODE -ne 0) { throw "rescoring baseline/$c failed" }
}
python -m scripts.analysis.score_asof_backtest compare --variants "cand_adapt_bucket_rescored,guardA,guardB" --cutoffs "2025-05,2025-08,2025-11" --output-dir "outputs\backtests\report\guard_202607"
Write-Output "=== GUARD CAMPAIGN COMPLETE $(Get-Date -Format s) ==="
