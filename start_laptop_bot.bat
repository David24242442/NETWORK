@echo off
setlocal
cd /d "%~dp0"

set "PY_CMD="
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 --version >nul 2>nul
    if %errorlevel%==0 set "PY_CMD=py -3"
)

if "%PY_CMD%"=="" (
    where python >nul 2>nul
    if %errorlevel%==0 (
        python --version >nul 2>nul
        if %errorlevel%==0 set "PY_CMD=python"
    )
)

if "%PY_CMD%"=="" (
    echo [ERROR] Python 3 was not found on this PC.
    echo.
    echo Install Python 3.12 with one of these options:
    echo   1. Run in PowerShell: winget install Python.Python.3.12
    echo   2. Or download from:  https://www.python.org/downloads/
    echo      ^(IMPORTANT: check "Add python.exe to PATH" during install!^)
    echo.
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment using %PY_CMD%...
    %PY_CMD% -m venv .venv
    if errorlevel 1 (
        echo [ERROR] Failed to create virtual environment.
        pause
        exit /b 1
    )
    echo Installing dependencies...
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Failed to install dependencies.
        pause
        exit /b 1
    )
)

if not exist ".env" (
    echo [ERROR] .env file not found! Copy .env.example to .env and add your TELEGRAM_BOT_TOKEN first.
    pause
    exit /b 1
)

echo Starting Telegram Laptop Automation Bot...
".venv\Scripts\python.exe" -m bot.main
pause
