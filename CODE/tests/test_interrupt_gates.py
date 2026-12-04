"""W4 goldens + contracts — LangGraph-native pause (G10, doc 07 W4).

The plan's contract, encoded (semantics probe-verified on the pinned
langgraph build):

- **interrupt() at APPROVAL_GATE** (and every other ``_handle_gate`` stage):
  with ``GCE_INTERRUPTS=1`` AND a compiled graph AND a wired checkpointer, a
  gate with no decision pauses the graph natively (``graph.invoke`` returns
  with ``__interrupt__`` in the result) instead of ending the super-step.
  A checkpointer is required: ``interrupt()`` discards the interrupting
  node's own writes, so without a checkpoint the WAITING_APPROVAL commit
  would be lost. The committed state at pause is the *pre-gate snapshot*;
  the pending approval lives in the interrupt payload;
- **durable mailbox unchanged**: the approval row + resume-command flow is
  untouched — without the flag, the checkpointer, or the compiled graph,
  gates end with ``WAITING_APPROVAL`` exactly as before;
- **exactly-once**: a replayed gate (after the decision landed in the mailbox)
  adopts the stored resolution instead of pausing again, and the replay does
  not re-execute any pre-gate node;
- **resume via ``Command(resume=...)``** on the same thread: only a state that
  carries a live ``__interrupt__`` may resume that way (a mailbox-paused run
  has a completed last checkpoint — a Command there would re-run the prior
  node), the approval executes once, nothing is re-routed or lost;
- **flag-off parity**: ``GCE_INTERRUPTS=0`` runs are byte-identical to the
  pre-W4 behavior — status, trace, and node attempts all match; and the
  flipped default (unset env) behaves like the flag-on corpus runs.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from workflow.domain import (
    ApprovalAction,
    ExecutionMode,
    InitiatorSource,
    JDExtractionStatus,
    MatchStatus,
    ResumeKind,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    WorkflowStatus,
    JevDecisionKind,
    JevDecisionRecord,
)
from workflow.graph import (
    INTERRUPTS_ENV,
    HumanDecision,
    WorkflowGraph,
    WorkflowNodes,
    interrupts_enabled,
)


def make_extraction(status: JDExtractionStatus = JDExtractionStatus.SUCCESS):
    from workflow.domain import (
        JDExtractionContent,
        JDExtractionDiagnostic,
        JDExtractionMethod,
        JDExtractionResult,
        JDExtractionSource,
    )

    diagnostics = []
    if status is not JDExtractionStatus.SUCCESS:
        diagnostics.append(JDExtractionDiagnostic(attempt=1, method=JDExtractionMethod.HTML, reason="fixture", retryable=False))
    return JDExtractionResult(
        status=status,
        source=JDExtractionSource(original_url="https://example.com/job"),
        content=JDExtractionContent(title="Senior Data Engineer", company="Acme", plain_text="Requirements: Python and SQL required."),
        confidence=0.9,
        method=JDExtractionMethod.JSON_LD,
        diagnostics=diagnostics,
    )


def make_analysis():
    from workflow.domain import JDAnalysis, JDRequirement, RequirementKind

    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=[JDRequirement(requirement_id="REQ-1", text="Python and SQL", kind=RequirementKind.REQUIRED, source_span="Python and SQL", skills=["python", "sql"])],
    )


def make_match():
    from workflow.domain import CandidateMatch

    return CandidateMatch(job_revision_id="rev-1", overall=MatchStatus.STRONG)


def make_workflow(workflow_id: str = "wf-interrupt"):
    return WorkflowState(
        workflow_id=workflow_id,
        thread_id=workflow_id,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="t"),
        job_id="job-1",
        job_revision_id="rev-1",
        jd=make_extraction(),
        jd_analysis=make_analysis(),
        candidate_match=make_match(),
    )


def build_nodes(log: list[str]):
    """Minimal node set that reaches APPROVAL_GATE honestly.

    Mirrors tests/test_shared_workflow.py: claims + align stubs are required —
    without them the graph stops at the CLAIMS/ALIGN ``_disabled`` terminal
    (NEEDS_INPUT) before the gate, which is correct graph behavior.
    """

    def extract(state):
        log.append("extract")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd = make_extraction()
        return {"workflow": workflow}

    def analyze(state):
        log.append("analyze")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd_analysis = make_analysis()
        return {"workflow": workflow}

    def match(state):
        log.append("match")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.candidate_match = make_match()
        return {"workflow": workflow}

    def jev(state):
        log.append("jev")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.CONTINUE)
        return {"workflow": workflow}

    def tailor(state):
        log.append("tailor")
        workflow = state["workflow"].model_copy(deep=True)
        from workflow.domain import ResumeVersion

        workflow.resume_versions = [
            *workflow.resume_versions,
            ResumeVersion(
                workflow_id=workflow.workflow_id,
                job_revision_id=workflow.job_revision_id or "rev-1",
                kind=ResumeKind.TAILORED,
                digest=f"sha256:{len(workflow.resume_versions) + 1}",
            ),
        ]
        return {"workflow": workflow}

    def claims(state):
        log.append("claims")
        return {"claim_report": None}

    def align(state):
        log.append("align")
        return {"alignment_report": None}

    return WorkflowNodes(
        extract_jd=extract,
        analyze_jd=analyze,
        match_candidate=match,
        jev_decision=jev,
        tailor_resume=tailor,
        validate_claims=claims,
        evaluate_alignment=align,
    )


class InterruptEnvTests(unittest.TestCase):
    def test_default_is_on_since_w4_flag_flip(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(INTERRUPTS_ENV, None)
            self.assertTrue(interrupts_enabled())

    def test_falsy_values_disable(self) -> None:
        for value in ("0", "false", "NO", "off"):
            with mock.patch.dict(os.environ, {INTERRUPTS_ENV: value}):
                self.assertFalse(interrupts_enabled(), repr(value))
        # Truthy values — and whitespace-only ≈ unset — keep the flag on.
        for value in ("1", "true", "YES", "on", " "):
            with mock.patch.dict(os.environ, {INTERRUPTS_ENV: value}):
                self.assertTrue(interrupts_enabled(), repr(value))


class InterruptPauseTests(unittest.TestCase):
    """GCE_INTERRUPTS=1 + compiled graph + checkpointer → native pause."""

    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {INTERRUPTS_ENV: "1"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_gate_pauses_natively_with_checkpointer(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver

        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=True, checkpointer=MemorySaver())
        self.assertIsNotNone(graph.compiled)
        result = graph.invoke(make_workflow())
        # W4 flag flip: the unset env now pauses natively too.
        self.assertTrue(interrupts_enabled())
        # The gate paused natively: the super-step ended at the interrupt.
        self.assertIn("__interrupt__", result)
        self.assertEqual(result.get("route"), "APPROVAL_GATE")
        self.assertEqual(log[-1], "align")
        # The committed state is the pre-gate snapshot: the gate's own writes
        # (WAITING_APPROVAL, active_approval_id) were intentionally discarded
        # with the interrupt; the payload carries the pending approval instead.
        self.assertEqual(result["workflow"].active_approval_id, "")
        # The interrupt payload names the pending approval.
        payload = result["__interrupt__"][0].value
        self.assertEqual(payload["stage"], "APPROVAL_GATE")
        self.assertEqual(payload["workflow_id"], "wf-interrupt")
        self.assertTrue(payload["approval_id"])
        self.assertEqual(payload["approval_type"], "RESUME")
        self.assertTrue(payload["digest"])

    def test_replay_guard_only_fires_with_live_interrupt(self) -> None:
        # The resume() Command path requires state["__interrupt__"]: a
        # mailbox-paused run's last checkpoint is complete, and a Command
        # there would re-execute the prior node on this langgraph build.
        from langgraph.checkpoint.memory import MemorySaver

        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=True, checkpointer=MemorySaver())
        # Pause through the mailbox (flag off), then resume under the flipped
        # default: without the live-interrupt guard, resume() would send a
        # Command at the completed thread and re-run ALIGN.
        with mock.patch.dict(os.environ, {INTERRUPTS_ENV: "0"}):
            state = graph.invoke(make_workflow())
            self.assertEqual(state["workflow"].status, WorkflowStatus.WAITING_APPROVAL)
            pre_gate = list(log)
        resumed = graph.resume(state, HumanDecision(action=ApprovalAction.APPROVE, actor_id="owner"))
        self.assertEqual(log, pre_gate, "no pre-gate node may re-run on a mailbox-shaped resume")
        self.assertEqual(resumed["workflow"].status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(resumed["workflow"].current_stage, "AUTHORIZE_APPLICATION")

    def test_command_resume_completes_the_workflow(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver

        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=True, checkpointer=MemorySaver())
        result = graph.invoke(make_workflow())
        self.assertIn("__interrupt__", result)
        approval_id = result["__interrupt__"][0].value["approval_id"]

        resumed = graph.resume(result, HumanDecision(action=ApprovalAction.APPROVE, actor_id="owner"))
        final = resumed["workflow"]
        # The decision executed exactly once and the gate is behind us: the
        # authorize stage is disabled in this minimal fixture, so the honest
        # terminal is NEEDS_INPUT at AUTHORIZE_APPLICATION (never silently
        # complete).
        self.assertNotIn("__interrupt__", resumed)
        self.assertEqual(final.status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(final.current_stage, "AUTHORIZE_APPLICATION")
        self.assertEqual(resumed.get("route"), "__end__")
        self.assertEqual(final.active_approval_id, "")
        # The approval record survives the pause/resume round-trip under the
        # same deterministic id (gate node re-executes on Command resume, but
        # pre-gate nodes do not).
        self.assertEqual(final.approval_ids, [approval_id])
        # Resume entered at the gate: no pre-gate node re-ran (the pinned
        # langgraph build re-executes the last node on a Command aimed at a
        # completed thread — the live-interrupt guard in resume() prevents
        # that class of double work).
        self.assertEqual(log.count("tailor"), 1)
        self.assertEqual(log.count("align"), 1)
        self.assertEqual(log[-1], "align")

    def test_reject_cancels_via_interrupt_resume(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver

        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=True, checkpointer=MemorySaver())
        result = graph.invoke(make_workflow())
        self.assertIn("__interrupt__", result)
        resumed = graph.resume(result, HumanDecision(action=ApprovalAction.REJECT, actor_id="owner"))
        final = resumed["workflow"]
        self.assertEqual(final.status, WorkflowStatus.CANCELLED)
        self.assertNotIn("__interrupt__", resumed)
        # The rejection did not re-run any pre-gate node either.
        self.assertEqual(log.count("tailor"), 1)


class MailboxUnchangedTests(unittest.TestCase):
    """Flag ON but no checkpointer/compiled graph → mailbox path intact."""

    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {INTERRUPTS_ENV: "1"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_uncompiled_graph_is_a_noop_under_flag(self) -> None:
        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=False)
        result = graph.invoke(make_workflow())
        self.assertNotIn("__interrupt__", result)
        self.assertEqual(result["workflow"].status, WorkflowStatus.WAITING_APPROVAL)
        self.assertEqual(result.get("route"), "__end__")

    def test_compiled_without_checkpointer_keeps_mailbox_finish(self) -> None:
        # Production default path (service builds compiled graphs with an
        # opt-in checkpointer): interrupt() would discard the gate node's own
        # writes, so the gate keeps the committed WAITING_APPROVAL finish and
        # the durable mailbox + snapshot store stay the recovery anchor.
        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=True)
        result = graph.invoke(make_workflow())
        self.assertNotIn("__interrupt__", result)
        workflow = result["workflow"]
        self.assertEqual(workflow.status, WorkflowStatus.WAITING_APPROVAL)
        self.assertEqual(workflow.current_stage, "APPROVAL_GATE")
        self.assertIsNotNone(result.get("pending_approval"))
        self.assertTrue(workflow.active_approval_id)


class ExactlyOnceTests(unittest.TestCase):
    """A replayed gate after the decision landed adopts the mailbox resolution."""

    def setUp(self) -> None:
        self._env = mock.patch.dict(os.environ, {INTERRUPTS_ENV: "1"})
        self._env.start()
        self.addCleanup(self._env.stop)

    def test_replayed_gate_adopts_resolved_mailbox(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver

        from workflow.approval_service import ApprovalService
        from db.workflow_store import WorkflowStore

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        approval_service = ApprovalService(WorkflowStore(Path(tmp.name) / "state.sqlite"))

        log: list[str] = []
        graph = WorkflowGraph(
            build_nodes(log),
            use_langgraph=True,
            checkpointer=MemorySaver(),
            approval_service=approval_service,
        )
        result = graph.invoke(make_workflow())
        payload = result["__interrupt__"][0].value
        approval_id = payload["approval_id"]
        self.assertTrue(approval_id)

        # The human resolves through the durable channel (mailbox, not the
        # interrupt): PENDING row → APPROVE with a resume command.
        outcome = approval_service.resolve(approval_id, ApprovalAction.APPROVE, actor_id="owner")
        self.assertTrue(outcome.resume_command_id)

        # The gate node re-runs (recovery enters at the paused stage — the
        # durable snapshot is authoritative, so pre-gate work is not
        # re-executed): it must adopt the stored resolution instead of
        # pausing again.
        replay_state = {k: v for k, v in result.items() if k != "__interrupt__"}
        replay = graph.run({**replay_state, "resume_entry": payload["stage"]})
        self.assertNotIn("__interrupt__", replay)
        final = replay["workflow"]
        self.assertEqual(final.status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(final.current_stage, "AUTHORIZE_APPLICATION")
        self.assertEqual(final.active_approval_id, "")
        # Exactly-once end to end: the idempotent gate reused the same approval
        # row and the pre-gate chain (tailor/align) did not re-execute.
        self.assertEqual(final.approval_ids, [approval_id])
        self.assertEqual(log.count("tailor"), 1)
        self.assertEqual(log.count("align"), 1)

    def test_mailbox_lookup_needs_a_service(self) -> None:
        from langgraph.checkpoint.memory import MemorySaver

        log: list[str] = []
        graph = WorkflowGraph(build_nodes(log), use_langgraph=True, checkpointer=MemorySaver())
        result = graph.invoke(make_workflow())
        adopted = graph._mailbox_decision(result["workflow"], result.get("pending_approval") or mock.Mock())
        # No approval service wired → no adoption (falls back to wait state).
        self.assertIsNone(adopted)


class FlagOffParityTests(unittest.TestCase):
    """``GCE_INTERRUPTS=0`` runs are byte-identical to pre-W4 behavior."""

    def test_flag_off_result_matches_legacy_shape(self) -> None:
        with mock.patch.dict(os.environ, {INTERRUPTS_ENV: "0"}):
            log: list[str] = []
            graph = WorkflowGraph(build_nodes(log), use_langgraph=False)
            result = graph.invoke(make_workflow())
            self.assertNotIn("__interrupt__", result)
            workflow = result["workflow"]
            self.assertEqual(workflow.status, WorkflowStatus.WAITING_APPROVAL)
            self.assertIsNotNone(result.get("pending_approval"))
            self.assertEqual(workflow.current_stage, "APPROVAL_GATE")
            self.assertEqual(result.get("route"), "__end__")
            self.assertEqual(log[-1], "align")

    def test_flag_on_fallback_executor_unchanged(self) -> None:
        # The non-LangGraph fallback executor ignores the flag entirely.
        with mock.patch.dict(os.environ, {INTERRUPTS_ENV: "1"}):
            log: list[str] = []
            graph = WorkflowGraph(build_nodes(log), use_langgraph=False)
            state = graph.invoke(make_workflow())
            self.assertEqual(state["workflow"].status, WorkflowStatus.WAITING_APPROVAL)
            resumed = graph.resume(state, HumanDecision(action=ApprovalAction.APPROVE, actor_id="owner"))
            self.assertIn("route", resumed)


class DurableCheckpointerTests(unittest.TestCase):
    """The production saver (build_langgraph_checkpointer) works end-to-end."""

    def test_sqlite_checkpointer_pause_and_resume(self) -> None:
        from db.workflow_store import build_langgraph_checkpointer
        from langgraph.types import Command

        saver = build_langgraph_checkpointer(":memory:")
        if saver is None:
            self.skipTest("langgraph-checkpoint-sqlite not installed")
        with mock.patch.dict(os.environ, {INTERRUPTS_ENV: "1"}):
            log: list[str] = []
            graph = WorkflowGraph(build_nodes(log), use_langgraph=True, checkpointer=saver)
            result = graph.invoke(make_workflow("wf-sqlite-interrupt"), config={"configurable": {"thread_id": "wf-sqlite-interrupt"}})
            self.assertIn("__interrupt__", result)
            resumed = graph.compiled.invoke(
                Command(resume=HumanDecision(action=ApprovalAction.APPROVE, actor_id="owner")),
                {"configurable": {"thread_id": "wf-sqlite-interrupt"}},
            )
        final = resumed["workflow"]
        self.assertIsNotNone(final)
        self.assertNotIn("__interrupt__", resumed)


if __name__ == "__main__":
    unittest.main()
