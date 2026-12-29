@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
echo [ECNU-Charger DEMO] Initializing synthetic demo DB (data\demo_ecnu_charger.db)...
python -u tools\init_demo_db.py
if errorlevel 1 (
    echo [ERROR] Demo DB initialization failed.
    pause
    exit /b 1
)
set "ECNU_DB=%~dp0data\demo_ecnu_charger.db"
set "ECNU_COLLECTOR_STATUS_PATH=%~dp0data\logs\demo_collector_status.json"
set "ECNU_HOSTS="
set "ECNU_HOST=127.0.0.1"
set "ECNU_ALLOW_IPS="
set "ECNU_AUTH_ENABLED="
set "ECNU_TLS_CERT="
set "ECNU_TLS_KEY="
set "ECNU_REMOTE_MODE="
echo [ECNU-Charger DEMO] Starting read-only dashboard at http://127.0.0.1:8765/dashboard
echo [ECNU-Charger DEMO] All data is SYNTHETIC (DEMO_SIMULATION). Press Ctrl+C to stop.
python -u tools\server.py
pause
