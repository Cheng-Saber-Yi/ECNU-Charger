@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo ================================================================
echo  ECNU-Charger v1.2.0 — One-Click Setup / 一键安装向导
echo  Project Root: %~dp0
echo ================================================================

rem Clear stray ECNU_* env vars from parent shells
for /f "tokens=1 delims==" %%V in ('set ECNU_ 2^>nul') do set "%%V="

rem Locate Python 3.11+ (prefers py -3, then python; NEVER silently downloads software)
set "PY_CMD="
where py >nul 2>nul
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
    if not errorlevel 1 set "PY_CMD=py -3"
)
if not defined PY_CMD (
    where python >nul 2>nul
    if not errorlevel 1 (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3,11) else 1)" >nul 2>nul
        if not errorlevel 1 set "PY_CMD=python"
    )
)

if not defined PY_CMD (
    echo.
    echo [ERROR] Python 3.11+ was not found on this computer.
    echo [ERROR] 未检测到 Python 3.11 或更高版本。本项目不会静默下载安装未经核验的软件。
    echo.
    echo Official installation options / 官方安装方式:
    echo   1^) Official website: https://www.python.org/downloads/windows/
    echo      ^(Check "Add python.exe to PATH" during installation / 安装时勾选 Add python.exe to PATH^)
    echo   2^) Windows Package Manager:
    echo      winget install --id Python.Python.3.13 -e --source winget
    echo.
    echo After installing Python 3.11+, re-run SETUP.bat.
    pause
    exit /b 2
)

echo [OK] Found Python launcher: %PY_CMD%
%PY_CMD% -u "tools\setup_env.py" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
    echo.
    echo [ERROR] Setup stopped with exit code %RC%. Fix the issue above and re-run SETUP.bat ^(safe to retry^).
    pause
    exit /b %RC%
)

if exist ".venv\Scripts\python.exe" (
    set "RUN_PY=.venv\Scripts\python.exe"
) else (
    set "RUN_PY=%PY_CMD%"
)

echo.
echo [OK] Environment setup completed cleanly!
if "%ECNU_SETUP_NO_GUI%"=="1" (
    exit /b 0
)
echo.%* | findstr /i /c:"--no-gui" /c:"--check-only" /c:"--json" >nul
if not errorlevel 1 (
    exit /b 0
)
echo [INFO] Launching GUI Setup Wizard ^(or run START_ECNU_CHARGER.bat anytime^)...
"%RUN_PY%" -u "tools\setup_wizard_gui.py"
pause
