"""Phase 6 tests for durable workflow state, recovery, and concurrency.

Port of layoff-pilot/tests/test_workflow_recovery.py with imports retargeted and
the schema assertions narrowed to migration 001. Hermetic: temporary SQLite
databases, fake nodes, injected crashes, and threads. No network, no models, no
Telegram, no browser.
"""

from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import paths
from db.workflow_store import (
    WorkflowStore,
    build_langgraph_checkpointer,
    decode_graph_state,
    encode_graph_state,
)
from etl import intake
from etl.importer import normalize_job
from workflow.domain import (
    ApprovalAction,
    CandidateMatch,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
    JevDecisionKind,
    JevDecisionRecord,
    MatchStatus,
    RequirementKind,
    RequirementMatch,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
)
from workflow.graph import STAGE_APPROVAL, STAGE_TAILOR, HumanDecision, WorkflowGraph, WorkflowNodes
from workflow.service import WorkflowService
from workflow.worker import (
    COMMAND_START,
    STEP_CHECKPOINT,
    STEP_NODE_PERSISTENCE,
    InjectedCrash,
    WorkflowWorker,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def make_extraction() -> JDExtractionResult:
    return JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://example.com/job"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Requirements: Python and SQL."),
        method=JDExtractionMethod.JSON_LD,
    )


def make_analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)],
    )


def make_match() -> CandidateMatch:
    return CandidateMatch(
        job_revision_id="rev-1",
        overall=MatchStatus.STRONG,
        entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG)],
    )


def make_nodes(*, jev: str | None = None) -> WorkflowNodes:
    def extract(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd = make_extraction()
        return {"workflow": workflow}

    def analyze(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd_analysis = make_analysis()
        return {"workflow": workflow}

    def match(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.candidate_match = make_match()
        return {"workflow": workflow}

    jev_node = None
    if jev == "request_approval":
        def jev_node(state):
            workflow = state["workflow"].model_copy(deep=True)
            workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
            return {"workflow": workflow}

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev_node)


def make_workflow(workflow_id: str = "wf-1") -> WorkflowState:
    return WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        job_id="job-1",
        job_revision_id="rev-1",
    )


def norm(raw: dict) -> dict:
    return normalize_job(raw, input_path=Path("upload.json"), import_batch="batch-1")


BASE_JOB = {
    "company": "Acme",
    "job_title": "Data Engineer",
    "apply_url": "https://acme.example/jobs/1",
    "location": "Austin, TX",
    "job_description": "python sql spark pipelines",
    "relevance_score": "4.5",
}


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db_path = Path(self._tmp.name) / "state.sqlite"
        self.store = WorkflowStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()


# ---------------------------------------------------------------------------
# Migrations and paths
# ---------------------------------------------------------------------------


class MigrationTests(_StoreCase):
    def test_migrations_are_idempotent_and_versioned(self) -> None:
        self.assertEqual(self.store.schema_version(), 31)
        self.assertEqual(self.store.applied_migrations(), list(range(1, 32)))
        self.store.initialize()
        self.assertEqual(self.store.applied_migrations(), list(range(1, 32)))

        tables = self.store.table_names()
        for table in (
            "jobs",
            "job_revisions",
            "source_cursors",
            "ingestion_batches",
            "application_cases",
            "workflow_runs",
            "node_attempts",
            "workflow_commands",
            "workflow_checkpoints",
            "events",
            "outbox",
            "execution_attempts",
            "artifact_manifest",
            "etl_publications",
            "approvals",
            "approval_resolutions",
            "approval_supersessions",
            "execution_grants",
            "approval_legacy_map",
            "telegram_inbox",
            "telegram_cursors",
            "telegram_messages",
            "answer_metadata",
            "question_mappings",
            "human_application_answers",
            "browser_sessions",
        ):
            self.assertIn(table, tables)


class OperationalPathTests(unittest.TestCase):
    def test_env_override_is_honored(self) -> None:
        override = Path(tempfile.gettempdir()) / "custom-state.db"
        with patch.dict(os.environ, {"GCE_STATE_DB_PATH": str(override)}):
            self.assertEqual(paths.workflow_db_path(), override)

    def test_default_path_is_local_not_project(self) -> None:
        with patch.dict(os.environ, {"GCE_STATE_DB_PATH": ""}):
            resolved = paths.workflow_db_path()
        self.assertEqual(resolved.name, "state.sqlite")
        project_root = paths.PROJECT_ROOT.resolve()
        self.assertNotIn(project_root, resolved.resolve().parents)

    def test_synced_detection(self) -> None:
        self.assertTrue(paths.is_synced_or_project_path(paths.PROJECT_ROOT / "db" / "x.db"))


# ---------------------------------------------------------------------------
# Durable intake
# ---------------------------------------------------------------------------


class DurableIntakeTests(_StoreCase):
    def test_ingest_persists_jobs_revisions_events_and_cursor(self) -> None:
        result = intake.ingest_jobs_durable(
            [norm(BASE_JOB)], store=self.store, source="mini_google", cursor="c1", import_batch="b1"
        )

        self.assertEqual(result.created, 1)
        jobs = self.store.list_jobs()
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]["current_revision"], 1)
        self.assertEqual(len(self.store.list_revisions(jobs[0]["job_id"])), 1)
        self.assertEqual(self.store.get_cursor("mini_google"), "c1")
        self.assertEqual(len(self.store.list_events()), 1)
        self.assertEqual(len(self.store.list_batches()), 1)

    def test_reimport_is_idempotent_and_creates_one_new_revision(self) -> None:
        intake.ingest_jobs_durable([norm(BASE_JOB)], store=self.store, source="s", cursor="c1")
        same = intake.ingest_jobs_durable([norm(BASE_JOB)], store=self.store, source="s", cursor="c2")
        self.assertEqual((same.created, same.updated, same.unchanged), (0, 0, 1))
        self.assertEqual(len(self.store.list_jobs()), 1)
        self.assertEqual(len(self.store.list_events()), 1)
        self.assertEqual(self.store.get_cursor("s"), "c2")

        changed = intake.ingest_jobs_durable(
            [norm({**BASE_JOB, "job_description": "python sql kafka streaming"})],
            store=self.store,
            source="s",
            cursor="c3",
        )
        self.assertEqual(changed.updated, 1)
        job = self.store.list_jobs()[0]
        self.assertEqual(job["current_revision"], 2)
        self.assertEqual(len(self.store.list_revisions(job["job_id"])), 2)
        self.assertEqual(len(self.store.list_events()), 2)

    def test_cursor_rolls_back_when_event_persist_fails(self) -> None:
        original = self.store._insert_event

        def boom(conn, event):  # pragma: no cover - invoked via monkeypatch
            raise RuntimeError("event write failed")

        self.store._insert_event = boom  # type: ignore[assignment]
        with self.assertRaises(RuntimeError):
            intake.ingest_jobs_durable([norm(BASE_JOB)], store=self.store, source="s", cursor="c1")
        self.store._insert_event = original  # type: ignore[assignment]

        self.assertEqual(self.store.get_cursor("s"), "")
        self.assertEqual(self.store.list_jobs(), [])
        self.assertEqual(self.store.list_events(), [])


