"""Leased durable command worker (Phase 6).

The worker is the durable orchestrator behind the shared business workflow. It
claims one command from the store's transactional inbox, executes the graph,
records node attempts, persists a snapshot checkpoint, and completes the
command. It never polls Telegram, runs a scheduler, submits a browser form,
sends outreach, or answers chat; it only executes the persisted workflow.

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/worker.py``.

Recovery model (see docs/architecture/decisions.md D4/D13):

- A command is claimed with an atomic lease. Two workers can never hold the same
  command at once; a crashed worker's lease expires and the command is reclaimed.
- Steps are ordered ``execute -> node attempts -> checkpoint -> complete``. A
  crash between any two steps is recoverable: replay is idempotent because cases,
  node attempts, checkpoints and command completion all use stable keys.
- If a checkpoint already exists for the command, the worker skips re-execution
  and only completes the command. This is replay/reconciliation, not exactly
  once.
- ``crash_after`` injects a deterministic crash at a named step for recovery
  tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from src.etl import intake, manual_import
from src.db.workflow_store import WorkflowCommand, WorkflowStore, stable_job_id, utc_now
from src.workflow.domain import (
    ApplicationResult,
    ApprovalAction,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
    application_country_code,
)
from src.workflow.graph import HumanDecision, WorkflowGraphState
from src.workflow.retry_policy import retry_decision
from src.workflow.service import WorkflowService

logger = logging.getLogger("workflow.worker")
SUCCESS_LEVEL = 25
logging.addLevelName(SUCCESS_LEVEL, "SUCCESS")


def _success(self: logging.Logger, message: str, *args: Any, **kwargs: Any) -> None:
    if self.isEnabledFor(SUCCESS_LEVEL):
        self._log(SUCCESS_LEVEL, message, args, **kwargs)


logging.Logger.success = _success  # type: ignore[attr-defined]

COMMAND_START = "START_WORKFLOW"
COMMAND_RESUME = "RESUME_WORKFLOW"
COMMAND_START_URL = "START_URL_WORKFLOW"
COMMAND_APPLY = "APPLY_APPLICATION"
COMMAND_PREPARE = "PREPARE_APPLICATION"

STEP_NODE_PERSISTENCE = "node_persistence"
STEP_CHECKPOINT = "checkpoint"
STEP_COMPLETE = "complete"
STEP_APPLICATION_SUBMIT = "application_submit"
CRASH_POINTS = (STEP_NODE_PERSISTENCE, STEP_CHECKPOINT, STEP_COMPLETE, STEP_APPLICATION_SUBMIT)


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _available_at(delay_seconds: float) -> str:
    """ISO timestamp ``delay_seconds`` in the future (bounded backoff)."""
    if delay_seconds <= 0:
        return ""
    return (datetime.now(timezone.utc) + timedelta(seconds=float(delay_seconds))).isoformat()


class InjectedCrash(RuntimeError):
    """Raised by a worker configured with ``crash_after`` for recovery tests."""

    def __init__(self, point: str) -> None:
        self.point = point
        super().__init__(f"injected crash after step: {point}")


@dataclass(frozen=True)
class WorkerResult:
    command_id: str
    workflow_id: str
    status: str
    node_trace: tuple[str, ...]
    executed: bool
    checkpoint_id: str = ""


def decision_to_payload(decision: HumanDecision) -> dict[str, Any]:
    return {
        "action": decision.action.value,
        "actor_id": decision.actor_id,
        "source": decision.source,
        "note": decision.note,
    }


def decision_from_payload(payload: dict[str, Any]) -> HumanDecision:
    try:
        action = ApprovalAction(str(payload.get("action") or "HOLD").upper())
    except ValueError as exc:
        raise ValueError(f"invalid approval action: {payload.get('action')!r}") from exc
    return HumanDecision(
        action=action,
        actor_id=str(payload.get("actor_id") or ""),
        source=str(payload.get("source") or ""),
        note=str(payload.get("note") or ""),
    )


def approval_binding_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """The exact approval identity a resume command was accepted against.

    ``{"approval_id": ..., "request_revision": ...}`` when the command carries
    one, otherwise an empty mapping. An empty mapping means "no accepted
    approval identity" and never implies a revision.
    """
    raw = payload.get("approval_binding") or payload
    approval_id = str(raw.get("approval_id") or "")
    if not approval_id:
        return {}
    try:
        revision = int(raw.get("request_revision") or 1)
    except (TypeError, ValueError):
        return {}
    return {"approval_id": approval_id, "request_revision": revision}


class _LeaseHeartbeat:
    """Re-extends a command's lease while that command is still executing.

    Commands can legitimately run for many minutes (multi-call LLM tailoring,
    browser application preparation) — far longer than the claim lease. Without
    renewal, a peer worker (``GCE_WORKER_CONCURRENCY > 1``) or the stale-lease
    watchdog would re-claim the command mid-run and double-execute it. A daemon
    thread re-extends the lease every ``lease_seconds / 3`` and exits as soon
    as renewal reports the lease is no longer ours (settled or re-claimed).
    Heartbeat failures never interrupt execution — worst case is the old
    expire-and-replay behavior.
    """

    def __init__(self, store: WorkflowStore, command_id: str, worker_id: str, lease_seconds: float) -> None:
        self._store = store
        self._command_id = command_id
        self._worker_id = worker_id
        self._lease_seconds = max(1.0, float(lease_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        interval = max(1.0, self._lease_seconds / 3.0)
        self._thread = threading.Thread(
            target=self._loop,
            args=(interval,),
            name=f"lease-hb-{self._command_id[-8:]}",
            daemon=True,
        )
        self._thread.start()

    def _loop(self, interval: float) -> None:
        while not self._stop.wait(interval):
            try:
                renewed = self._store.renew_command(self._command_id, self._worker_id, self._lease_seconds)
            except Exception:  # noqa: BLE001 - a missed beat must not kill the run
                logger.debug("lease heartbeat failed for %s", self._command_id, exc_info=True)
                continue
            if not renewed:
                # No longer ours: settled by its owner or re-claimed elsewhere.
                return

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


class WorkflowWorker:
    """Claim and durably execute queued workflow commands."""

    def __init__(
        self,
        store: WorkflowStore,
        service: WorkflowService,
        *,
        worker_id: str = "",
        lease_seconds: float = 60.0,
        max_attempts: int = 5,
        crash_after: str | None = None,
        clock: Callable[[], str] | None = None,
        application_executor: object | None = None,
        application_preparation: object | None = None,
        agent_control: object | None = None,
    ) -> None:
        if crash_after is not None and crash_after not in CRASH_POINTS:
            raise ValueError(f"unknown crash point: {crash_after}")
        self.store = store
        self.service = service
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.lease_seconds = float(lease_seconds)
        self.max_attempts = int(max_attempts)
        self.crash_after = crash_after
        self.clock = clock or utc_now
        # Optional authorized browser executor (Phase 12); required only for
        # APPLY_APPLICATION commands. It never decides to apply by itself.
        self.application_executor = application_executor
        # Optional shared application-preparation service (Phase 5); required only
        # for PREPARE_APPLICATION commands. It never submits.
        self.application_preparation = application_preparation
        # Optional durable pause control (Phase 5). When supplied, the worker
        # claims no new command while paused (in-flight commands are untouched).
        self.agent_control = agent_control

    # --- enqueue helpers ----------------------------------------------------

    def enqueue_start(self, workflow: WorkflowState, *, dedupe_key: str = "") -> WorkflowCommand:
        return self.store.enqueue_command(
            COMMAND_START,
            workflow_id=workflow.workflow_id,
            payload={"workflow": json.loads(workflow.model_dump_json())},
            dedupe_key=dedupe_key or f"start:{workflow.workflow_id}",
            max_attempts=self.max_attempts,
        )

    def enqueue_watched_start(self, workflow: WorkflowState, *, job_revision_id: str = "") -> WorkflowCommand:
        """Enqueue a deterministic AUTONOMOUS start for a scheduled-watcher case.

        The dedupe key is scoped to the exact job revision, so an unchanged
        revision is a no-op and a changed JD creates at most one new start.
        """
        revision = job_revision_id or workflow.job_revision_id
        key = f"cron:{workflow.workflow_id}:{revision}"
        return self.store.enqueue_command(
            COMMAND_START,
            workflow_id=workflow.workflow_id,
            payload={"workflow": json.loads(workflow.model_dump_json())},
            dedupe_key=key,
            max_attempts=self.max_attempts,
        )

    def enqueue_resume(
        self,
        workflow_id: str,
        decision: HumanDecision,
        *,
        dedupe_key: str = "",
        approval_id: str = "",
        request_revision: int = 0,
    ) -> WorkflowCommand:
        payload: dict[str, Any] = {"decision": decision_to_payload(decision)}
        if approval_id:
            payload["approval_id"] = str(approval_id)
            payload["request_revision"] = int(request_revision or 1)
        return self.store.enqueue_command(
            COMMAND_RESUME,
            workflow_id=workflow_id,
            payload=payload,
            dedupe_key=dedupe_key or f"resume:{workflow_id}:{decision.action.value}",
            max_attempts=self.max_attempts,
        )

    def enqueue_approval_resume(
        self,
        workflow_id: str,
        decision: HumanDecision,
        *,
        approval_id: str,
        request_revision: int = 1,
        dedupe_key: str = "",
    ) -> WorkflowCommand:
        """Delegate a durable resume for a resolved approval (Phase 7).

        ``ApprovalService`` writes this command atomically with the resolution;
        this helper is the worker-facing delegation path for callers that need
        the same deterministic one-command-per-resolution dedupe key.
        """
        key = dedupe_key or f"resume:{workflow_id}:{approval_id}:{decision.action.value}:{int(request_revision)}"
        return self.store.enqueue_command(
            COMMAND_RESUME,
            workflow_id=workflow_id,
            payload={
                "decision": decision_to_payload(decision),
                "approval_id": str(approval_id),
                "request_revision": int(request_revision or 1),
            },
            dedupe_key=key,
            max_attempts=self.max_attempts,
        )

    def enqueue_url_start(
        self,
        url: str,
        *,
        target_country: str,
        destination_country_code: str = "",
        actor_id: str = "",
        update_id: str = "",
        source: str = "telegram_url",
        dedupe_key: str = "",
    ) -> WorkflowCommand:
        """Resolve the shared case and queue once, before acknowledging its actual ID."""
        from src.workflow.intake_coordinator import destination,normalize_source,reserve_case,digest,_command
        if not manual_import.is_http_url(url):raise ValueError('A valid HTTP job URL is required.')
        scope=destination({'target_country':target_country,'destination_country_code':destination_country_code})
        canonical=intake.canonicalize_url(url)
        key=dedupe_key or f"{source}:{scope['region']}:{scope['country']}:{canonical}"
        if not scope['country']:
            # Preserve old queue consumers; an unresolved region cannot start a graph.
            unresolved=_det_id('wf',source,update_id or url)
            return self.store.enqueue_command(COMMAND_START_URL,workflow_id=unresolved,payload={'url':url,'target_country':target_country,'destination_country_code':'','actor_id':actor_id,'update_id':str(update_id),'source':source,'workflow_id':unresolved},dedupe_key=key,max_attempts=self.max_attempts)
        row=manual_import.job_from_url(url)
        row.update(country=scope['country'],destination_country_code=scope['country'],target_country=scope['region'],source=source,intake_source_quality='url_only')
        options={'destination_country_code':scope['country'],'target_country':scope['region'],'operation_key':'telegram:'+key,'_request_hash':digest({'url':canonical,**scope})}
        payload={'url':url,'target_country':scope['region'],'destination_country_code':scope['country'],'actor_id':actor_id,'update_id':str(update_id),'source':source}
        with self.store.transaction() as conn:
            self.store.ingest_jobs_atomic([row],source=source,connection=conn)
            identity=intake.job_identity(normalize_source(row,source=source))
            saved=self.store.find_intake_job(conn, identity)
            import json
            job={**json.loads(saved['payload_json']),'job_id':saved['job_id'],'job_revision_id':f"{saved['job_id']}:{saved['current_revision']}"}
            wf,result,created=reserve_case(self.store,job,options,mode='queued',execution_mode=ExecutionMode.AUTONOMOUS,initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL,actor_id=actor_id,correlation_id=str(update_id)),owner='telegram',command_type=COMMAND_START_URL,command_payload=payload,connection=conn)
            command_id=result['command_id']
            if not command_id:
                command=_command(conn,self.store,wf,COMMAND_START_URL,{**payload,'reuse_workflow_id':wf.workflow_id},'intake:reuse:'+wf.workflow_id)
                command_id=command['command_id']
        return self.store.get_command(command_id)

    def enqueue_application(
        self,
        workflow_id: str,
        plan: object,
        *,
        dedupe_key: str = "",
    ) -> WorkflowCommand:
        """Enqueue a durable, authorized application execution (Phase 12).

        The plan is serialized as-is (immutable, already authorized); the worker
        executes it through the injected application executor on recovery too.
        """
        plan_id = str(getattr(plan, "plan_id", "") or "")
        key = dedupe_key or f"apply:{workflow_id}:{plan_id}"
        payload = {"plan": json.loads(plan.model_dump_json())}  # type: ignore[attr-defined]
        return self.store.enqueue_command(
            COMMAND_APPLY,
            workflow_id=workflow_id,
            payload=payload,
            dedupe_key=key,
            max_attempts=self.max_attempts,
        )

    def enqueue_prepare_application(self, workflow_id: str, *, dedupe_key: str = "") -> WorkflowCommand:
        """Enqueue a durable application-preparation run (Phase 5).

        Re-running preparation after a human answers resumes the same browser
        flow: known answers are refilled, the next unknown required question
        becomes NEEDS_INPUT, and a fully resolved page produces the plan.
        W5 (G12) batch mode: the default dedupe key is workflow-level
        (``prepare-batch:{workflow_id}``) and is released when a prep run
        terminates, so one live batch exists per workflow regardless of how
        many answers arrived for it.
        """
        from src.workflow.session_manager import register_requested_session
        register_requested_session(self.store, workflow_id)
        key = dedupe_key or f"prepare-batch:{workflow_id}"
        return self.store.enqueue_command(
            COMMAND_PREPARE,
            workflow_id=workflow_id,
            payload={},
            dedupe_key=key,
            max_attempts=self.max_attempts,
        )

    def enqueue_go_apply(self, workflow_id: str, *, resume: bool = False, proof_digest: str = "") -> WorkflowCommand:
        """W11 (T1/T3): the Go Apply trigger — an initiated PREPARE run.

        Reuses the durable PREPARE command (no new command type); the Go Apply
        dedupe key makes a double-click a no-op while the initiated run is
        queued/leased, and the per-ATS-host suffix keeps a second session for
        the same tenant behind the first (they would fight over the same
        draft state). Resume commands are deduplicated within a session generation;
        a new generation supplies a distinct key after a guarded reopen.
        """
        from src.workflow.session_manager import register_requested_session,SessionAuthority
        # For a verified new launch, the worker registers the resolved destination
        # after revalidation. An existing resume keeps the session generation fence.
        session = register_requested_session(self.store, workflow_id) if resume else None
        if resume:
            if session and session['state'] not in {'QUEUED','STARTING','APPLY_RUNNING'}:
                SessionAuthority(self.store).request_control(workflow_id,'resume',generation=session['generation'],
                    operation_key='compat-resume:'+str(session['generation'])+':'+str(session['updated_at']))
            key = f"go-apply-resume:{workflow_id}:generation:{session['generation'] if session else 0}"
        else:
            key = f"go-apply:{workflow_id}"
            try:
                state = self.store.load_graph_state(workflow_id) or {}
                workflow = state.get("workflow")
                url = ""
                jd = getattr(workflow, "jd", None)
                if jd is not None and getattr(jd, "source", None) is not None:
                    url = str(getattr(jd.source, "original_url", "") or "")
                from src.workflow.apply_session import host_of

                host = host_of(url)
                if host:
                    key = f"go-apply:{workflow_id}@{host}"
            except Exception:  # noqa: BLE001 - host scoping is an optimization
                pass
        if proof_digest and not resume:
            key += ":" + proof_digest
        command = self.store.enqueue_command(
            COMMAND_PREPARE,
            workflow_id=workflow_id,
            payload={"initiated": "go_apply", "resume": bool(resume), "destination_proof_digest": proof_digest},
            dedupe_key=key,
            max_attempts=self.max_attempts,
        )
        try:
            from src.workflow.apply_session import SESSION_QUEUED, record_state

            record_state(
                self.store,
                workflow_id,
                SESSION_QUEUED,
                note="Go Apply requested by operator" if not resume else "Apply session resume requested",
            )
        except Exception:  # noqa: BLE001 - the tape must never block the trigger
            pass
        return command

    # --- processing ---------------------------------------------------------

    def process_one(self) -> WorkerResult | None:
        """Claim and process one command, or return ``None`` when idle."""
        result, _command = self.process_next()
        return result

    def process_next(self) -> tuple[WorkerResult | None, WorkflowCommand | None]:
        """Claim and process one command, also returning the claimed command.

        Returning the command lets the standalone loop finalize only resume
        commands (PDF) without guessing which command was claimed.
        """
        claimed = self.try_claim()
        if claimed is None:
            return None, None
        return self.process_claimed(claimed)

    def try_claim(self) -> WorkflowCommand | None:
        """Atomically claim one runnable command, or ``None`` when idle/paused."""
        if self.agent_control is not None and getattr(self.agent_control, "is_paused", lambda: False)():
            return None
        return self.store.claim_command(self.worker_id, self.lease_seconds, now=self.clock())

    def process_claimed(self, command: WorkflowCommand) -> tuple[WorkerResult | None, WorkflowCommand | None]:
        """Execute an already-claimed command, heartbeat-renewing its lease."""
        heartbeat = _LeaseHeartbeat(self.store, command.command_id, self.worker_id, self.lease_seconds)
        heartbeat.start()
        try:
            return self._settle(command)
        finally:
            heartbeat.stop()

    def _settle(self, command: WorkflowCommand) -> tuple[WorkerResult | None, WorkflowCommand | None]:
        try:
            return self._run(command), command
        except InjectedCrash:
            # Leave the command leased so a later worker recovers it.
            logger.warning("injected crash at %s for command %s", self.crash_after, command.command_id)
            raise
        except Exception as exc:  # noqa: BLE001 - record and re-raise
            logger.exception("command %s failed", command.command_id)
            decision = retry_decision(
                attempt=command.attempts,
                max_attempts=command.max_attempts,
                effect=command.command_type,
                message=str(exc),
            )
            available_at = _available_at(decision.delay_seconds) if decision.retryable else ""
            self.store.fail_command(
                command.command_id,
                self.worker_id,
                f"{decision.failure_class.value}: {exc}",
                retry=decision.retryable,
                available_at=available_at,
            )
            raise

    def process_all(self, limit: int = 100) -> list[WorkerResult]:
        results: list[WorkerResult] = []
        for _ in range(max(0, int(limit))):
            result = self.process_one()
            if result is None:
                break
            results.append(result)
        return results

    @staticmethod
    def _status(workflow: WorkflowState) -> str:
        return workflow.status.value if hasattr(workflow.status, "value") else str(workflow.status)

    def _result(self, command: WorkflowCommand, state: WorkflowGraphState, *, executed: bool, checkpoint_id: str) -> WorkerResult:
        workflow = state["workflow"]
        return WorkerResult(
            command_id=command.command_id,
            workflow_id=workflow.workflow_id,
            status=self._status(workflow),
            node_trace=tuple(state.get("node_trace") or []),
            executed=executed,
            checkpoint_id=checkpoint_id,
        )

    def _result_payload(self, result: WorkerResult) -> dict[str, Any]:
        return {
            "workflow_id": result.workflow_id,
            "status": result.status,
            "node_trace": list(result.node_trace),
            "executed": result.executed,
            "checkpoint_id": result.checkpoint_id,
        }

    def _crash(self, point: str) -> None:
        if self.crash_after == point:
            raise InjectedCrash(point)

    def _run(self, command: WorkflowCommand) -> WorkerResult:
        if command.command_type==COMMAND_START_URL and command.payload.get('reuse_workflow_id'):
            state=self.store.load_graph_state(str(command.payload['reuse_workflow_id']))
            if not state:raise RuntimeError('Existing workflow is unavailable; no replacement was started.')
            result=self._result(command,state,executed=False,checkpoint_id='')
            self.store.complete_command(command.command_id,self.worker_id,self._result_payload(result))
            return result
        existing = self.store.checkpoint_for_command(command.command_id)
        if existing is not None:
            # Already checkpointed before the crash: only complete the command.
            state = existing.state
            result = self._result(command, state, executed=False, checkpoint_id=existing.checkpoint_id)
            self._crash(STEP_COMPLETE)
            self.store.complete_command(command.command_id, self.worker_id, self._result_payload(result))
            return result

        # W8 (G19): bind the per-workflow invocation sink so every LLM call made
        # while executing this command lands as an LLM_INVOCATION event row the
        # Pipeline view can read (server-side, no client inference).
        try:
            from src.agents.observability import bind_invocation_sink, reset_invocation_sink, workflow_sink

            _sink_token = bind_invocation_sink(workflow_sink(self.store, self._workflow_id_for(command)))
        except Exception:  # noqa: BLE001 - observability must never block execution
            _sink_token = None
        try:
            state = self._execute(command)
        finally:
            reset_invocation_sink(_sink_token)
        workflow = state["workflow"]
        workflow = state["workflow"]
        self.store.record_node_attempts(
            workflow.workflow_id,
            command.command_id,
            list(state.get("node_trace") or []),
        )
        self._crash(STEP_NODE_PERSISTENCE)

        checkpoint_id = self.store.save_checkpoint(
            workflow.workflow_id,
            workflow.thread_id or workflow.workflow_id,
            state,
            command_id=command.command_id,
        )
        self._crash(STEP_CHECKPOINT)

        result = self._result(command, state, executed=True, checkpoint_id=checkpoint_id)
        self._crash(STEP_COMPLETE)
        self.store.complete_command(command.command_id, self.worker_id, self._result_payload(result))
        return result

    def _workflow_id_for(self, command: WorkflowCommand) -> str:
        """Best-effort workflow id for the invocation sink (never raises)."""
        try:
            payload = command.payload or {}
            if command.command_type == COMMAND_START:
                return str(payload.get("workflow", {}).get("workflow_id") or "")
            for key in ("workflow_id", "target"):
                if payload.get(key):
                    return str(payload[key])
            return ""
        except Exception:  # noqa: BLE001
            return ""

    def _execute(self, command: WorkflowCommand) -> WorkflowGraphState:
        if command.command_type == COMMAND_START:
            workflow = WorkflowState.model_validate(command.payload["workflow"])
            # Idempotent: a replayed start must not create a second case.
            self.store.ensure_case(workflow)
            return self.service.start_workflow(workflow)
        if command.command_type == COMMAND_START_URL:
            return self._execute_url_start(command)
        if command.command_type == COMMAND_APPLY:
            return self._execute_application(command)
        if command.command_type == COMMAND_PREPARE:
            return self._execute_prepare(command)
        if command.command_type == COMMAND_RESUME:
            state = self.store.load_graph_state(command.workflow_id)
            if state is None:
                raise RuntimeError(f"no durable state for workflow {command.workflow_id}")
            payload = command.payload or {}
            decision = decision_from_payload(payload.get("decision") or {})
            binding = approval_binding_from_payload(payload)
            return self.service.resume_workflow(state, decision, approval_binding=binding)
        raise ValueError(f"unsupported command type: {command.command_type}")

    def _execute_url_start(self, command: WorkflowCommand) -> WorkflowGraphState:
        if command.payload.get('intake_reserved'):
            workflow=WorkflowState.model_validate(command.payload['workflow'])
            return self._retain_url_extraction(self.service.start_workflow(workflow),str(command.payload.get('source') or 'telegram_url'))
        url = str(command.payload.get("url") or "").strip()
        if not url:
            raise ValueError("START_URL_WORKFLOW requires a url")
        from src.workflow.intake_coordinator import destination, normalize_source, reserve_case
        options = dict(command.payload)
        scope = destination(options, for_start=True)
        source = str(options.get("source") or "telegram_url")
        row = manual_import.job_from_url(url)
        row.update(country=scope['country'], destination_country_code=scope['country'], target_country=scope['region'], source=source)
        with self.store.transaction() as conn:
            self.store.ingest_jobs_atomic([row], source=source, connection=conn)
            identity = intake.job_identity(normalize_source(row, source=source))
            saved = self.store.find_intake_job(conn, identity)
            import json
            job = {**json.loads(saved['payload_json']), 'job_id':saved['job_id'], 'job_revision_id':f"{saved['job_id']}:{saved['current_revision']}"}
            options['operation_key'] = 'telegram-command:' + command.command_id
            workflow, result, created = reserve_case(self.store, job, options, execution_mode=ExecutionMode.AUTONOMOUS,
                initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL,actor_id=str(options.get('actor_id') or ''),correlation_id=str(options.get('update_id') or '')),
                owner='telegram', connection=conn)
        if not created:
            return self.store.load_graph_state(workflow.workflow_id) or {'workflow':workflow}
        state = self.service.start_workflow(workflow)
        extracted = state.get('workflow',workflow).jd
        if extracted and extracted.content and extracted.content.plain_text:
            enriched = {**job, 'job_description':extracted.content.plain_text}
            intake.ingest_jobs_durable([enriched],store=self.store,source=source)
        return state

    def _retain_url_extraction(self,state,source):
        workflow=state['workflow'];extracted=workflow.jd
        if not extracted or not extracted.content or not extracted.content.plain_text:return state
        from src.workflow.intake_coordinator import lookup_job
        job=lookup_job(self.store,workflow.job_id)
        resolved=str(extracted.source.resolved_url or job.get('resolved_url') or job.get('url') or '')
        enriched={**job,'job_description':extracted.content.plain_text,'intake_source_quality':'extracted'}
        if manual_import.is_http_url(resolved):enriched.update(url=resolved,apply_url=resolved,resolved_url=resolved,canonical_url=intake.canonicalize_url(resolved))
        for key in ('company','title','location'):
            if getattr(extracted.content,key,''):enriched[key]=getattr(extracted.content,key)
        intake.ingest_jobs_durable([enriched],store=self.store,source=source)
        return state

    def _execute_prepare(self, command: WorkflowCommand) -> WorkflowGraphState:
        if self.application_preparation is None:
            raise RuntimeError("no application preparation service configured for PREPARE_APPLICATION")
        workflow_id = command.workflow_id
        state = self.store.load_graph_state(workflow_id)
        if state is None:
            raise RuntimeError(f"no durable state for workflow {workflow_id}")
        if command.payload.get("initiated") == "go_apply" or hasattr(self.application_preparation, "_resolve_destination"):
            from src.workflow.application_destination import application_start_gate
            from src.workflow.apply_session import SESSION_BLOCKED, record_session_event

            floor = getattr(getattr(self.service, "graph", None), "min_jd_alignment", None)
            gate = application_start_gate(
                self.store, state, job_lookup=getattr(self.application_preparation, "job_lookup", None),
                resume=bool(command.payload.get("resume")) or state["workflow"].status == WorkflowStatus.NEEDS_INPUT,
                min_alignment=floor,
            )
            blockers = gate["application_blockers"]
            queued_proof = command.payload.get("destination_proof_digest")
            if not blockers and queued_proof and queued_proof != gate["destination_proof_digest"]:
                blockers = ["Application blocked: Destination proof changed after queueing"]
            if blockers:
                reason = ". ".join(blockers)
                # The gate supplies fixed messages and bounded numeric scores.
                record_session_event(self.store, workflow_id, f"{SESSION_BLOCKED} — {reason}",
                                     dedupe_part=command.command_id.removeprefix("cmd_"), _projected=True)
                self.store.record_workflow_events(workflow_id, [{"actor": "APPLICATION_PREP", "message": reason}])
                return state
        manager=getattr(self.application_preparation,'session_manager',None)
        if manager is not None:
            manager.enqueue(workflow_id,resume=bool(command.payload.get('resume')),refresh_answers=command.payload.get('initiated')!='go_apply',intent_key=command.command_id)
        else:
            self.application_preparation.prepare(workflow_id)
        # Preparation persists its own checkpoint; return the latest durable state
        # so the worker records the attempt/checkpoint consistently.
        return self.store.load_graph_state(workflow_id) or {}

    def _execute_application(self, command: WorkflowCommand) -> WorkflowGraphState:
        # Phase 12 owns the browser application executor; APPLY_APPLICATION is
        # unavailable (honest failure) until then.
        from src.workflow.application_executor import ApplicationPlan

        if self.application_executor is None:
            raise RuntimeError("no application executor configured for APPLY_APPLICATION")
        plan = ApplicationPlan.model_validate(command.payload["plan"])
        if not plan.workflow_id:
            raise RuntimeError("application plan is missing a workflow id")
        state = self.store.load_graph_state(plan.workflow_id)
        if state is None:
            raise RuntimeError(f"no durable state for workflow {plan.workflow_id}")

        result = self.application_executor.execute(plan, submit=True)  # type: ignore[attr-defined]
        workflow = state["workflow"].model_copy(deep=True)
        submitted = result.status in {"VERIFIED", "RECONCILING"}
        workflow.application_result = ApplicationResult(
            status=result.status,
            confirmation_ref=result.confirmation_ref,
            submitted_at=utc_now() if submitted else "",
            notes=result.reason,
        )
        updated: WorkflowGraphState = {**state, "workflow": workflow, "application_execution": result}
        # Crash point after the browser submit attempt but before the checkpoint:
        # replay must detect the durable submission and reconcile, not resubmit.
        self._crash(STEP_APPLICATION_SUBMIT)
        return updated


__all__ = [
    "COMMAND_START",
    "COMMAND_RESUME",
    "COMMAND_START_URL",
    "COMMAND_APPLY",
    "COMMAND_PREPARE",
    "STEP_NODE_PERSISTENCE",
    "STEP_CHECKPOINT",
    "STEP_COMPLETE",
    "STEP_APPLICATION_SUBMIT",
    "CRASH_POINTS",
    "InjectedCrash",
    "WorkerResult",
    "decision_to_payload",
    "decision_from_payload",
    "WorkflowWorker",
]


def _configure_console_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
    )


def _default_state_db_path() -> Path:
    # Canonical resolution shared by the UI, the worker, and the Telegram
    # poller: GCE_STATE_DB_PATH, else the per-user operational directory.
    # A previous revision preferred the in-repo db/state.sqlite here while the
    # other processes used the operational DB, so Telegram-queued commands were
    # never claimed. Never diverge again: one function, one file.
    from src.paths import workflow_db_path

    return workflow_db_path()


def _service_for_store(store: WorkflowStore) -> WorkflowService:
    """W9 (H2): thin adapter — the single factory lives in workflow.bootstrap."""
    from src.workflow.bootstrap import service_for_store

    return service_for_store(store)


def _job_lookup_from_store(store: WorkflowStore, job_id: str) -> dict[str, Any] | None:
    if not job_id:
        return None
    for row in getattr(store, "list_jobs", lambda: [])():
        if str(row.get("job_id") or "") == str(job_id):
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            payload.setdefault("company", row.get("company") or "")
            payload.setdefault("title", row.get("title") or "")
            payload.setdefault("url", row.get("url") or "")
            payload.setdefault("id", job_id)
            return payload
    return None


def _service_for_workflow(store: WorkflowStore, workflow_id: str) -> WorkflowService:
    """Build the real resume-tailoring service for a durable workflow.

    The UI process injects this through ``ui_server``. The standalone worker runs
    in a separate process, so it must reconstruct the same graph from durable
    state before processing an approved resume command.
    """
    from src.workflow.approval_service import ApprovalService

    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return _service_for_store(store)
    job = _job_lookup_from_store(store, str(getattr(workflow, "job_id", "") or "")) or {}
    job = {
        **job,
        "target_country": getattr(getattr(workflow, "target_country", None), "value", ""),
        "destination_country_code": getattr(workflow, "destination_country_code", ""),
        "intake_profile_binding": getattr(workflow, "intake_profile_binding", {}),
    }
    try:
        from src.workflow.bootstrap import job_service

        return job_service(store, ApprovalService(store), job)
    except Exception as exc:  # noqa: BLE001 - preserve worker liveness; finalization will report honestly
        if getattr(workflow, "intake_profile_binding", {}):raise
        logger.warning("tailoring service reconstruction failed for %s: %s", workflow_id, exc)
        return _service_for_store(store)


def _service_for_command(store: WorkflowStore, command: WorkflowCommand) -> WorkflowService:
    if command.command_type == COMMAND_START_URL:
        try:
            from src.workflow.approval_service import ApprovalService
            from src.workflow.ui_server import _default_service_factory

            country = str(command.payload.get("target_country") or "US").strip().upper()
            # W9 (H2): the single factory lives in workflow.bootstrap; keep
            # routing through the ``ui_server._default_service_factory`` seam
            # so operators and tests can intercept URL-start construction.
            return _default_service_factory(store, ApprovalService(store))(
                {
                    "url": str(command.payload.get("url") or ""),
                    "target_country": country,
                    "destination_country_code": str(command.payload.get("destination_country_code") or ""),
                    "intake_profile_binding": command.payload.get("intake_profile_binding") or {},
                }
            )
        except Exception as exc:  # noqa: BLE001 - command execution will record the failure
            if command.payload.get("intake_profile_binding"):raise
            logger.warning("URL command service reconstruction failed for %s: %s", command.workflow_id, exc)
            return _service_for_store(store)
    return _service_for_workflow(store, command.workflow_id)


def _set_workflow_status(store: WorkflowStore, workflow_id: str, status: WorkflowStatus, *, error: str = "") -> None:
    state = store.load_graph_state(workflow_id)
    if not state or "workflow" not in state:
        logger.error("Cannot update status for %s: no durable workflow state", workflow_id)
        return
    workflow = state["workflow"].model_copy(deep=True)
    workflow.status = status
    if status in {WorkflowStatus.COMPLETED, WorkflowStatus.PDF_GENERATED}:
        workflow.completed_at = workflow.completed_at or utc_now()
    if error:
        from src.workflow.domain import ErrorCategory, WorkflowError

        workflow.errors = [
            *workflow.errors,
            WorkflowError(
                stage=workflow.current_stage or "FINALIZE",
                category=ErrorCategory.INFRA,
                retryable=False,
                safe_message=error,
            ),
        ]
    updated = {**state, "workflow": workflow}
    store.save_checkpoint(
        workflow.workflow_id,
        workflow.thread_id or workflow.workflow_id,
        updated,
        command_id="worker-finalize",
    )


def _record_semantic_audit(store: WorkflowStore, workflow_id: str) -> None:
    """Persist human-readable agent summaries as durable workflow events."""
    try:
        from src.workflow.review import semantic_audit_entries

        state = store.load_graph_state(workflow_id) or {}
        draft = store.latest_resume_draft(workflow_id)
        entries = semantic_audit_entries(state, draft)
        if entries:
            written = store.record_workflow_events(workflow_id, entries)
            logger.debug("recorded %d semantic audit entries for %s", written, workflow_id)
    except Exception:  # noqa: BLE001 - audit capture must never break finalization
        logger.exception("semantic audit capture failed for %s", workflow_id)


def _notify_resume_pdf_ready(store: WorkflowStore, workflow_id: str) -> None:
    """Queue one Telegram progress notice after an autonomous PDF is ready."""
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return
    try:
        from src.notifications.observer import NotificationObserver

        NotificationObserver(store).observe(
            event_type="resume_pdf_ready",
            workflow_id=workflow_id,
            execution_mode=workflow.execution_mode,
            summary="The tailored resume PDF is ready. Review it in the Web UI.",
            correlation_id=workflow_id,
        )
    except Exception:  # noqa: BLE001 - notification delivery must not block finalization
        logger.exception("resume-ready notification enqueue failed for %s", workflow_id)


def _notify_workflow_attention(store: WorkflowStore, workflow_id: str) -> None:
    """Notify the autonomous operator when a graph stops without an approval."""
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return
    status = getattr(workflow.status, "value", str(workflow.status))
    if status not in {WorkflowStatus.NEEDS_INPUT.value, WorkflowStatus.FAILED.value}:
        return
    error = workflow.errors[-1] if workflow.errors else None
    summary = str(getattr(error, "safe_message", "") or status.replace("_", " ").lower())
    stage = str(getattr(error, "stage", "") or workflow.current_stage or "workflow")
    try:
        from src.notifications.observer import NotificationObserver

        NotificationObserver(store).observe(
            event_type="workflow_attention",
            workflow_id=workflow_id,
            execution_mode=workflow.execution_mode,
            summary=f"{stage}: {summary}",
            correlation_id=f"{workflow_id}:{status}:{stage}",
        )
    except Exception:  # noqa: BLE001 - notifications must not alter workflow state
        logger.exception("workflow attention notification enqueue failed for %s", workflow_id)


def _finalize_workflow(store: WorkflowStore, workflow_id: str) -> None:
    """Render the actual resume PDF, then mark PDF_GENERATED / FAILED."""
    from src.workflow.artifacts import generate_resume_pdf

    _record_semantic_audit(store, workflow_id)
    if not store.latest_resume_draft(workflow_id):
        logger.info("Skipping PDF generation for %s: no tailored resume draft is available", workflow_id)
        _set_workflow_status(
            store,
            workflow_id,
            WorkflowStatus.NEEDS_INPUT,
            error="PDF generation skipped: tailored resume draft was not generated",
        )
        return
    try:
        result = generate_resume_pdf(store, workflow_id)
    except Exception as exc:  # noqa: BLE001 - a render failure must not kill the worker
        logger.exception("PDF generation failed for workflow %s", workflow_id)
        logger.error("Cannot generate PDF for %s: %s", workflow_id, exc)
        _set_workflow_status(store, workflow_id, WorkflowStatus.FAILED, error=f"PDF generation failed: {exc}")
        return
    if not result.get("ok"):
        reason = str(result.get("error") or "unknown error")
        logger.error("Cannot generate PDF: %s", reason)
        from src.workflow.approval_readiness import MATERIAL_AUTHORITY_CHANGED, MATERIAL_REVIEW_REQUIRED
        status = WorkflowStatus.NEEDS_INPUT if reason in {
            "Tailored resume draft was not generated", MATERIAL_REVIEW_REQUIRED, MATERIAL_AUTHORITY_CHANGED,
        } else WorkflowStatus.FAILED
        _set_workflow_status(store, workflow_id, status, error=reason)
        return
    logger.info("PDF renderer produced artifact for workflow %s: %s", workflow_id, result.get("pdf_path"))
    # Compute + persist the explainable alignment report so the review pane can
    # show the exact matched/missing breakdown.
    try:
        from src.workflow.review import ensure_alignment

        state = store.load_graph_state(workflow_id) or {}
        ensure_alignment(store, workflow_id, state)
    except Exception:  # noqa: BLE001 - alignment is advisory
        logger.exception("alignment computation failed for %s", workflow_id)
    _set_workflow_status(store, workflow_id, WorkflowStatus.PDF_GENERATED)
    logger.success("Workflow %s completed. PDF generated at %s", workflow_id, result.get("pdf_path"))  # type: ignore[attr-defined]
    _notify_resume_pdf_ready(store, workflow_id)
    _maybe_queue_preparation(store, workflow_id)


def _render_blocked_resume_review(store: WorkflowStore, workflow_id: str) -> bool:
    """Render a review-only draft without changing validation or apply status."""
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    status = getattr(getattr(workflow, "status", None), "value", workflow.status if workflow is not None else "")
    if workflow is None or status != WorkflowStatus.NEEDS_INPUT.value:
        return False
    if workflow.current_stage not in {"VALIDATE_CLAIMS", "EVALUATE_ALIGNMENT"}:
        return False
    if not store.latest_resume_draft(workflow_id):
        return False
    if any(
        row.get("kind") == "resume_review_pdf" and Path(str(row.get("ref") or "")).is_file()
        for row in store.list_artifacts(workflow_id=workflow_id)
    ):
        return True
    from src.workflow.artifacts import generate_resume_pdf

    try:
        result = generate_resume_pdf(store, workflow_id, review_only=True)
        if not result.get("ok"):
            raise RuntimeError(str(result.get("error") or "renderer returned no PDF"))
        store.record_workflow_events(workflow_id, [{
            "actor": "RENDERER",
            "message": "Review-only PDF generated; claim validation still needs attention. Application preparation is blocked.",
        }])
        logger.info("Review-only PDF generated for blocked workflow %s", workflow_id)
        return True
    except Exception as exc:  # noqa: BLE001 - keep the original validation stop reason
        logger.warning("Review-only PDF unavailable for %s: %s", workflow_id, exc)
        try:
            store.record_workflow_events(workflow_id, [{"actor": "RENDERER", "message": f"Review-only PDF unavailable: {exc}"}])
        except Exception:  # noqa: BLE001
            logger.exception("Could not record review PDF failure for %s", workflow_id)
        return False


def _preparation_enabled() -> bool:
    return str(os.environ.get("GCE_ENABLE_APPLICATION_PREP", "")).strip() in {"1", "true", "TRUE", "yes"}


def _prep_apply_url(store: WorkflowStore, workflow: Any) -> str:
    jd = getattr(workflow, "jd", None)
    source = getattr(jd, "source", None) if jd is not None else None
    url = str(getattr(source, "original_url", "") or "") if source is not None else ""
    if url:
        return url
    job_id = str(getattr(workflow, "job_id", "") or "")
    if job_id:
        try:
            for row in store.list_jobs():
                if str(row.get("job_id") or "") == job_id:
                    return str(row.get("apply_url") or row.get("url") or "")
        except Exception:  # noqa: BLE001 - a lookup failure is a skip, not a crash
            return ""
    return ""


def _maybe_queue_preparation(store: WorkflowStore, workflow_id: str) -> str:
    """Enqueue application preparation after a finalized PDF, with an Activity event.

    Returns the recorded reason. Preparation must never silently stop at
    ``PDF_GENERATED``: it is queued (enabled + apply URL present), or an
    explicit skip reason is recorded.
    """
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return ""
    if not _preparation_enabled():
        message = "Application preparation disabled by configuration"
    elif not _prep_apply_url(store, workflow):
        message = "Application preparation skipped: no application URL"
    else:
        try:
            store.enqueue_command(
                COMMAND_PREPARE,
                workflow_id=workflow_id,
                payload={},
                dedupe_key=f"prepare:{workflow_id}",
            )
            message = "Application preparation queued"
        except Exception as exc:  # noqa: BLE001 - the failure itself must be visible
            message = f"Application preparation failed: {exc}"
    try:
        store.record_workflow_events(workflow_id, [{"actor": "APPLICATION_PREP", "message": message}])
    except Exception:  # noqa: BLE001 - audit capture must never break finalization
        logger.exception("preparation audit capture failed for %s", workflow_id)
    logger.info("Preparation decision for %s: %s", workflow_id, message)
    return message


def _live_submit_profile(store: WorkflowStore, workflow: Any) -> Any:
    """Build the candidate profile for a live APPLICATION_SUBMIT (G4 session 3).

    Mirrors the preparation profile_provider exactly (same construction, same
    precedence human > vault > profile): base resume for the workflow's
    country/domain, employment backfill, then human-saved answers + vault into
    ``approved_application_answers``. The executor's live gate refuses without
    a profile; a construction failure returns None (honest BLOCKED) — never a
    fabricated candidate.
    """
    from src.workflow.passport_sections import profile_for_workflow
    canonical = profile_for_workflow(store, workflow)
    from src.agents.profile_selection import selected_domain_from_workflow
    from src.ingestion.candidate_evidence import profile_and_evidence_from_resume
    from src.workflow.artifacts import resolve_base_resume
    from src.workflow.domain import resume_country_code

    country = str(getattr(workflow, "destination_country_code", "") or resume_country_code(workflow))
    domain = selected_domain_from_workflow(workflow)
    base_path = __import__("src.workflow.intake_profiles",fromlist=["workflow_base"]).workflow_base(workflow,country,domain) if getattr(workflow,"intake_profile_binding",{}) else resolve_base_resume(country, domain)
    if base_path is None and canonical is None:
        return None
    profile, _evidence = (canonical, []) if canonical is not None else profile_and_evidence_from_resume(
        country,
        resume_path=base_path,
    )
    if canonical is None and not profile.employment and str(base_path).lower().endswith(".docx"):
        from src.ingestion.resume_employment import employment_from_docx

        try:
            profile = profile.model_copy(update={"employment": employment_from_docx(base_path)})
        except (ValueError, OSError):
            pass  # an unfamiliar resume layout is honest Needs Input
    # G4 session 3: the executor revalidates plan answers against the profile's
    # approved answers. The plan is built by preparation from a profile whose
    # approved_application_answers include (a) cross-workflow saved answers,
    # (b) THIS workflow's resolved human answers keyed by canonical_key, and
    # (c) those same human answers keyed by the page's RAW question text when
    # no canonical key exists (the free-text draft, the selection-criteria
    # confirmation, chrome like the login probe). Mirror preparation's
    # _with_human_answers exactly — human rows are the durable truth and
    # precedence is human > vault > profile (04 §4.1).
    answers: dict[str, Any] = dict(getattr(profile, "approved_application_answers", {}) or {})
    human_keys: set[str] = set()
    try:
        from src.workflow.application_questions import ApplicationQuestionService, answer_from_row

        service = ApplicationQuestionService(store)
        for row in service.list_questions(str(getattr(workflow, "workflow_id", ""))):
            if str(row.get("status") or "") != "resolved":
                continue
            key = str(row.get("canonical_key") or "")
            human = None
            try:
                human = service._human_answer(str(row.get("question_id") or ""))
            except Exception:  # noqa: BLE001 - fall through to the row value
                human = None
            human_value: Any = None
            if human is not None and human.get("value_json") not in (None, ""):
                try:
                    human_value = json.loads(str(human["value_json"]))
                except Exception:  # noqa: BLE001 - fall through to the row value
                    human_value = None
            # (b) canonical-keyed merge: the human row or the row's own value
            if key:
                if human_value is not None:
                    answers[key] = human_value
                    human_keys.add(key)
                elif str(row.get("answer_source") or "") == "user_response":
                    answers[key] = answer_from_row(row)
                    human_keys.add(key)
            # (c) raw question-text merge so executor._check_answers — which
            # compares by the plan's question text — can reverify this
            # workflow's per-application answers verbatim.
            text = str(row.get("question") or "").strip()
            if text:
                raw = human_value
                if raw is None and str(row.get("answer_source") or "") == "user_response":
                    raw = answer_from_row(row)
                if isinstance(raw, list):
                    raw = raw[0] if len(raw) == 1 and not isinstance(raw[0], (dict, list)) else None
                if raw is not None and not isinstance(raw, (dict, float)):
                    answers[text] = raw
    except Exception:  # noqa: BLE001 - answer merge must never block the profile build
        pass
    try:
        from src.agents.answer_vault import vault_answers_for

        destination = application_country_code(workflow)
        vault = vault_answers_for(store, profile_id=str(getattr(profile, "profile_id", "") or ""), country_code=destination)
        for key, value in vault.items():
            # Human rows already merged keep precedence (human > vault). The
            # DEMOGRAPHIC_KEYS skip of the profile_provider fill pipeline does
            # NOT apply here: this profile only feeds the executor's
            # revalidation of an already operator-approved plan, and these
            # vault rows are user_approved + safe_for_auto_use explicit
            # operator data (e.g. gender 'Male' from the GE opt-in).
            if str(key) not in human_keys:
                answers.setdefault(str(key), str(value))
    except Exception:  # noqa: BLE001 - a vault problem must never block the profile build
        pass
    return profile.model_copy(update={"approved_application_answers": answers})


def _application_executor_from_env(store: WorkflowStore) -> object | None:
    """Build the shared application executor from the environment.

    Dry-run is the default: live submission requires an explicit
    ``GCE_ALLOW_LIVE_SUBMIT=1``. Returning ``None`` (construction failure)
    preserves the honest ``APPLY_APPLICATION`` failure path.
    """
    live = str(os.environ.get("GCE_ALLOW_LIVE_SUBMIT", "")).strip().lower() in {"1", "true", "yes"}
    try:
        from src.workflow.application_executor import ApplicationExecutor
        from src.workflow.approval_service import ApprovalService

        return ApplicationExecutor(
            store=store,
            approval_service=ApprovalService(store),
            dry_run=not live,
            live_enabled=live,
        )
    except Exception as exc:  # noqa: BLE001 - executor stays optional
        logger.warning("application executor unavailable: %s", exc)
        return None


def _peek_runnable_command(store: WorkflowStore, *, now: str | None = None) -> WorkflowCommand | None:
    """The oldest runnable command (pending and due, or lease-expired)."""
    now_iso = now or utc_now()
    for command in store.list_commands():
        if command.status == "pending" and (not command.available_at or command.available_at <= now_iso):
            return command
        if (
            command.status == "leased"
            and command.lease_expires_at
            and command.lease_expires_at <= now_iso
        ):
            return command
    return None


def _approved_resume_apply_stop(store: WorkflowStore, workflow_id: str) -> bool:
    """True when a NEEDS_INPUT stop is the disabled-AUTHORIZE stop after approval.

    The resume approval has already been granted whenever the graph reaches
    AUTHORIZE_APPLICATION (the approved gate routes there), and that node is
    intentionally unwired in this phase - the graph's honest stop contract
    (tests/test_interrupt_gates.py). The approved draft is final, so
    finalization must still run; the apply phase stays operator-driven through
    Go Apply (RUNBOOK 8.1 A step 2). Any other NEEDS_INPUT stop (claims,
    alignment, human input) keeps the skip.
    """
    from src.workflow.graph import STAGE_AUTHORIZE

    try:
        state = store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
        if workflow is None:
            return False
        status = getattr(getattr(workflow, "status", None), "value", "") or str(getattr(workflow, "status", "") or "")
        stage = str(getattr(workflow, "current_stage", "") or "")
        return status == WorkflowStatus.NEEDS_INPUT.value and stage == STAGE_AUTHORIZE
    except Exception:  # noqa: BLE001 - the skip-and-log path must never crash
        return False


def _run_worker_iteration(store: WorkflowStore) -> str:
    """Process one runnable command of ANY type; finalize only resume commands.

    Returns the processed command type, or ``"idle"``/``"paused"``. This is the
    body of the standalone loop, factored out so release tests can drive the
    exact production path without an infinite loop.
    """
    return _run_worker_pool_iteration(store, concurrency=1)


def _run_worker_pool_iteration(store: WorkflowStore, *, concurrency: int = 1) -> str:
    """Claim up to ``concurrency`` runnable commands and run them in parallel.

    Independent workflows execute concurrently (independent LLM pipelines);
    commands of the *same* workflow stay strictly serial via the claim-time
    workflow exclusion. Each slot claims under its own worker id and settles
    under the same id (W10 lease-owner validation). Resume-command
    finalization (PDF, application-prep queueing, notifications) runs on the
    main thread after each command settles, in FIFO claim order. Cross-process
    exclusivity remains the lease's job; in-process long commands are protected
    by the per-command lease heartbeat.
    """
    from src.workflow import agent_control

    if agent_control.is_paused():
        logger.info("Agent is paused; not claiming new work.")
        return "paused"

    claimed: list[tuple[WorkflowCommand, str]] = []
    busy_workflows: set[str] = set()
    for _ in range(max(1, int(concurrency))):
        slot_worker_id = f"pool-{uuid.uuid4().hex[:8]}"
        command = store.claim_command(
            slot_worker_id,
            lease_seconds=60.0,
            exclude_workflow_ids=sorted(busy_workflows),
        )
        if command is None:
            break
        claimed.append((command, slot_worker_id))
        busy_workflows.add(command.workflow_id)
    if not claimed:
        return "idle"
    for command, _slot in claimed:
        logger.info("Pool claimed %s for workflow %s", command.command_type, command.workflow_id)

    def _execute(command: WorkflowCommand, slot_worker_id: str) -> tuple[WorkerResult | None, WorkflowCommand | None]:
        try:
            service = _service_for_command(store, command)
            worker = WorkflowWorker(
                store,
                service,
                worker_id=slot_worker_id,
                application_executor=_application_executor_from_env(store),
                application_preparation=_application_preparation_from_env(store),
            )
        except Exception:  # Setup failed before any workflow action.
            logger.error("service setup failed for command %s", command.command_id)
            store.fail_command(command.command_id, slot_worker_id,
                "Service setup failed; review pinned profile and configuration.", retry=False)
            return None, None
        return worker.process_claimed(command)

    results: dict[str, tuple[WorkerResult | None, WorkflowCommand | None]] = {}
    if len(claimed) == 1:
        command, slot = claimed[0]
        results[command.command_id] = _execute(command, slot)
    else:
        threads = []
        for command, slot in claimed:
            def _target(cmd: WorkflowCommand = command, sid: str = slot) -> None:
                try:
                    results[cmd.command_id] = _execute(cmd, sid)
                except Exception:  # noqa: BLE001 - process_claimed already recorded the failure; keep siblings alive
                    logger.exception("pool execution failed for command %s", cmd.command_id)
            thread = threading.Thread(target=_target, name=f"pool-{command.command_id[-8:]}")
            threads.append(thread)
            thread.start()
        for thread in threads:
            thread.join()

    processed = "idle"
    for command, _slot in claimed:  # FIFO settlement order for finalization side effects
        result, settled = results.get(command.command_id, (None, None))
        if result is None or settled is None:
            continue
        processed = str(settled.command_type)
        if settled.command_type == COMMAND_RESUME:
            # A resume command can complete its ledger entry while the graph is
            # blocked on claim validation, alignment, or human input. Never turn
            # that draft into a misleading "tailored PDF" or start application prep.
            blocked = result.status in {"NEEDS_INPUT", "FAILED", "RECONCILING", "WAITING_APPROVAL", "HELD", "CANCELLED"}
            if blocked and result.status == "NEEDS_INPUT" and _approved_resume_apply_stop(store, result.workflow_id):
                # W23d: the graph's honest disabled-AUTHORIZE_APPLICATION stop
                # happens *after* approve_tailored_resume - the draft is final,
                # only the apply phase is not graph-driven in this phase
                # (RUNBOOK 8.1 A step 2: "approve the resume, let the PDF
                # finalize"; Go Apply is unlocked by PDF_GENERATED).
                blocked = False
            if blocked:
                logger.info("Skipping approved PDF finalization for %s: workflow status is %s", result.workflow_id, result.status)
            else:
                _finalize_workflow(store, result.workflow_id)
        if settled.command_type in {COMMAND_START, COMMAND_START_URL, COMMAND_RESUME} and result.status == "NEEDS_INPUT":
            _render_blocked_resume_review(store, result.workflow_id)
        if settled.command_type in {COMMAND_START, COMMAND_START_URL, COMMAND_RESUME}:
            _notify_workflow_attention(store, result.workflow_id)
    return processed


def _reconcile_pdf_generated_preparation(store: WorkflowStore, *, limit: int = 100) -> int:
    """Queue/record application-prep decisions for PDFs finalized before this hotfix.

    The normal path runs immediately after PDF generation. This startup sweep is
    idempotent and only covers already-finalized workflows, so old PDF_GENERATED
    rows no longer remain silent after the worker is restarted on current code.
    """
    reconciled = 0
    for case in store.list_cases():
        if reconciled >= max(0, int(limit)):
            break
        if str(case.get("status") or "").upper() != WorkflowStatus.PDF_GENERATED.value:
            continue
        workflow_id = str(case.get("workflow_id") or "")
        if not workflow_id:
            continue
        _maybe_queue_preparation(store, workflow_id)
        reconciled += 1
    if reconciled:
        logger.info("Reconciled application preparation for %d PDF_GENERATED workflows", reconciled)
    return reconciled


def _reconcile_blocked_resume_reviews(store: WorkflowStore, *, limit: int = 100) -> int:
    """Backfill review PDFs for already-blocked claim-validation workflows."""
    created = 0
    scanned = 0
    for case in store.list_cases():
        if scanned >= max(0, int(limit)):
            break
        if str(case.get("status") or "").upper() != WorkflowStatus.NEEDS_INPUT.value:
            continue
        scanned += 1
        created += int(_render_blocked_resume_review(store, str(case.get("workflow_id") or "")))
    return created


def _portal_credentials_from_env() -> dict[str, str]:
    """W13 (T5): read operator-local portal credentials (never logged).

    One JSON file (GCE_PORTAL_CREDENTIALS_FILE) — same trust pattern as
    GCE_GMAIL_CLIENT_SECRETS_FILE. Keys are lowercased; values are returned
    as-is and flow only through the G16 provider chain into the browser.
    """
    from pathlib import Path as _Path

    path = str(os.environ.get("GCE_PORTAL_CREDENTIALS_FILE", "") or "").strip()
    data = json.loads(_Path(path).read_text(encoding="utf-8")) if path else {}
    if not isinstance(data, dict):
        raise ValueError("portal credentials file must contain a JSON object")
    credentials = {str(k).strip().lower(): str(v) for k, v in data.items() if str(k).strip()}
    # Operator-authorized trials can grant registration for exact career-site
    # tenant keys without enabling it for every workflow sharing credentials.
    tenants = str(os.environ.get('GCE_WORKDAY_REGISTRATION_TENANTS', '') or '').strip()
    if tenants:
        credentials['registration_tenants'] = tenants
    return credentials

def _application_preparation_from_env(store: WorkflowStore) -> object | None:
    """Build the shared preparation service when the operator enables it.

    Disabled by default so the worker never spawns a real browser unless asked.
    """
    if not _preparation_enabled():
        return None
    try:
        from src.workflow.application_preparation import ApplicationPreparationService
        from src.workflow.approval_service import ApprovalService
        from src.workflow.browser_bridge import BrowserBridge
        from src.agents.profile_selection import selected_domain_from_workflow
        from src.ingestion.candidate_evidence import profile_and_evidence_from_resume
        from src.workflow.artifacts import resolve_base_resume
        from src.workflow.domain import resume_country_code

        def bridge_factory(workflow: Any) -> Any:
            # W11 (T4): Go Apply sessions run headed when the operator asks
            # (GCE_APPLY_HEADED=1). The Node side already falls back to the
            # system Chrome channel when the bundled build is absent; env vars
            # reach the child process through the transport's env merge.
            extra_env: dict[str, str] = {}
            if str(os.environ.get("GCE_APPLY_HEADED", "")).strip().lower() in {"1", "true", "yes", "on"}:
                extra_env["GCE_BROWSER_HEADLESS"] = "false"
            if extra_env:
                from src.workflow.browser_bridge import StdioTransport

                return BrowserBridge(StdioTransport(env=extra_env))
            return BrowserBridge()

        def profile_provider(workflow: Any) -> Any:
            from src.workflow.passport_sections import profile_for_workflow
            canonical = profile_for_workflow(store, workflow)
            if canonical is not None:
                return canonical
            country = str(getattr(workflow, "destination_country_code", "") or resume_country_code(workflow))
            domain = selected_domain_from_workflow(workflow)
            base_path = __import__("src.workflow.intake_profiles",fromlist=["workflow_base"]).workflow_base(workflow,country,domain) if getattr(workflow,"intake_profile_binding",{}) else resolve_base_resume(country, domain)
            if base_path is None:
                return None
            profile, _evidence = profile_and_evidence_from_resume(
                country,
                resume_path=base_path,
            )
            if not profile.employment and str(base_path).lower().endswith(".docx"):
                from src.ingestion.resume_employment import employment_from_docx

                try:
                    profile = profile.model_copy(update={'employment': employment_from_docx(base_path)})
                except (ValueError, OSError):
                    pass  # an unfamiliar resume layout is honest Needs Input
            # S1: reusable human answers are not profile facts. The shared
            # resolver consults approved scoped Vault/learning authority; the
            # page-bound human provider supplies current-workflow corrections.
            # Flattening either into profile fallback discards that authority.
            return profile

        otp_reader = None
        if str(os.environ.get("GCE_GMAIL_OTP_ENABLED", "")).strip().lower() in {"1", "true", "yes"}:
            try:
                from src.notifications.gmail_otp import GmailOtpReader

                otp_reader = GmailOtpReader.from_env()
            except Exception as exc:  # noqa: BLE001 - preparation remains available for manual review
                logger.warning("Gmail OTP reader unavailable; verification will stop for manual attention: %s", exc)

        # W13 (T5, plan 10 §4 W3/W4): locally stored tenant credentials — one
        # operator-local JSON file via GCE_PORTAL_CREDENTIALS_FILE (same
        # pattern as GCE_GMAIL_CLIENT_SECRETS_FILE; contents never logged,
        # values never persisted by the engine). Absent → sign-in walls stop
        # honestly for a human (the provider raises NeedsInputForField).
        try:
            portal_credentials = _portal_credentials_from_env()
        except Exception as exc:  # noqa: BLE001 - a bad credentials file must never disable preparation
            logger.warning("portal credentials file ignored: %s", exc)
            portal_credentials = {}

        # Phase 8C review: the 8C disclosure scope is never ambient. The
        # normal worker stays 8B-only unless the operator explicitly opts a
        # run into the authorized disclosure flow via GCE_INCLUDE_DISCLOSURES.
        include_disclosures = str(os.environ.get("GCE_INCLUDE_DISCLOSURES", "")).strip().lower() in {"1", "true", "yes", "on"}
        if include_disclosures:
            logger.warning("application preparation disclosure scope enabled via GCE_INCLUDE_DISCLOSURES")
        service = ApplicationPreparationService(
            store,
            ApprovalService(store),
            bridge_factory=bridge_factory,
            profile_provider=profile_provider,
            job_lookup=lambda job_id: _job_lookup_from_store(store, job_id),
            otp_reader=otp_reader,
            portal_credentials=portal_credentials,
            check_duplicates=True,
            require_resume_binding=True,
            include_disclosures=include_disclosures,
        )
        from src.workflow.session_runtime import manager_for
        service.session_manager=manager_for(service)
        return service
    except Exception as exc:  # noqa: BLE001 - preparation stays optional
        logger.warning("application preparation unavailable: %s", exc)
        return None


def _expired_lease_watchdog(store: WorkflowStore, *, max_attempts: int = 5) -> int:
    """Fail leased commands whose lease expired long ago and was never renewed.

    Safety net for a worker process that died mid-command (or a hung model
    call later killed): its command stays ``leased`` forever and — because
    claim order is FIFO by created_at — every later command queues behind it.
    ``claim_command`` re-claims expired leases, but a lease whose owner is
    gone and whose attempts are exhausted must be failed explicitly so the
    queue can drain. Only leases expired for several minutes are touched, so
    an in-progress slow command (renewing within its lease) is never disturbed.
    """
    from datetime import timedelta

    from src.db.store.base import _shift_seconds

    cutoff = _shift_seconds(utc_now(), -300.0)
    recovered = 0
    for command in store.list_commands():
        if command.status != "leased":
            continue
        if not command.lease_expires_at or command.lease_expires_at > cutoff:
            continue
        if command.attempts >= max_attempts:
            store.fail_command(
                command.command_id,
                command.lease_owner or "watchdog",
                f"lease expired at {command.lease_expires_at} with no renewal after {command.attempts} attempts; "
                "watchdog failed the command so the queue can drain (workflow may be re-approved)",
                retry=False,
            )
            logger.warning(
                "Watchdog: failed stale command %s (%s for %s) after %s attempts",
                command.command_id, command.command_type, command.workflow_id, command.attempts,
            )
            recovered += 1
        else:
            store.expire_leases(now=cutoff)
            logger.warning(
                "Watchdog: released expired lease on %s (%s for %s) after %s attempts",
                command.command_id, command.command_type, command.workflow_id, command.attempts,
            )
            recovered += 1
    return recovered


def main() -> int:
    _configure_console_logging()
    from src.paths import load_project_env, log_state_db_startup

    load_project_env()
    from src.db.backup import RESTORE_MARKER

    state_path = _default_state_db_path()
    if (Path(state_path).resolve().parent / RESTORE_MARKER).exists():
        logger.error("Worker startup refused for an isolated restore drill")
        return 2
    log_state_db_startup(logger.info, "Worker")
    store = WorkflowStore(state_path)
    _reconcile_pdf_generated_preparation(store)
    _reconcile_blocked_resume_reviews(store)
    try:
        worker_concurrency = max(1, min(8, int(str(os.environ.get("GCE_WORKER_CONCURRENCY", "1")).strip() or "1")))
    except ValueError:
        worker_concurrency = 1
    logger.info(
        "Global Career Engine Worker started. Polling for approved workflows... (concurrency=%d)",
        worker_concurrency,
    )
    # stage-6: daily discovery scheduler (no-op unless GCE_ENABLE_DISCOVERY=1
    # and discovery.enabled are both on; registered after the worker pool).
    try:
        from src.workflow.bootstrap import start_discovery_scheduler_if_enabled

        start_discovery_scheduler_if_enabled(store)
    except Exception:  # noqa: BLE001 - scheduler must never take the worker down
        logger.exception("discovery scheduler registration failed")
    # W21 (plan doc 12 rung 2): nightly autopilot scheduler — no-op unless
    # GCE_AUTOPILOT_ENABLED and autopilot.enabled are both on; registered
    # under the same must-never-take-the-worker-down discipline.
    try:
        from src.workflow.bootstrap import start_autopilot_scheduler_if_enabled

        start_autopilot_scheduler_if_enabled(store)
    except Exception:  # noqa: BLE001 - scheduler must never take the worker down
        logger.exception("autopilot scheduler registration failed")
    last_watchdog = 0.0
    try:
        while True:
            try:
                now_mono = time.monotonic()
                if now_mono - last_watchdog > 120:
                    last_watchdog = now_mono
                    _expired_lease_watchdog(store)
                    # W16 (plan 11 §4.2): fail headed apply sessions whose
                    # heartbeat went silent (worker died mid-run). Exempts
                    # TAKEOVER/NEEDS_INPUT (human-paced) and never touches a
                    # workflow that is not canonically RUNNING.
                    try:
                        from src.workflow.apply_session import sweep_stale_apply_sessions

                        stale = sweep_stale_apply_sessions(store)
                        if stale:
                            logger.warning("Apply-session watchdog: marked %d stale session(s) FAILED(waiting_state_lost)", stale)
                    except Exception:  # noqa: BLE001 - the sweep must never take the worker down
                        logger.exception("apply-session staleness sweep failed")
                outcome = _run_worker_pool_iteration(store, concurrency=worker_concurrency)
                if outcome in {"idle", "paused"}:
                    logger.debug("No runnable commands found. Sleeping...")
                    time.sleep(5)
            except Exception:
                logger.exception("Worker polling iteration failed")
                time.sleep(5)
    except KeyboardInterrupt:
        logger.info("Global Career Engine Worker stopped.")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
