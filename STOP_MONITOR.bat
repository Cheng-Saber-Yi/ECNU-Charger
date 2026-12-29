@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
echo [ECNU-Charger] Gracefully stopping collector (waits for current DB commit) and dashboard server...
python -u tools\monitor_ctl.py stop --component all %*
pause
