from __future__ import annotations

from types import SimpleNamespace

from workflow.application_control import pause_workflow, resume_workflow, takeover_workflow
from workflow.domain import WorkflowStatus
from workflow.commands import ChannelContext, deliver_material, request_material_revision


class _Store:
    def __init__(self) -> None:
        self.workflow = SimpleNamespace(workflow_id="wf-1", thread_id="wf-1",
                                        status=WorkflowStatus.RUNNING)
        self.state = {"workflow": self.workflow}
        self.artifacts = [{"kind": "resume_pdf", "workflow_id": "wf-1",
                           "digest": "sha256:material", "ref": "D:/synthetic/resume.pdf",
                           "metadata_json": '{"resume_binding":{"approval_id":"appr-1","approval_revision":2}}'}]

    def load_graph_state(self, workflow_id: str) -> dict:
        return dict(self.state) if workflow_id == "wf-1" else {}

    def save_checkpoint(self, workflow_id: str, thread_id: str, state: dict) -> None:
        self.state = dict(state)
        self.workflow = state["workflow"]

    def list_artifacts(self, workflow_id: str | None = None) -> list[dict]:
        return list(self.artifacts)

    def _read(self) -> object:
        class _Conn:
            def execute(self, *args, **kwargs):
                return SimpleNamespace(fetchone=lambda: None)
        return _ConnContext(_Conn())


class _ConnContext:
    def __init__(self, conn: object) -> None:
        self.conn = conn
    def __enter__(self):
        return self.conn
    def __exit__(self, exc_type, exc, tb):
        return False


class _Transport:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[tuple[str, str]] = []

    def send_message(self, chat_id: str, text: str) -> dict:
        if self.fail:
            raise RuntimeError("delivery unavailable")
        self.sent.append((chat_id, text))
        return {"message_id": "m-1"}


def test_per_workflow_pause_resume_never_changes_global_control() -> None:
    store = _Store()
    paused = pause_workflow(store, "wf-1", actor="user-1")
    assert paused["ok"] and paused["changed"] and paused["paused"]
    assert store.workflow.status == WorkflowStatus.SAVED

    resumed = resume_workflow(store, "wf-1", actor="user-1")
    assert resumed["ok"] and resumed["changed"] and not resumed["paused"]
    assert store.workflow.status == WorkflowStatus.RUNNING


def test_takeover_without_live_session_returns_clear_handoff() -> None:
    store = _Store()
    result = takeover_workflow(store, "wf-1", actor="user-1")
    assert not result["ok"]
    assert result["outcome"] == "no_live_session"
    assert result["reason"] == "no live owned session was available"
    assert result["handoff"] == "operator review required"


def test_material_delivery_failure_records_no_approval(monkeypatch) -> None:
    store = _Store()
    monkeypatch.setattr("workflow.resume_provenance.verify_resume_binding", lambda *args, **kwargs: (True, ""))
    context = ChannelContext("telegram", "user-1", "wf-1", frozenset({"wf-1"}),
                             channel_enabled=True, chat_id="chat-1")
    transport = _Transport(fail=True)

    result = deliver_material(store, object(), context, transport)

    assert not result.ok
    assert "delivery failed" in result.reason.lower()
    assert not result.approval_id == "APPROVED"


def test_material_revision_feedback_is_recorded(monkeypatch) -> None:
    store = _Store()
    request = SimpleNamespace(
        approval_id="appr-new",
        request_revision=3,
        context=SimpleNamespace(artifact_digest="sha256:material-new",
                                extra={"package": {"pdf_digest": "sha256:material-new"}}),
    )
    monkeypatch.setattr("workflow.approval_readiness.request_material_review",
                        lambda *args, **kwargs: request)
    monkeypatch.setattr("workflow.recovery.record_audit",
                        lambda *args, **kwargs: {"event_id": "evt-1"})
    context = ChannelContext("telegram", "user-1", "wf-1", frozenset({"wf-1"}),
                             channel_enabled=True, chat_id="chat-1")

    result = request_material_revision(store, object(), context, "make the summary shorter")

    assert result["ok"]
    assert result["approval_id"] == "appr-new"
    assert result["revision"] == 3


def test_distinct_material_feedback_has_distinct_audit_identity(monkeypatch) -> None:
    store = _Store()
    request = SimpleNamespace(
        approval_id="appr-new",
        request_revision=3,
        context=SimpleNamespace(artifact_digest="sha256:material-new", extra={}),
    )
    monkeypatch.setattr("workflow.approval_readiness.request_material_review",
                        lambda *args, **kwargs: request)
    messages = []

    def capture(*args, **kwargs):
        messages.append(str(kwargs.get("message") or ""))
        return {"event_id": "evt-1"}

    monkeypatch.setattr("workflow.recovery.record_audit", capture)
    context = ChannelContext("telegram", "user-1", "wf-1", frozenset({"wf-1"}),
                             channel_enabled=True, chat_id="chat-1")

    first = request_material_revision(store, object(), context, "shorten the summary")
    repeated = request_material_revision(store, object(), context, "shorten the summary")
    changed = request_material_revision(store, object(), context, "add a Linux skill")

    assert first["ok"] and repeated["ok"] and changed["ok"]
    assert messages[0] == messages[1]
    assert messages[0] != messages[2]


def test_malformed_material_metadata_is_delivery_failure(monkeypatch) -> None:
    store = _Store()
    store.artifacts[0]["metadata_json"] = "{malformed"
    monkeypatch.setattr("workflow.resume_provenance.verify_resume_binding",
                        lambda *args, **kwargs: (True, ""))
    context = ChannelContext("telegram", "user-1", "wf-1", frozenset({"wf-1"}),
                             channel_enabled=True, chat_id="chat-1")

    result = deliver_material(store, object(), context, _Transport())

    assert not result.ok
    assert "metadata" in result.reason
