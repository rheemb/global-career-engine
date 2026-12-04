"""DuckDB analytics manager (Phase 2).

Owns the DuckDB connection used for ETL batches and rebuildable analytics. One
manager is intended to be the single writer for a database file; a re-entrant
lock serializes transaction entry inside a process, and the documentation below
records the single-writer rule for callers. SQLite (Phase 6) is authoritative for
workflow state; DuckDB can always be rebuilt from raw batch manifests.

No connection is opened at import time.
"""

from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import duckdb

SCHEMA_VERSION = 1

_MEMORY_PATHS = {":memory:"}

_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS etl_batches (
        batch_id TEXT PRIMARY KEY,
        source TEXT NOT NULL,
        provider TEXT NOT NULL DEFAULT '',
        query TEXT NOT NULL DEFAULT '',
        captured_at TEXT NOT NULL,
        raw_count INTEGER NOT NULL DEFAULT 0,
        clean_count INTEGER NOT NULL DEFAULT 0,
        invalid_count INTEGER NOT NULL DEFAULT 0,
        duplicate_count INTEGER NOT NULL DEFAULT 0,
        raw_hash TEXT NOT NULL DEFAULT '',
        normalized_hash TEXT NOT NULL DEFAULT '',
        committed BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS raw_jobs (
        batch_id TEXT NOT NULL,
        row_index INTEGER NOT NULL,
        source TEXT NOT NULL DEFAULT '',
        provider TEXT NOT NULL DEFAULT '',
        site TEXT NOT NULL DEFAULT '',
        query TEXT NOT NULL DEFAULT '',
        raw_hash TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL,
        captured_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS clean_jobs (
        batch_id TEXT NOT NULL,
        job_id TEXT NOT NULL,
        country TEXT NOT NULL DEFAULT '',
        company_name TEXT NOT NULL DEFAULT '',
        job_title TEXT NOT NULL DEFAULT '',
        apply_url TEXT NOT NULL DEFAULT '',
        source_type TEXT NOT NULL DEFAULT '',
        source_provider TEXT NOT NULL DEFAULT '',
        source_site TEXT NOT NULL DEFAULT '',
        posting_date TEXT NOT NULL DEFAULT '',
        freshness TEXT NOT NULL DEFAULT 'unknown',
        role_keyword TEXT NOT NULL DEFAULT '',
        description TEXT NOT NULL DEFAULT '',
        total_score DOUBLE NOT NULL DEFAULT 0,
        priority TEXT NOT NULL DEFAULT 'low',
        raw_hash TEXT NOT NULL DEFAULT '',
        normalized_hash TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_observations (
        batch_id TEXT NOT NULL,
        job_id TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        signal_phrases_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alignment_reports (
        report_id TEXT PRIMARY KEY,
        workflow_id TEXT NOT NULL DEFAULT '',
        job_revision_id TEXT NOT NULL DEFAULT '',
        jd_hash TEXT NOT NULL DEFAULT '',
        evidence_version TEXT NOT NULL DEFAULT '',
        scorer_version TEXT NOT NULL DEFAULT '',
        aggregate_score DOUBLE,
        original_score DOUBLE,
        tailored_score DOUBLE,
        not_evaluable BOOLEAN NOT NULL DEFAULT FALSE,
        payload_json TEXT NOT NULL,
        projected_at TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alignment_components (
        report_id TEXT NOT NULL,
        name TEXT NOT NULL,
        applicable BOOLEAN NOT NULL DEFAULT TRUE,
        numerator DOUBLE NOT NULL DEFAULT 0,
        denominator DOUBLE NOT NULL DEFAULT 0,
        weight DOUBLE NOT NULL DEFAULT 0,
        score DOUBLE,
        citations_json TEXT NOT NULL DEFAULT '[]'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS jd_extractions (
        extraction_id TEXT PRIMARY KEY,
        original_url TEXT NOT NULL DEFAULT '',
        resolved_url TEXT NOT NULL DEFAULT '',
        ats TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT '',
        method TEXT NOT NULL DEFAULT '',
        source_hash TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL DEFAULT '',
        text_length INTEGER NOT NULL DEFAULT 0,
        diagnostics_count INTEGER NOT NULL DEFAULT 0,
        retryable BOOLEAN NOT NULL DEFAULT FALSE,
        raw_artifact_ref TEXT NOT NULL DEFAULT '',
        captured_at TEXT NOT NULL DEFAULT ''
    )
    """,
)


class DuckDBManager:
    """Thin, single-writer DuckDB connection owner for the ``db/`` layer."""

    def __init__(self, path: str | Path, *, read_only: bool = False) -> None:
        self.path = Path(path)
        self.read_only = bool(read_only)
        self._conn: duckdb.DuckDBPyConnection | None = None
        self._lock = threading.RLock()

    @property
    def is_memory(self) -> bool:
        return str(self.path) in _MEMORY_PATHS

    def connect(self) -> duckdb.DuckDBPyConnection:
        if self._conn is None:
            if not self.is_memory:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = duckdb.connect(str(self.path), read_only=self.read_only)
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def __enter__(self) -> "DuckDBManager":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def initialize(self) -> None:
        """Create the Phase 2 schema if it does not exist."""
        with self._lock:
            conn = self.connect()
            for statement in _DDL:
                conn.execute(statement)

    @contextmanager
    def transaction(self) -> Iterator[duckdb.DuckDBPyConnection]:
        """Run statements in one DuckDB transaction (BEGIN/COMMIT/ROLLBACK)."""
        with self._lock:
            conn = self.connect()
            conn.execute("BEGIN TRANSACTION")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def query(self, sql: str, params: list[Any] | None = None) -> list[tuple]:
        with self._lock:
            return self.connect().execute(sql, params or []).fetchall()

    def scalar(self, sql: str, params: list[Any] | None = None) -> Any:
        rows = self.query(sql, params)
        return rows[0][0] if rows else None

    def list_batches(self) -> list[dict[str, Any]]:
        with self._lock:
            cur = self.connect().execute(
                "SELECT batch_id, source, provider, query, captured_at, raw_count, clean_count, "
                "invalid_count, duplicate_count, raw_hash, normalized_hash, committed "
                "FROM etl_batches ORDER BY captured_at, batch_id"
            )
            columns = [desc[0] for desc in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]

    # --- Phase 6 two-database seam -----------------------------------------

    def batch_is_committed(self, batch_id: str) -> bool:
        """True when a committed batch manifest exists for ``batch_id``."""
        return bool(self.scalar("SELECT committed FROM etl_batches WHERE batch_id = ?", [batch_id]))

    def list_committed_batches(self) -> list[dict[str, Any]]:
        """Committed batch manifests (for reconciliation against SQLite receipts)."""
        with self._lock:
            cur = self.connect().execute(
                "SELECT batch_id, source, provider, query, captured_at, raw_count, clean_count, "
                "invalid_count, duplicate_count, raw_hash, normalized_hash FROM etl_batches "
                "WHERE committed = TRUE ORDER BY captured_at, batch_id"
            )
            columns = [desc[0] for desc in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]

    def clean_records(self, batch_id: str) -> list[dict[str, Any]]:
        """Return the clean job payloads for a batch (used by reconciliation)."""
        with self._lock:
            rows = self.connect().execute(
                "SELECT payload_json FROM clean_jobs WHERE batch_id = ? ORDER BY rowid", [batch_id]
            ).fetchall()
        return [json.loads(row[0]) for row in rows]


__all__ = ["SCHEMA_VERSION", "DuckDBManager"]
