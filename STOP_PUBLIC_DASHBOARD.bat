@echo off
chcp 65001 >nul
cd /d "%~dp0"
where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found in PATH.
    pause
    exit /b 1
)
echo [ECNU-Charger Public] Stopping isolated public student dashboard only (private server and collector untouched)...
python -u tools\public_ctl.py stop %*
pause
