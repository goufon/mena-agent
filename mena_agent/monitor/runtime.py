"""Daemon operational utilities for Shadow Mode monitor & auto-dispatcher (Wave 3).

- Atomic JSON file writes (`tmp` -> `fsync` -> `os.replace`) so state files never corrupt on crash.
- Non-blocking `fcntl.flock` process lock preventing duplicate `watch_shadow.py` instances.
- Log file rotation (`RotatingFileHandler`) and old transcript retention cleanup.
- Persisted Telegram `bot_offset` so restarts never replay the last slash command.
"""

from __future__ import annotations

import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_LOG_PATH = Path(__file__).resolve().parents[2] / ".cache" / "watch_shadow.log"
DEFAULT_LOCK_PATH = Path(__file__).resolve().parents[2] / ".cache" / "watch_shadow.lock"
DEFAULT_BOT_STATE_PATH = Path(__file__).resolve().parents[2] / ".cache" / "telegram_bot_state.json"


def atomic_write_json(path: Path, payload: Any) -> None:
    """Write JSON atomically using a unique sibling temp file + fsync + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def load_bot_offset(path: Path = DEFAULT_BOT_STATE_PATH) -> int | None:
    """Load persisted Telegram `getUpdates` offset, or None if unavailable."""
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        val = raw.get("bot_offset") if isinstance(raw, dict) else None
        return int(val) if isinstance(val, int) and not isinstance(val, bool) and val > 0 else None
    except (OSError, ValueError):
        return None


def save_bot_offset(offset: int | None, path: Path = DEFAULT_BOT_STATE_PATH) -> None:
    """Persist Telegram `getUpdates` offset atomically."""
    if offset is None or offset <= 0:
        return
    atomic_write_json(path, {"bot_offset": int(offset), "updated_at": int(time.time())})


def prune_old_files(
    directory: Path,
    *,
    max_age_days: int = 14,
    max_files: int = 200,
    now_ts: float | None = None,
) -> int:
    """Delete old log/prompt files in `directory` by age and total count (ignores subdirectories)."""
    if not directory.is_dir():
        return 0
    ts = time.time() if now_ts is None else float(now_ts)
    cutoff = ts - max(1, int(max_age_days)) * 86_400
    files: list[tuple[float, Path]] = []
    for entry in directory.iterdir():
        if not entry.is_file():
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        files.append((mtime, entry))
    files.sort(key=lambda x: x[0], reverse=True)  # newest first
    removed = 0
    for idx, (mtime, p) in enumerate(files):
        if idx >= max_files or mtime < cutoff:
            try:
                p.unlink()
                removed += 1
            except OSError:
                pass
    return removed


class ProcessLockError(RuntimeError):
    """Raised when another instance already holds the daemon lockfile."""


class ProcessLock:
    """Non-blocking exclusive `fcntl.flock` guard preventing duplicate daemon instances."""

    def __init__(self, path: Path = DEFAULT_LOCK_PATH) -> None:
        self.path = Path(path)
        self._fh = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = self.path.open("a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ProcessLockError(f"Уже запущен другой экземпляр ({self.path})") from exc
            fh.seek(0)
            fh.truncate()
            fh.write(f"{os.getpid()}\n")
            fh.flush()
        except Exception:
            try:
                fh.close()
            except OSError:
                pass
            raise
        self._fh = fh

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def configure_daemon_logging(
    log_path: Path | None = DEFAULT_LOG_PATH,
    *,
    level: int = logging.INFO,
) -> logging.Logger:
    """Configure structured rotating logging for `watch_shadow.py` without duplicate handlers."""
    logger = logging.getLogger("mena_agent.monitor")
    logger.setLevel(level)
    if logger.handlers:
        return logger
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    stream_h = logging.StreamHandler()
    stream_h.setFormatter(fmt)
    logger.addHandler(stream_h)
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_h = RotatingFileHandler(log_path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        file_h.setFormatter(fmt)
        logger.addHandler(file_h)
    logger.propagate = False
    return logger
