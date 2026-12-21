"""Deterministic read-only Shadow Mode portfolio & market monitor (zero LLM tokens)."""

from .bot import (
    BOT_COMMANDS,
    handle_bot_command,
    main_menu_keyboard,
    poll_telegram_commands_once,
    poll_telegram_until,
    register_bot_commands,
)
from .notify import (
    format_telegram_message,
    format_telegram_messages,
    fragment_slug,
    marketplace_links,
    send_telegram_alert,
    telegram_configured,
)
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
    "BOT_COMMANDS",
    "DEFAULT_EVENTS_PATH",
    "DEFAULT_STATE_PATH",
    "MonitorConfig",
    "MonitorEvent",
    "append_events",
    "format_report",
    "format_telegram_message",
    "format_telegram_messages",
    "fragment_slug",
    "handle_bot_command",
    "main_menu_keyboard",
    "marketplace_links",
    "poll_telegram_commands_once",
    "poll_telegram_until",
    "register_bot_commands",
    "run_watch_cycle",
    "send_telegram_alert",
    "telegram_configured",
]
