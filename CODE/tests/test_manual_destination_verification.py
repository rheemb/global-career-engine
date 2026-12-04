"""The public Greenhouse verifier binds evidence and cannot start a session."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow import application_destination as destination
from src.workflow import ui_data, ui_server
from src.workflow.application_preparation import ApplicationPreparationService
from src.workflow.domain import (
    ExecutionMode, InitiatorSource, JDExtractionContent, JDExtractionMethod,
    JDExtractionResult, JDExtractionSource, JDExtractionStatus, ResumeJDAlignmentReport,
    TargetCountry, WorkflowInitiator, WorkflowState, WorkflowStatus,
)
from src.workflow.worker import WorkflowWorker


URL = "https://job-boards.greenhouse.io/example/jobs/5521"
OBSERVATION = {
    "statusCode": 200, "finalUrl": URL, "action": URL,
    "heading": "Data Engineer", "title": "Job Application for Data Engineer at Example",
    "body": "Build reliable data pipelines and validate analytical outputs. " * 5,
    "fields": [
        {"label": "Email", "type": "text", "required": True},
        {"label": "Resume/CV", "type": "file", "required": True},
    ],
}


@pytest.fixture
def case(tmp_path):
    store = WorkflowStore(tmp_path / "destination.sqlite")
    job = {"url": URL, "original_url": URL, "title": "Data Engineer", "company": "Example",
           "job_description": OBSERVATION["body"], "source": "manual_url"}
    job_id, revision = ui_server._persist_manual(SimpleNamespace(store=store), job, "manual_url")
    workflow = WorkflowState(
        workflow_id="wf_greenhouse", job_id=job_id, job_revision_id=revision,
        execution_mode=ExecutionMode.UI, target_country=TargetCountry.EU,
        initiator=WorkflowInitiator(source=InitiatorSource.UI), status=WorkflowStatus.PDF_GENERATED,
        jd=JDExtractionResult(
            status=JDExtractionStatus.SUCCESS, method=JDExtractionMethod.MANUAL,
            source=JDExtractionSource(original_url=URL, ats="greenhouse"),
            content=JDExtractionContent(title="Data Engineer", company="Example", plain_text=job["job_description"]),
        ),
    )
    store.ensure_case(workflow)
    state = {"workflow": workflow, "alignment_report": ResumeJDAlignmentReport(
        job_revision_id=revision, aggregate_score=0,
    )}
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, state)
    return store, workflow


def observe(url):
    assert url == URL
    return OBSERVATION


def test_verify_binds_proof_and_surfaces_questions_without_starting_or_regenerating(case):
    store, workflow = case
    wid = workflow.workflow_id
    state_before = store.load_graph_state(wid)
    before = ui_data.application_payload(store, None, wid)
    assert before["destination_verification_available"]
    assert before["application_blockers"] == [
        "Application blocked: Destination URL unverified",
        "Application blocked: JD alignment below threshold (0%)",
    ]
    inspection = destination.verify_manual_destination(store, wid, inspect=observe)
    assert inspection["status"] == "VERIFIED_APPLICATION_DESTINATION"
    assert inspection["questions"] == OBSERVATION["fields"]
    stored_proof, _ = destination.destination_proof(store, workflow)
    assert stored_proof.apply_url == stored_proof.posting_url == URL
    assert stored_proof.identity.requisition_id == "5521"
    after = ui_data.application_payload(store, None, wid)
    assert after["destination_inspection"]["questions"] == OBSERVATION["fields"]
    assert after["application_blockers"] == ["Application blocked: JD alignment below threshold (0%)"]
    assert not after["go_apply_available"]
    grid_row = next(r for r in ui_data.grid_rows(store, None)["rows"] if r["id"] == wid)
    assert grid_row["application_blockers"] == after["application_blockers"]
    assert store.load_graph_state(wid) == state_before
    assert not store.list_commands()
    assert [artifact["kind"] for artifact in store.list_artifacts(wid)] == ["destination_proof"]


@pytest.mark.parametrize(("change", "reason"), [
    ({"finalUrl": URL.replace("5521", "5522")}, "posting_tenant_or_requisition_changed"),
    ({"action": URL.replace("example", "different")}, "application_form_tenant_or_requisition_changed"),
    ({"action": ""}, "application_form_not_observed"),
    ({"title": "Job Application for Data Engineer at Other"}, "posting_employer_identity_not_observed"),
    ({"error": "posting_http_403"}, "posting_http_403"),
    ({"fields": OBSERVATION["fields"][:1]}, "application_form_controls_not_observed"),
])
def test_unproven_form_stays_blocked_without_publishing_proof(case, change, reason):
    store, workflow = case
    with pytest.raises(ValueError, match=reason):
        destination.verify_manual_destination(store, workflow.workflow_id, inspect=lambda _: {**OBSERVATION, **change})
    assert not store.list_artifacts(workflow.workflow_id)


def test_revision_change_while_observing_refuses_binding(case):
    store, workflow = case
    def changing_inspection(url):
        state = store.load_graph_state(workflow.workflow_id)
        state["workflow"].job_revision_id = "another_revision"
        store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, state)
        return observe(url)

    with pytest.raises(ValueError, match="destination_job_revision_changed_during_inspection"):
        destination.verify_manual_destination(store, workflow.workflow_id, inspect=changing_inspection)
    assert not store.list_artifacts(workflow.workflow_id)


def test_manual_url_intake_marks_destination_unverified(monkeypatch):
    from src.etl.url_import import UrlImporter

    job = {"source": "manual_url", "url": URL, "title": "Data Engineer", "company": "Example"}
    monkeypatch.setattr(UrlImporter, "analyze", lambda *_: SimpleNamespace(
        extraction_status="SUCCESS", jd_text=OBSERVATION["body"], as_job=lambda: job.copy(),
    ))
    prepared = ui_server._prepare_manual_url(SimpleNamespace(), {"job_url": URL, "target_country": "US"})
    assert prepared["destination_status"] == "unverified"
    assert "destination_resolution" not in prepared


def test_verified_aligned_request_reaches_preparation_and_rechecks_expired_proof(case, monkeypatch):
    from src.etl.discovery import resolution

    store, workflow = case
    wid = workflow.workflow_id
    destination.verify_manual_destination(store, wid, inspect=observe)
    state = store.load_graph_state(wid)
    state["alignment_report"] = ResumeJDAlignmentReport(job_revision_id=workflow.job_revision_id, aggregate_score=60)
    store.save_checkpoint(wid, wid, state)
    preparation = ApplicationPreparationService(store, bridge_factory=lambda _: None, notify=False)
    calls = []
    monkeypatch.setattr(preparation, "prepare", lambda requested: calls.append(requested))
    worker = WorkflowWorker(store, SimpleNamespace(), application_preparation=preparation)
    ctx = SimpleNamespace(store=store, job_lookup=None)
    monkeypatch.setattr(ui_server, "get_ui_workflow_context", lambda: ctx)
    monkeypatch.setattr(ui_server, "_worker_for_ui", lambda _: worker)
    assert ui_data.application_payload(store, None, wid)["go_apply_available"]
    assert ui_server.route_post(f"/api/workflows/{wid}/go-apply", {})[0] == 200
    assert worker.process_one().executed
    assert calls == [wid]

    destination.verify_manual_destination(store, wid, inspect=observe)
    assert ui_server.route_post(f"/api/workflows/{wid}/go-apply", {})[0] == 200

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(days=2)

    monkeypatch.setattr(resolution, "datetime", Later)
    assert worker.process_one().executed
    assert calls == [wid]
    assert ui_server.route_post(f"/api/workflows/{wid}/go-apply", {})[0] == 409
    assert any("Destination proof expired" in e["message"] for e in ui_data.application_payload(
        store, None, wid,
    )["session_events"])


def test_verify_endpoint_refuses_client_supplied_url(case, monkeypatch):
    store, workflow = case
    monkeypatch.setattr(ui_server, "get_ui_workflow_context", lambda: SimpleNamespace(store=store))
    code, *_ = ui_server.route_post(f"/api/workflows/{workflow.workflow_id}/verify-application-destination",
                                    {"url": URL})
    assert code == 400
    assert not store.list_artifacts(workflow.workflow_id)


def test_verify_endpoint_returns_current_read_only_inspection(case, monkeypatch):
    from src.etl import jd_extraction

    store, workflow = case
    def browser(url, *, greenhouse_form):
        assert greenhouse_form is True
        return observe(url)

    monkeypatch.setattr(jd_extraction, "browser_observation", browser)
    monkeypatch.setattr(ui_server, "get_ui_workflow_context", lambda: SimpleNamespace(store=store))
    path = f"/api/workflows/{workflow.workflow_id}/verify-application-destination"
    status, _, body = ui_server.route_post(path, {})
    assert status == 200
    assert b'"VERIFIED_APPLICATION_DESTINATION"' in body
    assert b'"Resume/CV"' in body
    assert not store.list_commands()
