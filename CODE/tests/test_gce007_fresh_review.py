"""GCE-007 Phase 1 Option 1 — fresh-review authority controls.

These are the maintained end-to-end controls for the two independent
re-reviews that returned REVISE:

* the parked-worker control (behavioral): a workflow parked on a historical
  gate revision that accepts a fresh revision must resume against the fresh
  revision, and the parked revision must never supersede it;
* the integrity controls: a row superseded between two reads is never
  accepted, a superseded row keeps its original decision metadata, and an
  unsupported skill under the correct employer fails closed at publication.

Everything here is synthetic and local: no provider, employer, account or
portal access, and no submission of any kind.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from s5_test_support import package_case

HISTORICAL_AT = "2026-01-02T03:04:05+00:00"
HISTORICAL_ACTOR = "historical-reviewer"


def _gate_service(store, approval_service):
    """A minimal graph service wired to the durable approval service."""
    from src.workflow.graph import WorkflowNodes
    from src.workflow.service import WorkflowService

    def _passthrough(state):
        return state

    nodes = WorkflowNodes(
        extract_jd=_passthrough,
        analyze_jd=_passthrough,
        match_candidate=_passthrough,
    )
    return WorkflowService(
        nodes,
        store=store,
        approval_service=approval_service,
        use_langgraph=False,
    )


def _park_at_material_gate(store, workflow, approval_id):
    """Persist a workflow paused at the material gate on a historical revision."""
    from src.workflow.domain import WorkflowStatus

    state = store.load_graph_state(workflow.workflow_id) or {"workflow": workflow}
    parked = workflow.model_copy(deep=True)
    parked.current_stage = "APPROVAL_GATE"
    parked.status = WorkflowStatus.WAITING_APPROVAL
    parked.active_approval_id = approval_id
    store.save_checkpoint(
        workflow.workflow_id,
        workflow.workflow_id,
        {
            **state,
            "workflow": parked,
            "approval_type": "RESUME",
            "approval_action": "approve_tailored_resume",
            "approval_target": "AUTHORIZE_APPLICATION",
            "resume_entry": "APPROVAL_GATE",
            "route": "__end__",
        },
    )
    return parked


def _historical_package_row(store, approval_id, *, actor=HISTORICAL_ACTOR, resolved_at=HISTORICAL_AT):
    """Turn a package approval into the historical exact-PDF record it was.

    The reviewed bytes stay exactly as they are; only the current QA evidence
    is missing, which is the historical shape the fresh-review decision
    covers.
    """
    with store.transaction() as conn:
        current = conn.execute(
            "SELECT context_json FROM approvals WHERE approval_id=?", (approval_id,)
        ).fetchone()
        context = json.loads(current["context_json"] or "{}")
        package = dict((context.get("extra") or {}).get("package") or {})
        package.pop("material_qa", None)
        context["extra"] = {**(context.get("extra") or {}), "package": package}
        conn.execute(
            "UPDATE approvals SET status='APPROVED', resolved_by=?, resolved_at=?, resolution=?, "
            "updated_at=? WHERE approval_id=?",
            (actor, resolved_at, "APPROVE", resolved_at, approval_id),
        )
        conn.execute(
            "UPDATE approvals SET context_json=? WHERE approval_id=?",
            (json.dumps(context), approval_id),
        )
    return package


def _new_revision(service, workflow, draft, revision):
    """Open a newer request revision of the same material gate."""
    from src.workflow.domain import ApprovalContext, ApprovalRequest, ApprovalType

    return service.create_request(
        ApprovalRequest(
            workflow_id=workflow.workflow_id,
            job_id=workflow.job_id,
            approval_type=ApprovalType.RESUME,
            execution_mode=workflow.execution_mode,
            target_country=workflow.target_country,
            requested_action="approve_tailored_resume",
            request_revision=revision,
            context=ApprovalContext(artifact_digest=draft.digest),
        )
    )


def test_duplicate_replay_references_allow_fresh_typography_package(tmp_path, monkeypatch):
    from src.workflow.approval_readiness import context, readiness, request_material_review
    from src.workflow.ui_data import job_detail

    store, workflow, draft, service, old = package_case(tmp_path, monkeypatch, real_pdf=True)
    old_row = service.get_row(old.approval_id)
    old_package = context(old_row)["extra"]["package"]
    version = workflow.resume_versions[-1]
    replay = version.model_copy(update={"created_at": HISTORICAL_AT})
    workflow.resume_versions.extend([replay, replay])
    _park_at_material_gate(store, workflow, old.approval_id)
    updated = store.latest_resume_draft(workflow.workflow_id)
    updated["fonts"] = {"family": "Times New Roman", "name_pt": 18, "body_pt": 10}
    store.save_resume_draft(workflow.workflow_id, updated)

    blockers = readiness(store, old_row)["blockers"]
    assert blockers == ["The selected résumé font or template revision changed. Request a fresh material review."]
    fresh = request_material_review(store, service, workflow.workflow_id)
    fresh_row = service.get_row(fresh.approval_id)
    package = context(fresh_row)["extra"]["package"]
    assert fresh.request_revision == 2
    assert fresh_row["status"] == "PENDING"
    assert readiness(store, fresh_row)["ready"]
    assert len(package["identity"]["versions"]) == 1
    assert package["identity"]["render_spec"]["fonts"]["family"] == "Times New Roman"
    assert job_detail(store, service, workflow.workflow_id)["pdf_review_revision"] == 2
    assert request_material_review(store, service, workflow.workflow_id).approval_id == fresh.approval_id
    assert service.get_row(old.approval_id)["status"] == "SUPERSEDED"
    assert context(service.get_row(old.approval_id))["extra"]["package"] == old_package
    assert len(store.load_graph_state(workflow.workflow_id)["workflow"].resume_versions) == 3

    workflow.resume_versions.append(version.model_copy(update={"claim_report_id": "conflicting-report"}))
    _park_at_material_gate(store, workflow, fresh.approval_id)
    assert "Unique current tailored version and profile provenance are required." in readiness(store, fresh_row)["blockers"]


def test_failed_or_stale_typography_review_preserves_previous_package(tmp_path, monkeypatch):
    from src.workflow import artifacts
    from src.workflow.approval_readiness import request_material_review

    store, workflow, _, service, old = package_case(tmp_path, monkeypatch)
    old_package = old.context.extra["package"]
    prior_rows = service.list_approvals(workflow_id=workflow.workflow_id)
    draft = store.latest_resume_draft(workflow.workflow_id)
    draft["fonts"] = {"family": "Times New Roman"}
    store.save_resume_draft(workflow.workflow_id, draft)

    with pytest.raises(ValueError, match="typography changed"):
        request_material_review(store, service, workflow.workflow_id,
                                expected_render_spec_digest=old_package["identity"]["render_spec_digest"])

    def fail_render(*args, **kwargs):
        return {"ok": False, "error": "Synthetic review render unavailable"}

    monkeypatch.setattr(artifacts, "generate_resume_pdf", fail_render)
    with pytest.raises(ValueError, match="Synthetic review render unavailable"):
        request_material_review(store, service, workflow.workflow_id)
    assert service.list_approvals(workflow_id=workflow.workflow_id) == prior_rows
    assert service.get(old.approval_id).status.value == "PENDING"
    assert service.get(old.approval_id).context.extra["package"] == old_package


def test_parked_worker_resumes_the_accepted_fresh_revision(tmp_path, monkeypatch):
    """A parked worker consumes the accepted fresh revision, not the old one.

    The workflow is parked at the material gate on a historical revision 1
    whose exact PDF bytes carry no current QA. A fresh review produces
    revision 2, the human approves exactly that revision, and the ordinary
    worker path processes the queued resume command. Revision 2 must stay the
    current approved package, revision 1 must never be reconstructed as a new
    request, the historical decision must stay readable, and finalization must
    promote the identical approved bytes.
    """
    from src.workflow import worker as worker_module
    from src.workflow.approval_readiness import request_material_review

    store, workflow, draft, service, historical = package_case(tmp_path, monkeypatch)
    historical_package = _historical_package_row(store, historical.approval_id)
    _park_at_material_gate(store, workflow, historical.approval_id)

    fresh = request_material_review(store, service, workflow.workflow_id)
    assert fresh.approval_id != historical.approval_id
    assert fresh.request_revision == 2
    package = fresh.context.extra["package"]
    assert package["material_qa"]["fact_scope_digest"]

    outcome = service.resolve(fresh.approval_id, "APPROVE", actor_id="current-reviewer", source="ui")
    assert outcome.status == "resolved"
    assert outcome.resume_command_id

    # The queued resume command carries the exact accepted approval identity.
    resume_commands = [
        command for command in store.list_commands()
        if command.command_type == "RESUME_WORKFLOW" and command.workflow_id == workflow.workflow_id
    ]
    assert len(resume_commands) == 1
    assert resume_commands[0].payload["approval_id"] == fresh.approval_id
    assert int(resume_commands[0].payload["request_revision"]) == 2

    # The historical revision was superseded, but its own decision metadata is
    # preserved and its bytes stay readable.
    old_row = service.get_row(historical.approval_id)
    assert old_row["status"] == "SUPERSEDED"
    assert old_row["resolved_by"] == HISTORICAL_ACTOR
    assert old_row["resolved_at"] == HISTORICAL_AT
    assert old_row["resolution"] == "APPROVE"
    assert Path(historical_package["ref"]).is_file()

    # The ordinary worker path: claim the queued command, execute it, settle
    # it and run the production finalization.
    approval_ids_before_resume = {
        row["approval_id"] for row in service.list_approvals(workflow_id=workflow.workflow_id)
    }
    monkeypatch.setattr(worker_module, "_service_for_command", lambda store, command: _gate_service(store, service))
    monkeypatch.setattr("src.workflow.agent_control.is_paused", lambda: False)
    processed = worker_module._run_worker_pool_iteration(store)
    assert processed == "RESUME_WORKFLOW"

    # Revision 2 is still the current approved package; the resuming worker
    # created no request at all.
    package_rows = [
        row for row in service.list_approvals(workflow_id=workflow.workflow_id)
        if row["requested_action"] == "approve_tailored_resume"
    ]
    assert {row["approval_id"] for row in package_rows} == approval_ids_before_resume
    assert service.get_row(fresh.approval_id)["status"] == "APPROVED"
    assert service.get_row(historical.approval_id)["status"] == "SUPERSEDED"

    # The historical decision and bytes are still readable after the resume.
    assert service.get_row(historical.approval_id)["resolved_by"] == HISTORICAL_ACTOR
    assert Path(historical_package["ref"]).is_file()

    # Finalization promoted the identical approved reference and digest.
    promoted = [row for row in store.list_artifacts(workflow.workflow_id) if row["kind"] == "resume_pdf"]
    assert len(promoted) == 1
    assert promoted[0]["ref"] == package["ref"]
    assert promoted[0]["digest"] == package["pdf_digest"]
    assert Path(promoted[0]["ref"]).read_bytes() == Path(package["ref"]).read_bytes()
    final = (store.load_graph_state(workflow.workflow_id) or {}).get("workflow")
    assert final is not None and final.status.value == "PDF_GENERATED"


def test_stale_resume_without_an_accepted_revision_cannot_supersede_the_fresh_one(tmp_path, monkeypatch):
    """A resume that names no accepted revision can never supersede it.

    The accepted revision is the only upload authority. A durable resume
    command that carries no approval identity must not reconstruct the
    historical revision the workflow was parked on, because that would let
    the historical revision supersede the accepted one.
    """
    from src.workflow.approval_readiness import request_material_review
    from src.workflow.domain import ApprovalAction
    from src.workflow.graph import HumanDecision
    from src.workflow.worker import WorkflowWorker, decision_to_payload

    store, workflow, draft, service, historical = package_case(tmp_path, monkeypatch)
    _historical_package_row(store, historical.approval_id)
    _park_at_material_gate(store, workflow, historical.approval_id)

    # A stale resume command, queued before the fresh review, that names no
    # accepted approval identity.
    worker = WorkflowWorker(store, _gate_service(store, service), worker_id="test-worker")
    worker.store.enqueue_command(
        "RESUME_WORKFLOW",
        workflow_id=workflow.workflow_id,
        payload={"decision": decision_to_payload(HumanDecision(action=ApprovalAction.APPROVE, actor_id="test"))},
        dedupe_key=f"resume:{workflow.workflow_id}:stale-unbound",
    )

    fresh = request_material_review(store, service, workflow.workflow_id)
    assert service.resolve(fresh.approval_id, "APPROVE", actor_id="current-reviewer").status == "resolved"
    assert service.get_row(historical.approval_id)["status"] == "SUPERSEDED"
    approval_ids_before = {
        row["approval_id"] for row in service.list_approvals(workflow_id=workflow.workflow_id)
    }

    claimed = worker.try_claim()
    assert claimed is not None and claimed.command_type == "RESUME_WORKFLOW"
    assert "approval_id" not in (claimed.payload or {})
    worker.process_claimed(claimed)

    # No request was reconstructed and the accepted revision still holds.
    approval_ids_after = {
        row["approval_id"] for row in service.list_approvals(workflow_id=workflow.workflow_id)
    }
    assert approval_ids_after == approval_ids_before
    assert service.get_row(fresh.approval_id)["status"] == "APPROVED"
    state = store.load_graph_state(workflow.workflow_id) or {}
    assert state["workflow"].status.value == "WAITING_APPROVAL"
    assert "superseded" in str(state.get("approval_blocker") or "")


def test_the_accepted_revision_binds_only_its_own_gate(tmp_path, monkeypatch):
    """The accepted revision must not be reused by a later gate in the same run.

    The compiled graph keeps a state channel when a node returns without the
    key, so the binding has to be cleared explicitly. A leaked binding makes
    the next gate reuse the already accepted approval instead of asking for
    its own decision.
    """
    from src.workflow.domain import ApprovalAction, ApprovalContext, ApprovalRequest, ApprovalType
    from src.workflow.graph import HumanDecision, WorkflowNodes
    from src.workflow.service import WorkflowService

    store, workflow, draft, service, _ = package_case(tmp_path, monkeypatch)
    match = service.create_request(ApprovalRequest(
        workflow_id=workflow.workflow_id, job_id=workflow.job_id, execution_mode=workflow.execution_mode,
        target_country=workflow.target_country, approval_type=ApprovalType.RESUME,
        requested_action="review_candidate_match", context=ApprovalContext(artifact_digest=draft.digest),
    ))
    assert service.resolve(match.approval_id, "APPROVE").status == "resolved"

    def _passthrough(state):
        return state

    nodes = WorkflowNodes(
        extract_jd=_passthrough,
        analyze_jd=_passthrough,
        match_candidate=_passthrough,
        evaluate_alignment=_passthrough,
    )
    # The compiled (LangGraph) runner is the production default and is the
    # one that keeps a state channel between nodes.
    graph_service = WorkflowService(nodes, store=store, approval_service=service, use_langgraph=True)

    state = store.load_graph_state(workflow.workflow_id) or {"workflow": workflow}
    parked = workflow.model_copy(deep=True)
    parked.current_stage = "APPROVAL_GATE"
    state = {**state, "workflow": parked, "resume_entry": "APPROVAL_GATE", "route": "__end__",
             "approval_action": "review_candidate_match", "approval_type": "RESUME",
             "approval_target": "EVALUATE_ALIGNMENT"}

    result = graph_service.resume_workflow(
        state,
        HumanDecision(action=ApprovalAction.APPROVE, actor_id="owner"),
        approval_binding={"approval_id": match.approval_id, "request_revision": match.request_revision},
    )
    # The binding is spent on the gate it belongs to.
    assert result.get("resume_approval") is None
    assert result["workflow"].status.value == "WAITING_APPROVAL"
    pending = result["pending_approval"]
    assert pending.requested_action == "approve_tailored_resume"
    assert pending.approval_id != match.approval_id
    assert service.get_row(match.approval_id)["status"] == "APPROVED"


@pytest.mark.parametrize("changed", ["gate", "status"])
def test_bound_resume_blocks_wrong_gate_or_superseded_decision(tmp_path, monkeypatch, changed):
    from src.workflow.domain import ApprovalAction
    from src.workflow.graph import HumanDecision

    store, workflow, _, service, request = package_case(tmp_path, monkeypatch)
    assert service.resolve(request.approval_id, "APPROVE").status == "resolved"
    _park_at_material_gate(store, workflow, request.approval_id)
    state = store.load_graph_state(workflow.workflow_id)
    if changed == "gate":
        state["approval_action"] = "review_candidate_match"
    else:
        get = service.get

        def superseding_get(approval_id):
            old = get(approval_id)
            with store.transaction() as conn:
                conn.execute("UPDATE approvals SET status='SUPERSEDED' WHERE approval_id=?", (approval_id,))
            return old

        monkeypatch.setattr(service, "get", superseding_get)
    result = _gate_service(store, service).resume_workflow(
        state, HumanDecision(action=ApprovalAction.APPROVE),
        approval_binding={"approval_id": request.approval_id, "request_revision": request.request_revision},
    )
    assert result["workflow"].status.value == "WAITING_APPROVAL"
    assert result["resume_approval"] is None
    assert ("different workflow gate" if changed == "gate" else "no longer current") in result["approval_blocker"]


def test_open_session_cannot_upload_after_its_approval_is_superseded(tmp_path, monkeypatch):
    from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
    from src.workflow.approval_readiness import request_material_review
    from src.workflow.artifacts import generate_resume_pdf
    from src.workflow.browser_models import BrowserField
    from src.workflow.resume_provenance import verify_resume_binding

    store, workflow, _, service, request = package_case(tmp_path, monkeypatch)
    assert service.resolve(request.approval_id, "APPROVE").status == "resolved"
    assert generate_resume_pdf(store, workflow.workflow_id)["ok"]
    artifact = next(row for row in store.list_artifacts(workflow.workflow_id) if row["kind"] == "resume_pdf")
    assert verify_resume_binding(store, workflow, artifact) == (True, "")
    answers = ResolverAnswerProvider(
        None, resume_path=artifact["ref"], resume_digest=artifact["digest"],
        resume_upload_authority=lambda: verify_resume_binding(store, workflow, artifact),
    )

    class Bridge:
        def upload(self, *args, **kwargs):
            pytest.fail("a superseded approval must never reach the bridge")

    fresh = request_material_review(store, service, workflow.workflow_id)
    assert fresh.approval_id != request.approval_id
    field = BrowserField(field_id="resume", control="file_upload")
    did_upload, reason = ApplicationBrowserAgent(Bridge(), answers)._upload_with_verification(field, artifact["ref"])
    assert not did_upload and "no longer current" in reason


def test_superseded_approval_between_reads_is_not_accepted(tmp_path, monkeypatch):
    """A row superseded between two reads must never authorize preparation."""
    from src.workflow import artifacts
    from src.workflow.resume_provenance import approved_approval_row, verify_resume_binding

    store, workflow, draft, service, request = package_case(tmp_path, monkeypatch)
    assert service.resolve(request.approval_id, "APPROVE").status == "resolved"
    promoted = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    assert promoted["reused_approved_bytes"]
    artifact = next(row for row in store.list_artifacts(workflow.workflow_id) if row["kind"] == "resume_pdf")
    assert verify_resume_binding(store, workflow, artifact) == (True, "")

    # A new revision supersedes the approved row between the binding read and
    # the provenance re-read.
    newer = _new_revision(service, workflow, draft, 2)
    assert newer.approval_id != request.approval_id
    assert approved_approval_row(store, workflow.workflow_id, draft.digest, approval_id=request.approval_id) is None
    valid, reason = verify_resume_binding(store, workflow, artifact)
    assert valid is False
    assert "no longer current" in reason
    # The superseded approval cannot promote bytes either.
    blocked = artifacts.generate_resume_pdf(store, workflow.workflow_id)
    assert blocked["ok"] is False
    assert "no longer current" in blocked["error"]


def test_new_revision_preserves_the_historical_decision_metadata(tmp_path, monkeypatch):
    """Creating a revision never rewrites the old row's decision fields."""
    store, workflow, draft, service, request = package_case(tmp_path, monkeypatch)
    assert service.resolve(request.approval_id, "APPROVE", actor_id="historic-owner").status == "resolved"
    before = service.get_row(request.approval_id)
    assert before["resolved_by"] == "historic-owner"
    assert before["resolution"] == "APPROVE"
    resolved_at = before["resolved_at"]
    assert resolved_at

    newer = _new_revision(service, workflow, draft, 2)
    after = service.get_row(request.approval_id)
    assert after["status"] == "SUPERSEDED"
    assert after["resolved_by"] == "historic-owner"
    assert after["resolved_at"] == resolved_at
    assert after["resolution"] == "APPROVE"
    # The supersession event itself is archived separately.
    supersessions = service.list_supersessions(request.approval_id)
    assert len(supersessions) == 1
    assert supersessions[0]["original_status"] == "APPROVED"
    assert supersessions[0]["original_resolved_by"] == "historic-owner"
    assert supersessions[0]["original_resolution"] == "APPROVE"
    assert supersessions[0]["superseded_by_approval_id"] == newer.approval_id


