"""Maintained controls for GCE-020 append-only CRM tracking and reminders."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow.tracking import TrackingService, project_records


@pytest.fixture()
def service(tmp_path):
    store = WorkflowStore(tmp_path / "state.sqlite")
    return TrackingService(store, now=lambda: datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc))


def test_replay_reproduces_projection_and_repeat_append_is_idempotent(service):
    service.set_stage("wf-1", "PREPARING", occurred_at="2026-11-20T10:00:00Z")
    service.record_outcome("wf-1", "pending", occurred_at="2026-11-20T10:05:00Z")
    service.add_note("wf-1", "Recruiter said two weeks", occurred_at="2026-11-20T10:06:00Z")
    first = service.project("wf-1")
    replayed = project_records(service.records("wf-1"), now=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc))
    assert replayed == first
    assert first["workflow"]["stage"] == "PREPARING"
    assert first["outcome"]["state"] == "pending"
    assert first["notes"][0]["text"] == "Recruiter said two weeks"
    # The same logical record is a no-op on replay.
    assert service.set_stage("wf-1", "PREPARING", occurred_at="2026-11-20T10:00:00Z")["written"] == 0
    assert service.project("wf-1") == first


def test_superseding_correction_retains_the_original_and_projects_the_new_value(service):
    original = service.set_stage("wf-2", "PREPARING", occurred_at="2026-11-20T09:00:00Z")
    correction = service.correct(
        "wf-2",
        supersedes=original["tracking_id"],
        kind="STAGE_SET",
        data={"stage": "READY_FOR_REVIEW", "note": "corrected stage"},
        occurred_at="2026-11-20T09:30:00Z",
    )
    records = service.records("wf-2")
    assert len(records) == 2, "the original record must be retained, not edited"
    assert records[0]["stage"] == "PREPARING"
    projection = service.project("wf-2")
    assert projection["workflow"]["stage"] == "READY_FOR_REVIEW"
    assert projection["counts"]["superseded"] == 1
    assert correction["tracking_id"] != original["tracking_id"]
    with pytest.raises(ValueError, match="does not exist"):
        service.correct("wf-2", supersedes="trk_missing", kind="STAGE_SET", data={"stage": "X"})


def test_timezone_normalization_and_reminder_is_an_outbox_intent_only(service):
    result = service.schedule_reminder(
        "wf-3",
        reminder_id="rem-1",
        label="Follow up with recruiter",
        due_at="2026-11-21T09:00:00",
        timezone_name="Europe/Berlin",
        occurred_at="2026-11-20T10:00:00Z",
    )
    assert result["due_at_utc"] == "2026-11-21T08:00:00+00:00"
    assert result["delivery"] == "manual_only"
    outbox = service.store.list_outbox()
    assert len(outbox) == 1 and outbox[0]["channel"] == "reminder" and outbox[0]["status"] == "pending"
    payload = json.loads(outbox[0]["payload_json"])
    assert payload["delivery"] == "manual_only" and payload["due_at_utc"] == "2026-11-21T08:00:00+00:00"
    assert service.project("wf-3")["reminders"][0]["state"] == "due_soon"
    late = service.project("wf-3", now=datetime(2026, 11, 22, tzinfo=timezone.utc))
    assert late["reminders"][0]["state"] == "overdue"
    # The outbox row stays pending: this service never sends.
    assert service.store.list_outbox(status="pending")[0]["attempts"] == 0
    replay = service.schedule_reminder("wf-3", reminder_id="rem-1", label="Follow up with recruiter",
                                       due_at="2026-11-21T09:00:00", timezone_name="Europe/Berlin")
    assert replay["written"] == 0 and replay["outbox_id"] == result["outbox_id"]
    with pytest.raises(ValueError, match="different schedule"):
        service.schedule_reminder("wf-3", reminder_id="rem-1", label="Changed", due_at="2026-11-22T09:00:00")
    with pytest.raises(ValueError, match="current schedule"):
        service.cancel_reminder("wf-3", reminder_id="rem-1", occurred_at="2026-11-20T09:00:00Z")
    service.cancel_reminder("wf-3", reminder_id="rem-1")
    assert not service.reminders("wf-3")
    assert service.store.list_outbox()[0]["status"] == "cancelled"
    assert service.cancel_reminder("wf-3", reminder_id="rem-1")["written"] == 0


def test_pending_and_rejection_are_separate_from_a_failed_workflow(service):
    service.set_stage("wf-4", "FAILED", occurred_at="2026-11-20T08:00:00Z")
    service.record_outcome("wf-4", "pending", occurred_at="2026-11-20T08:01:00Z")
    pending = service.project("wf-4")
    assert pending["workflow"]["stage"] == "FAILED"
    assert pending["outcome"]["state"] == "pending"
    service.record_outcome("wf-4", "rejected", note="Employer reply", occurred_at="2026-11-20T09:00:00Z")
    rejected = service.project("wf-4")
    assert rejected["workflow"]["stage"] == "FAILED"
    assert rejected["outcome"]["state"] == "rejected"
    assert [row["state"] for row in rejected["outcome"]["history"]] == ["pending", "rejected"]


def test_submission_claim_requires_a_verified_receipt_or_labeled_attestation(service):
    with pytest.raises(ValueError, match="verified receipt"):
        service.claim_submission("wf-5")
    with pytest.raises(ValueError, match="verified submission claim"):
        service.claim_submission("wf-5", receipt={"action": "submit_application", "status": "dry_run"})
    service.claim_submission(
        "wf-5",
        manual_attestation="I submitted through the employer site myself",
        occurred_at="2026-11-20T10:00:00Z",
    )
    manual = service.project("wf-5")["submission"]
    assert manual["kind"] == "manual_attestation" and manual["verified_external"] is False
    assert "no verified receipt" in manual["label"]
    with pytest.raises(ValueError, match="verified submission claim"):
        service.claim_submission("wf-5", receipt={"receipt_id": "receipt-1", "status": "confirmed"})
    with service.store.transaction() as conn:
        conn.execute(
            "INSERT INTO application_receipts (receipt_id,plan_id,workflow_id,action,status,confirmation_ref,created_at) "
            "VALUES ('receipt-1','plan-1','wf-5','submit_application','confirmed','conf-1','2026-11-20')"
        )
        conn.execute(
            "INSERT INTO application_submissions (plan_id,workflow_id,status,receipt_id,created_at,updated_at) "
            "VALUES ('plan-1','wf-5','confirmed','receipt-1','2026-11-20','2026-11-20')"
        )
    with pytest.raises(ValueError, match="verified submission claim"):
        service.claim_submission("different-workflow", receipt={"receipt_id": "receipt-1"})
    service.claim_submission(
        "wf-5",
        receipt={
            "receipt_id": "receipt-1",
            "action": "submit_application",
            "status": "confirmed",
            "confirmation_ref": "conf-1",
        },
        occurred_at="2026-11-20T10:05:00Z",
    )
    verified = service.project("wf-5")["submission"]
    assert verified["kind"] == "verified_receipt" and verified["verified_external"] is True
    assert verified["confirmation_ref"] == "conf-1"


def test_material_and_answer_archives_keep_exact_bytes_and_digests(service, tmp_path):
    body = b"%PDF synthetic submitted material"
    digest = hashlib.sha256(body).hexdigest()
    reference = tmp_path / "submitted.pdf"
    reference.write_bytes(body)
    answers = [{"question": "Authorized?", "answer": "Yes"}, {"question": "Salary?", "answer": "100000"}]
    with service.store.transaction() as conn:
        conn.execute("INSERT INTO application_plans (plan_id,workflow_id,payload_json,created_at) VALUES (?,?,?,?)",
                     ("plan-1", "wf-6", json.dumps({"answers": answers, "uploaded_documents": [
                         {"kind": "resume_pdf", "ref": str(reference), "digest": digest}]}), "2026-11-20"))
    service.archive_material("wf-6", kind="resume_pdf", ref=str(reference), digest=digest, plan_id="plan-1")
    with pytest.raises(ValueError, match="does not match"):
        service.archive_material("wf-6", kind="resume_pdf", ref=str(reference), digest="incorrect", plan_id="plan-1")
    with pytest.raises(ValueError, match="workflow's plan"):
        service.archive_material("wf-other", kind="resume_pdf", ref=str(reference), digest=digest, plan_id="plan-1")
    archive = service.archive_answers("wf-6", plan_id="plan-1", answers=answers)
    projection = service.project("wf-6")
    assert projection["materials"][0]["digest"] == digest
    assert projection["answer_archives"][0]["answers_digest"] == archive["answers_digest"]
    assert projection["answer_archives"][0]["count"] == 2
    artifacts = {row["kind"]: row for row in service.store.list_artifacts("wf-6")}
    assert artifacts["tracking_material_pdf"]["digest"] == digest
    assert artifacts["answer_archive"]["digest"] == archive["answers_digest"]
    exact = json.loads(artifacts["answer_archive"]["metadata_json"])["canonical_answers_json"]
    assert json.loads(exact) == answers
    assert hashlib.sha256(exact.encode()).hexdigest() == archive["answers_digest"]
    assert "100000" not in json.dumps(projection)
    reference.write_bytes(b"%PDF changed after archival")
    archived = service.store.db_path.parent / artifacts["tracking_material_pdf"]["ref"]
    assert hashlib.sha256(archived.read_bytes()).hexdigest() == digest


def test_contacts_and_notes_are_append_only_and_correctable(service):
    service.add_contact(
        "wf-7", contact_id="c1", name="Ada", email="ada@example.invalid", role="Recruiter",
        occurred_at="2026-11-20T09:00:00Z",
    )
    service.add_note("wf-7", "First call", occurred_at="2026-11-20T09:01:00Z")
    contact = service.project("wf-7")["contacts"][0]
    assert contact["name"] == "Ada"
    original = service.records("wf-7")[0]
    service.add_contact(
        "wf-7", contact_id="c1", name="Ada Lovelace", email="ada@example.invalid", role="Hiring manager",
        occurred_at="2026-11-20T09:30:00Z", supersedes=original["tracking_id"],
    )
    projection = service.project("wf-7")
    assert projection["contacts"][0]["name"] == "Ada Lovelace"
    assert projection["contacts"][0]["role"] == "Hiring manager"
    assert projection["counts"]["superseded"] == 1
    assert projection["notes"][0]["text"] == "First call"
