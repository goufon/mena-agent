"""Deterministic read-only Shadow Mode portfolio & market monitor (zero LLM tokens)."""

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
    "run_watch_cycle",
]
