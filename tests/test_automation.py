"""Unit tests for the Telegram Laptop Workspace & Network Automation Bot."""

from __future__ import annotations

import asyncio
from datetime import time, timezone
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from bot.config import BotConfig
from bot.monitor import CheckResult, MonitorStateStore, NetworkMonitor, classify_target
from bot.runner import MAX_TELEGRAM_OUTPUT, TaskContext, TaskRegistry, build_default_registry
from bot.triggers import AutomationController, matches_keyword
from bot.workspace import OpenApp, WorkspaceManager


def test_config_from_env_and_username_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
    monkeypatch.setenv("ALLOWED_USERNAMES", "@David_Adom")
    monkeypatch.setenv("ALLOWED_CHAT_IDS", "111")
    monkeypatch.setenv("NOTIFY_CHAT_ID", "111")
    monkeypatch.setenv("PROTECTED_APPS", "telegram, spotify")
    monkeypatch.setenv("TRIGGER_KEYWORDS", "Deploy, Check Network")
    monkeypatch.setenv("WATCHED_CHANNEL_IDS", "-10012345")
    monkeypatch.setenv("MONITOR_TARGETS", "https://Example.com, 1.1.1.1:443, 8.8.8.8")
    monkeypatch.setenv("SCHEDULE_INTERVAL_SECONDS", "300")
    monkeypatch.setenv("SCHEDULE_DAILY_UTC", "08:30")
    monkeypatch.setenv("WEBHOOK_SECRET", "top-secret")

    cfg = BotConfig.from_env()
    assert cfg.telegram_bot_token == "123456:TEST_TOKEN"
    assert cfg.allowed_usernames == {"david_adom"}
    assert cfg.is_authorized(chat_id=999, username="David_Adom") is True
    assert cfg.is_authorized(chat_id=999, username="@david_adom") is True
    assert cfg.is_authorized(chat_id=111, username="other_user") is True
    assert cfg.is_authorized(chat_id=999, username="stranger") is False
    assert cfg.protected_apps == ["telegram", "spotify"]
    assert cfg.monitor_targets == ["https://Example.com", "1.1.1.1:443", "8.8.8.8"]
    assert cfg.schedule_daily_utc == time(8, 30, tzinfo=timezone.utc)


def test_workspace_snapshot_history_and_protection(tmp_path: Path) -> None:
    manager = WorkspaceManager(
        sessions_dir=tmp_path / "sessions",
        extra_protected_apps=["telegram"],
    )
    sample_apps = [
        OpenApp("chrome", 1001, "GitHub - NETWORK"),
        OpenApp("Code", 1002, "bot/workspace.py - Visual Studio Code"),
        OpenApp("explorer", 1003, "Desktop"),
        OpenApp("Telegram", 1004, "Telegram"),
    ]

    snap, path, count = manager.save_snapshot(sample_apps, note="morning work")
    assert count == 1
    assert path.exists()
    report = manager.format_snapshot_report(snap, saved_count=count)
    assert "GitHub - NETWORK" in report
    assert "Visual Studio Code" in report

    # History loads the saved snapshot
    history = manager.load_history()
    assert len(history) == 1
    history_text = manager.format_history_report(history, date_label="today")
    assert "GitHub - NETWORK" in history_text

    # Protected system apps (explorer) and user-protected apps (Telegram) are excluded from /clear
    closeable = manager.filter_closeable_apps(sample_apps)
    assert [a.process_name for a in closeable] == ["chrome", "Code"]

    # Targeted /clear <app> filter
    only_chrome = manager.filter_closeable_apps(sample_apps, target_filter="chrome")
    assert [a.process_name for a in only_chrome] == ["chrome"]


def test_classify_target() -> None:
    assert classify_target("https://example.com/health") == ("http", "https://example.com/health")
    assert classify_target("http://127.0.0.1:8080") == ("http", "http://127.0.0.1:8080")
    assert classify_target("1.1.1.1:443") == ("tcp", "1.1.1.1:443")
    assert classify_target("ping:router.local") == ("ping", "router.local")
    assert classify_target("8.8.8.8") == ("ping", "8.8.8.8")


