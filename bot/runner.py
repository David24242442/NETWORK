"""Pluggable automation task registry and runner."""

from __future__ import annotations

import asyncio
import logging
import platform
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from bot.config import BotConfig
from bot.monitor import NetworkMonitor
from bot.workspace import WorkspaceManager

logger = logging.getLogger(__name__)

MAX_TELEGRAM_OUTPUT = 3500


@dataclass(frozen=True)
class TaskContext:
    """Metadata passed to every triggered automation task."""

    trigger_source: str  # "command", "keyword", "channel_post", "schedule", "webhook"
    args: list[str] = field(default_factory=list)
    text: str = ""
    chat_id: int | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class TaskResult:
    """Structured outcome returned by a task execution."""

    task_name: str
    success: bool
    output: str
    duration_seconds: float
    silent: bool = False

    def format_telegram_message(self) -> str:
        """Render a concise Telegram-friendly summary within message length limits."""
        status_label = "SUCCESS" if self.success else "FAILED"
        body = self.output.strip() or "(no output)"
        if len(body) > MAX_TELEGRAM_OUTPUT:
            body = body[:MAX_TELEGRAM_OUTPUT] + "\n... [truncated]"
        return (
            f"[{status_label}] Task `{self.task_name}` finished in {self.duration_seconds:.2f}s\n\n"
            f"{body}"
        )


TaskHandler = Callable[[TaskContext], Awaitable[str]]


class TaskRegistry:
    """Stores named async tasks and executes them with timeout & error handling."""

    def __init__(self, timeout_seconds: int = 60) -> None:
        self._tasks: dict[str, tuple[str, TaskHandler]] = {}
        self.timeout_seconds = timeout_seconds

    def register(self, name: str, description: str = "") -> Callable[[TaskHandler], TaskHandler]:
        """Decorator to register an async task handler under a name."""

        def decorator(func: TaskHandler) -> TaskHandler:
            self._tasks[name] = (description or func.__doc__ or "", func)
            return func

        return decorator

    def list_tasks(self) -> dict[str, str]:
        """Return mapping of task names to descriptions."""
        return {name: desc for name, (desc, _) in self._tasks.items()}

    def has_task(self, name: str) -> bool:
        return name in self._tasks

    async def run(self, name: str, context: TaskContext) -> TaskResult:
        """Execute a registered task with timeout protection."""
        if name not in self._tasks:
            available = ", ".join(sorted(self._tasks.keys())) or "none"
            return TaskResult(
                task_name=name,
                success=False,
                output=f"Unknown task '{name}'. Available tasks: {available}",
                duration_seconds=0.0,
            )

        _, handler = self._tasks[name]
        started = asyncio.get_running_loop().time()
        try:
            raw_output = await asyncio.wait_for(handler(context), timeout=self.timeout_seconds)
            elapsed = asyncio.get_running_loop().time() - started
            output_str = "" if raw_output is None else str(raw_output)
            return TaskResult(
                task_name=name,
                success=True,
                output=output_str,
                duration_seconds=elapsed,
                silent=(output_str == ""),
            )
        except asyncio.TimeoutError:
            elapsed = asyncio.get_running_loop().time() - started
            logger.error("Task '%s' timed out after %ss", name, self.timeout_seconds)
            return TaskResult(
                task_name=name,
                success=False,
                output=f"Task timed out after {self.timeout_seconds}s.",
                duration_seconds=elapsed,
            )
        except Exception as exc:  # pragma: no cover - defensive catch
            elapsed = asyncio.get_running_loop().time() - started
            logger.exception("Task '%s' failed with error", name)
            return TaskResult(
                task_name=name,
                success=False,
                output=f"Error: {exc}",
                duration_seconds=elapsed,
            )


async def run_subprocess(command: list[str], cwd: str | None = None) -> str:
    """Helper to run a project script or CLI command asynchronously without a shell."""
    proc = await asyncio.create_subprocess_exec(
        *command,
        cwd=cwd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    out_text = stdout.decode("utf-8", errors="replace").strip()
    err_text = stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command exited with code {proc.returncode}.\n"
            f"STDOUT:\n{out_text}\nSTDERR:\n{err_text}".strip()
        )
    return out_text or err_text or "Command completed with exit code 0."


