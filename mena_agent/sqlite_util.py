"""Production SQLite WAL helpers shared by `GiftStore` and `PaperJournal`.

Applies recommended single-node production PRAGMAs on every connection:
- `isolation_level=None` (autocommit) + explicit `BEGIN IMMEDIATE` via `write_tx()` so
  concurrent writers (`watch_shadow.py` + `mena_agent.mcp`) queue cleanly on `busy_timeout`
  instead of hitting immediate DEFERRED->RESERVED upgrade deadlocks (`SQLITE_BUSY`);
- nested `write_tx()` uses SQLite `SAVEPOINT` so inner exceptions roll back cleanly;
- `read_tx()` opens a consistent read-only snapshot (`BEGIN`...`COMMIT`) for multi-query reports;
- `PRAGMA busy_timeout = 30000`, `PRAGMA foreign_keys = ON`, `PRAGMA synchronous = NORMAL`;
- conditional `PRAGMA journal_mode = WAL` (only issues the write lock when not already WAL).
"""

from __future__ import annotations

import itertools
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_BUSY_TIMEOUT_MS = 30_000
_SP_COUNTER = itertools.count(1)


def open_sqlite(
    path: Path | str,
    *,
    row_factory=None,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
) -> sqlite3.Connection:
    """Open a SQLite connection tuned for safe concurrent WAL access."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    timeout_s = max(1.0, busy_timeout_ms / 1000.0)
    conn = sqlite3.connect(
        p,
        timeout=timeout_s,
        check_same_thread=False,
        isolation_level=None,
    )
    if row_factory is not None:
        conn.row_factory = row_factory
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    cur_mode = conn.execute("PRAGMA journal_mode").fetchone()
    if not cur_mode or str(cur_mode[0]).lower() != "wal":
        conn.execute("PRAGMA journal_mode = WAL")
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Acquire an immediate write transaction (`BEGIN IMMEDIATE`), or a `SAVEPOINT` if nested."""
    if conn.in_transaction:
        sp = f"mena_sp_{next(_SP_COUNTER)}"
        conn.execute(f"SAVEPOINT {sp}")
        try:
            yield conn
        except BaseException:
            if conn.in_transaction:
                conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                conn.execute(f"RELEASE SAVEPOINT {sp}")
            raise
        else:
            if conn.in_transaction:
                conn.execute(f"RELEASE SAVEPOINT {sp}")
        return

    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")


@contextmanager
def read_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Open a consistent read snapshot (`BEGIN`...`COMMIT`) for multi-query reads under WAL."""
    if conn.in_transaction:
        yield conn
        return
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")


def get_user_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def set_user_version(conn: sqlite3.Connection, version: int) -> None:
    conn.execute(f"PRAGMA user_version = {int(version)}")


def wal_checkpoint(conn: sqlite3.Connection, mode: str = "PASSIVE") -> tuple[int, int, int] | None:
    """Run a non-blocking WAL checkpoint (`PASSIVE` by default) to keep `-wal` file size bounded."""
    m = mode.upper()
    if m not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
        raise ValueError(f"unsupported WAL checkpoint mode: {mode!r}")
    row = conn.execute(f"PRAGMA wal_checkpoint({m})").fetchone()
    if row is None:
        return None
    return (int(row[0]), int(row[1]), int(row[2]))
