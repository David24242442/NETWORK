"""Configuration loader for the Telegram Automation Bot."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import time, timezone
from typing import Optional

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover

    def load_dotenv(*_args, **_kwargs) -> bool:
        return False


def _parse_int_set(raw: str) -> set[int]:
    """Parse a comma-separated string of integer chat IDs."""
    result: set[int] = set()
    for item in raw.split(","):
        cleaned = item.strip()
        if cleaned:
            result.add(int(cleaned))
    return result


def _parse_username_set(raw: str) -> set[str]:
    """Parse a comma-separated list of Telegram usernames (with or without leading @)."""
    result: set[str] = set()
    for item in raw.split(","):
        cleaned = item.strip().lstrip("@").lower()
        if cleaned:
            result.add(cleaned)
    return result


def _parse_str_list(raw: str, lowercase: bool = True) -> list[str]:
    """Parse a comma-separated list of non-empty strings."""
    items = [item.strip() for item in raw.split(",") if item.strip()]
    return [item.lower() for item in items] if lowercase else items


def _parse_optional_int(raw: str) -> Optional[int]:
    cleaned = raw.strip()
    return int(cleaned) if cleaned else None


def _parse_daily_time(raw: str) -> Optional[time]:
    cleaned = raw.strip()
    if not cleaned:
        return None
    parts = cleaned.split(":")
    if len(parts) != 2:
        raise ValueError(f"SCHEDULE_DAILY_UTC must be in HH:MM format, got: {raw!r}")
    hour, minute = int(parts[0]), int(parts[1])
    return time(hour=hour, minute=minute, tzinfo=timezone.utc)


def _parse_bool(raw: str, default: bool = False) -> bool:
    cleaned = raw.strip().lower()
    if not cleaned:
        return default
    return cleaned in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class BotConfig:
    """Typed runtime configuration loaded from environment variables."""

    telegram_bot_token: str
    allowed_chat_ids: set[int] = field(default_factory=set)
    allowed_usernames: set[str] = field(default_factory=set)
    notify_chat_id: Optional[int] = None

    # Laptop workspace tracking (/start, /history, /clear)
    work_sessions_dir: str = "data/work_sessions"
    protected_apps: list[str] = field(default_factory=list)

    # Trigger 1: Keyword triggers
    trigger_keywords: list[str] = field(default_factory=list)

    # Trigger 2: Channel / group post triggers
    watched_channel_ids: set[int] = field(default_factory=set)
    channel_trigger_task: str = "monitor"

    # Trigger 3: Recurring schedule triggers
    schedule_interval_seconds: int = 300
    schedule_daily_utc: Optional[time] = None
    schedule_task: str = "monitor_changes"

    # Trigger 4: External webhook HTTP server
    webhook_enabled: bool = True
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 1234
    webhook_secret: str = ""

    # Network / service monitoring
    monitor_targets: list[str] = field(default_factory=list)
    monitor_timeout_seconds: float = 5.0
    monitor_state_file: str = "data/monitor_state.json"
    monitor_alert_on_unchanged: bool = False

    # Task runner
    task_timeout_seconds: int = 60

    def is_chat_allowed(self, chat_id: int) -> bool:
        """Return True if chat_id is authorized (legacy helper without username)."""
        return self.is_authorized(chat_id=chat_id, username=None)

    def is_authorized(self, chat_id: int, username: str | None = None) -> bool:
        """Return True if the chat_id or Telegram username is allowed to control the bot."""
        if not self.allowed_chat_ids and not self.allowed_usernames:
            return True
        if chat_id in self.allowed_chat_ids:
            return True
        if username:
            normalized = username.strip().lstrip("@").lower()
            if normalized in self.allowed_usernames:
                return True
        return False

    @classmethod
    def from_env(cls, env_file: Optional[str] = None, require_token: bool = True) -> "BotConfig":
        """Load configuration from environment variables (and optional .env file)."""
        load_dotenv(dotenv_path=env_file, override=False)

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        if require_token and not token:
            raise ValueError(
                "TELEGRAM_BOT_TOKEN is not set. Add it to your environment or .env file."
            )

        return cls(
            telegram_bot_token=token,
            allowed_chat_ids=_parse_int_set(os.getenv("ALLOWED_CHAT_IDS", "")),
            allowed_usernames=_parse_username_set(os.getenv("ALLOWED_USERNAMES", "")),
            notify_chat_id=_parse_optional_int(os.getenv("NOTIFY_CHAT_ID", "")),
            work_sessions_dir=(
                os.getenv("WORK_SESSIONS_DIR", "data/work_sessions").strip()
                or "data/work_sessions"
            ),
            protected_apps=_parse_str_list(os.getenv("PROTECTED_APPS", ""), lowercase=True),
            trigger_keywords=_parse_str_list(os.getenv("TRIGGER_KEYWORDS", ""), lowercase=True),
            watched_channel_ids=_parse_int_set(os.getenv("WATCHED_CHANNEL_IDS", "")),
            channel_trigger_task=os.getenv("CHANNEL_TRIGGER_TASK", "monitor").strip() or "monitor",
            schedule_interval_seconds=int(
                os.getenv("SCHEDULE_INTERVAL_SECONDS", "300").strip() or "300"
            ),
            schedule_daily_utc=_parse_daily_time(os.getenv("SCHEDULE_DAILY_UTC", "")),
            schedule_task=os.getenv("SCHEDULE_TASK", "monitor_changes").strip() or "monitor_changes",
            webhook_enabled=_parse_bool(os.getenv("WEBHOOK_ENABLED", "true"), default=True),
            webhook_host=os.getenv("WEBHOOK_HOST", "0.0.0.0").strip() or "0.0.0.0",
            webhook_port=int(os.getenv("WEBHOOK_PORT", "1234").strip() or "1234"),
            webhook_secret=os.getenv("WEBHOOK_SECRET", "").strip(),
            monitor_targets=_parse_str_list(os.getenv("MONITOR_TARGETS", ""), lowercase=False),
            monitor_timeout_seconds=float(
                os.getenv("MONITOR_TIMEOUT_SECONDS", "5").strip() or "5"
            ),
            monitor_state_file=(
                os.getenv("MONITOR_STATE_FILE", "data/monitor_state.json").strip()
                or "data/monitor_state.json"
            ),
            monitor_alert_on_unchanged=_parse_bool(
                os.getenv("MONITOR_ALERT_ON_UNCHANGED", "false"), default=False
            ),
            task_timeout_seconds=int(os.getenv("TASK_TIMEOUT_SECONDS", "60").strip() or "60"),
        )
