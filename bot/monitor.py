"""Network, URL, and TCP service monitoring with state-change detection."""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

logger = logging.getLogger(__name__)

TargetKind = Literal["http", "tcp", "ping"]
TargetStatus = Literal["UP", "DOWN"]
TransitionKind = Literal["FIRST_UP", "FIRST_DOWN", "RECOVERED", "WENT_DOWN", "UNCHANGED"]


@dataclass(frozen=True)
class CheckResult:
    """Outcome of checking a single URL, TCP port, or host."""

    target: str
    kind: TargetKind
    status: TargetStatus
    latency_ms: float
    detail: str
    checked_at: str

    def format_line(self, transition: TransitionKind | None = None) -> str:
        tag = f"[{self.status}]"
        if transition == "WENT_DOWN":
            tag = "[ALERT: WENT DOWN]"
        elif transition == "RECOVERED":
            tag = "[RECOVERED: BACK UP]"
        elif transition == "FIRST_DOWN":
            tag = "[ALERT: DOWN]"
        return f"{tag} {self.target} ({self.kind}, {self.latency_ms:.0f}ms) — {self.detail}"


def classify_target(target: str) -> tuple[TargetKind, str]:
    """Determine whether target is an HTTP URL, host:port TCP check, or ping host."""
    cleaned = target.strip()
    lowered = cleaned.lower()
    if lowered.startswith("http://") or lowered.startswith("https://"):
        return "http", cleaned
    if lowered.startswith("ping:"):
        return "ping", cleaned[5:].strip()
    if ":" in cleaned and not cleaned.startswith("["):
        host, maybe_port = cleaned.rsplit(":", 1)
        if host and maybe_port.isdigit():
            return "tcp", cleaned
    return "ping", cleaned


def _sync_http_check(url: str, timeout: float) -> tuple[TargetStatus, str]:
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "TelegramNetworkMonitor/1.0"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            code = getattr(resp, "status", resp.getcode())
            if 200 <= code < 400:
                return "UP", f"HTTP {code}"
            return "DOWN", f"HTTP {code}"
    except urllib.error.HTTPError as exc:
        return "DOWN", f"HTTP {exc.code} ({exc.reason})"
    except Exception as exc:
        return "DOWN", f"Connection error: {exc}"


async def check_http(url: str, timeout: float = 5.0) -> CheckResult:
    """Check an HTTP/HTTPS URL in a worker thread."""
    started = time.perf_counter()
    status, detail = await asyncio.to_thread(_sync_http_check, url, timeout)
    latency_ms = (time.perf_counter() - started) * 1000.0
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return CheckResult(
        target=url,
        kind="http",
        status=status,
        latency_ms=latency_ms,
        detail=detail,
        checked_at=now,
    )


async def check_tcp(target: str, timeout: float = 5.0) -> CheckResult:
    """Check whether a TCP host:port accepts connections."""
    host, port_str = target.rsplit(":", 1)
    port = int(port_str)
    started = time.perf_counter()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass
        _ = reader
        latency_ms = (time.perf_counter() - started) * 1000.0
        return CheckResult(
            target=target,
            kind="tcp",
            status="UP",
            latency_ms=latency_ms,
            detail=f"TCP port {port} open",
            checked_at=now,
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - started) * 1000.0
        return CheckResult(
            target=target,
            kind="tcp",
            status="DOWN",
            latency_ms=latency_ms,
            detail=f"TCP port {port} failed: {exc}",
            checked_at=now,
        )


