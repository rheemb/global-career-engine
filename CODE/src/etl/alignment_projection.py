"""Rebuildable alignment analytics projection (Phase 11).

The authoritative alignment reports live in SQLite (Phase 11 migration 006).
DuckDB holds a **rebuildable projection** for analytics: it can be dropped and
rebuilt from the durable reports at any time, and losing it never loses an
approval or execution decision.

Idempotent by ``report_id``; a replay overwrites the projected rows. No network,
no model.
"""

from __future__ import annotations

import json
from typing import Any, Iterable

from src.db.duckdb_manager import DuckDBManager


def _report_payload(report: Any) -> dict[str, Any]:
    if hasattr(report, "model_dump"):
        return report.model_dump(mode="json")
    return dict(report)


class AlignmentProjection:
    def __init__(self, manager: DuckDBManager) -> None:
        self.manager = manager
        self.manager.initialize()

    def record(self, report: Any, *, workflow_id: str = "", projected_at: str = "") -> str:
        payload = _report_payload(report)
        report_id = str(payload.get("report_id") or "")
        if not report_id:
            raise ValueError("alignment report requires a report_id")
        components = list(payload.get("components") or [])
        with self.manager.transaction() as conn:
            conn.execute("DELETE FROM alignment_reports WHERE report_id = ?", [report_id])
            conn.execute("DELETE FROM alignment_components WHERE report_id = ?", [report_id])
            conn.execute(
                "INSERT INTO alignment_reports (report_id, workflow_id, job_revision_id, jd_hash, evidence_version, "
                "scorer_version, aggregate_score, original_score, tailored_score, not_evaluable, payload_json, projected_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    report_id,
                    workflow_id or str(payload.get("workflow_id") or ""),
                    str(payload.get("job_revision_id") or ""),
                    str(payload.get("jd_hash") or ""),
                    str(payload.get("evidence_version") or ""),
                    str(payload.get("scorer_version") or ""),
                    payload.get("aggregate_score"),
                    payload.get("original_score"),
                    payload.get("tailored_score"),
                    bool(payload.get("not_evaluable")),
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    projected_at,
                ],
            )
            if components:
                conn.executemany(
                    "INSERT INTO alignment_components (report_id, name, applicable, numerator, denominator, weight, score, citations_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (
                            report_id,
                            str(component.get("name") or ""),
                            bool(component.get("applicable", True)),
                            float(component.get("numerator") or 0),
                            float(component.get("denominator") or 0),
                            float(component.get("weight") or 0),
                            component.get("score"),
                            json.dumps(list(component.get("citations") or [])),
                        )
                        for component in components
                    ],
                )
        return report_id

    def rebuild(self, reports: Iterable[Any]) -> int:
        """Drop and rebuild the projection from the authoritative reports."""
        with self.manager.transaction() as conn:
            conn.execute("DELETE FROM alignment_reports")
            conn.execute("DELETE FROM alignment_components")
        count = 0
        for report in reports:
            self.record(report)
            count += 1
        return count

    def get(self, report_id: str) -> dict[str, Any] | None:
        rows = self.manager.query("SELECT payload_json FROM alignment_reports WHERE report_id = ?", [report_id])
        if not rows or not rows[0][0]:
            return None
        return json.loads(rows[0][0])

    def count(self) -> int:
        return int(self.manager.scalar("SELECT count(*) FROM alignment_reports") or 0)

    def components(self, report_id: str) -> list[dict[str, Any]]:
        with self.manager._lock:  # noqa: SLF001 - read-only helper
            cur = self.manager.connect().execute(
                "SELECT name, applicable, numerator, denominator, weight, score, citations_json "
                "FROM alignment_components WHERE report_id = ? ORDER BY name",
                [report_id],
            )
            columns = [d[0] for d in cur.description]
            return [dict(zip(columns, row)) for row in cur.fetchall()]


__all__ = ["AlignmentProjection"]
