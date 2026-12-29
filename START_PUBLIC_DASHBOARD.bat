@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
set "ECNU_PUBLIC_HOST="
set "ECNU_PUBLIC_PORT="
set "ECNU_PUBLIC_DB="
set "ECNU_PUBLIC_SNAPSHOT_PATH="
set "ECNU_PUBLIC_ALLOW_CAMPUS_BIND="
set "ECNU_PUBLIC_CAMPUS_APPROVED="
echo [ECNU-Charger Public] Project Root: %~dp0
echo [ECNU-Charger Public] Starting isolated read-only student dashboard (default 127.0.0.1:8766, disabled by default)...
echo [ECNU-Charger Public] Does NOT start collector, does NOT modify firewall, does NOT touch private server (8765).
python -u tools\public_ctl.py start %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [ERROR] Public dashboard startup aborted, exit code %RC%.
    pause
    exit /b %RC%
)
pause
