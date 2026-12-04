"""Phase 5 tests for the single shared business workflow.

Port of layoff-pilot/tests/test_shared_workflow.py with imports retargeted to the
new namespace. The legacy ``layoff_pilot.graph`` compatibility-shim test is
dropped (the destination does not carry the legacy graph). The Telegram patch
test is replaced with an injected-channel test because no Telegram transport
exists in this phase. Hermetic: fake nodes and injected human channels only. No
network, no models, no Telegram, no browser.
"""

from __future__ import annotations

import unittest

from workflow.domain import (
    ApprovalAction,
    CandidateEvidence,
    CandidateMatch,
    ClaimReport,
    EvidenceVerificationStatus,
    ExecutionMode,
    InitiatorSource,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionDiagnostic,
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
    ResumeJDAlignmentReport,
    ResumeKind,
    ResumeVersion,
    TargetCountry,
    WorkflowInitiator,
    WorkflowStatus,
)
from workflow.graph import (
    STAGE_ALIGN,
    STAGE_APPROVAL,
    STAGE_AUTHORIZE,
    STAGE_TAILOR,
    STAGE_EXTRACT,
    STAGE_LOAD,
    HumanDecision,
    WorkflowNodes,
    build_workflow_nodes,
)
from workflow.service import WorkflowService


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def make_extraction(status: JDExtractionStatus = JDExtractionStatus.SUCCESS, retryable: bool = False) -> JDExtractionResult:
    usable = status in {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL}
    diagnostics = []
    if status is not JDExtractionStatus.SUCCESS:
        diagnostics.append(
            JDExtractionDiagnostic(attempt=1, method=JDExtractionMethod.HTML, reason="fixture", retryable=retryable)
        )
    return JDExtractionResult(
        status=status,
        source=JDExtractionSource(original_url="https://example.com/job"),
        content=JDExtractionContent(
            title="Data Engineer",
            company="Acme",
            plain_text="Requirements: Python and SQL." if usable else "",
        ),
        method=JDExtractionMethod.JSON_LD,
        diagnostics=diagnostics,
    )


def make_analysis() -> JDAnalysis:
    return JDAnalysis(
        job_revision_id="rev-1",
        requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)],
    )


def make_match(overall: MatchStatus = MatchStatus.STRONG) -> CandidateMatch:
    return CandidateMatch(
        job_revision_id="rev-1",
        overall=overall,
        entries=[RequirementMatch(requirement_id="R1", status=overall, evidence_ids=[])],
    )


def make_claim_report(blocks: bool) -> ClaimReport:
    # C1 (W3): "block" means the deterministic safety floor (fabricated
    # content). A flagged unsupported claim alone no longer blocks.
    return ClaimReport(
        resume_version_id="res-1",
        unsupported_count=1 if blocks else 0,
        ambiguous_count=0,
        safety_blocks_count=1 if blocks else 0,
    )


def make_alignment() -> ResumeJDAlignmentReport:
    return ResumeJDAlignmentReport(job_revision_id="rev-1", aggregate_score=70.0)


def make_nodes(
    *,
    extraction_status: JDExtractionStatus = JDExtractionStatus.SUCCESS,
    retryable: bool = False,
    jev: str | None = None,
    match_overall: MatchStatus = MatchStatus.STRONG,
    tailor: bool = True,
    claims: str | None = "ok",
    align: bool = True,
    track: bool = False,
) -> tuple[WorkflowNodes, list[str]]:
    log: list[str] = []

    def extract(state):
        log.append("extract")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd = make_extraction(extraction_status, retryable)
        return {"workflow": workflow}

    def analyze(state):
        log.append("analyze")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd_analysis = make_analysis()
        return {"workflow": workflow}

    def match(state):
        log.append("match")
        workflow = state["workflow"].model_copy(deep=True)
        workflow.candidate_match = make_match(match_overall)
        return {"workflow": workflow}

    jev_node = None
    if jev == "continue":
        def jev_node(state):
            log.append("jev")
            workflow = state["workflow"].model_copy(deep=True)
            workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.CONTINUE)
            return {"workflow": workflow}
    elif jev == "stop":
        def jev_node(state):
            log.append("jev")
            workflow = state["workflow"].model_copy(deep=True)
            workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.STOP)
            return {"workflow": workflow}
    elif jev == "request_approval":
        def jev_node(state):
            log.append("jev")
            workflow = state["workflow"].model_copy(deep=True)
            workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
            return {"workflow": workflow}

    tailor_node = None
    if tailor:
        def tailor_node(state):
            log.append("tailor")
            workflow = state["workflow"].model_copy(deep=True)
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

    claims_node = None
    if claims is not None:
        blocks = claims == "block"

        def claims_node(state):
            log.append("claims")
            return {"claim_report": make_claim_report(blocks)}

    align_node = None
    if align:
        def align_node(state):
            log.append("align")
            return {"alignment_report": make_alignment()}

    track_node = None
    if track:
        def track_node(state):
            log.append("track")
            return {}

    nodes = WorkflowNodes(
        extract_jd=extract,
        analyze_jd=analyze,
        match_candidate=match,
        jev_decision=jev_node,
        tailor_resume=tailor_node,
        validate_claims=claims_node,
        evaluate_alignment=align_node,
        track_result=track_node,
    )
    return nodes, log


