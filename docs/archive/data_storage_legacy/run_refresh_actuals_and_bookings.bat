@echo off
setlocal

if not defined ESSBASE_PASSWORD (
    echo ERROR: ESSBASE_PASSWORD environment variable is not set.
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
