"""Start and resume the single shared business workflow (Phase 5).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/workflow_service.py``. It owns workflow creation
(stable workflow/thread IDs) and in-process resume by jumping the graph entry to
the pending stage.

Durable persistence (application case, node attempts, snapshot checkpoints) is
provided by the Phase 6 :class:`db.workflow_store.WorkflowStore`; a store and a
LangGraph checkpointer may be injected but default to ``None`` (opt-in
durability). The ``with_*`` classmethods (``with_tailoring``,
``with_alignment``, ``with_application``, ``with_outreach``) wire the
Phase 10/11/12/13 graph nodes; a bare graph leaves unwired stages to stop with
an explicit ``NEEDS_INPUT`` ``disabled_stage`` marker rather than faking
success.
"""

from __future__ import annotations

from typing import Any, Callable

from src.workflow.domain import (
    ExecutionMode,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
    new_id,
)
from src.workflow.graph import (
    DEFAULT_MAX_REPAIR_ATTEMPTS,
    HumanChannel,
    HumanDecision,
    NodeHook,
    WorkflowGraph,
    WorkflowGraphState,
    WorkflowNodes,
)
from src.workflow.policy import PolicyEngine


class WorkflowService:
    """Start and resume the single shared business workflow."""

    def __init__(
        self,
        nodes: WorkflowNodes,
        *,
        store: Any | None = None,
        policy: PolicyEngine | None = None,
        human_channel: HumanChannel | None = None,
        channel_resolver: Callable[[ExecutionMode], HumanChannel | None] | None = None,
        checkpointer: object | None = None,
        use_langgraph: bool = True,
        max_repair_attempts: int = DEFAULT_MAX_REPAIR_ATTEMPTS,
        on_node: NodeHook | None = None,
        approval_service: object | None = None,
        interaction_router: object | None = None,
    ) -> None:
        self.store = store
        self.approval_service = approval_service
        if interaction_router is None and store is not None:
            from src.workflow.human_interaction import HumanInteractionRouter, telegram_notifications_enabled

            interaction_router = HumanInteractionRouter(store, telegram_enabled=telegram_notifications_enabled())
        self.graph = WorkflowGraph(
            nodes,
            policy=policy,
            human_channel=human_channel,
            channel_resolver=channel_resolver,
            checkpointer=checkpointer,
            use_langgraph=use_langgraph,
            max_repair_attempts=max_repair_attempts,
            on_node=on_node,
            approval_service=approval_service,
            interaction_router=interaction_router,
        )

    # --- pure graph execution ----------------------------------------------

    def start_workflow(self, workflow: WorkflowState) -> WorkflowGraphState:
        return self.graph.invoke(workflow)

    def resume_workflow(
        self,
        state: WorkflowGraphState,
        decision: HumanDecision,
        *,
        approval_binding: dict | None = None,
        config: dict | None = None,
    ) -> WorkflowGraphState:
        return self.graph.resume(state, decision, approval_binding=approval_binding, config=config)

    # --- orchestration (optional store injected in Phase 6) ------------------

    def start(
        self,
        *,
        execution_mode: ExecutionMode,
        target_country: TargetCountry,
        initiator: WorkflowInitiator,
        workflow_id: str = "",
        job_id: str = "",
        job_revision_id: str = "",
        application_case_id: str = "",
        destination_country_code: str = "",
        locale: str = "",
        config: dict | None = None,
        jd: Any | None = None,
        intake_profile_binding: dict | None = None,
    ) -> WorkflowGraphState:
        workflow = WorkflowState(
            workflow_id=workflow_id or new_id("wf"),
            execution_mode=execution_mode,
            target_country=target_country,
            destination_country_code=destination_country_code,
            locale=locale,
            initiator=initiator,
            job_id=job_id,
            job_revision_id=job_revision_id,
            application_case_id=application_case_id,
            # A pre-supplied extraction (e.g. pasted manual JD text) makes the
            # graph skip URL extraction and go straight to analyze.
            jd=jd,
            intake_profile_binding=intake_profile_binding or {},
            selected_profile_id=(intake_profile_binding or {}).get("profile_id", ""),
            selected_profile_domain=(intake_profile_binding or {}).get("domain", ""),
            profile_selection_source="intake" if intake_profile_binding else "",
        )
        if self.store is not None:
            self.store.ensure_case(workflow)
        state = self.start_workflow(workflow)
        if self.store is not None:
            # W8 (G19): in-process starts (UI start, tests) bind the invocation
            # sink too so the Pipeline view has summaries for these runs.
            try:
                from src.agents.observability import bind_invocation_sink, reset_invocation_sink, workflow_sink

                token = bind_invocation_sink(workflow_sink(self.store, workflow.workflow_id))
            except Exception:  # noqa: BLE001
                token = None
            try:
                self._persist(workflow, state, command_id="")
            finally:
                reset_invocation_sink(token)
        return state

    def resume(
        self,
        state: WorkflowGraphState | str,
        decision: HumanDecision,
        *,
        approval_binding: dict | None = None,
        config: dict | None = None,
        command_id: str = "",
    ) -> WorkflowGraphState:
        if isinstance(state, str):
            state = self.load_state(state)
        result = self.resume_workflow(state, decision, approval_binding=approval_binding, config=config)
        if self.store is not None:
            self._persist(result["workflow"], result, command_id=command_id)
        return result

    def load_state(self, workflow_id: str) -> WorkflowGraphState:
        """Load the latest durable graph state for a workflow (Phase 6 store)."""
        if self.store is None:
            raise RuntimeError("no workflow store configured")
        loaded = self.store.load_graph_state(workflow_id)
        if loaded is None:
            raise KeyError(f"unknown workflow: {workflow_id}")
        return loaded  # type: ignore[return-value]

    def _persist(self, workflow: WorkflowState, state: WorkflowGraphState, *, command_id: str) -> None:
        if self.store is None:
            return
        self.store.ensure_case(workflow)
        self.store.record_node_attempts(
            workflow.workflow_id,
            command_id,
            list(state.get("node_trace") or []),
        )
        self.store.save_checkpoint(
            workflow.workflow_id,
            workflow.thread_id or workflow.workflow_id,
            state,
            command_id=command_id,
        )

    # --- Phase 10: evidence-backed tailoring factory ------------------------

    @classmethod
    def with_tailoring(
        cls,
        *,
        jd_url: str,
        evidence: Any,
        profile: Any,
        template: Any,
        existing_resume: str,
        existing_sections: dict[str, str] | None = None,
        candidate_evidence: Any = (),
        candidate_profile_version: int = 1,
        candidate_evidence_version: str = "",
        fetcher: Any = None,
        browser_fetcher: Any = None,
        model: Any = None,
        strategy: str = "deterministic",
        store: Any | None = None,
        approval_service: object | None = None,
        base_resume_path: Any = None,
        track_file_path: Any = None,
        available_domains: Any = (),
        override_domain: str = "",
        preferred_domain: str = "",
        profile_country: str = "",
        **kwargs: Any,
    ) -> "WorkflowService":
        """Wire the Phase 10 evidence-backed tailoring + claim nodes.

        Additive: the deterministic base-resume tracker runs before the tailor
        node. Alignment/application/outreach remain unavailable until their
        phases. No model is called unless ``strategy="model"`` and a model is
        supplied.
        """
        from src.agents.resume_tailoring import build_base_resume_tracker_node, build_tailoring_nodes
        from src.workflow.graph import build_workflow_nodes

        tailor_node, claims_node = build_tailoring_nodes(
            evidence=evidence,
            profile=profile,
            template=template,
            existing_resume=existing_resume,
            existing_sections=existing_sections,
            model=model,
            strategy=strategy,
            store=store,
            base_resume_path=base_resume_path,
            track_file_path=track_file_path,
        )
        tracker_node = build_base_resume_tracker_node(
            base_resume_path=base_resume_path,
            track_file_path=track_file_path,
            existing_resume=existing_resume,
            existing_sections=existing_sections,
        )
        nodes = build_workflow_nodes(
            jd_url=jd_url,
            candidate_evidence=candidate_evidence or evidence,
            candidate_profile_version=candidate_profile_version,
            candidate_evidence_version=candidate_evidence_version,
            fetcher=fetcher,
            browser_fetcher=browser_fetcher,
            base_resume_tracker=tracker_node,
            tailor_resume=tailor_node,
            validate_claims=claims_node,
            available_domains=available_domains,
            override_domain=override_domain,
            preferred_domain=preferred_domain,
            profile_country=profile_country,
        )
        return cls(nodes, store=store, approval_service=approval_service, **kwargs)

    @classmethod
    def with_alignment(
        cls,
        *,
        jd_url: str,
        evidence: Any,
        profile: Any,
        template: Any,
        existing_resume: str,
        existing_sections: dict[str, str] | None = None,
        candidate_evidence: Any = (),
        candidate_profile_version: int = 1,
        candidate_evidence_version: str = "",
        fetcher: Any = None,
        browser_fetcher: Any = None,
        model: Any = None,
        strategy: str = "deterministic",
        alignment_config: Any = None,
        store: Any | None = None,
        approval_service: object | None = None,
        base_resume_path: Any = None,
        track_file_path: Any = None,
        available_domains: Any = (),
        override_domain: str = "",
        preferred_domain: str = "",
        profile_country: str = "",
        **kwargs: Any,
    ) -> "WorkflowService":
        """Wire Phase 10 tailoring + Phase 11 explainable alignment nodes.

        The alignment node compares the exact same draft the workflow produced,
        so base/tailored scores share the same JD/evidence/config inputs. Reports
        only persist when a store is supplied.
        """
        from src.agents.resume_alignment import build_tailoring_alignment_nodes
        from src.agents.resume_tailoring import build_base_resume_tracker_node
        from src.workflow.graph import build_workflow_nodes

        tailor_node, claims_node, alignment_node = build_tailoring_alignment_nodes(
            evidence=evidence,
            profile=profile,
            template=template,
            existing_resume=existing_resume,
            existing_sections=existing_sections,
            model=model,
            strategy=strategy,
            config=alignment_config,
            store=store,
            base_resume_path=base_resume_path,
            track_file_path=track_file_path,
        )
        tracker_node = build_base_resume_tracker_node(
            base_resume_path=base_resume_path,
            track_file_path=track_file_path,
            existing_resume=existing_resume,
            existing_sections=existing_sections,
        )
        nodes = build_workflow_nodes(
            jd_url=jd_url,
            candidate_evidence=candidate_evidence or evidence,
            candidate_profile_version=candidate_profile_version,
            candidate_evidence_version=candidate_evidence_version,
            fetcher=fetcher,
            browser_fetcher=browser_fetcher,
            base_resume_tracker=tracker_node,
            tailor_resume=tailor_node,
            validate_claims=claims_node,
            evaluate_alignment=alignment_node,
            available_domains=available_domains,
            override_domain=override_domain,
            preferred_domain=preferred_domain,
            profile_country=profile_country,
        )
        return cls(nodes, store=store, approval_service=approval_service, **kwargs)

    @classmethod
    def with_application(
        cls,
        *,
        jd_url: str,
        plans: Any,
        executor: Any,
        evidence: Any = (),
        candidate_profile_version: int = 1,
        candidate_evidence_version: str = "",
        profile: Any = None,
        approval_service: object | None = None,
        fetcher: Any = None,
        browser_fetcher: Any = None,
        store: Any | None = None,
        **kwargs: Any,
    ) -> "WorkflowService":
        """Wire the Phase 12 authorized application nodes into the shared graph.

        Additive: the executor never decides to apply, and live submit stays
        disabled unless explicitly enabled on the executor.
        """
        from src.workflow.application_executor import build_application_nodes
        from src.workflow.graph import build_workflow_nodes

        authorize_node, apply_node, verify_node = build_application_nodes(
            executor,
            plans=plans,
            profile=profile,
            approval_service=approval_service,
        )
        nodes = build_workflow_nodes(
            jd_url=jd_url,
            candidate_evidence=evidence,
            candidate_profile_version=candidate_profile_version,
            candidate_evidence_version=candidate_evidence_version,
            fetcher=fetcher,
            browser_fetcher=browser_fetcher,
            authorize_application=authorize_node,
            apply_application=apply_node,
            verify_application=verify_node,
        )
        return cls(nodes, store=store, approval_service=approval_service, **kwargs)

    @classmethod
    def with_outreach(
        cls,
        *,
        jd_url: str,
        contact_candidates: Any = (),
        outreach_plans: Any = None,
        approval_service: object | None = None,
        store: Any | None = None,
        claim_report_provider: Any = None,
        evidence: Any = (),
        profile: Any = None,
        template: Any = None,
        existing_resume: str = "",
        existing_sections: dict[str, str] | None = None,
        model: Any = None,
        strategy: str = "deterministic",
        alignment_config: Any = None,
        **kwargs: Any,
    ) -> "WorkflowService":
        """Wire cited contact research + authorized outreach into the graph.

        Sending still requires an APPROVED outreach approval and an
        outreach-scoped grant; drafting does not send. Application approval is
        not outreach approval.
        """
        from src.agents.contact_research import build_contact_research_node
        from src.workflow.graph import build_workflow_nodes
        from src.workflow.outreach_executor import OutreachExecutor, build_outreach_nodes

        tailor_node = claims_node = alignment_node = None
        if evidence and profile is not None and template is not None:
            from src.agents.resume_alignment import build_tailoring_alignment_nodes

            tailor_node, claims_node, alignment_node = build_tailoring_alignment_nodes(
                evidence=evidence,
                profile=profile,
                template=template,
                existing_resume=existing_resume,
                existing_sections=existing_sections,
                model=model,
                strategy=strategy,
                config=alignment_config,
                store=store,
            )

        executor = OutreachExecutor(store=store, approval_service=approval_service)
        draft_node, send_node = build_outreach_nodes(
            executor,
            plans=outreach_plans if outreach_plans is not None else {},
            approval_service=approval_service,
            claim_report_provider=claim_report_provider,
        )
        research_node = build_contact_research_node(candidates=contact_candidates, store=store)

        nodes = build_workflow_nodes(
            jd_url=jd_url,
            candidate_evidence=evidence,
            tailor_resume=tailor_node,
            validate_claims=claims_node,
            evaluate_alignment=alignment_node,
            contact_research=research_node,
            draft_outreach=draft_node,
            send_outreach=send_node,
        )
        return cls(nodes, store=store, approval_service=approval_service, **kwargs)


__all__ = ["WorkflowService"]