def test_monitor_state_transitions(tmp_path: Path) -> None:
    store = MonitorStateStore(tmp_path / "state.json")
    assert store.get_last_status("1.1.1.1:443") == "UNKNOWN"

    up = CheckResult("1.1.1.1:443", "tcp", "UP", 12.0, "TCP port 443 open", "2026-12-21 10:00:00 UTC")
    down = CheckResult("1.1.1.1:443", "tcp", "DOWN", 5000.0, "Timeout", "2026-12-21 10:05:00 UTC")

    assert store.record(up) == "FIRST_UP"
    assert store.record(up) == "UNCHANGED"
    assert store.record(down) == "WENT_DOWN"
    assert store.record(down) == "UNCHANGED"
    assert store.record(up) == "RECOVERED"


@pytest.mark.asyncio
async def test_tcp_monitor_and_change_only_task(tmp_path: Path) -> None:
    server = await asyncio.start_server(lambda _r, w: w.close(), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    target = f"127.0.0.1:{port}"

    monitor = NetworkMonitor(
        targets=[target],
        timeout_seconds=2.0,
        state_file=tmp_path / "monitor_state.json",
    )
    registry = build_default_registry(timeout_seconds=5, monitor=monitor)

    try:
        first = await registry.run("monitor_changes", TaskContext(trigger_source="schedule"))
        assert first.success is True
        assert first.silent is True

        full = await registry.run("monitor", TaskContext(trigger_source="command"))
        assert full.success is True
        assert full.silent is False
        assert f"[UP] {target}" in full.output
    finally:
        server.close()
        await server.wait_closed()

    down_alert = await registry.run("monitor_changes", TaskContext(trigger_source="schedule"))
    assert down_alert.success is True
    assert down_alert.silent is False
    assert "WENT DOWN" in down_alert.output


def test_matches_keyword() -> None:
    assert matches_keyword("Please CHECK NETWORK now", ["check network", "sync"]) is True
    assert matches_keyword("hello world", ["check network", "sync"]) is False


@pytest.mark.asyncio
async def test_task_registry_timeout_and_truncation() -> None:
    registry = TaskRegistry(timeout_seconds=1)

    @registry.register("slow", "Sleeps too long")
    async def slow_task(_ctx: TaskContext) -> str:
        await asyncio.sleep(5)
        return "done"

    @registry.register("noisy", "Returns very long text")
    async def noisy_task(_ctx: TaskContext) -> str:
        return "x" * (MAX_TELEGRAM_OUTPUT + 500)

    slow_res = await registry.run("slow", TaskContext(trigger_source="schedule"))
    assert slow_res.success is False
    assert "timed out" in slow_res.output

    noisy_res = await registry.run("noisy", TaskContext(trigger_source="command"))
    assert noisy_res.success is True
    assert "[truncated]" in noisy_res.format_telegram_message()


@pytest.mark.asyncio
async def test_webhook_endpoints() -> None:
    cfg = BotConfig(
        telegram_bot_token="test-token",
        webhook_secret="my-secret",
    )
    registry = build_default_registry(timeout_seconds=5, config=cfg)
    controller = AutomationController(config=cfg, registry=registry)
    app = controller.create_webhook_app(application=None)

    async with TestClient(TestServer(app)) as client:
        health_resp = await client.get("/health")
        assert health_resp.status == 200
        health_data = await health_resp.json()
        assert health_data["status"] == "ok"
        assert "work_snapshot" in health_data["tasks"]
        assert "work_clear" in health_data["tasks"]

        unauth_resp = await client.post("/trigger", json={"task": "status"})
        assert unauth_resp.status == 401

        ok_resp = await client.post(
            "/trigger",
            headers={"X-Webhook-Secret": "my-secret"},
            json={"task": "status"},
        )
        assert ok_resp.status == 200
        ok_data = await ok_resp.json()
        assert ok_data["success"] is True
        assert "Bot is online." in ok_data["output"]
