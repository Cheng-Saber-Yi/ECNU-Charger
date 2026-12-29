@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

rem Clear stray ECNU_* env vars so parent shells cannot hijack local deployment.
for /f "tokens=1 delims==" %%V in ('set ECNU_ 2^>nul') do set "%%V="

set "PY_EXE="
if exist ".venv\Scripts\python.exe" (
    set "PY_EXE=.venv\Scripts\python.exe"
) else (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY_EXE=py -3"
    )
    if not defined PY_EXE (
        where python >nul 2>nul
        if not errorlevel 1 (
            python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
            if not errorlevel 1 set "PY_EXE=python"
        )
    )
)

if not defined PY_EXE (
    echo [ERROR] Python 3.11+ not found. Please run SETUP.bat first.
    pause
    exit /b 2
)

echo [ECNU-Charger] Project Root: %~dp0
echo [ECNU-Charger] Launching unified control panel...
%PY_EXE% -u "tools\app_launcher_gui.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo [ERROR] Control panel exited with code %RC%.
    pause
    exit /b %RC%
)
