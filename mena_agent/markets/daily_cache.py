"""Big exchange lists (STON.fi assets 19.5 MB, DeDust pools 25 MB) are downloaded once a day,
not per question (spec 06, § 3). A failed download falls back to the newest older file."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import date
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[2] / ".cache" / "markets"


def _files(name: str, root: Path) -> list[Path]:
    return sorted(root.glob(f"{name}-????-??-??.json"))


def get(name: str, fetch: Callable[[], bytes], *, today: date | None = None, root: Path | None = None) -> bytes:
    """Today's copy of `name`; downloads it on the first call of the day. Raises if nothing is available.

    One download per name at a time (a lock: parallel questions wait instead of fetching 25 MB each);
    the answer must parse as JSON before it becomes today's file; written through a unique temp file."""
    root = root or ROOT
    day = (today or date.today()).isoformat()
    path = root / f"{name}-{day}.json"
    if path.exists():
        return path.read_bytes()
    with _lock(name):
        if path.exists():  # another thread finished the download while we waited
            return path.read_bytes()
        try:
            data = fetch()
            json.loads(data)  # a truncated or broken answer is a failed download, not today's file
        except Exception:
            older = _files(name, root)
            if older:
                return older[-1].read_bytes()
            raise
        root.mkdir(parents=True, exist_ok=True)
        handle, tmp = tempfile.mkstemp(dir=root, prefix=f".{name}-", suffix=".tmp")
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(tmp, path)
        for old in _files(name, root)[:-2]:  # keep yesterday as the fallback
            old.unlink(missing_ok=True)
        return data


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock(name: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(name, threading.Lock())


def age(name: str, *, today: date | None = None, root: Path | None = None) -> int | None:
    """Days since the newest copy was downloaded; None if there is none."""
    files = _files(name, root or ROOT)
    if not files:
        return None
    newest = date.fromisoformat(files[-1].stem[len(name) + 1:])
    return ((today or date.today()) - newest).days
