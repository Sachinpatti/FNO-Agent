@echo off
title NSE F&O Live Alert Dashboard
cd /d "%~dp0"

echo ============================================================
echo   Starting NSE F&O Live Dashboard on http://localhost:8080
echo ============================================================

if not exist "fno_env\Scripts\activate.bat" (
    echo [ERROR] Virtual environment 'fno_env' was not found.
    echo Please make sure fno_env is created in this directory.
    pause
    exit /b 1
)

powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like '*python*' -and $_.CommandLine -match 'fnoscan\.main\s+dashboard' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
timeout /t 1 /nobreak >nul

call "fno_env\Scripts\activate.bat"

echo Opening browser at http://localhost:8080 ...
start "" http://localhost:8080

python -m fnoscan.main dashboard --port 8080
pause
