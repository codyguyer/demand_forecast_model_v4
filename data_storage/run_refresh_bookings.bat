@echo off
setlocal

set "ESSBASE_PASSWORD=mPokAvaMag21!"

python "%~dp0refresh_essbase_workbook.py" --workbook "%~dp0Bookings_raw_data.xlsx" --username cguyer --password "%ESSBASE_PASSWORD%"
