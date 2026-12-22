"""Laptop workspace tracker: inspects open windows, saves daily work logs, and closes apps safely."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import platform
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

# Critical OS / host / bot processes that /clear must NEVER close.
DEFAULT_PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "applicationframehost",
        "cmd",
        "conhost",
        "csrss",
        "dwm",
        "explorer",
        "idle",
        "lsass",
        "openconsole",
        "powershell",
        "pwsh",
        "python",
        "python3",
        "pythonw",
        "searchhost",
        "services",
        "shellexperiencehost",
        "smss",
        "startmenuexperiencehost",
        "svchost",
        "system",
        "systemsettings",
        "taskmgr",
        "textinputhost",
        "windowsterminal",
        "wininit",
        "winlogon",
    }
)


@dataclass(frozen=True)
class OpenApp:
    """Represents a visible desktop application window currently open on the laptop."""

    process_name: str
    pid: int
    window_title: str


@dataclass(frozen=True)
class WorkSnapshot:
    """A saved point-in-time record of open applications on the laptop."""

    timestamp_utc: str
    host: str
    apps: list[OpenApp]
    note: str = ""

    def to_dict(self) -> dict:
        return {
            "timestamp_utc": self.timestamp_utc,
            "host": self.host,
            "note": self.note,
            "apps": [asdict(app) for app in self.apps],
        }


class WorkspaceManager:
    """Inspects open laptop apps, saves daily work logs, and safely closes open apps."""

    def __init__(
        self,
        sessions_dir: str | Path = "data/work_sessions",
        extra_protected_apps: list[str] | None = None,
    ) -> None:
        self.sessions_dir = Path(sessions_dir)
        self.protected_processes: set[str] = set(DEFAULT_PROTECTED_PROCESSES)
        if extra_protected_apps:
            self.protected_processes.update(app.strip().lower() for app in extra_protected_apps if app.strip())
        self._own_pid = os.getpid()

    def is_protected(self, app: OpenApp) -> bool:
        """Return True if an app must not be closed by /clear."""
        if app.pid == self._own_pid:
            return True
        name = app.process_name.lower()
        if name.endswith(".exe"):
            name = name[:-4]
        return name in self.protected_processes

    async def list_open_apps(self) -> list[OpenApp]:
        """List visible open windows on the current machine (Windows PowerShell or Linux fallback)."""
        system = platform.system().lower()
        if system == "windows":
            return await self._list_open_apps_windows()
        return await self._list_open_apps_posix()

    async def _list_open_apps_windows(self) -> list[OpenApp]:
        ps_script = (
            "Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -ne '' } | "
            "Select-Object ProcessName, Id, MainWindowTitle | ConvertTo-Json -Compress"
        )
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            ps_script,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            err = stderr.decode("utf-8", errors="replace").strip()
            logger.warning("PowerShell window scan failed: %s", err)
            return []

        raw = stdout.decode("utf-8", errors="replace").strip()
        if not raw:
            return []

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            logger.warning("Could not parse PowerShell JSON output: %s", raw[:200])
            return []

        rows = [parsed] if isinstance(parsed, dict) else parsed
        apps: list[OpenApp] = []
        for row in rows:
            title = str(row.get("MainWindowTitle", "")).strip()
            name = str(row.get("ProcessName", "")).strip()
            pid = int(row.get("Id", 0))
            if name and title:
                apps.append(OpenApp(process_name=name, pid=pid, window_title=title))
        return apps

    async def _list_open_apps_posix(self) -> list[OpenApp]:
        """Lightweight fallback on Linux/macOS (uses wmctrl if installed, else returns empty)."""
        try:
            proc = await asyncio.create_subprocess_exec(
                "wmctrl",
                "-lp",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode != 0:
                return []
            apps: list[OpenApp] = []
            for line in stdout.decode("utf-8", errors="replace").splitlines():
                parts = line.split(None, 4)
                if len(parts) == 5:
                    pid = int(parts[2]) if parts[2].isdigit() else 0
                    title = parts[4].strip()
                    if title:
                        apps.append(OpenApp(process_name="window", pid=pid, window_title=title))
            return apps
        except FileNotFoundError:
            return []

    def _session_file_for_date(self, date_str: str | None = None) -> Path:
        day = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        return self.sessions_dir / f"{day}.json"

    def save_snapshot(self, apps: list[OpenApp], note: str = "") -> tuple[WorkSnapshot, Path, int]:
        """Append a WorkSnapshot to today's JSON log and return (snapshot, file_path, total_today)."""
        now_utc = datetime.now(timezone.utc)
        snapshot = WorkSnapshot(
            timestamp_utc=now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
            host=platform.node(),
            apps=apps,
            note=note,
        )
        path = self._session_file_for_date(now_utc.strftime("%Y-%m-%d"))
        path.parent.mkdir(parents=True, exist_ok=True)

        existing: list[dict] = []
        if path.exists():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    existing = loaded
            except Exception as exc:
                logger.warning("Could not read existing work log %s: %s", path, exc)

        existing.append(snapshot.to_dict())
        path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        return snapshot, path, len(existing)

    def load_history(self, date_str: str | None = None) -> list[dict]:
        """Load saved work snapshots for the given YYYY-MM-DD date (defaults to today UTC)."""
        path = self._session_file_for_date(date_str)
        if not path.exists():
            return []
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, list) else []
        except Exception as exc:
            logger.warning("Could not load work history %s: %s", path, exc)
            return []

    def filter_closeable_apps(
        self, apps: list[OpenApp], target_filter: str | None = None
    ) -> list[OpenApp]:
        """Return open apps that are safe to close (and optionally match a name/title filter)."""
        closeable = [app for app in apps if not self.is_protected(app)]
        if target_filter:
            needle = target_filter.strip().lower()
            closeable = [
                app
                for app in closeable
                if needle in app.process_name.lower() or needle in app.window_title.lower()
            ]
        return closeable

    async def close_apps(
        self,
        apps: list[OpenApp],
        force: bool = False,
    ) -> tuple[list[OpenApp], list[tuple[OpenApp, str]]]:
        """Close the given apps gracefully (or forcefully if force=True).

        Returns (closed_apps, failed_apps_with_reason).
        """
        closed: list[OpenApp] = []
        failed: list[tuple[OpenApp, str]] = []
        system = platform.system().lower()

        for app in apps:
            if self.is_protected(app):
                failed.append((app, "protected system/bot process"))
                continue
            try:
                if system == "windows":
                    ok, reason = await self._close_app_windows(app, force=force)
                else:
                    ok, reason = await self._close_app_posix(app, force=force)
                if ok:
                    closed.append(app)
                else:
                    failed.append((app, reason))
            except Exception as exc:
                failed.append((app, str(exc)))

        return closed, failed

    async def _close_app_windows(self, app: OpenApp, force: bool = False) -> tuple[bool, str]:
        if force:
            ps_cmd = f"Stop-Process -Id {app.pid} -Force -ErrorAction Stop"
        else:
            ps_cmd = (
                f"$p = Get-Process -Id {app.pid} -ErrorAction Stop; "
                f"if ($p.CloseMainWindow()) {{ Start-Sleep -Milliseconds 300; exit 0 }} "
                f"else {{ exit 2 }}"
            )
        proc = await asyncio.create_subprocess_exec(
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            ps_cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode == 0:
            return True, "closed"
        if proc.returncode == 2:
            return False, "did not respond to graceful close (try /clear force)"
        err = stderr.decode("utf-8", errors="replace").strip()
        return False, err or f"exit code {proc.returncode}"

    async def _close_app_posix(self, app: OpenApp, force: bool = False) -> tuple[bool, str]:
        sig = "-9" if force else "-15"
        proc = await asyncio.create_subprocess_exec(
            "kill",
            sig,
            str(app.pid),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode == 0:
            return True, "closed"
        return False, stderr.decode("utf-8", errors="replace").strip() or "kill failed"

    @staticmethod
    def format_snapshot_report(snapshot: WorkSnapshot, saved_count: int) -> str:
        """Render a clean Telegram message listing currently open work and save confirmation."""
        lines = [
            f"Work Session Saved (#{saved_count} today)",
            f"Host: {snapshot.host}",
            f"Time: {snapshot.timestamp_utc}",
            "",
        ]
        if not snapshot.apps:
            lines.append("No open desktop windows detected right now.")
        else:
            lines.append(f"Open Applications ({len(snapshot.apps)}):")
            for idx, app in enumerate(snapshot.apps, start=1):
                title = app.window_title if len(app.window_title) <= 70 else app.window_title[:67] + "..."
                lines.append(f"{idx}. [{app.process_name}] {title}")
        return "\n".join(lines)

    @staticmethod
    def format_history_report(entries: list[dict], date_label: str) -> str:
        """Render a daily summary of saved work snapshots."""
        if not entries:
            return f"No saved work sessions found for {date_label}."

        unique_titles: list[str] = []
        seen: set[str] = set()
        for entry in entries:
            for app in entry.get("apps", []):
                label = f"[{app.get('process_name', '?')}] {app.get('window_title', '')}"
                if label not in seen:
                    seen.add(label)
                    unique_titles.append(label)

        lines = [
            f"Work History for {date_label} ({len(entries)} snapshots saved):",
            f"Unique windows/tasks seen ({len(unique_titles)}):",
        ]
        for idx, item in enumerate(unique_titles[:30], start=1):
            lines.append(f"{idx}. {item[:80]}")
        if len(unique_titles) > 30:
            lines.append(f"... and {len(unique_titles) - 30} more")
        return "\n".join(lines)
