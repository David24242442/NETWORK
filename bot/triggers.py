"""Telegram and HTTP triggers for running automation tasks."""

from __future__ import annotations

import hmac
import html
import logging
from datetime import datetime, timezone
from typing import Any

from aiohttp import web
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters

from bot.config import BotConfig
from bot.monitor import NetworkMonitor
from bot.runner import TaskContext, TaskRegistry
from bot.workspace import WorkspaceManager

logger = logging.getLogger(__name__)


def matches_keyword(text: str, keywords: list[str]) -> bool:
    """Return True if any configured keyword appears in text (case-insensitive)."""
    if not text or not keywords:
        return False
    lowered = text.lower()
    return any(kw in lowered for kw in keywords)


class AutomationController:
    """Wires Telegram commands, keywords, channel posts, schedules, and webhooks."""

    def __init__(
        self,
        config: BotConfig,
        registry: TaskRegistry,
        monitor: NetworkMonitor | None = None,
        workspace: WorkspaceManager | None = None,
    ) -> None:
        self.config = config
        self.registry = registry
        self.monitor = monitor
        self.workspace = workspace or WorkspaceManager(
            sessions_dir=config.work_sessions_dir,
            extra_protected_apps=config.protected_apps,
        )

    def _is_update_authorized(self, update: Update) -> bool:
        if not update.effective_chat:
            return False
        username = update.effective_user.username if update.effective_user else None
        return self.config.is_authorized(update.effective_chat.id, username=username)

    async def _send_notification(
        self, application: Application, text: str, chat_id: int | None = None
    ) -> None:
        target_chat = chat_id or self.config.notify_chat_id
        if target_chat is None:
            logger.warning("No NOTIFY_CHAT_ID configured; skipping Telegram notification: %s", text)
            return
        await application.bot.send_message(chat_id=target_chat, text=text)

    # ------------------------------------------------------------------
    # Workspace Commands: /start, /history, /clear
    # ------------------------------------------------------------------
    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        chat_id = update.effective_chat.id
        username = update.effective_user.username if update.effective_user else None

        if not self._is_update_authorized(update):
            await update.message.reply_text(
                f"Unauthorized account.\n"
                f"Chat ID: {chat_id}\n"
                f"Username: @{username or 'none'}\n"
                f"Ask the owner to add your chat ID or username in .env."
            )
            return

        apps = await self.workspace.list_open_apps()
        note = " ".join(context.args or []).strip()
        snapshot, _path, count = self.workspace.save_snapshot(apps, note=note)
        report = self.workspace.format_snapshot_report(snapshot, saved_count=count)

        menu = (
            "\n\nCommands:\n"
            "/start [note] - Show & save everything currently open on your laptop\n"
            "/history [YYYY-MM-DD] - View everything you worked on today\n"
            "/clear - Preview open apps to close (confirm with /clear confirm)\n"
            "/clear <app> - Close a specific app (e.g. /clear chrome)\n"
            "/monitor [target] - Check servers, URLs, or ports\n"
            "/tasks - List all automation tasks"
        )
        await update.message.reply_text(f"{report}{menu}")

    async def cmd_history(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        if not self._is_update_authorized(update):
            await update.message.reply_text("Unauthorized account.")
            return

        date_arg = context.args[0] if context.args else None
        label = date_arg or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        entries = self.workspace.load_history(date_arg)
        await update.message.reply_text(self.workspace.format_history_report(entries, date_label=label))

    async def cmd_clear(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        if not self._is_update_authorized(update):
            await update.message.reply_text("Unauthorized account.")
            return

        args = [a.strip() for a in (context.args or []) if a.strip()]
        apps = await self.workspace.list_open_apps()

        if not args:
            # Preview mode: save a snapshot first and ask for confirmation
            self.workspace.save_snapshot(apps, note="pre-clear preview")
            closeable = self.workspace.filter_closeable_apps(apps)
            if not closeable:
                await update.message.reply_text(
                    "Your laptop is already clear — no closeable user apps are open."
                )
                return

            lines = [
                f"Saved a snapshot. Ready to close {len(closeable)} open app(s):",
            ]
            for idx, app in enumerate(closeable, start=1):
                lines.append(f"{idx}. [{app.process_name}] {app.window_title[:65]}")
            lines.append(
                "\nReply with:\n"
                "- /clear confirm (gracefully close all listed apps)\n"
                "- /clear force (force-close if an app won't close)\n"
                "- /clear <appname> (close just one app, e.g. /clear chrome)"
            )
            await update.message.reply_text("\n".join(lines))
            return

        first_arg = args[0].lower()
        if first_arg in {"confirm", "force"}:
            force = first_arg == "force"
            self.workspace.save_snapshot(apps, note=f"pre-clear ({first_arg})")
            targets = self.workspace.filter_closeable_apps(apps)
            if not targets:
                await update.message.reply_text("No closeable user apps are currently open.")
                return
            await update.message.reply_text(
                f"{'Force-closing' if force else 'Closing'} {len(targets)} app(s)..."
            )
            closed, failed = await self.workspace.close_apps(targets, force=force)
        else:
            # Close a specific app by name or window title substring
            target_filter = " ".join(args)
            self.workspace.save_snapshot(apps, note=f"pre-clear ({target_filter})")
            targets = self.workspace.filter_closeable_apps(apps, target_filter=target_filter)
            if not targets:
                await update.message.reply_text(
                    f"No open closeable apps matched '{target_filter}'."
                )
                return
            await update.message.reply_text(
                f"Closing {len(targets)} app(s) matching '{target_filter}'..."
            )
            closed, failed = await self.workspace.close_apps(targets, force=False)

        lines = [f"Done! Closed {len(closed)} app(s):"]
        for app in closed:
            lines.append(f"- [{app.process_name}] {app.window_title[:60]}")
        if failed:
            lines.append(f"\nStill open ({len(failed)}):")
            for app, reason in failed:
                lines.append(f"- [{app.process_name}] {reason}")
        await update.message.reply_text("\n".join(lines))

    # ------------------------------------------------------------------
    # General & Network Monitor Commands
    # ------------------------------------------------------------------
    async def cmd_help(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.message:
            return
        keywords = ", ".join(self.config.trigger_keywords) or "(none)"
        await update.message.reply_text(
            "Active Commands & Triggers:\n"
            "- /start [note] — Show & save all open laptop apps\n"
            "- /history [YYYY-MM-DD] — View saved daily work sessions\n"
            "- /clear [confirm|force|<app>] — Close open apps on your laptop\n"
            "- /monitor [target] & /targets — Network & URL monitoring\n"
            "- /run <task> [args] & /tasks — Run any registered task\n"
            f"- Keywords: {keywords}\n"
            f"- Schedule: task={self.config.schedule_task}, "
            f"interval={self.config.schedule_interval_seconds}s\n"
            f"- Webhook: {'enabled' if self.config.webhook_enabled else 'disabled'} "
            f"on port {self.config.webhook_port}"
        )

    async def cmd_targets(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        if not self._is_update_authorized(update):
            await update.message.reply_text("Unauthorized account.")
            return
        if not self.config.monitor_targets:
            await update.message.reply_text(
                "No MONITOR_TARGETS configured in .env.\n"
                "You can still test any target with: /monitor https://example.com"
            )
            return
        lines = ["Configured Monitor Targets:"]
        for target in self.config.monitor_targets:
            last = self.monitor.state.get_last_status(target) if self.monitor else "UNKNOWN"
            lines.append(f"- [{last}] {target}")
        await update.message.reply_text("\n".join(lines))

    async def cmd_monitor(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        chat_id = update.effective_chat.id
        if not self._is_update_authorized(update):
            await update.message.reply_text("Unauthorized account.")
            return

        args = context.args or []
        await update.message.reply_text("Running network check...")
        result = await self.registry.run(
            "monitor",
            TaskContext(
                trigger_source="command",
                args=args,
                text=update.message.text or "",
                chat_id=chat_id,
            ),
        )
        await update.message.reply_text(result.format_telegram_message())

    async def cmd_tasks(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        if not self._is_update_authorized(update):
            await update.message.reply_text("Unauthorized account.")
            return
        tasks = self.registry.list_tasks()
        lines = [f"- {name}: {desc}" for name, desc in sorted(tasks.items())]
        await update.message.reply_text("Available tasks:\n" + "\n".join(lines))

    async def cmd_run(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message:
            return
        chat_id = update.effective_chat.id
        if not self._is_update_authorized(update):
            await update.message.reply_text("Unauthorized account.")
            return

        args = context.args or []
        task_name = args[0] if args else "default"
        task_args = args[1:] if len(args) > 1 else []

        await update.message.reply_text(f"Triggering task '{task_name}'...")
        result = await self.registry.run(
            task_name,
            TaskContext(
                trigger_source="command",
                args=task_args,
                text=update.message.text or "",
                chat_id=chat_id,
            ),
        )
        if result.silent:
            await update.message.reply_text(f"Task '{task_name}' completed: no status changes.")
        else:
            await update.message.reply_text(result.format_telegram_message())

    async def on_text_message(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not update.effective_chat or not update.message or not update.message.text:
            return
        if not self._is_update_authorized(update):
            return

        text = update.message.text
        if not matches_keyword(text, self.config.trigger_keywords):
            return

        chat_id = update.effective_chat.id
        logger.info("Keyword trigger matched in chat %s", chat_id)
        result = await self.registry.run(
            "default",
            TaskContext(
                trigger_source="keyword",
                text=text,
                chat_id=chat_id,
            ),
        )
        if not result.silent:
            await update.message.reply_text(result.format_telegram_message())

    # ------------------------------------------------------------------
    # Trigger 2: Channel Posts
    # ------------------------------------------------------------------
    async def on_channel_post(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        post = update.channel_post
        if not post or not update.effective_chat:
            return
        chat_id = update.effective_chat.id
        if self.config.watched_channel_ids and chat_id not in self.config.watched_channel_ids:
            return

        text = post.text or post.caption or ""
        logger.info("Channel post trigger received from chat %s", chat_id)
        result = await self.registry.run(
            self.config.channel_trigger_task,
            TaskContext(
                trigger_source="channel_post",
                text=text,
                chat_id=chat_id,
            ),
        )
        if not result.silent:
            await self._send_notification(context.application, result.format_telegram_message())

    # ------------------------------------------------------------------
    # Trigger 3: Recurring Schedule (JobQueue)
    # ------------------------------------------------------------------
    async def on_scheduled_job(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        logger.info("Scheduled trigger firing task '%s'", self.config.schedule_task)
        result = await self.registry.run(
            self.config.schedule_task,
            TaskContext(trigger_source="schedule"),
        )
        if result.silent:
            logger.info("Scheduled task '%s' had no changes; skipping alert.", self.config.schedule_task)
            return
        await self._send_notification(context.application, result.format_telegram_message())

    def register_telegram_handlers(self, application: Application) -> None:
        """Attach all Telegram handlers and scheduled jobs to the Application."""
        application.add_handler(CommandHandler("start", self.cmd_start))
        application.add_handler(CommandHandler("history", self.cmd_history))
        application.add_handler(CommandHandler("clear", self.cmd_clear))
        application.add_handler(CommandHandler("help", self.cmd_help))
        application.add_handler(CommandHandler("targets", self.cmd_targets))
        application.add_handler(CommandHandler("monitor", self.cmd_monitor))
        application.add_handler(CommandHandler("tasks", self.cmd_tasks))
        application.add_handler(CommandHandler("run", self.cmd_run))
        application.add_handler(
            MessageHandler(
                filters.TEXT & ~filters.COMMAND & ~filters.UpdateType.CHANNEL_POSTS,
                self.on_text_message,
            )
        )
        application.add_handler(
            MessageHandler(filters.UpdateType.CHANNEL_POSTS, self.on_channel_post)
        )

        if application.job_queue is not None:
            if self.config.schedule_interval_seconds > 0:
                application.job_queue.run_repeating(
                    self.on_scheduled_job,
                    interval=self.config.schedule_interval_seconds,
                    first=self.config.schedule_interval_seconds,
                    name="interval_automation",
                )
                logger.info(
                    "Registered repeating schedule every %ss for task '%s'",
                    self.config.schedule_interval_seconds,
                    self.config.schedule_task,
                )

            if self.config.schedule_daily_utc is not None:
                application.job_queue.run_daily(
                    self.on_scheduled_job,
                    time=self.config.schedule_daily_utc,
                    name="daily_automation",
                )
                logger.info(
                    "Registered daily schedule at %s UTC for task '%s'",
                    self.config.schedule_daily_utc.strftime("%H:%M"),
                    self.config.schedule_task,
                )

    # ------------------------------------------------------------------
    # Trigger 4: External Webhook HTTP Server
    # ------------------------------------------------------------------
    def _is_webhook_authorized(self, provided_secret: str) -> bool:
        if not self.config.webhook_secret:
            return True
        return hmac.compare_digest(provided_secret, self.config.webhook_secret)

    def create_webhook_app(self, application: Application | None = None) -> web.Application:
        """Build an aiohttp web application exposing /health and POST /trigger."""
        web_app = web.Application()

        async def health(_request: web.Request) -> web.Response:
            return web.json_response(
                {
                    "status": "ok",
                    "tasks": sorted(self.registry.list_tasks().keys()),
                    "monitored_targets": self.config.monitor_targets,
                }
            )

        async def trigger(request: web.Request) -> web.Response:
            provided_secret = request.headers.get("X-Webhook-Secret", "")
            if not self._is_webhook_authorized(provided_secret):
                return web.json_response({"error": "unauthorized"}, status=401)

            try:
                body: dict[str, Any] = await request.json() if request.can_read_body else {}
            except Exception:
                return web.json_response({"error": "invalid JSON body"}, status=400)

            task_name = str(body.get("task", "default"))
            raw_args = body.get("args", [])
            args = [str(item) for item in raw_args] if isinstance(raw_args, list) else []
            payload = body.get("payload", {})
            if not isinstance(payload, dict):
                payload = {"value": payload}

            result = await self.registry.run(
                task_name,
                TaskContext(
                    trigger_source="webhook",
                    args=args,
                    payload=payload,
                ),
            )

            if application is not None and not result.silent:
                notify_chat = body.get("chat_id")
                target_chat = int(notify_chat) if notify_chat is not None else None
                await self._send_notification(
                    application,
                    result.format_telegram_message(),
                    chat_id=target_chat,
                )

            status_code = 200 if result.success else 500
            return web.json_response(
                {
                    "task": result.task_name,
                    "success": result.success,
                    "silent": result.silent,
                    "duration_seconds": round(result.duration_seconds, 3),
                    "output": result.output,
                },
                status=status_code,
            )

        async def index(_request: web.Request) -> web.Response:
            tasks_html = "".join(
                f"<li><code>{html.escape(name)}</code> — {html.escape(desc)}</li>"
                for name, desc in sorted(self.registry.list_tasks().items())
            )
            targets_html = "".join(
                f"<li><code>{html.escape(t)}</code> — "
                f"<b>{html.escape(self.monitor.state.get_last_status(t) if self.monitor else 'UNKNOWN')}</b></li>"
                for t in self.config.monitor_targets
            ) or "<li>No monitor targets configured</li>"
            today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            snapshots_today = len(self.workspace.load_history(today))
            page = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Telegram Automation Bot</title>
  <style>
    body {{ font-family: system-ui, sans-serif; max-width: 760px; margin: 2rem auto; padding: 0 1rem; background: #0f172a; color: #e2e8f0; }}
    h1, h2 {{ color: #38bdf8; }}
    .card {{ background: #1e293b; padding: 1rem 1.25rem; border-radius: 10px; margin-bottom: 1rem; }}
    code {{ background: #334155; padding: 2px 6px; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>Telegram Automation Bot</h1>
  <div class="card">
    <p>Status: <b>Online</b> | Port: <code>{self.config.webhook_port}</code> | Work snapshots saved today ({today}): <b>{snapshots_today}</b></p>
    <p>Endpoints: <code>GET /</code>, <code>GET /health</code>, <code>POST /trigger</code></p>
  </div>
  <div class="card">
    <h2>Monitored Targets</h2>
    <ul>{targets_html}</ul>
  </div>
  <div class="card">
    <h2>Registered Tasks</h2>
    <ul>{tasks_html}</ul>
  </div>
</body>
</html>"""
            return web.Response(text=page, content_type="text/html")

        web_app.router.add_get("/", index)
        web_app.router.add_get("/health", health)
        web_app.router.add_post("/trigger", trigger)
        return web_app
