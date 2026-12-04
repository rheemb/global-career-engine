"""Phase 14 tests for the scheduled-ETL seam.

Hermetic: temp SQLite, a fake loader, an injected clock, and a fake worker. No
live scrape, no CLI subprocess, no OS schedule registration. Verifies the
watcher only *enqueues* work and stays disabled by default.
"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from db.workflow_store import WorkflowStore
from workflow.cron_watcher import AutonomousConfig, CronWatcher, WatcherSettings

FIXED = "2026-09-27T08:00:05+00:00"


class _FakeWorker:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def enqueue_watched_start(self, workflow, *, job_revision_id=""):
        self.calls.append({"workflow_id": workflow.workflow_id, "job_revision_id": job_revision_id})
        return SimpleNamespace(command_id=f"cmd-{len(self.calls)}", workflow_id=workflow.workflow_id)


def _row(title: str = "Data Engineer") -> dict:
    return {"company_name": "Acme", "job_title": title, "apply_url": "https://acme.example/jobs/1", "relevance_score": 0.9, "job_description": "python sql"}


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.export = Path(self._tmp.name) / "export.json"
        self.export.write_text("[]", encoding="utf-8")

    def _config(self, *, enabled: bool) -> AutonomousConfig:
        return AutonomousConfig(
            watcher=WatcherSettings(enabled=enabled, schedule="08:00", timezone="UTC", source="mini_google", source_path=str(self.export), target_country="US", min_score=0.1)
        )

    def _watcher(self, *, enabled: bool, worker, rows) -> CronWatcher:
        return CronWatcher(
            self.store,
            config=self._config(enabled=enabled),
            worker=worker,
            clock=lambda: FIXED,
            stat=lambda p: SimpleNamespace(st_size=128, st_mtime_ns=1),
            reader=lambda p: b'[{"company_name":"Acme"}]',
            loader=lambda p: list(rows),
        )


class SchedulingTests(_Base):
    def test_disabled_by_default_enqueues_nothing(self) -> None:
        worker = _FakeWorker()
        result = self._watcher(enabled=False, worker=worker, rows=[_row()]).run_once()
        self.assertNotEqual(result.status, "imported")
        self.assertEqual(worker.calls, [])
        self.assertEqual(self.store.list_commands(), [])

    def test_enabled_tick_imports_and_enqueues_one_watched_start(self) -> None:
        worker = _FakeWorker()
        watcher = self._watcher(enabled=True, worker=worker, rows=[_row()])
        result = watcher.run_once()
        self.assertEqual(result.status, "imported")
        self.assertEqual(len(worker.calls), 1)
        # Exactly one watched start is enqueued; the watcher never executes it.
        self.assertEqual(len(result.command_ids), 1)

    def test_replay_is_idempotent(self) -> None:
        worker = _FakeWorker()
        watcher = self._watcher(enabled=True, worker=worker, rows=[_row()])
        watcher.run_once()
        self.assertEqual(len(worker.calls), 1)
        # A forced re-run over the same unchanged snapshot does not re-enqueue.
        watcher.run_once(force=True)
        self.assertEqual(len(worker.calls), 1)

    def test_uses_injected_loader_not_a_cli(self) -> None:
        seen: list[object] = []

        def loader(path):
            seen.append(path)
            return [_row()]

        worker = _FakeWorker()
        watcher = CronWatcher(
            self.store,
            config=self._config(enabled=True),
            worker=worker,
            clock=lambda: FIXED,
            stat=lambda p: SimpleNamespace(st_size=128, st_mtime_ns=1),
            reader=lambda p: b'[{"company_name":"Acme"}]',
            loader=loader,
        )
        watcher.run_once()
        self.assertEqual(len(seen), 1)


if __name__ == "__main__":
    unittest.main()
