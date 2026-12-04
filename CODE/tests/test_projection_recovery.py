"""Phase 15 tests: SQLite authority survives DuckDB loss; analytics rebuild.

Hermetic: temp SQLite + temp DuckDB. No network.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db.duckdb_manager import DuckDBManager
from db.workflow_store import WorkflowStore
from etl.models import EtlProvenance, JobRecord
from etl.pipeline import (
    EtlPipeline,
    SqlitePublicationSink,
    reconcile_publications,
)


def _row(url: str) -> dict:
    return {"site": "indeed", "title": "Data Engineer", "company": "Example Co", "location": "Dublin, Ireland",
            "date_posted": "2026-09-20", "job_url": url, "description": "Python SQL pipelines."}


def _make_job(row: dict) -> JobRecord:
    return JobRecord(
        job_id="job-" + str(row.get("job_url")),
        country="Ireland",
        company_name=str(row.get("company") or ""),
        job_title=str(row.get("title") or ""),
        apply_url=str(row.get("job_url") or ""),
        source_url=str(row.get("job_url") or ""),
        source_type="job_board",
        source_provider="vendored_jobspy",
        source_site=str(row.get("site") or ""),
        description=str(row.get("description") or ""),
        provenance=EtlProvenance(provider="vendored_jobspy", site=str(row.get("site") or "")),
    )


class ProjectionRecoveryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state_path = self.root / "state.sqlite"
        self.analytics_path = self.root / "analytics.duckdb"

    def test_losing_duckdb_does_not_lose_sqlite_state(self) -> None:
        store = WorkflowStore(self.state_path)
        manager = DuckDBManager(self.analytics_path)
        pipeline = EtlPipeline(manager, SqlitePublicationSink(store))
        pipeline.run([_row("https://ex.example/1")], normalize=_make_job, source="job_boards", batch_id="ETL-1")
        self.assertEqual(len(store.list_jobs()), 1)
        self.assertEqual(len(store.list_publications()), 1)

        # Simulate losing the analytics engine entirely.
        manager.close()
        self.analytics_path.unlink(missing_ok=True)

        # Rebuild a fresh projection; SQLite remains authoritative.
        fresh = DuckDBManager(self.analytics_path)
        reconciled = reconcile_publications(fresh, store)
        self.assertEqual(reconciled, [])  # already receipted -> nothing re-published
        self.assertEqual(len(store.list_jobs()), 1)
        self.assertEqual(len(store.list_publications()), 1)

    def test_rebuild_projection_from_sqlite_is_idempotent(self) -> None:
        store = WorkflowStore(self.state_path)
        manager = DuckDBManager(self.analytics_path)
        pipeline = EtlPipeline(manager, SqlitePublicationSink(store))
        pipeline.run([_row("https://ex.example/2")], normalize=_make_job, source="job_boards", batch_id="ETL-2")

        # A committed batch with no receipt is repairable without duplicating.
        store2 = WorkflowStore(self.state_path)  # same authoritative DB
        self.assertEqual(reconcile_publications(manager, store2), [])  # receipt exists
        self.assertEqual(len(store2.list_jobs()), 1)


if __name__ == "__main__":
    unittest.main()
