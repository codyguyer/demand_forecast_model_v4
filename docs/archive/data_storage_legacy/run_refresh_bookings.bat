@echo off
setlocal

if not defined ESSBASE_PASSWORD (
    echo ERROR: ESSBASE_PASSWORD environment variable is not set.
    exit /b 1
)

python "%~dp0refresh_essbase_workbook.py" --workbook "%~dp0Bookings_raw_data.xlsx" --username cguyer --password "%ESSBASE_PASSWORD%"
