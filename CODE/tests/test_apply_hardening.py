"""W16 apply-hardening tests — backup command + session heartbeat/watchdog.

Covers the W16 stage file (plan 11 §4.2 hardening debt that W11–W15 never
scoped):

- ``python -m src.db backup`` core (``run_backup``): online SQLite backup of
  the state + checkpoint DBs into a stamp directory; retention prunes the
  oldest stamps beyond ``--keep``; missing/failed sources are reported, not
  silently swallowed; DuckDB is never touched;
- heartbeat: ``SessionHeartbeat`` emits ``APPLY_SESSION_HEARTBEAT`` rows,
  minute-deduped via the deterministic event id, invisible to the session
  tape and the health projection (which only render APPLY_SESSION_EVENT);
- staleness sweep: a stale ``APPLY_RUNNING`` / ``WAITING_OTP`` session is
  marked ``FAILED — waiting_state_lost`` on the tape and the canonical
  workflow flips ``RUNNING → FAILED`` (and nothing else — a workflow already
  WAITING_APPROVAL is untouched); fresh heartbeats protect the session;
  TAKEOVER, NEEDS_INPUT and APPLY_QUEUED are exempt; the sweep is idempotent.

All hermetic: temp stores, fake clocks, no browser, no network.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from src.db.workflow_store import WorkflowStore
from src.workflow import ui_data
from src.workflow.apply_session import (
    HEARTBEAT_EVENT_TYPE,
    SESSION_FAILED,
    SESSION_NEEDS_INPUT,
    SESSION_QUEUED,
    SESSION_RUNNING,
    SESSION_TAKEOVER,
    SESSION_WAITING_OTP,
    SessionHeartbeat,
    sweep_stale_apply_sessions,
)
from src.workflow.domain import WorkflowStatus


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _workflow(store: WorkflowStore, workflow_id: str, *, status: WorkflowStatus = WorkflowStatus.RUNNING, url: str = "https://jobs.ashbyhq.com/acme/123") -> None:
    from src.workflow.domain import (
        ExecutionMode,
        InitiatorSource,
        JDExtractionContent,
        JDExtractionMethod,
        JDExtractionResult,
        JDExtractionSource,
        JDExtractionStatus,
        TargetCountry,
        WorkflowInitiator,
        WorkflowState,
    )

    workflow = WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="test"),
        job_id="job-1",
        job_revision_id="job-1-1",
        status=status,
        jd=JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            method=JDExtractionMethod.MANUAL,
            source=JDExtractionSource(original_url=url, ats="ashby"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Build pipelines."),
        ),
    )
    store.ensure_case(workflow)


def _seed_state(store: WorkflowStore, workflow_id: str, state: str, *, at: str) -> None:
    store.record_workflow_events(
        workflow_id,
        [{"event_type": "APPLY_SESSION_EVENT", "actor": "APPLY_SESSION", "message": state, "occurred_at": at}],
    )


def _seed_heartbeat(store: WorkflowStore, workflow_id: str, *, at: str) -> None:
    store.record_workflow_events(
        workflow_id,
        [{"event_type": HEARTBEAT_EVENT_TYPE, "actor": "APPLY_SESSION", "message": f"heartbeat {at[:16]}", "occurred_at": at}],
    )


def _session_states(store: WorkflowStore, workflow_id: str) -> list[str]:
    rows = [row for row in store.list_events(workflow_id=workflow_id) if row["event_type"] == "APPLY_SESSION_EVENT"]
    states = []
    for row in rows:
        message = str((json.loads(row["payload_json"] or "{}")).get("message") or "")
        for known in ("APPLY_QUEUED", "APPLY_RUNNING", "WAITING_OTP", "TAKEOVER", "NEEDS_INPUT", "READY_FOR_FINAL_REVIEW", "BLOCKED", "FAILED"):
            if message.startswith(known):
                states.append(known)
                break
    return states


def _canonical_status(store: WorkflowStore, workflow_id: str) -> WorkflowStatus:
    workflow = (store.load_graph_state(workflow_id) or {}).get("workflow")
    assert workflow is not None
    return workflow.status


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")


class BackupTests(unittest.TestCase):
    def test_backup_copies_databases_and_prunes_old_stamps(self) -> None:
        from src.db.backup import run_backup

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state = root / "state.sqlite"
        checkpoints = root / "checkpoints.sqlite"
        for path in (state, checkpoints):
            conn = sqlite3.connect(str(path))
            conn.execute("CREATE TABLE t (x INTEGER)")
            conn.execute("INSERT INTO t VALUES (1)")
            conn.commit()
            conn.close()
        backup_root = root / "backups"
        now = datetime.now(timezone.utc)
        for hours_ago in range(10, 1, -1):  # nine pre-existing stamps
            stamp = (now - timedelta(hours=hours_ago)).strftime("%Y%m%dT%H%M%SZ")
            (backup_root / stamp).mkdir(parents=True)

        result = run_backup(keep=7, state_path=state, checkpoint_path=checkpoints, backup_root=backup_root)

        self.assertTrue(result["ok"], result)
        self.assertEqual(result["backed_up"], ["state.sqlite", "checkpoints.sqlite"])
        self.assertEqual(result["pruned"], 3)  # 9 old + 1 new = 10 stamps, keep 7
        destination = Path(result["destination"])
        conn = sqlite3.connect(str(destination / "state.sqlite"))
        rows = conn.execute("SELECT x FROM t").fetchall()
        conn.close()
        self.assertEqual(rows, [(1,)], "the backup must be a restorable database, not a file copy")

    def test_missing_databases_are_skipped_and_reported(self) -> None:
        from src.db.backup import run_backup

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        result = run_backup(
            state_path=Path(tmp.name) / "nope.sqlite",
            checkpoint_path=Path(tmp.name) / "also-nope.sqlite",
            backup_root=Path(tmp.name) / "backups",
        )
        self.assertFalse(result["ok"])
        self.assertEqual(result["backed_up"], [])
        self.assertEqual(len(result["skipped"]), 2)

    def test_unreadable_source_is_an_error_not_a_crash(self) -> None:
        from src.db.backup import run_backup

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        result = run_backup(
            state_path=Path(tmp.name),  # a directory: sqlite cannot open it
            checkpoint_path=Path(tmp.name) / "nope.sqlite",
            backup_root=Path(tmp.name) / "backups",
        )
        self.assertFalse(result["ok"])
        self.assertTrue(result["errors"])
        self.assertTrue(any(e.startswith("state.sqlite:") for e in result["errors"]))

    def test_zero_keep_prunes_nothing(self) -> None:
        from src.db.backup import run_backup

        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        state = root / "state.sqlite"
        conn = sqlite3.connect(str(state))
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.close()
        backup_root = root / "backups"
        stamp = "20250101T000000Z"
        (backup_root / stamp).mkdir(parents=True)
        result = run_backup(keep=0, state_path=state, checkpoint_path=root / "nope.sqlite", backup_root=backup_root)
        self.assertTrue(result["ok"])
        self.assertEqual(result["pruned"], 0, "keep<=0 means no pruning")
        self.assertTrue((backup_root / stamp).exists())


class HeartbeatTests(_StoreCase):
    def test_heartbeat_writes_minute_deduped_rows(self) -> None:
        base = datetime(2026, 10, 2, 12, 0, 30, tzinfo=timezone.utc)
        ticks = iter(_iso(base + timedelta(seconds=offset)) for offset in range(0, 180, 30))
        heartbeat = SessionHeartbeat(self.store, "wf_hb", interval_seconds=30, now=lambda: next(ticks))
        results = [heartbeat.emit() for _ in range(6)]
        # Buckets: 12:00, 12:01, 12:01, 12:02, 12:02, 12:03 → 4 rows written.
        self.assertEqual(sum(1 for r in results if r), 4)
        rows = [row for row in self.store.list_events(workflow_id="wf_hb") if row["event_type"] == HEARTBEAT_EVENT_TYPE]
        self.assertEqual(len(rows), 4)

    def test_disabled_heartbeat_writes_nothing(self) -> None:
        heartbeat = SessionHeartbeat(self.store, "wf_hb0", interval_seconds=0)
        self.assertFalse(heartbeat.enabled)
        self.assertFalse(heartbeat.emit())
        rows = [row for row in self.store.list_events(workflow_id="wf_hb0") if row["event_type"] == HEARTBEAT_EVENT_TYPE]
        self.assertEqual(rows, [])

    def test_heartbeat_rows_are_invisible_to_tape_and_health(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_hb1")
        _seed_state(self.store, "wf_hb1", SESSION_RUNNING, at=_iso(now - timedelta(seconds=10)))
        _seed_heartbeat(self.store, "wf_hb1", at=_iso(now - timedelta(seconds=5)))

        tape_events, latest_state = ui_data._session_tape(self.store, "wf_hb1")
        self.assertEqual(latest_state, SESSION_RUNNING)
        self.assertEqual(len(tape_events), 1, "the tape must not render heartbeat plumbing")

        health = ui_data._apply_sessions_health(self.store)
        self.assertEqual(health["active"], 1)
        self.assertEqual(health["sessions"][0]["session_state"], SESSION_RUNNING)


class SweepTests(_StoreCase):
    def test_stale_running_session_fails_with_canonical_flip(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw1", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw1", SESSION_RUNNING, at=_iso(now - timedelta(seconds=300)))

        acted = sweep_stale_apply_sessions(self.store)

        self.assertEqual(acted, 1)
        self.assertEqual(_session_states(self.store, "wf_sw1"), [SESSION_RUNNING, SESSION_FAILED])
        self.assertEqual(_canonical_status(self.store, "wf_sw1"), WorkflowStatus.FAILED)
        workflow = (self.store.load_graph_state("wf_sw1") or {})["workflow"]
        self.assertIn("waiting_state_lost", workflow.errors[-1].safe_message)

    def test_sweep_is_idempotent(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw2", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw2", SESSION_RUNNING, at=_iso(now - timedelta(seconds=300)))
        self.assertEqual(sweep_stale_apply_sessions(self.store), 1)
        self.assertEqual(sweep_stale_apply_sessions(self.store), 0)
        self.assertEqual(_session_states(self.store, "wf_sw2").count(SESSION_FAILED), 1)

    def test_fresh_heartbeat_protects_the_session(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw3", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw3", SESSION_RUNNING, at=_iso(now - timedelta(seconds=300)))
        _seed_heartbeat(self.store, "wf_sw3", at=_iso(now - timedelta(seconds=10)))

        self.assertEqual(sweep_stale_apply_sessions(self.store), 0)
        self.assertEqual(_canonical_status(self.store, "wf_sw3"), WorkflowStatus.RUNNING)

    def test_stale_waiting_otp_fails_too(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw4", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw4", SESSION_WAITING_OTP, at=_iso(now - timedelta(seconds=300)))
        self.assertEqual(sweep_stale_apply_sessions(self.store), 1)
        self.assertEqual(_canonical_status(self.store, "wf_sw4"), WorkflowStatus.FAILED)

    def test_takeover_and_needs_input_never_go_stale(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw5", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw5", SESSION_TAKEOVER, at=_iso(now - timedelta(seconds=3600)))
        _workflow(self.store, "wf_sw6", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw6", SESSION_NEEDS_INPUT, at=_iso(now - timedelta(seconds=3600)))

        self.assertEqual(sweep_stale_apply_sessions(self.store), 0)
        self.assertEqual(_canonical_status(self.store, "wf_sw5"), WorkflowStatus.RUNNING)
        self.assertEqual(_canonical_status(self.store, "wf_sw6"), WorkflowStatus.RUNNING)

    def test_queued_state_is_exempt(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw7", status=WorkflowStatus.RUNNING)
        _seed_state(self.store, "wf_sw7", SESSION_QUEUED, at=_iso(now - timedelta(seconds=3600)))
        self.assertEqual(sweep_stale_apply_sessions(self.store), 0)

    def test_non_running_canonical_status_is_never_touched(self) -> None:
        now = datetime.now(timezone.utc)
        _workflow(self.store, "wf_sw8", status=WorkflowStatus.WAITING_APPROVAL)
        _seed_state(self.store, "wf_sw8", SESSION_RUNNING, at=_iso(now - timedelta(seconds=300)))

        self.assertEqual(sweep_stale_apply_sessions(self.store), 1, "the session tape is still marked")
        self.assertEqual(_canonical_status(self.store, "wf_sw8"), WorkflowStatus.WAITING_APPROVAL, "the watchdog must not invent state")

    def test_empty_store_is_a_no_op(self) -> None:
        self.assertEqual(sweep_stale_apply_sessions(self.store), 0)

    def test_worker_loop_calls_the_sweep(self) -> None:
        source = Path("CODE/src/workflow/worker.py").read_text(encoding="utf-8")
        self.assertIn("sweep_stale_apply_sessions", source)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
