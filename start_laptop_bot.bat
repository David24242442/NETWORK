@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating Python virtual environment...
    python -m venv .venv
    .venv\Scripts\pip.exe install -r requirements.txt
)

if not exist ".env" (
    echo .env file not found! Copy .env.example to .env and add your TELEGRAM_BOT_TOKEN first.
    pause
    exit /b 1
)

echo Starting Telegram Laptop Automation Bot...
.venv\Scripts\python.exe -m bot.main
pause
