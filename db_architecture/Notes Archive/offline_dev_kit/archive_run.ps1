
# Archive the latest run outputs into .\archive\YYYYMMDD_HHMM
param(
  [string]$Stamp = (Get-Date -Format "yyyyMMdd_HHmm")
)

$dest = ".\archive\$Stamp"
New-Item -ItemType Directory -Force -Path $dest | Out-Null

$paths = @(".\out", ".\out_actuals", ".\out_backtest_qty", ".\out_backtest_dollars")
foreach ($p in $paths) {
  if (Test-Path $p) {
    Copy-Item $p -Destination $dest -Recurse -Force
  }
}
Write-Host "Archived to $dest"