def test_imported_legacy_row_keeps_its_own_disposition(tmp_path):
    """An imported row without a resolution audit keeps what it already had."""
    from src.db.workflow_store import WorkflowStore
    from src.workflow.approval_service import ApprovalService
    from src.workflow.domain import (
        ApprovalContext,
        ApprovalRequest,
        ApprovalType,
        ExecutionMode,
        TargetCountry,
    )

    store = WorkflowStore(tmp_path / "legacy.sqlite")
    service = ApprovalService(store)
    imported = service.import_legacy_records(
        [
            {
                "request_id": "legacy-1",
                "status": "approved",
                "request": {
                    "action": "approve_tailored_resume",
                    "summary": "historical",
                    "job": {"metadata": {"workflow_id": "legacy-workflow", "approval_type": "RESUME"}},
                },
            }
        ],
        source="synthetic",
    )
    assert imported == 1
    row = service.list_approvals(workflow_id="legacy-workflow")[0]
    assert int(row["legacy"]) == 1
    assert row["status"] == "APPROVED"
    assert row["resolved_at"]
    original_resolution = row["resolution"]
    assert original_resolution

    newer = service.create_request(
        ApprovalRequest(
            workflow_id="legacy-workflow",
            approval_type=ApprovalType.RESUME,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            requested_action="approve_tailored_resume",
            request_revision=2,
            context=ApprovalContext(artifact_digest="sha256:synthetic"),
        )
    )
    assert newer.approval_id
    after = service.get_row(row["approval_id"])
    assert after["status"] == "SUPERSEDED"
    # Nothing is fabricated: the disposition that existed is the one preserved.
    assert after["resolved_at"] == row["resolved_at"]
    assert after["resolution"] == original_resolution
    assert service.list_resolutions(row["approval_id"]) == []