def start(service: WorkflowService, mode: ExecutionMode = ExecutionMode.UI, workflow_id: str = "wf-1"):
    return service.start(
        execution_mode=mode,
        target_country=TargetCountry.US,
        initiator=WorkflowInitiator(source=InitiatorSource.UI),
        workflow_id=workflow_id,
        job_id="job-1",
        job_revision_id="rev-1",
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class IdentityAndEntryTests(unittest.TestCase):
    def test_stable_workflow_and_thread_ids(self) -> None:
        nodes, _ = make_nodes()
        state = start(WorkflowService(nodes, use_langgraph=False))
        workflow = state["workflow"]
        self.assertEqual(workflow.workflow_id, "wf-1")
        self.assertEqual(workflow.thread_id, "wf-1")

    def test_generated_workflow_id_is_stable_for_thread(self) -> None:
        nodes, _ = make_nodes()
        state = WorkflowService(nodes, use_langgraph=False).start(
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            initiator=WorkflowInitiator(source=InitiatorSource.UI),
        )
        workflow = state["workflow"]
        self.assertTrue(workflow.workflow_id)
        self.assertEqual(workflow.thread_id, workflow.workflow_id)


class ValidationBarrierTests(unittest.TestCase):
    def test_failed_jd_stops_before_analysis(self) -> None:
        nodes, log = make_nodes(extraction_status=JDExtractionStatus.FAILED, retryable=False)
        state = start(WorkflowService(nodes, use_langgraph=False))
        self.assertEqual(state["workflow"].status, WorkflowStatus.NEEDS_INPUT)
        self.assertNotIn("analyze", log)
        self.assertNotIn(STAGE_ALIGN, state["node_trace"])
        self.assertEqual(state["node_trace"], [STAGE_LOAD, STAGE_EXTRACT])

    def test_retryable_jd_marks_retry_not_proceed(self) -> None:
        nodes, log = make_nodes(extraction_status=JDExtractionStatus.BLOCKED, retryable=True)
        state = start(WorkflowService(nodes, use_langgraph=False))
        self.assertEqual(state["workflow"].status, WorkflowStatus.RETRY_SCHEDULED)
        self.assertNotIn("analyze", log)


class PolicyBarrierTests(unittest.TestCase):
    def test_policy_veto_blocks_tailoring(self) -> None:
        nodes, log = make_nodes(jev="stop")
        state = start(WorkflowService(nodes, use_langgraph=False))
        workflow = state["workflow"]
        self.assertEqual(workflow.status, WorkflowStatus.CANCELLED)
        self.assertIsNotNone(workflow.policy_result)
        self.assertFalse(workflow.policy_result.allowed)
        self.assertTrue(any("policy veto" in err.safe_message for err in workflow.errors))
        self.assertNotIn("tailor", log)
        self.assertNotIn(STAGE_TAILOR, state["node_trace"])


class ApprovalGateTests(unittest.TestCase):
    def test_waits_for_human_without_channel(self) -> None:
        nodes, log = make_nodes(jev="request_approval")
        state = start(WorkflowService(nodes, use_langgraph=False))
        workflow = state["workflow"]
        self.assertEqual(workflow.status, WorkflowStatus.WAITING_APPROVAL)
        self.assertIsNotNone(state.get("pending_approval"))
        self.assertTrue(workflow.active_approval_id)
        self.assertIn(workflow.active_approval_id, workflow.approval_ids)
        self.assertNotIn("tailor", log)

    def test_resume_after_wait_continues_without_replaying(self) -> None:
        nodes, log = make_nodes(jev="request_approval")
        service = WorkflowService(nodes, use_langgraph=False)
        waiting = start(service)
        self.assertEqual(waiting["workflow"].status, WorkflowStatus.WAITING_APPROVAL)

        resumed = service.resume(waiting, HumanDecision(action=ApprovalAction.APPROVE, actor_id="tester"))
        self.assertEqual(resumed["workflow"].status, WorkflowStatus.WAITING_APPROVAL)
        self.assertEqual(log.count("tailor"), 1)
        self.assertEqual(resumed["node_trace"].count(STAGE_LOAD), 1)
        self.assertEqual(resumed["node_trace"].count(STAGE_EXTRACT), 1)

        final = service.resume(resumed, HumanDecision(action=ApprovalAction.APPROVE, actor_id="tester"))
        self.assertEqual(final["workflow"].status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(final.get("disabled_stage"), STAGE_AUTHORIZE)

    def test_identical_mode_transitions(self) -> None:
        def run(mode: ExecutionMode):
            nodes, log = make_nodes(jev="continue")
            resolver_seen: list[ExecutionMode] = []

            def resolver(execution_mode: ExecutionMode):
                resolver_seen.append(execution_mode)
                return lambda request: HumanDecision(action=ApprovalAction.APPROVE, source="test")

            service = WorkflowService(nodes, channel_resolver=resolver, use_langgraph=False)
            state = start(service, mode=mode)
            return state, log, resolver_seen

        ui_state, ui_log, ui_seen = run(ExecutionMode.UI)
        auto_state, auto_log, auto_seen = run(ExecutionMode.AUTONOMOUS)

        self.assertEqual(ui_state["node_trace"], auto_state["node_trace"])
        self.assertEqual(ui_log, auto_log)
        self.assertEqual(ui_seen, [ExecutionMode.UI])
        self.assertEqual(auto_seen, [ExecutionMode.AUTONOMOUS])

    def test_ui_mode_uses_injected_channel_without_telegram(self) -> None:
        # No Telegram transport exists in this phase. UI mode resolves the gate
        # through the injected channel only and preserves the execution mode.
        nodes, _ = make_nodes(jev="request_approval")
        seen: list[ExecutionMode] = []

        def channel(request):
            seen.append(request.execution_mode)
            return HumanDecision(action=ApprovalAction.APPROVE, source="ui")

        service = WorkflowService(nodes, human_channel=channel, use_langgraph=False)
        state = start(service, mode=ExecutionMode.UI)
        self.assertEqual(state["workflow"].execution_mode, ExecutionMode.UI)
        self.assertTrue(seen)
        self.assertTrue(all(mode is ExecutionMode.UI for mode in seen))


class BoundedRepairTests(unittest.TestCase):
    def test_claim_repair_is_bounded(self) -> None:
        nodes, log = make_nodes(jev="continue", claims="block")
        service = WorkflowService(nodes, use_langgraph=False, max_repair_attempts=1)
        state = start(service)
        self.assertEqual(state["workflow"].status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(log.count("tailor"), 2)
        self.assertEqual(log.count("claims"), 2)
        self.assertNotIn(STAGE_APPROVAL, state["node_trace"])


class DisabledNodeTests(unittest.TestCase):
    def test_missing_tailor_is_honest_not_faked(self) -> None:
        nodes, log = make_nodes(jev="continue", tailor=False)
        state = start(WorkflowService(nodes, use_langgraph=False))
        workflow = state["workflow"]
        self.assertEqual(workflow.status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(state.get("disabled_stage"), STAGE_TAILOR)
        self.assertNotEqual(workflow.status, WorkflowStatus.COMPLETED)
        self.assertNotIn("tailor", log)


class LangGraphParityTests(unittest.TestCase):
    def test_langgraph_and_fallback_share_transitions(self) -> None:
        lg_nodes, lg_log = make_nodes(jev="continue")
        lg_service = WorkflowService(lg_nodes, use_langgraph=True)
        if lg_service.graph.compiled is None:
            self.skipTest("langgraph not installed")
        lg_state = start(lg_service)

        fb_nodes, fb_log = make_nodes(jev="continue")
        fb_state = start(WorkflowService(fb_nodes, use_langgraph=False))

        self.assertEqual(lg_state["node_trace"], fb_state["node_trace"])
        self.assertEqual(lg_state["workflow"].status, fb_state["workflow"].status)
        self.assertEqual(lg_log, fb_log)


class RealWiringTests(unittest.TestCase):
    JD_HTML = (
        '<html><head><script type="application/ld+json">'
        '{"@context":"https://schema.org/","@type":"JobPosting","title":"Data Engineer",'
        '"description":"<p>Requirements: 5+ years with Python and SQL.</p>'
        '<p>Responsibilities: Build data pipelines.</p>",'
        '"hiringOrganization":{"name":"Acme"}}'
        "</script></head><body></body></html>"
    )

    def test_build_workflow_nodes_uses_phase3_and_phase4(self) -> None:
        evidence = CandidateEvidence(
            source_document="resume.docx",
            approved_skills=["python", "sql"],
            verification_status=EvidenceVerificationStatus.VERIFIED,
        )
        nodes = build_workflow_nodes(
            jd_url="https://careers.acme.com/jobs/1",
            candidate_evidence=[evidence],
            fetcher=lambda url: self.JD_HTML,
        )
        service = WorkflowService(nodes, use_langgraph=False)
        state = start(service)
        workflow = state["workflow"]

        self.assertIsNotNone(workflow.jd)
        self.assertEqual(workflow.jd.status, JDExtractionStatus.SUCCESS)
        self.assertIsNotNone(workflow.jd_analysis)
        self.assertIsNotNone(workflow.candidate_match)
        self.assertEqual(workflow.candidate_match.overall, MatchStatus.STRONG)
        # Tailoring is not implemented in this phase: stop honestly.
        self.assertEqual(workflow.status, WorkflowStatus.NEEDS_INPUT)
        self.assertEqual(state.get("disabled_stage"), STAGE_TAILOR)


if __name__ == "__main__":
    unittest.main()
