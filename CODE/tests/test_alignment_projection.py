"""Phase 11 tests for the rebuildable alignment analytics projection.

Hermetic: temporary DuckDB only. Verifies idempotency, rebuild, and that the
projection is derived from (and disposable relative to) the authoritative report.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from db.duckdb_manager import DuckDBManager
from etl.alignment_projection import AlignmentProjection
from workflow.domain import AlignmentComponent, ResumeJDAlignmentReport


def _report(report_id: str = "align-1", **overrides) -> ResumeJDAlignmentReport:
    data = {
        "report_id": report_id,
        "job_revision_id": "rev-1",
        "jd_hash": "sha256:jd",
        "evidence_version": "evidence/v1",
        "components": [
            AlignmentComponent(name="required_keyword_coverage", numerator=4, denominator=5, weight=0.3, score=0.8, citations=["REQ-001"]),
            AlignmentComponent(name="preferred_keyword_coverage", numerator=1, denominator=4, weight=0.1, score=0.25),
        ],
        "original_score": 40.0,
        "tailored_score": 72.0,
        "aggregate_score": 72.0,
    }
    data.update(overrides)
    return ResumeJDAlignmentReport(**data)


class ProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.manager = DuckDBManager(Path(self._tmp.name) / "analytics.duckdb")
        self.projection = AlignmentProjection(self.manager)

    def test_record_and_get(self) -> None:
        self.projection.record(_report(), workflow_id="wf-1")
        self.assertEqual(self.projection.count(), 1)
        stored = self.projection.get("align-1")
        self.assertEqual(stored["aggregate_score"], 72.0)
        self.assertEqual(stored["job_revision_id"], "rev-1")

    def test_record_is_idempotent(self) -> None:
        self.projection.record(_report())
        self.projection.record(_report())
        self.assertEqual(self.projection.count(), 1)
        self.assertEqual(len(self.projection.components("align-1")), 2)

    def test_rebuild_drops_and_reprojects(self) -> None:
        self.projection.record(_report("align-1"))
        self.projection.record(_report("align-2"))
        self.assertEqual(self.projection.count(), 2)
        # A transparent rebuild from the authoritative reports.
        self.assertEqual(self.projection.rebuild([_report("align-3")]), 1)
        self.assertEqual(self.projection.count(), 1)
        self.assertIsNone(self.projection.get("align-1"))
        self.assertIsNotNone(self.projection.get("align-3"))

    def test_not_evaluable_is_preserved(self) -> None:
        self.projection.record(_report("align-na", not_evaluable=True, aggregate_score=None, original_score=None, tailored_score=None))
        stored = self.projection.get("align-na")
        self.assertTrue(stored["not_evaluable"])
        self.assertIsNone(stored["aggregate_score"])


if __name__ == "__main__":
    unittest.main()
