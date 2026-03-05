@echo off
setlocal

if "%ESSBASE_PASSWORD%"=="" (
  echo ESSBASE_PASSWORD is not set.
  echo Set it in your shell before running this script.
  exit /b 1
)

python "%~dp0refresh_essbase_workbook.py" --workbook "%~dp0Actuals_raw_data.xlsx" --username cguyer --password "%ESSBASE_PASSWORD%"
if errorlevel 1 goto :fail

python "%~dp0refresh_essbase_workbook.py" --workbook "%~dp0Bookings_raw_data.xlsx" --username cguyer --password "%ESSBASE_PASSWORD%"
if errorlevel 1 goto :fail

echo.
echo Both workbooks refreshed successfully.
exit /b 0

:fail
echo.
echo Refresh failed. See output above.
exit /b 1
