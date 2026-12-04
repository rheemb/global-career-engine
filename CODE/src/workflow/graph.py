"""The single shared business workflow (Phase 5).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/workflow_graph.py`` (the legacy ``graph.py`` is
NOT used). One typed LangGraph state machine drives every per-case job workflow.
Both
execution modes (``AUTONOMOUS`` and ``UI``) use exactly this graph; the
execution mode only selects which injected human-interaction channel is used at
an approval gate. There is no second workflow and no mode-specific branching in
the transitions.

Design notes
-------------
- Nodes are **injected** callables (:class:`WorkflowNodes`). Phase 3/4 services
  are wired through :func:`build_workflow_nodes`; later-phase nodes
  (tailoring, alignment, browser application, outreach) are optional and, when
  absent, the graph stops at an explicit ``NEEDS_INPUT`` terminal with a
  ``disabled_stage`` marker instead of pretending to succeed.
- The deterministic :class:`~workflow.policy.PolicyEngine` is an
  authoritative barrier: a Jev recommendation cannot override a policy veto, and
  validation failures cannot reach later execution.
- Human interaction is an injected boundary
  (``human_channel`` / ``channel_resolver``), never Telegram or UI code inside
  the graph.
- A ``checkpointer`` may be injected, but this phase does **not** claim durable
  checkpointing; in-process resume works by jumping the graph entry to the
  pending stage with the retained state. Durable persistence and SQLite arrival
  are Phase 6.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence, TypedDict

from src.workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    CandidateEvidence,
    ClaimReport,
    ErrorCategory,
    ExecutionMode,
    JDExtractionStatus,
    ResumeJDAlignmentReport,
    WorkflowError,
    WorkflowState,
    WorkflowStatus,
    utc_now,
)
from src.workflow.policy import PolicyEngine, PolicyRequest

END_NODE = "__end__"

STAGE_LOAD = "LOAD"
STAGE_EXTRACT = "EXTRACT_JD"
STAGE_VALIDATE = "VALIDATE_JD"
STAGE_ANALYZE = "ANALYZE_JD"
STAGE_MATCH = "MATCH_CANDIDATE"
STAGE_SELECT_PROFILE = "SELECT_PROFILE"
STAGE_JEV = "JEV_DECISION"
STAGE_POLICY = "POLICY_DECISION"
STAGE_TAILOR = "TAILOR_RESUME"
STAGE_CLAIMS = "VALIDATE_CLAIMS"
STAGE_ALIGN = "EVALUATE_ALIGNMENT"
STAGE_APPROVAL = "APPROVAL_GATE"
STAGE_AUTHORIZE = "AUTHORIZE_APPLICATION"
STAGE_APPLY = "APPLY_APPLICATION"
STAGE_VERIFY = "VERIFY_APPLICATION"
STAGE_RECONCILE = "RECONCILE_APPLICATION"
STAGE_CONTACT = "CONTACT_RESEARCH"
STAGE_DRAFT = "DRAFT_OUTREACH"
STAGE_OUTREACH = "OUTREACH_GATE"
STAGE_SEND = "SEND_OUTREACH"
STAGE_TRACK = "TRACK"

NODE_ORDER: tuple[str, ...] = (
    STAGE_LOAD,
    STAGE_EXTRACT,
    STAGE_VALIDATE,
    STAGE_ANALYZE,
    STAGE_MATCH,
    STAGE_SELECT_PROFILE,
    STAGE_JEV,
    STAGE_POLICY,
    STAGE_TAILOR,
    STAGE_CLAIMS,
    STAGE_ALIGN,
    STAGE_APPROVAL,
    STAGE_AUTHORIZE,
    STAGE_APPLY,
    STAGE_VERIFY,
    STAGE_RECONCILE,
    STAGE_CONTACT,
    STAGE_DRAFT,
    STAGE_OUTREACH,
    STAGE_SEND,
    STAGE_TRACK,
)

USABLE_STATUSES = frozenset({JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL})
DEFAULT_MAX_REPAIR_ATTEMPTS = 1
#: W3 (G9): alignment floor (0..1) and loop budget — the ALIGN→TAILOR loop.
DEFAULT_MIN_JD_ALIGNMENT = 0.6
DEFAULT_MAX_ALIGNMENT_LOOPS = 2
#: W4 (G10): when enabled, human gates raise LangGraph-native ``interrupt()``
#: instead of returning WAITING_APPROVAL. The durable mailbox (approval rows +
#: resume commands) stays authoritative either way — the native pause is an
#: additional execution property, not a replacement (03 §3.6 rule 3).
#: Default ON as of W4 (flag flip after the full corpus passed with the flag
#: off and on); set ``GCE_INTERRUPTS=0`` to force the classic mailbox finish.
#: A native pause additionally requires a wired checkpointer: ``interrupt()``
#: discards the interrupting node's own writes, so without a checkpoint the
#: WAITING_APPROVAL commit would be lost — a compiled graph without a
#: checkpointer keeps the mailbox finish (durable snapshot authoritative).
INTERRUPTS_ENV = "GCE_INTERRUPTS"
_FALSY = {"0", "false", "no", "off"}


def interrupts_enabled() -> bool:
    """True unless ``GCE_INTERRUPTS`` is explicitly falsy (default ON — G10).

    Unset/empty → enabled (the W4 flag flip); ``0/false/no/off`` → gates keep
    the classic mailbox finish.
    """
    import os

    return os.environ.get(INTERRUPTS_ENV, "").strip().lower() not in _FALSY


class WorkflowGraphState(TypedDict, total=False):
    workflow: WorkflowState
    claim_report: ClaimReport | None
    alignment_report: ResumeJDAlignmentReport | None
    pending_approval: ApprovalRequest | None
    human_decision: "HumanDecision | None"
    approval_target: str | None
    approval_type: str | None
    approval_action: str | None
    approval_blocker: str | None
    #: The exact approval identity a durable resume command was accepted
    #: against. Carried on the resume path only; never reconstructed from the
    #: revision the graph happens to be parked on.
    resume_approval: dict[str, Any] | None
    disabled_stage: str | None
    route: str
    guard_exhausted: bool
    resume_entry: str
    node_trace: list[str]
    # Deterministic base-resume bullet length constraints (Phase 10). Computed by
    # ``base_resume_tracker`` before the tailor node; never from an LLM.
    base_resume_constraints: Any | None
    # Optional in-memory execution grants for policy evaluation (Phase 7). Not
    # persisted here; durable grants live in the approval service.
    execution_grants: list[Any] | None
    # Optional in-memory browser application result (Phase 12); durable receipts
    # live in the application store.
    application_execution: Any | None


WorkflowNode = Callable[[WorkflowGraphState], WorkflowGraphState]
NodeHook = Callable[[WorkflowGraphState, str], None]


@dataclass(frozen=True)
class HumanDecision:
    """A resolution of a pending approval from an injected human channel."""

    action: ApprovalAction
    actor_id: str = ""
    source: str = ""
    note: str = ""


HumanChannel = Callable[[ApprovalRequest], "HumanDecision | None"]


@dataclass
class WorkflowNodes:
    """Injected node implementations. Only extraction/analysis/matching are required."""

    extract_jd: WorkflowNode
    analyze_jd: WorkflowNode
    match_candidate: WorkflowNode
    #: Optional deterministic profile/base-resume selection step (Phase 1). Runs
    #: after matching to choose the profile domain from the JD + evidence. When
    #: absent the graph passes through without re-selecting.
    select_profile: WorkflowNode | None = None
    #: Optional deterministic pre-tailor step. When present it runs before
    #: ``tailor_resume`` and records per-bullet length constraints in state.
    base_resume_tracker: WorkflowNode | None = None
    jev_decision: WorkflowNode | None = None
    tailor_resume: WorkflowNode | None = None
    validate_claims: WorkflowNode | None = None
    evaluate_alignment: WorkflowNode | None = None
    authorize_application: WorkflowNode | None = None
    apply_application: WorkflowNode | None = None
    verify_application: WorkflowNode | None = None
    contact_research: WorkflowNode | None = None
    draft_outreach: WorkflowNode | None = None
    send_outreach: WorkflowNode | None = None
    track_result: WorkflowNode | None = None


def build_workflow_nodes(
    *,
    jd_url: str,
    candidate_evidence: Sequence[CandidateEvidence] = (),
    candidate_profile_version: int = 1,
    candidate_evidence_version: str = "",
    fetcher: Callable[[str], str] | None = None,
    browser_fetcher: Callable[[str], str] | None = None,
    jd_analysis_agent: object | None = None,
    candidate_matcher: object | None = None,
    select_profile: WorkflowNode | None = None,
    base_resume_tracker: WorkflowNode | None = None,
    available_domains: Sequence[str] = (),
    override_domain: str = "",
    preferred_domain: str = "",
    profile_country: str = "",
    jev_decision: WorkflowNode | None = None,
    tailor_resume: WorkflowNode | None = None,
    validate_claims: WorkflowNode | None = None,
    evaluate_alignment: WorkflowNode | None = None,
    authorize_application: WorkflowNode | None = None,
    apply_application: WorkflowNode | None = None,
    verify_application: WorkflowNode | None = None,
    contact_research: WorkflowNode | None = None,
    draft_outreach: WorkflowNode | None = None,
    send_outreach: WorkflowNode | None = None,
    track_result: WorkflowNode | None = None,
) -> WorkflowNodes:
    """Wire the real Phase 3/4 services into the shared workflow nodes.

    Later-phase nodes are passed through unchanged (and are usually ``None``),
    so the graph honestly stops before unavailable external execution.
    """
    from src.agents.candidate_matching import CandidateMatcher
    from src.agents.jd_analysis import JDAnalysisAgent
    from src.etl.jd_extraction import extract_jd

    agent = jd_analysis_agent if jd_analysis_agent is not None else JDAnalysisAgent()
    if candidate_matcher is not None:
        matcher = candidate_matcher
    else:
        # W2 (G6): the graph's default matcher uses the data-driven adjacency
        # graph — adding an industry family is a config edit, zero code.
        from src.agents.evidence.adjacency import load_adjacency

        matcher = CandidateMatcher(adjacency=load_adjacency())
    evidence = tuple(candidate_evidence)
    if select_profile is None and available_domains:
        from src.agents.profile_selection import build_profile_selection_node

        select_profile = build_profile_selection_node(
            available_domains=available_domains,
            override_domain=override_domain,
            preferred_domain=preferred_domain,
            evidence=evidence,
            country=profile_country,
        )

    def _extract(state: WorkflowGraphState) -> WorkflowGraphState:
        workflow = state["workflow"]
        if workflow.jd is not None:
            return {"workflow": workflow}
        extraction = extract_jd(jd_url, fetcher=fetcher, browser_fetcher=browser_fetcher)
        updated = workflow.model_copy(deep=True)
        updated.jd = extraction
        return {"workflow": updated}

    def _analyze(state: WorkflowGraphState) -> WorkflowGraphState:
        workflow = state["workflow"]
        if workflow.jd_analysis is not None:
            return {"workflow": workflow}
        if workflow.jd is None:
            raise RuntimeError("analyze_jd requires an extracted JD")
        revision_id = workflow.job_revision_id or workflow.workflow_id
        analysis = agent.analyze(workflow.jd, revision_id)  # type: ignore[attr-defined]
        # W2.5 (G24): country context advisory — immigration-term flagging and
        # the English-priority note. Additive, never fatal: an advisor problem
        # cannot break analysis.
        try:
            from src.agents.country.advisor import CountryAdvisor
            from src.agents.jd_analysis import apply_country_context

            destination = str(getattr(workflow, "destination_country_code", "") or "")
            country_profile = CountryAdvisor().for_destination(destination)
            if country_profile is not None:
                analysis = apply_country_context(
                    analysis,
                    destination=destination,
                    immigration_terms=country_profile.immigration_terms,
                    english_ok=country_profile.jd_analysis.english_ok,
                )
        except Exception:  # noqa: BLE001 - country advice must never break analysis
            pass
        updated = workflow.model_copy(deep=True)
        updated.jd_analysis = analysis
        return {"workflow": updated}

    def _match(state: WorkflowGraphState) -> WorkflowGraphState:
        workflow = state["workflow"]
        if workflow.candidate_match is not None:
            return {"workflow": workflow}
        if workflow.jd_analysis is None:
            raise RuntimeError("match_candidate requires a JD analysis")
        # W2.5 (G24): merge the country agent's answer defaults with the
        # owner's my_profile.yaml answers_seed (owner wins) so
        # immigration-flagged requirements are covered by the owner's
        # declaration, not scored MISSING.
        answer_seeds: dict[str, str] = {}
        try:
            from src.agents.country.advisor import CountryAdvisor, merge_answer_seeds
            from src.agents.evidence.profile_template import load_profile_template

            destination = str(getattr(workflow, "destination_country_code", "") or "")
            profile = CountryAdvisor().for_destination(destination)
            owner_template = load_profile_template()
            template_answers = dict(owner_template.answers_seed)
            answer_seeds = merge_answer_seeds(template_answers, profile)
        except Exception:  # noqa: BLE001 - country advice must never break matching
            answer_seeds = {}
        result = matcher.match(  # type: ignore[attr-defined]
            workflow.jd_analysis,
            evidence,
            profile_version=candidate_profile_version,
            evidence_version=candidate_evidence_version,
            answer_seeds=answer_seeds or None,
        )
        updated = workflow.model_copy(deep=True)
        updated.candidate_match = result
        return {"workflow": updated}

    return WorkflowNodes(
        extract_jd=_extract,
        analyze_jd=_analyze,
        match_candidate=_match,
        select_profile=select_profile,
        base_resume_tracker=base_resume_tracker,
        jev_decision=jev_decision,
        tailor_resume=tailor_resume,
        validate_claims=validate_claims,
        evaluate_alignment=evaluate_alignment,
        authorize_application=authorize_application,
        apply_application=apply_application,
        verify_application=verify_application,
        contact_research=contact_research,
        draft_outreach=draft_outreach,
        send_outreach=send_outreach,
        track_result=track_result,
    )


class WorkflowGraph:
    """The single, mode-agnostic typed workflow graph."""

    def __init__(
        self,
        nodes: WorkflowNodes,
        *,
        policy: PolicyEngine | None = None,
        human_channel: HumanChannel | None = None,
        channel_resolver: Callable[[ExecutionMode], HumanChannel | None] | None = None,
        checkpointer: object | None = None,
        use_langgraph: bool = True,
        max_repair_attempts: int = DEFAULT_MAX_REPAIR_ATTEMPTS,
        min_jd_alignment: float = DEFAULT_MIN_JD_ALIGNMENT,
        max_alignment_loops: int = DEFAULT_MAX_ALIGNMENT_LOOPS,
        on_node: NodeHook | None = None,
        approval_service: object | None = None,
        interaction_router: object | None = None,
    ) -> None:
        self.nodes = nodes
        self.policy = policy if policy is not None else PolicyEngine()
        self.human_channel = human_channel
        self.channel_resolver = channel_resolver
        self.checkpointer = checkpointer
        self.max_repair_attempts = max(0, int(max_repair_attempts))
        # W3 (G9): the ALIGN→TAILOR loop knobs (03 §3.6). Score is 0..100 in
        # alignment reports; ``min_jd_alignment`` is 0..1 per the spec.
        self.min_jd_alignment = min(1.0, max(0.0, float(min_jd_alignment)))
        self.max_alignment_loops = max(0, int(max_alignment_loops))
        # Optional durable-progress hook invoked after every node with the
        # updated state and stage name. Phase 6 uses it to persist node attempts.
        self.on_node = on_node
        # Optional durable approval service (Phase 7). When provided, approval
        # gates persist an idempotent request instead of only building one.
        self.approval_service = approval_service
        self.interaction_router = interaction_router
        self._compiled = self._compile() if use_langgraph else None

    # --- public API ---------------------------------------------------------

    @property
    def compiled(self) -> object | None:
        return self._compiled

    def invoke(self, workflow: WorkflowState, *, config: dict | None = None) -> WorkflowGraphState:
        state: WorkflowGraphState = {
            "workflow": workflow,
            "resume_entry": STAGE_LOAD,
            "node_trace": [],
        }
        return self.run(state, config=self._thread_config(workflow, config))

    def resume(
        self,
        state: WorkflowGraphState,
        decision: HumanDecision,
        *,
        approval_binding: dict | None = None,
        config: dict | None = None,
    ) -> WorkflowGraphState:
        workflow = state["workflow"]
        entry = workflow.current_stage if workflow.current_stage in NODE_ORDER else STAGE_LOAD
        merged_config = dict(config or {})
        binding = self._approval_binding(approval_binding)
        # W4 (G10): when the previous run paused in a native interrupt, resume
        # via ``Command(resume=...)`` on the same thread instead of re-entering
        # the stage. Distinguishable by the graph status recorded at pause time.
        # Only a state that carries a live ``__interrupt__`` may resume via
        # ``Command``: a mailbox-paused run (paused while the flag was off, or
        # without a checkpointer) has a *completed* last checkpoint, and a
        # Command there would re-execute the prior node (probe-verified on this
        # langgraph build) instead of resuming the paused gate.
        if interrupts_enabled() and self._compiled is not None and state.get("__interrupt__"):
            try:
                from langgraph.types import Command

                return self._compiled.invoke(Command(resume=self._interrupt_resume_payload(decision, binding)),
                                             self._thread_config(workflow, merged_config))
            except Exception:
                # No live interrupt on this thread (e.g. the pause predated the
                # flag flip): fall through to the mailbox path.
                pass
        next_state = {**state, "human_decision": decision, "resume_entry": entry}
        if binding:
            next_state["resume_approval"] = binding
        return self.run(next_state, config=merged_config)

    @staticmethod
    def _approval_binding(approval_binding: dict | None) -> dict:
        """Normalize an accepted approval identity carried by a resume command."""
        if not isinstance(approval_binding, dict):
            return {}
        approval_id = str(approval_binding.get("approval_id") or "")
        if not approval_id:
            return {}
        try:
            revision = int(approval_binding.get("request_revision") or 1)
        except (TypeError, ValueError):
            return {}
        return {"approval_id": approval_id, "request_revision": revision}

    @staticmethod
    def _interrupt_resume_payload(decision: HumanDecision, binding: dict) -> Any:
        """The native interrupt resume payload, carrying the accepted revision."""
        if not binding:
            return decision
        return {
            "action": decision.action.value,
            "actor_id": decision.actor_id,
            "source": decision.source,
            "note": decision.note,
            "approval_id": binding["approval_id"],
            "request_revision": binding["request_revision"],
        }

    def run(self, state: WorkflowGraphState, *, config: dict | None = None) -> WorkflowGraphState:
        if self._compiled is not None:
            return self._compiled.invoke(state, self._thread_config(state.get("workflow"), config))  # type: ignore[attr-defined]
        return self._run_fallback(state)

    def _thread_config(self, workflow: WorkflowState | None, config: dict | None) -> dict:
        """Default the LangGraph thread id to the workflow identity.

        Only relevant when a checkpointer is wired: LangGraph then *requires* a
        ``thread_id`` configurable, and the workflow's own stable identity is
        the honest default (``thread_id``, else ``workflow_id``).
        """
        if self.checkpointer is None:
            return config or {}
        merged = dict(config or {})
        inner = dict(merged.get("configurable") or {})
        if not inner.get("thread_id") and workflow is not None:
            inner["thread_id"] = workflow.thread_id or workflow.workflow_id
        merged["configurable"] = inner
        return merged

    # --- LangGraph compilation ---------------------------------------------

    def _compile(self) -> object | None:
        try:
            from langgraph.graph import END, StateGraph
        except ImportError:
            return None

        graph = StateGraph(WorkflowGraphState)
        for name in NODE_ORDER:
            graph.add_node(name, self._dispatch_node(name))

        entry_map = {name: name for name in NODE_ORDER}
        graph.set_conditional_entry_point(self._entry_router, entry_map)

        edge_map = {name: name for name in NODE_ORDER}
        edge_map[END_NODE] = END
        for name in NODE_ORDER:
            graph.add_conditional_edges(name, self._route_router, edge_map)

        if self.checkpointer is not None:
            return graph.compile(checkpointer=self.checkpointer)
        return graph.compile()

    def _dispatch_node(self, name: str) -> Callable[[WorkflowGraphState], WorkflowGraphState]:
        method = getattr(self, f"_node_{name.lower()}")

        def run(state: WorkflowGraphState) -> WorkflowGraphState:
            result = method(state)
            if self.on_node is not None:
                self.on_node(result, name)
            return result

        return run

    def _entry_router(self, state: WorkflowGraphState) -> str:
        entry = state.get("resume_entry") or STAGE_LOAD
        return entry if entry in NODE_ORDER else STAGE_LOAD

    def _route_router(self, state: WorkflowGraphState) -> str:
        route = state.get("route")
        return route if isinstance(route, str) and route else END_NODE

    def _run_fallback(self, state: WorkflowGraphState) -> WorkflowGraphState:
        name = self._entry_router(state)
        guard = 0
        limit = len(NODE_ORDER) + self.max_repair_attempts + 6
        while name != END_NODE and guard <= limit:
            state = self._dispatch_node(name)(state)
            name = self._route_router(state)
            guard += 1
        if name != END_NODE:
            workflow = state['workflow'].model_copy(deep=True)
            stage = workflow.current_stage or name
            self._error(workflow, stage, f'workflow step budget exhausted ({limit + 1} nodes); stopped at {stage}',
                        ErrorCategory.EXECUTION, False)
            return self._finish(state, workflow, list(state.get('node_trace') or []), END_NODE,
                                guard_exhausted=True)
        return state

    # --- node helpers -------------------------------------------------------

    def _enter(self, state: WorkflowGraphState, name: str) -> tuple[WorkflowState, list[str]]:
        workflow = state["workflow"].model_copy(deep=True)
        workflow.current_stage = name
        workflow.updated_at = utc_now()
        if not workflow.started_at:
            workflow.started_at = utc_now()
        trace = list(state.get("node_trace") or []) + [name]
        return workflow, trace

    def _finish(self, state: WorkflowGraphState, workflow: WorkflowState, trace: list[str], route: str, **extra: object) -> WorkflowGraphState:
        workflow.updated_at = utc_now()
        return {**state, **extra, "workflow": workflow, "node_trace": trace, "route": route}

    def _call(self, func: WorkflowNode, state: WorkflowGraphState) -> WorkflowGraphState:
        result = func(dict(state))
        if not isinstance(result, dict):
            raise TypeError("workflow node must return a dict")
        merged: WorkflowGraphState = {**state, **result}
        if "workflow" not in merged:
            raise TypeError("workflow node must return a 'workflow' key")
        return merged

    def _note(self, workflow: WorkflowState, stage: str, message: str, category: ErrorCategory, retryable: bool) -> None:
        workflow.errors = [
            *workflow.errors,
            WorkflowError(
                stage=stage,
                category=category,
                retryable=retryable,
                attempt=max(1, workflow.attempts_by_stage.get(stage, 1)),
                safe_message=message,
            ),
        ]

    def _error(self, workflow: WorkflowState, stage: str, message: str, category: ErrorCategory, retryable: bool) -> None:
        self._note(workflow, stage, message, category, retryable)
        workflow.status = WorkflowStatus.FAILED

    def _disabled(self, state: WorkflowGraphState, workflow: WorkflowState, trace: list[str], stage: str) -> WorkflowGraphState:
        workflow.status = WorkflowStatus.NEEDS_INPUT
        self._note(workflow, stage, f"{stage} implementation is not enabled in this phase", ErrorCategory.INFRA, False)
        return self._finish(state, workflow, trace, END_NODE, disabled_stage=stage)

    def _resolve_channel(self, mode: ExecutionMode) -> HumanChannel | None:
        if self.channel_resolver is not None:
            return self.channel_resolver(mode)
        return self.human_channel

    # --- nodes: intake -> decision -----------------------------------------

    def _node_load(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_LOAD)
        if workflow.status in {WorkflowStatus.READY, WorkflowStatus.SAVED}:
            workflow.status = WorkflowStatus.RUNNING
        return self._finish(state, workflow, trace, STAGE_EXTRACT)

    def _node_extract_jd(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_EXTRACT)
        if workflow.jd is None:
            try:
                state = self._call(self.nodes.extract_jd, {**state, "workflow": workflow})
                workflow = state["workflow"]
            except Exception as exc:  # noqa: BLE001
                self._error(workflow, STAGE_EXTRACT, f"JD extraction failed: {exc}", ErrorCategory.EXTRACTION, True)
                return self._finish(state, workflow, trace, END_NODE)
        status = workflow.jd.status if workflow.jd is not None else None
        if status in USABLE_STATUSES:
            return self._finish(state, workflow, trace, STAGE_VALIDATE)
        retryable = bool(workflow.jd is not None and any(d.retryable for d in workflow.jd.diagnostics))
        workflow.status = WorkflowStatus.RETRY_SCHEDULED if retryable else WorkflowStatus.NEEDS_INPUT
        self._note(
            workflow,
            STAGE_EXTRACT,
            f"JD extraction status: {status.value if status else 'NONE'}",
            ErrorCategory.EXTRACTION,
            retryable,
        )
        return self._finish(state, workflow, trace, END_NODE)

    def _node_validate_jd(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_VALIDATE)
        usable = (
            workflow.jd is not None
            and workflow.jd.status in USABLE_STATUSES
            and bool(workflow.jd.content.plain_text.strip())
        )
        if usable:
            return self._finish(state, workflow, trace, STAGE_ANALYZE)
        workflow.status = WorkflowStatus.NEEDS_INPUT
        self._note(workflow, STAGE_VALIDATE, "JD is missing or not usable; refusing to proceed", ErrorCategory.VALIDATION, True)
        return self._finish(state, workflow, trace, END_NODE)

    def _node_analyze_jd(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_ANALYZE)
        if workflow.jd_analysis is None:
            try:
                state = self._call(self.nodes.analyze_jd, {**state, "workflow": workflow})
                workflow = state["workflow"]
            except Exception as exc:  # noqa: BLE001
                self._error(workflow, STAGE_ANALYZE, f"JD analysis failed: {exc}", ErrorCategory.MODEL, True)
                return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_MATCH)

    def _node_match_candidate(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_MATCH)
        if workflow.candidate_match is None:
            try:
                state = self._call(self.nodes.match_candidate, {**state, "workflow": workflow})
                workflow = state["workflow"]
            except Exception as exc:  # noqa: BLE001
                self._error(workflow, STAGE_MATCH, f"Candidate matching failed: {exc}", ErrorCategory.MODEL, True)
                return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_SELECT_PROFILE)

    def _node_select_profile(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_SELECT_PROFILE)
        if self.nodes.select_profile is not None and not workflow.intake_profile_binding:
            try:
                state = self._call(self.nodes.select_profile, {**state, "workflow": workflow})
                workflow = state["workflow"]
            except Exception as exc:  # noqa: BLE001 - selection is non-fatal; falls back
                self._note(workflow, STAGE_SELECT_PROFILE, f"Profile selection failed: {exc}", ErrorCategory.INFRA, False)
        return self._finish(state, workflow, trace, STAGE_JEV)

    def _node_jev_decision(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_JEV)
        if self.nodes.jev_decision is not None and workflow.jev_decision is None:
            try:
                state = self._call(self.nodes.jev_decision, {**state, "workflow": workflow})
                workflow = state["workflow"]
            except Exception as exc:  # noqa: BLE001
                self._error(workflow, STAGE_JEV, f"Jev decision failed: {exc}", ErrorCategory.POLICY, True)
                return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_POLICY)

    def _node_policy_decision(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_POLICY)
        result = self.policy.evaluate(
            PolicyRequest(
                action="tailor_resume",
                jev_decision=workflow.jev_decision,
                candidate_match=workflow.candidate_match,
                claim_report=state.get("claim_report"),
                approval_grants=tuple(state.get("execution_grants") or ()),
            )
        )
        workflow.policy_version = result.policy_version
        workflow.policy_result = result
        if result.allowed:
            return self._finish(state, workflow, trace, STAGE_TAILOR)
        if result.requires_approval:
            return self._finish(
                state,
                workflow,
                trace,
                STAGE_APPROVAL,
                approval_target=STAGE_TAILOR,
                approval_type=ApprovalType.RESUME.value,
                approval_action="review_candidate_match",
            )
        workflow.status = WorkflowStatus.CANCELLED
        self._note(workflow, STAGE_POLICY, f"policy veto: {result.reason}", ErrorCategory.POLICY, False)
        return self._finish(state, workflow, trace, END_NODE)

    # --- nodes: resume ------------------------------------------------------

    def _node_tailor_resume(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_TAILOR)
        if self.nodes.tailor_resume is None:
            return self._disabled(state, workflow, trace, STAGE_TAILOR)
        workflow.attempts_by_stage = {
            **workflow.attempts_by_stage,
            STAGE_TAILOR: workflow.attempts_by_stage.get(STAGE_TAILOR, 0) + 1,
        }
        # Deterministic, LLM-free base-resume tracking runs first so the tailor
        # node receives each original bullet's exact length constraints.
        if self.nodes.base_resume_tracker is not None:
            try:
                state = self._call(self.nodes.base_resume_tracker, {**state, "workflow": workflow})
                workflow = state["workflow"]
            except Exception as exc:  # noqa: BLE001 - tracking must never break tailoring
                self._note(workflow, STAGE_TAILOR, f"base resume tracking skipped: {exc}", ErrorCategory.INFRA, True)
        try:
            state = self._call(self.nodes.tailor_resume, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_TAILOR, f"Resume tailoring failed: {exc}", ErrorCategory.MODEL, True)
            return self._finish(state, workflow, trace, END_NODE)
        # ``tailoring_no_meaningful`` is retained in state for observability, but
        # it never aborts the workflow: the draft is still validated, aligned and
        # rendered so the operator gets a PDF even when no supported JD-aligned
        # rewrite was possible. The audit trail reports the zero-change count.
        return self._finish(state, workflow, trace, STAGE_CLAIMS)

    def _node_validate_claims(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_CLAIMS)
        if self.nodes.validate_claims is None:
            return self._disabled(state, workflow, trace, STAGE_CLAIMS)
        try:
            state = self._call(self.nodes.validate_claims, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_CLAIMS, f"Claim validation failed: {exc}", ErrorCategory.VALIDATION, True)
            return self._finish(state, workflow, trace, END_NODE)
        report = state.get("claim_report")
        # W3 (C1): only the deterministic safety floor (fabricated metrics,
        # dates, employers, credentials) routes the repair loop. Unsupported /
        # ambiguous claims are *flags* — they ride along to approval with a
        # badge, never a NEEDS_INPUT dead-end (03 §3.6 rule 1).
        if report is not None and report.blocks_approval:
            attempts = workflow.attempts_by_stage.get(STAGE_TAILOR, 1)
            if attempts <= self.max_repair_attempts:
                self._note(
                    workflow,
                    STAGE_CLAIMS,
                    f"safety blocks (fabricated content) detected; repair attempt {attempts + 1}",
                    ErrorCategory.VALIDATION,
                    True,
                )
                return self._finish(state, workflow, trace, STAGE_TAILOR)
            workflow.status = WorkflowStatus.NEEDS_INPUT
            self._note(
                workflow,
                STAGE_CLAIMS,
                f"fabricated-content safety blocks remain after {attempts} tailoring attempt(s)",
                ErrorCategory.VALIDATION,
                False,
            )
            return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_ALIGN)

    def _node_evaluate_alignment(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_ALIGN)
        if self.nodes.evaluate_alignment is None:
            return self._disabled(state, workflow, trace, STAGE_ALIGN)
        try:
            state = self._call(self.nodes.evaluate_alignment, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_ALIGN, f"Alignment evaluation failed: {exc}", ErrorCategory.MODEL, True)
            return self._finish(state, workflow, trace, END_NODE)
        report = state.get("claim_report")
        if report is not None and report.blocks_approval:
            # Only safety blocks can reach this branch after the C1 claims node
            # (flags rode through); they exhausted the repair loop already.
            workflow.status = WorkflowStatus.NEEDS_INPUT
            self._note(workflow, STAGE_ALIGN, "fabricated-content safety blocks persist", ErrorCategory.VALIDATION, False)
            return self._finish(state, workflow, trace, END_NODE)
        # W3 (G9): ALIGN evaluates the loop condition — below-floor and loops
        # remaining → another TAILOR pass; floor met or loops spent → proceed
        # to the approval gate, badge below-floor (never dead-end).
        alignment = state.get("alignment_report")
        score = getattr(alignment, "aggregate_score", None) if alignment is not None else None
        loops = workflow.attempts_by_stage.get(STAGE_ALIGN, 0)
        below_floor = score is not None and float(score) < self.min_jd_alignment * 100
        if below_floor and loops < self.max_alignment_loops:
            # W23e: this branch is the *only* place the loop bound advances —
            # without the increment, attempts_by_stage[STAGE_ALIGN] stays 0 and
            # below-floor jobs re-tailor forever (the identical-prompt storm
            # observed live in W23d Q5).
            workflow.attempts_by_stage = {
                **workflow.attempts_by_stage,
                STAGE_ALIGN: loops + 1,
            }
            self._note(
                workflow,
                STAGE_ALIGN,
                f"alignment {float(score):.0f}% below floor {self.min_jd_alignment * 100:.0f}%; re-tailoring (loop {loops + 1}/{self.max_alignment_loops})",
                ErrorCategory.VALIDATION,
                True,
            )
            return self._finish(state, workflow, trace, STAGE_TAILOR)
        if below_floor:
            self._note(
                workflow,
                STAGE_ALIGN,
                f"alignment {float(score):.0f}% below floor {self.min_jd_alignment * 100:.0f}% after {self.max_alignment_loops} loop(s); proceeding with below-floor badge",
                ErrorCategory.VALIDATION,
                False,
            )
        return self._finish(
            state,
            workflow,
            trace,
            STAGE_APPROVAL,
            approval_target=STAGE_AUTHORIZE,
            approval_type=ApprovalType.RESUME.value,
            approval_action="approve_tailored_resume",
        )

    # --- nodes: human gate and downstream ----------------------------------

    def _node_approval_gate(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_APPROVAL)
        return self._handle_gate(state, workflow, trace, fallback_target=STAGE_AUTHORIZE)

    def _handle_gate(
        self,
        state: WorkflowGraphState,
        workflow: WorkflowState,
        trace: list[str],
        *,
        fallback_target: str,
    ) -> WorkflowGraphState:
        binding = dict(state.get("resume_approval") or {})
        decision = state.get("human_decision")

        request: ApprovalRequest | None = None
        if binding:
            # The durable resume command names the approval revision that the
            # human accepted. Bind to exactly that revision: nothing is
            # reconstructed and no new request is created, so the revision the
            # graph was parked on can never supersede the accepted one.
            request, blocker = self._bound_resume_request(self._build_approval(workflow, state), binding, decision)
            # The binding belongs to this gate only. A later gate in the same
            # run is a new gate and must ask for its own approval. The value
            # is cleared explicitly: a LangGraph channel keeps its previous
            # value when a node returns without the key.
            state = {**state, "resume_approval": None}
            if blocker:
                workflow.status = WorkflowStatus.WAITING_APPROVAL
                return self._finish(
                    state, workflow, trace, END_NODE,
                    pending_approval=None, human_decision=None, approval_blocker=blocker,
                )
        if request is None:
            request = self._build_approval(workflow, state)
            if self.approval_service is not None:
                # The revision this workflow was parked on must never be
                # reconstructed once a newer review has superseded it: that
                # would let the historical revision supersede the accepted one.
                parked = self.approval_service.get_row(request.approval_id)  # type: ignore[attr-defined]
                if (parked and str(parked.get("status") or "").upper() == "SUPERSEDED"
                        and (parked.get("superseded_by_request_key") or parked.get("resolution") == "APPROVE")):
                    workflow.status = WorkflowStatus.WAITING_APPROVAL
                    return self._finish(
                        state, workflow, trace, END_NODE,
                        pending_approval=None, human_decision=None,
                        approval_blocker=("The parked approval revision was superseded. "
                                          "Request a fresh material review."),
                    )
                from src.workflow.approval_readiness import prepare_package_request
                request = prepare_package_request(self.approval_service.store, request, workflow)
                # Persist idempotently; a replayed gate returns the same request.
                request = self.approval_service.create_request(request)  # type: ignore[attr-defined]
            if self.interaction_router is not None:
                self.interaction_router.route_approval(request)  # type: ignore[attr-defined]
        if request.approval_id not in workflow.approval_ids:
            workflow.approval_ids = [*workflow.approval_ids, request.approval_id]
        workflow.active_approval_id = request.approval_id

        # W4 (G10): decision resolution order is unchanged — state first, then
        # the injected channel — so tests and the worker are untouched.
        if decision is None:
            channel = self._resolve_channel(workflow.execution_mode)
            if channel is not None:
                decision = channel(request)

        if decision is None:
            # W4 (G10): with GCE_INTERRUPTS on AND a compiled (LangGraph) run,
            # pause natively. Two guarantees keep this safe:
            # 1. Exactly-once: if the durable mailbox already holds a resolution
            #    for this request (a replayed gate after the decision landed),
            #    adopt it instead of pausing again.
            # 2. Mailbox-first: the interrupt payload carries the pending
            #    request; the durable resume command — not the interrupt —
            #    remains the recovery anchor (worker path unchanged).
            if self.checkpointer is not None and self._compiled is not None and interrupts_enabled():
                adopted = self._mailbox_decision(workflow, request)
                if adopted is not None:
                    return self._apply_decision(state, workflow, trace, request, adopted, fallback_target)
                workflow.status = WorkflowStatus.WAITING_APPROVAL
                from langgraph.types import interrupt  # local: flag-off runs never import it

                payload = interrupt(
                    {
                        "stage": trace[-1] if trace else STAGE_APPROVAL,
                        "approval_id": request.approval_id,
                        "approval_type": request.approval_type.value,
                        "workflow_id": workflow.workflow_id,
                        "requested_action": request.requested_action,
                        "digest": request.context.artifact_digest,
                    }
                )
                resumed = self._decision_from_interrupt(payload)
                payload_binding = self._interrupt_approval_binding(payload)
                if payload_binding:
                    bound, bound_blocker = self._bound_resume_request(request, payload_binding, resumed)
                    if bound_blocker:
                        workflow.status = WorkflowStatus.WAITING_APPROVAL
                        return self._finish(
                            state, workflow, trace, END_NODE,
                            pending_approval=None, human_decision=None, approval_blocker=bound_blocker,
                        )
                    request = bound
                    workflow.active_approval_id = request.approval_id
                if resumed is not None:
                    return self._apply_decision(state, workflow, trace, request, resumed, fallback_target,
                                                bound_resume=bool(payload_binding))
                # A resume without a decision returns to the mailbox wait state.
                return self._finish(
                    state, workflow, trace, END_NODE, pending_approval=request, human_decision=None
                )
            workflow.status = WorkflowStatus.WAITING_APPROVAL
            return self._finish(
                state, workflow, trace, END_NODE, pending_approval=request, human_decision=None
            )

        return self._apply_decision(state, workflow, trace, request, decision, fallback_target,
                                    bound_resume=bool(binding))

    #: The durable status a resolved approval carries for each decision action.
    _BOUND_STATUS_BY_ACTION = {
        ApprovalAction.APPROVE: "APPROVED",
        ApprovalAction.REJECT: "REJECTED",
        ApprovalAction.SKIP: "REJECTED",
        ApprovalAction.HOLD: "HELD",
        ApprovalAction.EDIT: "SUPERSEDED",
        ApprovalAction.REGENERATE: "SUPERSEDED",
        ApprovalAction.CANCEL: "CANCELLED",
    }

    def _bound_resume_request(
        self,
        expected_gate: ApprovalRequest,
        binding: dict,
        decision: "HumanDecision | None",
    ) -> tuple[ApprovalRequest | None, str]:
        """Bind the gate to the exact accepted approval revision.

        Returns ``(request, "")`` when the accepted revision is current, or
        ``(None, reason)`` when it is not. The workflow may be parked on an
        older gate revision; that revision is never reconstructed and never
        allowed to supersede the accepted one.
        """
        if self.approval_service is None:
            return None, ""
        approval_id = str(binding.get("approval_id") or "")
        try:
            revision = int(binding.get("request_revision") or 1)
        except (TypeError, ValueError):
            return None, "The accepted approval revision is unreadable. Request a fresh material review."
        row = self.approval_service.get_row(approval_id)  # type: ignore[attr-defined]
        if not row:
            return None, "The accepted approval is no longer available. Request a fresh material review."
        if row.get("workflow_id") != expected_gate.workflow_id:
            return None, "The accepted approval belongs to a different workflow."
        if (row.get("approval_type"), row.get("requested_action")) != (
            expected_gate.approval_type.value, expected_gate.requested_action,
        ):
            return None, "The accepted approval belongs to a different workflow gate."
        if int(row.get("request_revision") or 1) != revision:
            return None, "The accepted approval revision changed. Request a fresh material review."
        status = str(row.get("status") or "").upper()
        if decision is not None:
            expected = self._BOUND_STATUS_BY_ACTION.get(decision.action)
            if expected and status != expected:
                return None, (
                    f"The accepted approval is no longer current (it is {status.lower()}, "
                    f"not {expected.lower()}). Request a fresh material review."
                )
            if decision.action is ApprovalAction.APPROVE:
                from src.workflow.approval_readiness import readiness
                check = readiness(self.approval_service.store, row)  # type: ignore[attr-defined]
                if not check["ready"]:
                    return None, "; ".join(check["blockers"])
        request = self.approval_service.get(approval_id)  # type: ignore[attr-defined]
        if request is None:
            return None, "The accepted approval is no longer available. Request a fresh material review."
        return request, ""

    @staticmethod
    def _interrupt_approval_binding(payload: Any) -> dict:
        """The accepted approval identity carried by a native interrupt resume."""
        if not isinstance(payload, dict):
            return {}
        approval_id = str(payload.get("approval_id") or "")
        if not approval_id:
            return {}
        try:
            revision = int(payload.get("request_revision") or 1)
        except (TypeError, ValueError):
            return {}
        return {"approval_id": approval_id, "request_revision": revision}

    def _mailbox_decision(self, workflow: WorkflowState, request: ApprovalRequest) -> "HumanDecision | None":
        """Adopt an existing durable resolution on a replayed gate (exactly-once)."""
        if self.approval_service is None:
            return None
        try:
            row = self.approval_service.get_row(request.approval_id)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001 - mailbox problems must never crash the gate
            return None
        if not row:
            return None
        status = str(row.get("status") or "").upper()
        action = str(row.get("resolution") or "").upper()
        if status in {"PENDING", "HELD"} or not action:
            return None
        if status == "SUPERSEDED" and (row.get("superseded_by_request_key") or action == "APPROVE"):
            # This row was retired by a newer request revision. Its original
            # decision stays readable as history, but it is never re-adopted as
            # the current gate decision.
            return None
        try:
            return HumanDecision(action=ApprovalAction(action), actor_id=str(row.get("resolved_by") or ""), source="mailbox")
        except ValueError:
            return None

    @staticmethod
    def _decision_from_interrupt(payload: Any) -> "HumanDecision | None":
        """Build a decision from a ``Command(resume=...)`` payload.

        Accepted shapes: a ``HumanDecision``, its dict dump, or a raw action
        string. Anything else → None (back to the mailbox wait state).
        """
        if payload is None:
            return None
        if isinstance(payload, HumanDecision):
            return payload
        if isinstance(payload, dict):
            try:
                return HumanDecision.model_validate(payload)
            except Exception:
                action = str(payload.get("action") or "").upper()
                try:
                    return HumanDecision(action=ApprovalAction(action)) if action else None
                except ValueError:
                    return None
        if isinstance(payload, (str, ApprovalAction)):
            try:
                return HumanDecision(action=ApprovalAction(str(payload).upper()))
            except ValueError:
                return None
        return None

    def _apply_decision(
        self,
        state: WorkflowGraphState,
        workflow: WorkflowState,
        trace: list[str],
        request: ApprovalRequest,
        decision: "HumanDecision",
        fallback_target: str,
        *,
        bound_resume: bool = False,
    ) -> WorkflowGraphState:

        action = decision.action
        if action is ApprovalAction.APPROVE and self.approval_service is not None:
            from src.workflow.approval_readiness import readiness
            row=self.approval_service.get_row(request.approval_id) or {}
            if bound_resume:
                # A bound resume consumes one specific accepted approval. It
                # must still be the durable APPROVED record for this action.
                status = str(row.get("status") or "").upper()
                if status != "APPROVED" or int(row.get("request_revision") or 1) != request.request_revision:
                    workflow.status=WorkflowStatus.WAITING_APPROVAL
                    return self._finish(state,workflow,trace,END_NODE,pending_approval=request,human_decision=None,
                                        approval_blocker=("The accepted approval is no longer current (it is "
                                                          f"{status.lower() or 'missing'}). Request a fresh material review."))
            check=readiness(self.approval_service.store,row)
            if not check["ready"]:
                workflow.status=WorkflowStatus.WAITING_APPROVAL
                return self._finish(state,workflow,trace,END_NODE,pending_approval=request,human_decision=None,
                                    approval_blocker="; ".join(check["blockers"]))
        if action is ApprovalAction.APPROVE:
            workflow.active_approval_id = ""
            workflow.status = WorkflowStatus.RUNNING
            target = state.get("approval_target") or fallback_target
            return self._finish(
                state, workflow, trace, target, pending_approval=request, human_decision=None, approval_target=None
            )
        if action is ApprovalAction.HOLD:
            workflow.status = WorkflowStatus.HELD
            return self._finish(
                state, workflow, trace, END_NODE, pending_approval=request, human_decision=None
            )
        if action in {ApprovalAction.EDIT, ApprovalAction.REGENERATE}:
            workflow.active_approval_id = ""
            workflow.status = WorkflowStatus.RUNNING
            return self._finish(
                state, workflow, trace, STAGE_TAILOR, pending_approval=request, human_decision=None, approval_target=None
            )
        workflow.active_approval_id = ""
        workflow.status = WorkflowStatus.CANCELLED
        return self._finish(
            state, workflow, trace, END_NODE, pending_approval=request, human_decision=None, approval_target=None
        )

    def _build_approval(self, workflow: WorkflowState, state: WorkflowGraphState) -> ApprovalRequest:
        approval_id = workflow.active_approval_id or f"appr_{workflow.workflow_id}_{len(workflow.approval_ids) + 1}"
        raw_type = state.get("approval_type")
        try:
            approval_type = ApprovalType(raw_type) if raw_type else ApprovalType.RESUME
        except ValueError:
            approval_type = ApprovalType.RESUME
        action = str(state.get("approval_action") or "approve")
        # Prefer an explicit digest set by the producing node (e.g. an outreach
        # draft digest); otherwise fall back to the latest resume version.
        explicit_digest = str(state.get("approval_digest") or "")
        digest = explicit_digest or (workflow.resume_versions[-1].digest if workflow.resume_versions else "")
        extra: dict[str, Any] = {}
        draft = state.get("outreach_draft_plan") or state.get("outreach_draft")
        if draft is not None:
            for name in ("channel", "recipient", "contact_id"):
                value = getattr(draft, name, "")
                if value:
                    extra[name] = value
        return ApprovalRequest(
            approval_id=approval_id,
            workflow_id=workflow.workflow_id,
            job_id=workflow.job_id,
            application_case_id=workflow.application_case_id,
            approval_type=approval_type,
            execution_mode=workflow.execution_mode,
            target_country=workflow.target_country,
            requested_action=action,
            context=ApprovalContext(
                summary=f"{action} for {workflow.job_id or workflow.workflow_id}",
                artifact_digest=digest,
                policy_version=workflow.policy_version,
                extra=extra,
            ),
        )

    def _node_authorize_application(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_AUTHORIZE)
        if self.nodes.authorize_application is None:
            return self._disabled(state, workflow, trace, STAGE_AUTHORIZE)
        try:
            state = self._call(self.nodes.authorize_application, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_AUTHORIZE, f"Authorization failed: {exc}", ErrorCategory.POLICY, False)
            return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_APPLY)

    def _node_apply_application(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_APPLY)
        if self.nodes.apply_application is None:
            return self._disabled(state, workflow, trace, STAGE_APPLY)
        try:
            state = self._call(self.nodes.apply_application, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_APPLY, f"Application execution failed: {exc}", ErrorCategory.EXECUTION, True)
            return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_VERIFY)

    def _node_verify_application(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_VERIFY)
        if self.nodes.verify_application is None:
            return self._disabled(state, workflow, trace, STAGE_VERIFY)
        try:
            state = self._call(self.nodes.verify_application, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_VERIFY, f"Application verification failed: {exc}", ErrorCategory.EXECUTION, True)
            return self._finish(state, workflow, trace, END_NODE)
        status = (workflow.application_result.status if workflow.application_result else "UNKNOWN").upper()
        # Phase 12: a dry-run / needs-input / blocked verification is an honest
        # stop, never a completed application. FAILED is terminal.
        if status == "FAILED":
            workflow.status = WorkflowStatus.FAILED
            self._note(workflow, STAGE_VERIFY, "application verification failed", ErrorCategory.EXECUTION, True)
            return self._finish(state, workflow, trace, END_NODE)
        if status in {"NEEDS_INPUT", "BLOCKED"}:
            workflow.status = WorkflowStatus.NEEDS_INPUT
            self._note(
                workflow,
                STAGE_VERIFY,
                f"application requires human input: {status}",
                ErrorCategory.EXECUTION,
                False,
            )
            return self._finish(state, workflow, trace, END_NODE, disabled_stage=STAGE_VERIFY)
        if status in {"UNKNOWN", "RECONCILING", "PENDING", "TIMEOUT", "DRY_RUN"}:
            return self._finish(state, workflow, trace, STAGE_RECONCILE)
        return self._finish(state, workflow, trace, STAGE_CONTACT)

    def _node_reconcile_application(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_RECONCILE)
        workflow.status = WorkflowStatus.RECONCILING
        self._note(
            workflow,
            STAGE_RECONCILE,
            "application outcome is unknown; reconcile before any retry",
            ErrorCategory.EXECUTION,
            True,
        )
        return self._finish(state, workflow, trace, END_NODE, disabled_stage=STAGE_RECONCILE)

    def _node_contact_research(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_CONTACT)
        if self.nodes.contact_research is None:
            return self._disabled(state, workflow, trace, STAGE_CONTACT)
        try:
            state = self._call(self.nodes.contact_research, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_CONTACT, f"Contact research failed: {exc}", ErrorCategory.MODEL, True)
            return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_DRAFT)

    def _node_draft_outreach(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_DRAFT)
        if self.nodes.draft_outreach is None:
            return self._disabled(state, workflow, trace, STAGE_DRAFT)
        try:
            state = self._call(self.nodes.draft_outreach, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_DRAFT, f"Outreach drafting failed: {exc}", ErrorCategory.MODEL, True)
            return self._finish(state, workflow, trace, END_NODE)
        return self._finish(
            state,
            workflow,
            trace,
            STAGE_OUTREACH,
            approval_target=STAGE_SEND,
            approval_type=ApprovalType.OUTREACH.value,
            approval_action="approve_outreach",
        )

    def _node_outreach_gate(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_OUTREACH)
        return self._handle_gate(state, workflow, trace, fallback_target=STAGE_SEND)

    def _node_send_outreach(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_SEND)
        if self.nodes.send_outreach is None:
            return self._disabled(state, workflow, trace, STAGE_SEND)
        try:
            state = self._call(self.nodes.send_outreach, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_SEND, f"Outreach execution failed: {exc}", ErrorCategory.EXECUTION, True)
            return self._finish(state, workflow, trace, END_NODE)
        return self._finish(state, workflow, trace, STAGE_TRACK)

    def _node_track(self, state: WorkflowGraphState) -> WorkflowGraphState:
        workflow, trace = self._enter(state, STAGE_TRACK)
        if self.nodes.track_result is None:
            return self._disabled(state, workflow, trace, STAGE_TRACK)
        try:
            state = self._call(self.nodes.track_result, {**state, "workflow": workflow})
            workflow = state["workflow"]
        except Exception as exc:  # noqa: BLE001
            self._error(workflow, STAGE_TRACK, f"Tracking failed: {exc}", ErrorCategory.INFRA, True)
            return self._finish(state, workflow, trace, END_NODE)
        workflow.status = WorkflowStatus.COMPLETED
        workflow.completed_at = utc_now()
        return self._finish(state, workflow, trace, END_NODE)


__all__ = [
    "END_NODE",
    "NODE_ORDER",
    "USABLE_STATUSES",
    "DEFAULT_MAX_REPAIR_ATTEMPTS",
    "STAGE_LOAD",
    "STAGE_EXTRACT",
    "STAGE_VALIDATE",
    "STAGE_ANALYZE",
    "STAGE_MATCH",
    "STAGE_JEV",
    "STAGE_POLICY",
    "STAGE_TAILOR",
    "STAGE_CLAIMS",
    "STAGE_ALIGN",
    "STAGE_APPROVAL",
    "STAGE_AUTHORIZE",
    "STAGE_APPLY",
    "STAGE_VERIFY",
    "STAGE_RECONCILE",
    "STAGE_CONTACT",
    "STAGE_DRAFT",
    "STAGE_OUTREACH",
    "STAGE_SEND",
    "STAGE_TRACK",
    "WorkflowGraphState",
    "WorkflowNode",
    "NodeHook",
    "HumanDecision",
    "HumanChannel",
    "WorkflowNodes",
    "build_workflow_nodes",
    "WorkflowGraph",
]