async def check_ping(host: str, timeout: float = 5.0) -> CheckResult:
    """Check host reachability via ICMP ping."""
    started = time.perf_counter()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    system = platform.system().lower()
    if system == "windows":
        cmd = ["ping", "-n", "1", "-w", str(int(timeout * 1000)), host]
    else:
        cmd = ["ping", "-c", "1", "-W", str(max(1, int(timeout))), host]

    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(proc.communicate(), timeout=timeout + 2.0)
        latency_ms = (time.perf_counter() - started) * 1000.0
        if proc.returncode == 0:
            return CheckResult(
                target=host,
                kind="ping",
                status="UP",
                latency_ms=latency_ms,
                detail="ICMP reply received",
                checked_at=now,
            )
        return CheckResult(
            target=host,
            kind="ping",
            status="DOWN",
            latency_ms=latency_ms,
            detail=f"Ping failed (exit {proc.returncode})",
            checked_at=now,
        )
    except Exception as exc:
        latency_ms = (time.perf_counter() - started) * 1000.0
        return CheckResult(
            target=host,
            kind="ping",
            status="DOWN",
            latency_ms=latency_ms,
            detail=f"Ping error: {exc}",
            checked_at=now,
        )


async def check_target(target: str, timeout: float = 5.0) -> CheckResult:
    """Dispatch a check based on target syntax (URL, host:port, or host)."""
    kind, normalized = classify_target(target)
    if kind == "http":
        return await check_http(normalized, timeout=timeout)
    if kind == "tcp":
        return await check_tcp(normalized, timeout=timeout)
    return await check_ping(normalized, timeout=timeout)


class MonitorStateStore:
    """Persists last known status per target and detects UP/DOWN transitions."""

    def __init__(self, state_file: str | Path) -> None:
        self.path = Path(state_file)
        self._state: dict[str, dict[str, str]] = self._load()

    def _load(self) -> dict[str, dict[str, str]]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception as exc:
            logger.warning("Could not read monitor state file %s: %s", self.path, exc)
            return {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(self._state, indent=2, sort_keys=True), encoding="utf-8")

    def get_last_status(self, target: str) -> str:
        entry = self._state.get(target)
        return entry["status"] if entry and "status" in entry else "UNKNOWN"

    def record(self, result: CheckResult) -> TransitionKind:
        """Update stored state for result.target and return the transition type."""
        prev = self._state.get(result.target, {}).get("status")
        self._state[result.target] = {
            "status": result.status,
            "detail": result.detail,
            "checked_at": result.checked_at,
        }
        self._save()

        if prev is None:
            return "FIRST_DOWN" if result.status == "DOWN" else "FIRST_UP"
        if prev == "UP" and result.status == "DOWN":
            return "WENT_DOWN"
        if prev == "DOWN" and result.status == "UP":
            return "RECOVERED"
        return "UNCHANGED"


class NetworkMonitor:
    """Runs concurrent checks across configured targets and tracks state changes."""

    def __init__(
        self,
        targets: list[str],
        timeout_seconds: float = 5.0,
        state_file: str | Path = "data/monitor_state.json",
    ) -> None:
        self.targets = [t.strip() for t in targets if t.strip()]
        self.timeout_seconds = timeout_seconds
        self.state = MonitorStateStore(state_file)

    async def check_all(
        self,
        override_targets: list[str] | None = None,
    ) -> list[tuple[CheckResult, TransitionKind]]:
        """Check all targets concurrently and record transitions."""
        active_targets = override_targets if override_targets else self.targets
        if not active_targets:
            return []

        results = await asyncio.gather(
            *(check_target(target, timeout=self.timeout_seconds) for target in active_targets)
        )
        return [(res, self.state.record(res)) for res in results]

    def format_summary(
        self,
        checks: list[tuple[CheckResult, TransitionKind]],
        only_changes: bool = False,
    ) -> str:
        """Format check results for Telegram. Returns empty string if only_changes and nothing changed."""
        if not checks:
            return "No monitor targets configured. Set MONITOR_TARGETS in .env or pass a target."

        if only_changes:
            notable = [
                (res, trans)
                for res, trans in checks
                if trans in {"WENT_DOWN", "RECOVERED", "FIRST_DOWN"}
            ]
            if not notable:
                return ""
            lines = ["Network Monitor Alert (Status Changed):"]
            lines.extend(res.format_line(trans) for res, trans in notable)
            return "\n".join(lines)

        up_count = sum(1 for res, _ in checks if res.status == "UP")
        lines = [f"Network Monitor Report ({up_count}/{len(checks)} UP):"]
        lines.extend(res.format_line(trans) for res, trans in checks)
        return "\n".join(lines)
