# One-click runner for loaders + backtests (PowerShell)
param(
  [string]$ForecastCsv = ".\Forecast Upload Template.csv",
  [string]$ActualsCsv = ".\Actuals Upload Template.csv",
  [string]$OutForecast = ".\out",
  [string]$OutActuals = ".\out_actuals",
  [string]$OutQty = ".\out_backtest_qty",
  [string]$OutDollars = ".\out_backtest_dollars",
  [string]$FromMonth = "",
  [string]$ToMonth = "",
  [string]$BU = "",
  [string]$Market = ""
)

# 1) Validate & clean
python loader_skeleton.py --input $ForecastCsv --outdir $OutForecast
python actuals_loader_skeleton.py --input $ActualsCsv --outdir $OutActuals

# 2) Backtests with optional filters
$qtyArgs = @("--clean_forecast", "$OutForecast\clean_forecast.csv",
             "--clean_actuals", "$OutActuals\clean_actuals.csv",
             "--metric", "qty",
             "--outdir", $OutQty)

if ($FromMonth) { $qtyArgs += @("--from_month", $FromMonth) }
if ($ToMonth)   { $qtyArgs += @("--to_month", $ToMonth) }
if ($BU)        { $qtyArgs += @("--include_bu", $BU) }
if ($Market)    { $qtyArgs += @("--include_market", $Market) }

python backtest_baseline.py @qtyArgs

$dolArgs = @("--clean_forecast", "$OutForecast\clean_forecast.csv",
             "--clean_actuals", "$OutActuals\clean_actuals.csv",
             "--metric", "dollars_usd",
             "--outdir", $OutDollars)

if ($FromMonth) { $dolArgs += @("--from_month", $FromMonth) }
if ($ToMonth)   { $dolArgs += @("--to_month", $ToMonth) }
if ($BU)        { $dolArgs += @("--include_bu", $BU) }
if ($Market)    { $dolArgs += @("--include_market", $Market) }

python backtest_baseline.py @dolArgs

Write-Host "Done. Outputs in $OutQty and $OutDollars"