@pytest.mark.parametrize("bullet_text,expected_ok", [
    ("Built a verified pipeline for Acme", True),
    ("Built a verified pipeline with Docker for Acme", False),
])
def test_unsupported_skill_under_the_correct_employer_fails_closed(tmp_path, monkeypatch, bullet_text, expected_ok):
    """Publication requires positive scoped support, not the safety floor alone."""
    from src.workflow import artifacts
    from src.workflow.domain import CandidateEvidence

    store, workflow, draft, _, _ = package_case(tmp_path, monkeypatch)
    quote = "Built a verified pipeline"
    section = draft.sections[0].model_copy(update={"bullets": [
        draft.sections[0].bullets[0].model_copy(update={
            "group": "Acme", "text": bullet_text, "evidence_ids": ["acme"],
        }),
    ]})
    selected = draft.model_copy(update={"sections": [section]})
    with store.transaction() as conn:
        item = CandidateEvidence(
            evidence_id="acme", employer="Acme", source_document="synthetic",
            source_quote=quote, verification_status="VERIFIED", approved_by="owner",
        )
        conn.execute(
            "INSERT INTO candidate_evidence (evidence_id,employer,source_document,source_hash,"
            "verification_status,approved_by,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
            ("acme", "Acme", item.source_document, item.source_hash, "VERIFIED", item.approved_by,
             item.model_dump_json(), item.created_at),
        )
        conn.execute(
            "UPDATE resume_drafts SET payload_json=? WHERE draft_id=?",
            (selected.model_dump_json(), selected.draft_id),
        )

    def render_attributed(_, supplied, geometry):
        return artifacts._render_section({"title": "Experience", "blocks": [
            {"style": "Heading 3", "text": "Acme"},
            {"style": "List Bullet", "text": quote},
        ]}, supplied)

    monkeypatch.setattr(artifacts, "_build_template_resume_html", render_attributed)
    result = artifacts.generate_resume_pdf(store, workflow.workflow_id, review_only=True)
    if expected_ok:
        assert result["ok"], result
    else:
        assert result["ok"] is False
        assert "not positively supported" in result["error"]