# ---------------------------------------------------------------------------
# Command inbox, leases, concurrency
# ---------------------------------------------------------------------------


class CommandInboxTests(_StoreCase):
    def test_enqueue_is_idempotent_by_dedupe_key(self) -> None:
        first = self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1")
        second = self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1")
        self.assertEqual(first.command_id, second.command_id)
        self.assertEqual(len(self.store.list_commands()), 1)

    def test_claim_is_exclusive_and_lease_recovers(self) -> None:
        self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1")

        first = self.store.claim_command("w1", lease_seconds=60, now="2026-01-01T00:00:00+00:00")
        self.assertIsNotNone(first)
        blocked = self.store.claim_command("w2", lease_seconds=60, now="2026-01-01T00:00:30+00:00")
        self.assertIsNone(blocked)

        recovered = self.store.claim_command("w2", lease_seconds=60, now="2026-01-01T00:01:30+00:00")
        self.assertIsNotNone(recovered)
        self.assertEqual(recovered.command_id, first.command_id)
        self.assertEqual(recovered.attempts, 2)
        self.assertEqual(recovered.lease_owner, "w2")

    def test_expire_leases_returns_held_commands_to_pending(self) -> None:
        self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1")
        self.store.claim_command("w1", lease_seconds=1, now="2026-01-01T00:00:00+00:00")
        expired = self.store.expire_leases(now="2026-01-01T00:00:10+00:00")
        self.assertEqual(expired, 1)
        self.assertEqual(self.store.list_commands()[0].status, "pending")

    def test_concurrent_claim_only_one_worker_wins(self) -> None:
        self.store.enqueue_command(COMMAND_START, workflow_id="wf-1", dedupe_key="d1")
        results: list[object] = []
        barrier = threading.Barrier(4)

        def contend() -> None:
            barrier.wait()
            claimed = self.store.claim_command(f"w-{threading.get_ident()}", lease_seconds=60)
            results.append(claimed)

        threads = [threading.Thread(target=contend) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        claimed = [item for item in results if item is not None]
        self.assertEqual(len(claimed), 1)


# ---------------------------------------------------------------------------
# Worker recovery
# ---------------------------------------------------------------------------


class WorkerRecoveryTests(_StoreCase):
    def _service(self, *, jev: str | None = None) -> WorkflowService:
        return WorkflowService(make_nodes(jev=jev), use_langgraph=False)

    def test_start_persists_case_checkpoint_and_attempts(self) -> None:
        worker = WorkflowWorker(self.store, self._service(), worker_id="w1", lease_seconds=60)
        worker.enqueue_start(make_workflow("wf-start"))

        result = worker.process_one()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertTrue(result.executed)
        self.assertEqual(result.status, "NEEDS_INPUT")
        self.assertEqual(len(self.store.list_cases()), 1)
        self.assertEqual(self.store.get_run("wf-start")["current_stage"], STAGE_TAILOR)
        self.assertEqual(len(self.store.list_node_attempts("wf-start")), len(result.node_trace))
        self.assertEqual(self.store.get_command(result.command_id).status, "done")

    def test_crash_before_checkpoint_recovers_without_duplicates(self) -> None:
        workflow = make_workflow("wf-crash1")
        worker = WorkflowWorker(
            self.store,
            self._service(),
            worker_id="w1",
            lease_seconds=0,
            crash_after=STEP_NODE_PERSISTENCE,
        )
        worker.enqueue_start(workflow)
        with self.assertRaises(InjectedCrash):
            worker.process_one()

        command = self.store.list_commands()[0]
        self.assertEqual(command.status, "leased")
        attempts_before = len(self.store.list_node_attempts("wf-crash1"))
        self.assertGreater(attempts_before, 0)
        self.assertIsNone(self.store.checkpoint_for_command(command.command_id))

        recovery = WorkflowWorker(self.store, self._service(), worker_id="w2", lease_seconds=0)
        result = recovery.process_one()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertTrue(result.executed)
        self.assertEqual(len(self.store.list_cases()), 1)
        self.assertEqual(len(self.store.list_node_attempts("wf-crash1")), attempts_before)
        self.assertEqual(self.store.get_command(command.command_id).status, "done")

    def test_crash_after_checkpoint_skips_reexecution(self) -> None:
        worker = WorkflowWorker(
            self.store,
            self._service(),
            worker_id="w1",
            lease_seconds=0,
            crash_after=STEP_CHECKPOINT,
        )
        worker.enqueue_start(make_workflow("wf-crash2"))
        with self.assertRaises(InjectedCrash):
            worker.process_one()

        command = self.store.list_commands()[0]
        self.assertIsNotNone(self.store.checkpoint_for_command(command.command_id))

        calls: list[str] = []

        class SpyService(WorkflowService):
            def start_workflow(self, workflow):  # type: ignore[override]
                calls.append(workflow.workflow_id)
                return super().start_workflow(workflow)

        recovery = WorkflowWorker(self.store, SpyService(make_nodes(), use_langgraph=False), worker_id="w2", lease_seconds=0)
        result = recovery.process_one()
        self.assertIsNotNone(result)
        assert result is not None
        self.assertFalse(result.executed)
        self.assertEqual(calls, [])
        self.assertEqual(self.store.get_command(command.command_id).status, "done")

    def test_resume_command_is_durable_and_progresses(self) -> None:
        service = self._service(jev="request_approval")
        worker = WorkflowWorker(self.store, service, worker_id="w1", lease_seconds=60)
        worker.enqueue_start(make_workflow("wf-resume"))
        start_result = worker.process_one()
        self.assertIsNotNone(start_result)
        assert start_result is not None
        self.assertEqual(start_result.status, "WAITING_APPROVAL")
        self.assertIn(STAGE_APPROVAL, start_result.node_trace)

        resume_worker = WorkflowWorker(self.store, service, worker_id="w2", lease_seconds=60)
        resume_worker.enqueue_resume("wf-resume", HumanDecision(action=ApprovalAction.APPROVE, actor_id="tester"))
        resume_result = resume_worker.process_one()
        self.assertIsNotNone(resume_result)
        assert resume_result is not None
        self.assertEqual(resume_result.status, "NEEDS_INPUT")
        self.assertTrue(resume_result.executed)
        self.assertEqual(self.store.get_run("wf-resume")["current_stage"], STAGE_TAILOR)
        attempts = self.store.list_node_attempts("wf-resume")
        self.assertTrue(any(item.command_id == resume_result.command_id for item in attempts))

    def test_failed_command_is_recorded(self) -> None:
        worker = WorkflowWorker(self.store, self._service(), worker_id="w1", lease_seconds=60, max_attempts=1)
        self.store.enqueue_command(
            COMMAND_START,
            workflow_id="wf-bad",
            payload={"workflow": {"not": "a workflow"}},
            dedupe_key="bad",
            max_attempts=1,
        )
        with self.assertRaises(Exception):
            worker.process_one()
        command = self.store.list_commands()[0]
        self.assertEqual(command.status, "failed")
        self.assertTrue(command.error)


class ArtifactLedgerTests(_StoreCase):
    def test_artifact_records_are_idempotent(self) -> None:
        first = self.store.record_artifact("wf-1", "resume", digest="sha256:abc", ref="output/resume.html")
        second = self.store.record_artifact("wf-1", "resume", digest="sha256:abc", ref="output/resume.html")
        self.assertEqual(first, second)
        self.assertEqual(len(self.store.list_artifacts("wf-1")), 1)

        self.store.record_artifact("wf-1", "resume", digest="sha256:def", ref="output/resume2.html")
        self.assertEqual(len(self.store.list_artifacts("wf-1")), 2)


# ---------------------------------------------------------------------------
# Serialization and optional saver
# ---------------------------------------------------------------------------


class SerializationTests(unittest.TestCase):
    def test_graph_state_round_trip(self) -> None:
        workflow = make_workflow("wf-ser")
        state = {"workflow": workflow, "node_trace": ["LOAD", "EXTRACT_JD"], "route": "EXTRACT_JD"}
        decoded = decode_graph_state(encode_graph_state(state))
        self.assertEqual(decoded["workflow"].workflow_id, "wf-ser")
        self.assertEqual(decoded["node_trace"], ["LOAD", "EXTRACT_JD"])
        self.assertEqual(decoded["route"], "EXTRACT_JD")


class CheckpointerFactoryTests(_StoreCase):
    def test_factory_is_optional_and_never_raises(self) -> None:
        try:
            checkpointer = build_langgraph_checkpointer(self.db_path)
        except Exception as exc:  # pragma: no cover - would indicate a regression
            self.fail(f"checkpointer factory raised: {exc}")

        import importlib.util

        if importlib.util.find_spec("langgraph.checkpoint.sqlite") is None:
            self.assertIsNone(checkpointer)
        else:  # pragma: no cover - only when the optional package is installed
            self.assertIsNotNone(checkpointer)

    def test_real_langgraph_checkpointer_persists_thread_state(self) -> None:
        import sqlite3

        checkpointer = build_langgraph_checkpointer(self.db_path)
        if checkpointer is None:
            self.skipTest("langgraph-checkpoint-sqlite not installed")
        if hasattr(checkpointer, "setup"):
            checkpointer.setup()

        graph = WorkflowGraph(make_nodes(jev="request_approval"), use_langgraph=True, checkpointer=checkpointer)
        self.assertIsNotNone(graph.compiled)
        config = {"configurable": {"thread_id": "wf-ckpt"}}
        # W4 (G10) native pause: by default the gate leaves a live interrupt
        # on the persisted thread; with GCE_INTERRUPTS=0 it keeps the classic
        # committed WAITING_APPROVAL mailbox pause. Either way the real saver
        # durably holds the thread state for recovery.
        state = graph.invoke(make_workflow("wf-ckpt"), config=config)
        if state.get("__interrupt__"):
            payload = state["__interrupt__"][0].value
            self.assertEqual(payload["stage"], STAGE_APPROVAL)
            self.assertTrue(payload["approval_id"])
        else:
            self.assertEqual(state["workflow"].status, WorkflowStatus.WAITING_APPROVAL)
        from workflow.graph import INTERRUPTS_ENV

        with patch.dict(os.environ, {INTERRUPTS_ENV: "0"}):
            mailbox_state = graph.invoke(make_workflow("wf-ckpt-mailbox"), config={"configurable": {"thread_id": "wf-ckpt-mailbox"}})
        self.assertNotIn("__interrupt__", mailbox_state)
        self.assertEqual(mailbox_state["workflow"].status, WorkflowStatus.WAITING_APPROVAL)

        conn = sqlite3.connect(str(self.db_path))
        try:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertTrue(any("checkpoint" in name for name in tables), tables)
            rows = conn.execute("SELECT COUNT(*) FROM checkpoints WHERE thread_id = ?", ("wf-ckpt",)).fetchone()[0]
            self.assertGreaterEqual(rows, 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
