@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
echo [ECNU-Charger] Starting LOCAL-ONLY dashboard (http://127.0.0.1:8765/dashboard) + 5-min collector...
python -u tools\monitor_ctl.py start --component all --mode local_only %*
pause
