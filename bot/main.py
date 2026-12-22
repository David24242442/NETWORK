"""Main entrypoint for the Telegram Automation Bot."""

from __future__ import annotations

import asyncio
import logging
import signal

from aiohttp import web
from telegram.ext import Application

from bot.config import BotConfig
from bot.monitor import NetworkMonitor
from bot.runner import build_default_registry
from bot.triggers import AutomationController
from bot.workspace import WorkspaceManager

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


async def run_bot(config: BotConfig) -> None:
    """Start the Telegram bot polling loop and optional HTTP webhook server."""
    if not config.allowed_chat_ids and not config.allowed_usernames:
        logger.warning(
            "Both ALLOWED_CHAT_IDS and ALLOWED_USERNAMES are empty — any Telegram user can "
            "trigger commands. Set ALLOWED_USERNAMES=David_Adom in .env to lock it down."
        )

    monitor = NetworkMonitor(
        targets=config.monitor_targets,
        timeout_seconds=config.monitor_timeout_seconds,
        state_file=config.monitor_state_file,
    )
    workspace = WorkspaceManager(
        sessions_dir=config.work_sessions_dir,
        extra_protected_apps=config.protected_apps,
    )
    registry = build_default_registry(
        timeout_seconds=config.task_timeout_seconds,
        config=config,
        monitor=monitor,
        workspace=workspace,
    )
    controller = AutomationController(
        config=config,
        registry=registry,
        monitor=monitor,
        workspace=workspace,
    )

    application = Application.builder().token(config.telegram_bot_token).build()
    controller.register_telegram_handlers(application)

    webhook_runner: web.AppRunner | None = None
    stop_event = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    await application.initialize()
    await application.start()
    assert application.updater is not None
    await application.updater.start_polling(drop_pending_updates=True)
    logger.info("Telegram bot polling started.")

    if config.webhook_enabled:
        web_app = controller.create_webhook_app(application=application)
        webhook_runner = web.AppRunner(web_app)
        await webhook_runner.setup()
        site = web.TCPSite(webhook_runner, host=config.webhook_host, port=config.webhook_port)
        await site.start()
        logger.info("Webhook server listening on http://%s:%s", config.webhook_host, config.webhook_port)

    try:
        await stop_event.wait()
    finally:
        logger.info("Shutting down Telegram Automation Bot...")
        if webhook_runner is not None:
            await webhook_runner.cleanup()
        await application.updater.stop()
        await application.stop()
        await application.shutdown()


def main() -> None:
    config = BotConfig.from_env()
    asyncio.run(run_bot(config))


if __name__ == "__main__":
    main()
