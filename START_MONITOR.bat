@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
set "ECNU_DB="
set "ECNU_MAP_DB="
set "ECNU_COLLECTOR_STATUS_PATH="
echo [ECNU-Charger] Project Root: %~dp0
echo [ECNU-Charger] Starting remote HTTPS+Auth dashboard + 5-min collector (detached)...
echo NOTE: Requires private\monitor_config.json, private\auth_config.json, and private\tls\ certs.
python -u tools\monitor_ctl.py start --component all --mode remote %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [ERROR] Startup aborted, exit code %RC%. Please fix the issue above before retrying.
    pause
    exit /b %RC%
)
pause
