"""Deterministic read-only Shadow Mode portfolio & market monitor (zero LLM tokens)."""

from .notify import format_telegram_message, format_telegram_messages, send_telegram_alert, telegram_configured
from .watcher import (
    DEFAULT_EVENTS_PATH,
    DEFAULT_STATE_PATH,
    MonitorConfig,
    MonitorEvent,
    append_events,
    format_report,
    run_watch_cycle,
)

__all__ = [
    "DEFAULT_EVENTS_PATH",
    "DEFAULT_STATE_PATH",
    "MonitorConfig",
    "MonitorEvent",
    "append_events",
    "format_report",
    "format_telegram_message",
    "format_telegram_messages",
    "run_watch_cycle",
    "send_telegram_alert",
    "telegram_configured",
]
