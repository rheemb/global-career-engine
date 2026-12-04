"""Synthetic-only fact-kind and legacy-scalar provenance checks."""
import pytest

from src.db.workflow_store import WorkflowStore
from src.workflow.contracts import ExperienceFact, RevisionRef
from src.workflow.passport import (
    DocumentPreviewInput, FACT_KINDS, confirm_experience, confirm_import,
    create_import_preview, current_experience, experience_history,
    import_legacy_scalar, propose_experience, request_experience_confirmation,
)

SOURCE = "EXPERIENCE\n- Supported synthetic Python pipelines for 3 years"


def _imported(store):
    preview = create_import_preview(store, DocumentPreviewInput(source_label="synthetic.txt", text=SOURCE))
    evidence_id = preview["preview"].evidence[0].evidence_id
    confirm_import(store, preview_id=preview["preview_id"], preview_hash=preview["preview_hash"],
                   selected_ids=[evidence_id], operation_key="synthetic-op")
    return evidence_id


def _proposal(store, evidence_id, kind):
    return propose_experience(store, evidence_id=evidence_id, expected_revision=0,
        experience=ExperienceFact(fact=RevisionRef(record_id=evidence_id, revision=1),
            subject="Python", quantity=3, unit="years", source_refs=[evidence_id],
            conditions={"country": "DE"}), actor_id="synthetic-owner", kind=kind)


def _confirm(store, evidence_id, revision, uses=("application",)):
    request = request_experience_confirmation(store, evidence_id=evidence_id,
        expected_revision=revision, allowed_uses=list(uses),
        future_reuse_approved=False, requested_by="synthetic-owner")
    return confirm_experience(store, confirmation_id=request["confirmation_id"],
                              confirmation_hash=request["confirmation_hash"])


def test_all_seven_fact_kinds_preserve_revision_and_confirmation(tmp_path):
    assert FACT_KINDS == {
        "VERIFIED_FACT", "USER_PROVIDED_FACT", "EXTRACTED_UNVERIFIED_FACT",
        "USER_PREFERENCE", "JOB_SPECIFIC_DECISION", "INFERENCE", "UNKNOWN",
    }
    for kind in sorted(FACT_KINDS):
        store = WorkflowStore(tmp_path / f"{kind}.sqlite")
        evidence_id = _imported(store)
        _proposal(store, evidence_id, kind)
        assert experience_history(store, evidence_id)[-1]["kind"] == kind
        assert _confirm(store, evidence_id, 1).status == "approved"
        assert [row["kind"] for row in experience_history(store, evidence_id)] == [kind, kind]
        assert current_experience(store, evidence_id, permitted_use="application",
            conditions={"country": "DE"}, future_reuse=False) is not None


def test_unknown_fact_kind_is_refused(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    evidence_id = _imported(store)
    with pytest.raises(ValueError, match="unknown fact kind"):
        _proposal(store, evidence_id, "OWNER_SAYS_SO")


def test_unknown_country_never_broadens_confirmed_scope(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    evidence_id = _imported(store)
    _proposal(store, evidence_id, "USER_PROVIDED_FACT")
    _confirm(store, evidence_id, 1)
    assert current_experience(store, evidence_id, permitted_use="application",
                              conditions={"country": "DE"}, future_reuse=False) is not None
    for conditions in ({}, {"country": "ZZ"}, {"country": ""}):
        assert current_experience(store, evidence_id, permitted_use="application",
                                  conditions=conditions, future_reuse=False) is None


def test_legacy_scalar_import_stays_unqualified_and_idempotent(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    fact = import_legacy_scalar(store, canonical_key="years_python", value="3",
        operation_key="legacy-op", actor_id="synthetic-owner")
    assert fact.subject == "python" and fact.quantity == 3 and fact.unit == "years"
    assert fact.experience_type == "unknown"
    assert fact.supported_intervals == [] and fact.as_of is None and fact.last_confirmed_at is None
    assert fact.conditions == {} and fact.allowed_uses == [] and not fact.future_reuse_approved
    assert fact.approved_answer_refs == [] and fact.status == "unverified"
    assert import_legacy_scalar(store, canonical_key="years_python", value="3",
        operation_key="legacy-op", actor_id="synthetic-owner") == fact
    history = experience_history(store, fact.fact.record_id)
    assert len(history) == 1 and history[0]["kind"] == "UNKNOWN"
    assert current_experience(store, fact.fact.record_id, permitted_use="application",
                              conditions={}, future_reuse=False) is None
    with store._read() as conn:
        row = conn.execute("SELECT verification_status,approved_by FROM candidate_evidence "
                           "WHERE evidence_id=?", (fact.fact.record_id,)).fetchone()
        assert row["verification_status"] == "UNVERIFIED" and row["approved_by"] == ""
    with pytest.raises(ValueError, match="conflicts"):
        import_legacy_scalar(store, canonical_key="years_python", value="9",
            operation_key="legacy-op", actor_id="synthetic-owner")


def test_legacy_scalar_rejects_invalid_inputs(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    with pytest.raises(ValueError, match="canonical key"):
        import_legacy_scalar(store, canonical_key="Years Python!", value="3",
                             operation_key="legacy-op", actor_id="synthetic-owner")
    with pytest.raises(ValueError, match="bounded text"):
        import_legacy_scalar(store, canonical_key="years_python", value="",
                             operation_key="legacy-op", actor_id="synthetic-owner")
    with pytest.raises(ValueError, match="actor"):
        import_legacy_scalar(store, canonical_key="years_python", value="3",
                             operation_key="legacy-op", actor_id=" ")
