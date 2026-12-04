"""Phase 6 tests for the SQLite migration runner and WAL settings.

Port of layoff-pilot/tests/test_db_migrate.py with imports retargeted and the
schema assertions narrowed to the single migration staged this phase (001).
Hermetic: temporary databases only. No network, no LLM, no server.
"""

from __future__ import annotations

import tempfile
import unittest
import os
from pathlib import Path
from unittest.mock import patch

from db import sqlite_manager as db_util
from db.migrate import (
    SCHEMA_MIGRATIONS_TABLE,
    discover_migrations,
    run_migrations,
)
from db.workflow_store import WorkflowStore


class MigrationRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "state.sqlite"

    def test_discover_is_alphabetical_and_starts_at_001(self) -> None:
        migrations = discover_migrations()
        self.assertGreaterEqual(len(migrations), 1)
        names = [m.name for m in migrations]
        self.assertEqual(names, sorted(names))
        self.assertEqual(migrations[0].name, "001_workflow.sql")

    def test_applies_all_then_is_idempotent(self) -> None:
        first = run_migrations(self.db_path)
        self.assertIn(1, first.applied)
        self.assertIn(2, first.applied)
        self.assertIn(3, first.applied)
        self.assertEqual(first.schema_version, 31)

        conn = db_util.connect_sqlite(self.db_path)
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn(SCHEMA_MIGRATIONS_TABLE, tables)
            self.assertIn("workflow_commands", tables)
            self.assertIn("jobs", tables)
            self.assertIn("etl_publications", tables)
            self.assertIn("approvals", tables)
            self.assertIn("execution_grants", tables)
            self.assertIn("telegram_inbox", tables)
            self.assertIn("answer_vault", tables)
        finally:
            conn.close()

        second = run_migrations(self.db_path)
        self.assertEqual(second.applied, ())
        self.assertEqual(second.schema_version, 31)

    def test_wal_and_busy_timeout_are_set(self) -> None:
        run_migrations(self.db_path)
        conn = db_util.connect_sqlite(self.db_path)
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], db_util.DEFAULT_BUSY_TIMEOUT_MS)
        finally:
            conn.close()

    def test_workflow_store_uses_shared_runner(self) -> None:
        store = WorkflowStore(self.db_path)
        self.assertEqual(store.schema_version(), 31)
        result = run_migrations(self.db_path)
        self.assertEqual(result.applied, ())

    def test_db_init_uses_configured_operational_paths(self) -> None:
        from src.db.__main__ import init

        state_path = Path(self._tmp.name) / "operational" / "state.sqlite"
        analytics_path = Path(self._tmp.name) / "operational" / "analytics.duckdb"
        with patch.dict(os.environ, {
            "GCE_STATE_DB_PATH": str(state_path),
            "GCE_ANALYTICS_DB_PATH": str(analytics_path),
        }):
            self.assertEqual(init(), 0)
        self.assertTrue(state_path.exists())
        self.assertTrue(analytics_path.exists())


if __name__ == "__main__":
    unittest.main()
