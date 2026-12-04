"""Operational diagnostics (Phase 15).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/doctor.py``. The
legacy path/file checks are dropped; this reports the durable store's schema, the
LLM configuration (never leaking secrets), and a recovery snapshot. Creating the
store is opt-in at call time (never at import).
"""

from __future__ import annotations

from typing import Any

import src.paths as paths
def doctor_report(*, store: Any = None) -> dict[str, Any]:
    report: dict[str, Any] = {"ok": True, "product": "global-career-engine", "db": {}, "migrations": []}

    try:
        from src.agents.llm import llm_status

        report["llm"] = llm_status()
    except Exception as exc:  # noqa: BLE001
        report["llm"] = {"enabled": False, "reason": f"unavailable: {exc}"}

    try:
        from src.db.workflow_store import WorkflowStore

        active = store if store is not None else WorkflowStore(paths.workflow_db_path())
        report["db"] = {
            "path": str(getattr(active, "db_path", "")),
            "schema_version": active.schema_version(),
            "tables": sorted(active.table_names()),
        }
        report["migrations"] = active.applied_migrations()
        try:
            from src.workflow.recovery import inspect

            report["recovery"] = inspect(active)
        except Exception:  # noqa: BLE001 - recovery is best-effort diagnostics
            report["recovery"] = {}
    except Exception as exc:  # noqa: BLE001
        report["ok"] = False
        report["error"] = str(exc)

    return report


__all__ = ["doctor_report"]