def build_default_registry(
    timeout_seconds: int = 60,
    config: BotConfig | None = None,
    monitor: NetworkMonitor | None = None,
    workspace: WorkspaceManager | None = None,
) -> TaskRegistry:
    """Create a TaskRegistry preloaded with workspace and monitoring tasks."""
    registry = TaskRegistry(timeout_seconds=timeout_seconds)
    active_monitor = monitor or NetworkMonitor(
        targets=config.monitor_targets if config else [],
        timeout_seconds=config.monitor_timeout_seconds if config else 5.0,
        state_file=config.monitor_state_file if config else "data/monitor_state.json",
    )
    active_workspace = workspace or WorkspaceManager(
        sessions_dir=config.work_sessions_dir if config else "data/work_sessions",
        extra_protected_apps=config.protected_apps if config else [],
    )
    alert_on_unchanged = config.monitor_alert_on_unchanged if config else False

    @registry.register("work_snapshot", "Scan open laptop apps and save a daily work snapshot")
    async def work_snapshot_task(ctx: TaskContext) -> str:
        apps = await active_workspace.list_open_apps()
        note = " ".join(ctx.args).strip()
        snapshot, _path, count = active_workspace.save_snapshot(apps, note=note)
        return active_workspace.format_snapshot_report(snapshot, saved_count=count)

    @registry.register("work_history", "Show saved work sessions for today (or YYYY-MM-DD)")
    async def work_history_task(ctx: TaskContext) -> str:
        date_arg = ctx.args[0] if ctx.args else None
        label = date_arg or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        entries = active_workspace.load_history(date_arg)
        return active_workspace.format_history_report(entries, date_label=label)

    @registry.register("work_clear", "Save a snapshot and close unclosed user apps on the laptop")
    async def work_clear_task(ctx: TaskContext) -> str:
        force = "force" in [a.lower() for a in ctx.args]
        apps = await active_workspace.list_open_apps()
        active_workspace.save_snapshot(apps, note="pre-clear snapshot")
        targets = active_workspace.filter_closeable_apps(apps)
        if not targets:
            return "No closeable user apps are currently open."
        closed, failed = await active_workspace.close_apps(targets, force=force)
        lines = [f"Closed {len(closed)} app(s):"]
        for app in closed:
            lines.append(f"- [{app.process_name}] {app.window_title[:60]}")
        if failed:
            lines.append(f"\nCould not close {len(failed)} app(s):")
            for app, reason in failed:
                lines.append(f"- [{app.process_name}] {reason}")
        return "\n".join(lines)

    @registry.register("monitor", "Check all configured URLs/servers/ports (or pass target args)")
    async def monitor_task(ctx: TaskContext) -> str:
        override = ctx.args if ctx.args else None
        checks = await active_monitor.check_all(override_targets=override)
        return active_monitor.format_summary(checks, only_changes=False)

    @registry.register(
        "monitor_changes",
        "Check targets and alert only when a service goes DOWN or RECOVERS",
    )
    async def monitor_changes_task(ctx: TaskContext) -> str:
        override = ctx.args if ctx.args else None
        checks = await active_monitor.check_all(override_targets=override)
        return active_monitor.format_summary(checks, only_changes=not alert_on_unchanged)

    @registry.register("default", "Run default automation (work snapshot or network monitor)")
    async def default_task(ctx: TaskContext) -> str:
        if ctx.args or active_monitor.targets:
            return await monitor_task(ctx)
        return await work_snapshot_task(ctx)

    @registry.register("status", "Check host environment and bot health")
    async def status_task(ctx: TaskContext) -> str:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        return (
            f"Bot is online.\n"
            f"Time: {now}\n"
            f"Host: {platform.node()} ({platform.system()} {platform.release()})\n"
            f"Python: {platform.python_version()}\n"
            f"Monitored targets: {len(active_monitor.targets)}"
        )

    return registry
