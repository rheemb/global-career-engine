"""Synthetic-only checks for the reviewed local Passport CLI."""
import io

from src.db.workflow_store import WorkflowStore
from src.workflow import passport_cli
from src.workflow.contracts import ExperienceFact, RevisionRef
from src.workflow.passport import (
    DocumentPreviewInput, confirm_import, create_import_preview, experience_history,
    propose_experience,
)

SOURCE = "EXPERIENCE\n- Supported synthetic Python pipelines for 3 years\n"


def _imported_evidence(store):
    preview = create_import_preview(store, DocumentPreviewInput(source_label="synthetic.txt", text=SOURCE))
    evidence_id = preview["preview"].evidence[0].evidence_id
    confirm_import(store, preview_id=preview["preview_id"], preview_hash=preview["preview_hash"],
                   selected_ids=[evidence_id], operation_key="synthetic-op")
    return evidence_id


def _proposal(store, evidence_id, *, expected_revision=0, **overrides):
    values = dict(fact=RevisionRef(record_id=evidence_id, revision=expected_revision + 1), subject="Python",
                  quantity=3, unit="years", source_refs=[evidence_id],
                  conditions={"country": "DE", "purpose": "application"})
    values.update(overrides)
    return propose_experience(store, evidence_id=evidence_id, expected_revision=expected_revision,
                              experience=ExperienceFact(**values), actor_id="synthetic-owner")


def test_cli_import_requires_explicit_selection_and_token(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    source = tmp_path / "synthetic.txt"
    source.write_text(SOURCE, encoding="utf-8")
    command = ["import", "--source-label", "synthetic.txt", "--path", str(source)]

    out = io.StringIO()
    code = passport_cli.main(command, store=store, stdin=io.StringIO("1\nno\n"), stdout=out)
    assert code == 1 and "Not imported" in out.getvalue()
    with store._read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM candidate_evidence").fetchone()[0] == 0

    out = io.StringIO()
    code = passport_cli.main(command, store=store, stdin=io.StringIO("1\nIMPORT\n"), stdout=out)
    assert code == 0 and "imported_unverified" in out.getvalue()
    assert "no verification or approval" in out.getvalue()
    with store._read() as conn:
        status = conn.execute("SELECT verification_status FROM candidate_evidence").fetchone()[0]
    assert status == "UNVERIFIED"


def test_cli_confirm_records_the_channel_principal_and_exact_revision(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    evidence_id = _imported_evidence(store)
    _proposal(store, evidence_id)

    out = io.StringIO()
    code = passport_cli.main(["confirm", "--evidence", evidence_id], store=store,
                             stdin=io.StringIO("resume\nno\nCONFIRM 1\n"), stdout=out)
    assert code == 0, out.getvalue()
    assert "Approved revision 2" in out.getvalue()
    latest = experience_history(store, evidence_id)[-1]
    assert latest["fact"].status == "approved"
    assert latest["fact"].allowed_uses == ["resume"]
    assert latest["actor_id"].startswith("cli:")


def test_cli_refuses_wrong_token_and_unsupported_qualifiers(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    evidence_id = _imported_evidence(store)
    _proposal(store, evidence_id)

    out = io.StringIO()
    code = passport_cli.main(["confirm", "--evidence", evidence_id], store=store,
                             stdin=io.StringIO("resume\nno\nCONFIRM 2\n"), stdout=out)
    assert code == 1 and "Not confirmed" in out.getvalue()
    assert experience_history(store, evidence_id)[-1]["fact"].status == "unverified"

    _proposal(store, evidence_id, expected_revision=1, subject="Go", quantity=9)
    out = io.StringIO()
    code = passport_cli.main(["confirm", "--evidence", evidence_id], store=store,
                             stdin=io.StringIO("resume\nno\nCONFIRM 3\n"), stdout=out)
    assert code == 1
    assert "not supported by the source text" in out.getvalue()
    assert experience_history(store, evidence_id)[-1]["fact"].status == "unverified"



def test_cli_cannot_read_or_confirm_remote_reviewers_fact(tmp_path):
    store = WorkflowStore(tmp_path / "synthetic.sqlite")
    preview = create_import_preview(store, DocumentPreviewInput(source_label="synthetic.txt", text=SOURCE),
                                    principal="sso:alice")
    evidence_id = preview["preview"].evidence[0].evidence_id
    confirm_import(store, preview_id=preview["preview_id"], preview_hash=preview["preview_hash"],
                   selected_ids=[evidence_id], operation_key="remote-import", principal="sso:alice")
    _proposal(store, evidence_id, subject="Private synthetic reviewer subject")
    output = io.StringIO()
    status = passport_cli.main(["confirm", "--evidence", evidence_id], store=store,
                               stdin=io.StringIO("resume\nno\nCONFIRM 1\n"), stdout=output)
    assert "Private synthetic reviewer subject" not in output.getvalue()
    assert status == 1 and output.getvalue() == "No current unverified proposal for this evidence.\n"
    assert experience_history(store, evidence_id)[-1]["fact"].status == "unverified"
