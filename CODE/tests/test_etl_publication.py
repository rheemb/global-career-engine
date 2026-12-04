"""Phase 6 tests for the SQLite<->DuckDB publication seam.

Hermetic: temporary DuckDB + SQLite, injected clock, fake normalizer. Verifies
idempotent publication receipts and explicit reconciliation (no distributed
transaction). No network, no providers.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from db.duckdb_manager import DuckDBManager
from db.workflow_store import WorkflowStore
from etl.models import EtlProvenance, JobRecord
from etl.pipeline import (
    EtlPipeline,
    InMemoryPublicationSink,
    SqlitePublicationSink,
    reconcile_publications,
)

FIXED = datetime(2026, 9, 27, 8, 0, 0, tzinfo=timezone.utc)


def _row(title: str, url: str, site: str = "indeed") -> dict:
    return {
        "site": site,
        "title": title,
        "company": "Example Co",
        "location": "Dublin, Ireland",
        "date_posted": "2026-09-20",
        "job_url": url,
        "description": "Python SQL pipelines.",
    }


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


class _FailingSink:
    """Simulates SQLite being unavailable at publish time."""

    def publish(self, manifest, records) -> None:
        raise RuntimeError("sqlite unavailable")


class PublicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.manager = DuckDBManager(root / "analytics.duckdb")
        self.store = WorkflowStore(root / "state.sqlite")

    def _pipeline(self, sink) -> EtlPipeline:
        return EtlPipeline(self.manager, sink, clock=lambda: FIXED)

    def test_commit_then_publish_creates_receipt_and_jobs(self) -> None:
        pipeline = self._pipeline(SqlitePublicationSink(self.store))
        manifest = pipeline.run(
            [_row("Data Engineer", "https://ex.example/1")],
            normalize=_make_job,
            source="job_boards",
            batch_id="ETL-1",
            provider="vendored_jobspy",
            query="data engineer",
        )

        self.assertTrue(manifest.committed)
        self.assertTrue(self.store.has_publication("ETL-1"))
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(len(self.store.list_publications()), 1)
        self.assertEqual(self.store.list_publications()[0]["batch_id"], "ETL-1")

    def test_republish_is_idempotent(self) -> None:
        pipeline = self._pipeline(SqlitePublicationSink(self.store))
        rows = [_row("Data Engineer", "https://ex.example/1")]
        pipeline.run(rows, normalize=_make_job, source="job_boards", batch_id="ETL-1")
        # Replay the same committed batch: the receipt makes it a no-op.
        pipeline.run(rows, normalize=_make_job, source="job_boards", batch_id="ETL-1")

        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(len(self.store.list_publications()), 1)
        self.assertEqual(len(self.store.list_events()), 1)

    def test_unpublished_committed_batch_is_reconciled(self) -> None:
        # A commit that was never published (e.g. SQLite was down) stays in DuckDB.
        pipeline = self._pipeline(InMemoryPublicationSink())
        pipeline.run([_row("Analytics Engineer", "https://ex.example/2")], normalize=_make_job, source="job_boards", batch_id="ETL-2")

        self.assertTrue(self.manager.batch_is_committed("ETL-2"))
        self.assertFalse(self.store.has_publication("ETL-2"))

        reconciled = reconcile_publications(self.manager, self.store)
        self.assertEqual(reconciled, ["ETL-2"])
        self.assertTrue(self.store.has_publication("ETL-2"))
        self.assertEqual(len(self.store.list_jobs()), 1)

        # Re-running reconciliation is a no-op (receipts are idempotent).
        self.assertEqual(reconcile_publications(self.manager, self.store), [])

    def test_failed_publish_leaves_batch_reconcilable(self) -> None:
        pipeline = self._pipeline(_FailingSink())
        with self.assertRaises(RuntimeError):
            pipeline.run([_row("Data Engineer", "https://ex.example/3")], normalize=_make_job, source="job_boards", batch_id="ETL-3")

        # The DuckDB batch committed; only the SQLite receipt is missing.
        self.assertTrue(self.manager.batch_is_committed("ETL-3"))
        self.assertFalse(self.store.has_publication("ETL-3"))

        reconciled = reconcile_publications(self.manager, self.store)
        self.assertEqual(reconciled, ["ETL-3"])
        self.assertTrue(self.store.has_publication("ETL-3"))
        self.assertEqual(len(self.store.list_jobs()), 1)

    def test_publication_receipt_is_bound_to_the_batch(self) -> None:
        pipeline = self._pipeline(SqlitePublicationSink(self.store))
        pipeline.run([_row("Data Engineer", "https://ex.example/4")], normalize=_make_job, source="job_boards", batch_id="ETL-4", query="q4")
        receipt = self.store.list_publications()[0]
        self.assertEqual(receipt["batch_id"], "ETL-4")
        self.assertEqual(receipt["source"], "job_boards")
        self.assertEqual(receipt["record_count"], 1)


if __name__ == "__main__":
    unittest.main()
