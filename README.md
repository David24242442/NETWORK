# Telegram Laptop Workspace & Network Automation Bot

A modular Python Telegram Bot (`python-telegram-bot` + `aiohttp`) locked to your Telegram account (`@David_Adom`) that:

1. **Tracks & Saves Your Daily Laptop Work (`/start`, `/history`)**
   * Sending **`/start`** scans every open window/application on your laptop, **saves a timestamped snapshot** to `data/work_sessions/YYYY-MM-DD.json`, and sends you the full list on Telegram.
   * Sending **`/history`** (or `/history 2026-12-22`) shows everything you worked on that day.
2. **Safely Closes Unclosed Apps Remotely (`/clear`)**
   * Sending **`/clear`** saves a final snapshot first, lists every open user app (automatically protecting Windows system processes and the bot itself), and asks for confirmation.
   * Sending **`/clear confirm`** gracefully closes all open user apps so nothing is left open on your laptop.
   * Sending **`/clear force`** force-closes stubborn apps, or **`/clear chrome`** closes only apps matching `chrome`.
3. **Monitors Servers, URLs & Ports (`/monitor`, `/targets`)**
   * Automatically checks `MONITOR_TARGETS` on a schedule and alerts Telegram only when a service goes **DOWN** or **RECOVERS**.
4. **Built to Expand**
   * Add new automation tasks in `bot/runner.py` and trigger them via Telegram commands, keywords, channel posts, schedules, or `POST /trigger` webhooks.

## Quick Start on Your Windows Laptop (Recommended for `/start` & `/clear`)

> **Why run natively on Windows instead of Docker?** Docker containers are isolated from your Windows desktop, so they cannot see or close your laptop's open apps. Run natively on Windows for full laptop control, or use Docker if deploying on a server strictly for network monitoring.

1. Create your bot with [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the bot token.
2. Copy `.env.example` to `.env`:
   ```powershell
   copy .env.example .env
   ```
3. Open `.env` and paste your `TELEGRAM_BOT_TOKEN` (`ALLOWED_USERNAMES=David_Adom` is already pre-filled so only your Telegram account can run commands).
4. Double-click **`start_laptop_bot.bat`** (or run `python -m bot.main` in PowerShell).
5. Open your bot on Telegram and send **`/start`**!

## Docker Setup (Server / Network Monitor Mode)

```bash
cp .env.example .env
docker compose up -d --build
```

## Running Tests

```bash
pytest -v
```
