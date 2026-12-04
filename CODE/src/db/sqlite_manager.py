"""Shared SQLite connection factory (infrastructure plumbing).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/db.py``.

Every SQLite connection opened by the application must use WAL journaling and a
bounded busy timeout so the transactional domain store and the LangGraph
checkpointer can write concurrently (notably during the 08:00 cron fan-out).

This module is the single place those PRAGMAs are applied. It depends only on
the standard library ``sqlite3`` and never imports any business module, so it is
safe to import from migrations, domain stores, and read-only inspectors alike.
"""

from __future__ import annotations

import contextlib
import sqlite3
from pathlib import Path
from typing import Any

# Requested infrastructure value. Bounds lock contention without freezing a
# worker indefinitely on a stuck writer.
DEFAULT_BUSY_TIMEOUT_MS = 5000

_MEMORY_PATHS = {":memory:", ""}


def is_memory_path(path: Any) -> bool:
    return str(path) in _MEMORY_PATHS


def apply_pragmas(
    conn: sqlite3.Connection,
    *,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    foreign_keys: bool = True,
    wal: bool = True,
) -> None:
    """Apply the connection-scoped PRAGMAs (idempotent, never fatal for WAL).

    ``journal_mode`` is persistent on the database file, but it is cheap and
    harmless to set it on every connection. Some SQLite builds/paths (e.g.
    in-memory databases or read-only files) reject WAL; those errors are
    suppressed so a connection is still usable.
    """
    if foreign_keys:
        conn.execute("PRAGMA foreign_keys = ON")
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    if wal:
        with contextlib.suppress(sqlite3.DatabaseError):
            conn.execute("PRAGMA journal_mode = WAL")


def connect_sqlite(
    path: str | Path,
    *,
    row_factory: Any | None = None,
    isolation_level: str | None = "",
    timeout: float = 30.0,
    busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
    foreign_keys: bool = True,
    wal: bool = True,
    check_same_thread: bool = True,
) -> sqlite3.Connection:
    """Open a configured SQLite connection (WAL + busy timeout)."""
    conn = sqlite3.connect(
        path,
        timeout=float(timeout),
        isolation_level=isolation_level,
        check_same_thread=check_same_thread,
    )
    if row_factory is not None:
        conn.row_factory = row_factory
    apply_pragmas(conn, busy_timeout_ms=busy_timeout_ms, foreign_keys=foreign_keys, wal=wal)
    return conn


__all__ = [
    "DEFAULT_BUSY_TIMEOUT_MS",
    "is_memory_path",
    "apply_pragmas",
    "connect_sqlite",
]
