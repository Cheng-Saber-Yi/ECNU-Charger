@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
echo [ECNU-Charger] Starting remote HTTPS+Auth dashboard + 5-min collector (detached)...
echo NOTE: Requires private\monitor_config.json, private\auth_config.json, and private\tls\ certs.
python -u tools\monitor_ctl.py start --component all --mode remote %*
pause
