@echo off
title NSE F&O Live Market Scanner
cd /d "%~dp0"

echo ============================================================
echo   Starting NSE F&O Live Scanner Engine
echo   - Intraday Scans: Market Hours (09:15 - 15:30 IST)
echo   - Swing Scans: Post-Market (15:45+ IST)
echo ============================================================

if not exist "fno_env\Scripts\activate.bat" (
    echo [ERROR] Virtual environment 'fno_env' was not found.
    pause
    exit /b 1
)

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like '*python*' -and $_.CommandLine -match 'fnoscan\.main\s+(run|scan)' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
timeout /t 1 /nobreak >nul

call "fno_env\Scripts\activate.bat"
python -m fnoscan.main run
pause
