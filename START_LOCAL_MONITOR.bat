@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
rem Clear inherited ECNU_* env vars so stray shells/demo vars cannot hijack production.
set "ECNU_DB="
set "ECNU_MAP_DB="
set "ECNU_COLLECTOR_STATUS_PATH="
set "ECNU_HOST="
set "ECNU_HOSTS="
set "ECNU_ALLOW_IPS="
set "ECNU_AUTH_ENABLED="
set "ECNU_AUTH_CONFIG="
set "ECNU_TLS_CERT="
set "ECNU_TLS_KEY="
set "ECNU_REMOTE_MODE="
echo [ECNU-Charger] Project Root: %~dp0
echo [ECNU-Charger] Starting LOCAL-ONLY dashboard (http://127.0.0.1:8765/dashboard) + 5-min collector...
python -u tools\monitor_ctl.py start --component all --mode local_only %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [ERROR] Startup aborted, exit code %RC%. Please fix the issue above before retrying.
    pause
    exit /b %RC%
)
pause
