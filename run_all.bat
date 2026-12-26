@echo off
title NSE F&O Master Launcher
cd /d "%~dp0"

echo ============================================================
echo   Launching NSE F&O Smart Money System (Scanner + Dashboard)
echo ============================================================

if not exist "fno_env\Scripts\activate.bat" (
    echo [ERROR] Virtual environment 'fno_env' was not found.
    pause
    exit /b 1
)

echo [0/2] Closing any previous Scanner / Dashboard instances...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like '*python*' -and $_.CommandLine -match 'fnoscan\.main\s+(run|dashboard|scan)' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
timeout /t 1 /nobreak >nul

echo [1/2] Starting Market Scanner in a background window...
start "NSE F&O Scanner" cmd /k "cd /d "%~dp0" && call fno_env\Scripts\activate.bat && python -m fnoscan.main run"

timeout /t 2 /nobreak >nul

echo [2/2] Opening Live Dashboard at http://localhost:8080 ...
start "" http://localhost:8080

call "fno_env\Scripts\activate.bat"
python -m fnoscan.main dashboard --port 8080
pause
