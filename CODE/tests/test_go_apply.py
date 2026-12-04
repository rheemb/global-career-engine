"""W11 Go Apply tests — trigger, durable session tape, takeover surface.

Covers the W11 stage-file gate:
- enqueue idempotency (double-click is a no-op) + per-host dedupe key;
- APPLY_SESSION event trail records the trigger + run transitions;
- resume is deduplicated within a session generation;
- session tape projection (latest state, badges, go-apply/takeover flags);
- verification blocker projects as WAITING_OTP (distinct from TAKEOVER);
- health block lists sessions;
- UI /go-apply route enqueues the same durable command;
- Telegram /apply enqueues the same durable command (idempotent);
- agent storage-state capture + reinjection round-trip.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from src.db.workflow_store import WorkflowStore
from src.workflow import ui_data
from src.workflow.worker import COMMAND_PREPARE, WorkflowWorker


def _workflow(store: WorkflowStore, workflow_id: str, *, url: str = "https://jobs.ashbyhq.com/acme/123") -> None:
    from src.workflow.domain import (
        ExecutionMode,
        InitiatorSource,
        JDExtractionContent,
        JDExtractionMethod,
        JDExtractionResult,
        JDExtractionSource,
        JDExtractionStatus,
        TargetCountry,
        WorkflowInitiator,
        WorkflowState,
        WorkflowStatus,
    )

    workflow = WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="test"),
        job_id="job-1",
        job_revision_id="job-1-1",
        status=WorkflowStatus.PDF_GENERATED,
        jd=JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            method=JDExtractionMethod.MANUAL,
            source=JDExtractionSource(original_url=url, ats="ashby"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Build pipelines."),
        ),
    )
    store.ensure_case(workflow)



def _record_go_apply_prerequisites(store, workflow_id):
    from datetime import datetime, timezone

    from src.etl.discovery.resolution import DestinationResolver, PageObservation
    from src.etl.opportunity_identity import RequisitionIdentity, source_sighting, url_requisition
    from src.workflow.domain import ResumeJDAlignmentReport

    state = store.load_graph_state(workflow_id)
    workflow = state["workflow"]
    url = workflow.jd.source.original_url
    issuer, requisition = url_requisition(url)
    identity = RequisitionIdentity(employer_id="acme", issuer=issuer, requisition_id=requisition)
    now = datetime.now(timezone.utc)
    sighting = source_sighting(provider="synthetic", source_url=url, jd_refs=("jd:acme",), observed_at=now)
    page = PageObservation(url=url, observed_at=now, reference="form:acme", content_sha256="a" * 64,
                           identity=identity, jd_refs=("jd:acme",), kind="application")
    proof = DestinationResolver(fetcher=lambda _: page).resolve(sighting, expected_identity=identity)
    assert proof.application_verified
    store.record_artifact(workflow_id, "destination_proof", digest=proof.evidence_digest, ref=page.reference,
                          metadata={"job_id": workflow.job_id, "job_revision_id": workflow.job_revision_id,
                                    "destination_resolution": proof.model_dump(mode="json")})
    state["alignment_report"] = ResumeJDAlignmentReport(job_revision_id=workflow.job_revision_id, aggregate_score=80)
    store.save_checkpoint(workflow_id, workflow_id, state)


class _StubService:
    def start_workflow(self, state):  # pragma: no cover - not used here
        return {}

    def resume_workflow(self, state, decision):  # pragma: no cover
        return {}


class _StoreCase(unittest.TestCase):
    """A file-backed store per test (:memory: does not survive connections)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")


class GoApplyEnqueueTest(_StoreCase):
    def test_enqueue_go_apply_is_idempotent_and_records_tape_event(self) -> None:
        _workflow(self.store, "wf_ga1")
        worker = WorkflowWorker(self.store, _StubService(), worker_id="w1")
        first = worker.enqueue_go_apply("wf_ga1")
        self.assertEqual(first.command_type, COMMAND_PREPARE)
        again = worker.enqueue_go_apply("wf_ga1")
        self.assertEqual(first.command_id, again.command_id)  # double-click is a no-op
        events = [e for e in self.store.list_events(workflow_id="wf_ga1") if e["event_type"] == "APPLY_SESSION_EVENT"]
        self.assertEqual(len(events), 1)
        self.assertIn("APPLY_QUEUED", events[0]["payload_json"])

    def test_dedupe_key_is_scoped_per_ats_host(self) -> None:
        _workflow(self.store, "wf_ga2", url="https://acme.wd5.myworkdayjobs.com/en-US/Acme/job/X")
        worker = WorkflowWorker(self.store, _StubService(), worker_id="w1")
        command = worker.enqueue_go_apply("wf_ga2")
        self.assertIn("@acme.wd5.myworkdayjobs.com", command.dedupe_key)

    def test_resume_is_idempotent_until_session_generation_changes(self) -> None:
        from src.workflow.session_manager import SessionAuthority
        _workflow(self.store, "wf_ga3")
        worker = WorkflowWorker(self.store, _StubService(), worker_id="w1")
        one = worker.enqueue_go_apply("wf_ga3", resume=True)
        two = worker.enqueue_go_apply("wf_ga3", resume=True)
        self.assertEqual(one.dedupe_key, two.dedupe_key)
        self.assertEqual(one.command_id, two.command_id)
        authority = SessionAuthority(self.store)
        authority.worker_heartbeat('w1')
        claimed = authority.claim_next('w1')
        self.assertIsNotNone(claimed)
        three = worker.enqueue_go_apply("wf_ga3", resume=True)
        self.assertNotEqual(one.dedupe_key, three.dedupe_key)
        self.assertNotEqual(one.command_id, three.command_id)
        self.assertEqual(three.command_type, COMMAND_PREPARE)


class SessionTapeProjectionTest(_StoreCase):
    def _payload(self, workflow_id: str) -> dict:
        return ui_data.application_payload(
            self.store,
            None,
            workflow_id,
            job_lookup=lambda job_id: {"company": "Acme", "title": "Data Engineer", "url": "https://jobs.ashbyhq.com/acme/123"},
        )

    def test_application_payload_carries_tape_state_and_go_apply_flag(self) -> None:
        _workflow(self.store, "wf_tape")
        _record_go_apply_prerequisites(self.store, "wf_tape")
        worker = WorkflowWorker(self.store, _StubService(), worker_id="w1")
        worker.enqueue_go_apply("wf_tape")
        from src.workflow.apply_session import record_state

        record_state(self.store, "wf_tape", "APPLY_RUNNING", note="headed run")
        payload = self._payload("wf_tape")
        self.assertTrue(payload["go_apply_available"])
        self.assertEqual(payload["session_state"], "APPLY_RUNNING")
        messages = [e["message"] for e in payload["session_events"]]
        self.assertTrue(any("APPLY_QUEUED" in m for m in messages))
        self.assertTrue(any("APPLY_RUNNING" in m for m in messages))

    def test_takeover_available_when_session_paused_for_human(self) -> None:
        _workflow(self.store, "wf_tape")
        from src.workflow.apply_session import record_state

        record_state(self.store, "wf_tape", "TAKEOVER", note="page blocker: CAPTCHA_REQUIRED")
        payload = self._payload("wf_tape")
        self.assertFalse(payload["takeover_available"])  # tape alone cannot prove a live human-owned tab
        self.assertEqual(payload["session_state"], "TAKEOVER")
        self.assertEqual(payload["canonical_session"]["state"], "UNAVAILABLE")
        self.assertFalse(payload["canonical_session"]["live"])

    def test_waiting_otp_is_distinct_from_takeover(self) -> None:
        _workflow(self.store, "wf_tape")
        from src.agents.application_browser import BrowserPreparation
        from src.workflow.apply_session import record_preparation_result

        prep = BrowserPreparation(status="BLOCKED", blocker="VERIFICATION_REQUIRED", reason="page blocker: VERIFICATION_REQUIRED")
        record_preparation_result(self.store, "wf_tape", prep)
        payload = self._payload("wf_tape")
        self.assertEqual(payload["session_state"], "WAITING_OTP")
        self.assertFalse(payload["takeover_available"])  # historic OTP event is not a retained handle
        self.assertEqual(payload["canonical_session"]["state"], "UNAVAILABLE")
        self.assertFalse(payload["canonical_session"]["live"])

    def test_health_lists_apply_sessions(self) -> None:
        _workflow(self.store, "wf_tape")
        from src.workflow.apply_session import record_state

        record_state(self.store, "wf_tape", "APPLY_RUNNING", note="run")
        health = ui_data.health_payload(self.store)
        block = health.get("apply_sessions") or {}
        self.assertGreaterEqual(block.get("active", 0), 1)
        states = [s["session_state"] for s in block.get("sessions", [])]
        self.assertIn("APPLY_RUNNING", states)


class UiRouteTest(_StoreCase):
    """The /go-apply route enqueues the same durable command (no inline run)."""

    def test_route_post_enqueues_and_dedupes(self) -> None:
        from src.workflow import ui_server

        _workflow(self.store, "wf_route")
        _record_go_apply_prerequisites(self.store, "wf_route")
        try:
            ui_server.set_ui_workflow_context(
                type(
                    "C",
                    (),
                    {
                        "store": self.store,
                        "approval_service": None,
                        "job_lookup": staticmethod(lambda job_id: None),
                        "service_factory": lambda job: _StubService(),
                        "worker_factory": None,
                    },
                )()
            )
            first = ui_server.route_post("/api/workflows/wf_route/go-apply", {})
            self.assertIn('"ok": true', first[2].decode())
            again = ui_server.route_post("/api/workflows/wf_route/go-apply", {})
            self.assertIn('"ok": true', again[2].decode())
            prepare_commands = [c for c in self.store.list_commands() if c.command_type == COMMAND_PREPARE]
            self.assertEqual(len(prepare_commands), 1)
        finally:
            ui_server.set_ui_workflow_context(None)


class TelegramApplyTest(_StoreCase):
    def test_apply_command_enqueues_same_durable_command(self) -> None:
        from src.notifications.telegram_commands import TelegramBot

        _workflow(self.store, "wf_tg")
        worker = WorkflowWorker(self.store, _StubService(), worker_id="w1")

        sent: list[tuple[str, str]] = []

        class Transport:
            def send_message(self, chat_id, text, keyboard=None):
                sent.append((str(chat_id), text))
                return {}

            def edit_message_text(self, chat_id, message_id, text):
                return {}

        bot = TelegramBot(store=self.store, worker=worker, transport=Transport(), allowed_chat_id="42",
                          allowed_user_ids=("42",), allowed_workflow_ids=("wf_tg",))
        outcome = bot.handle_update({"message": {"message_id": 1, "chat": {"id": 42}, "from": {"id": 42}, "text": "/apply wf_tg"}}, update_id="u1")
        self.assertEqual(outcome.status, "apply_queued")
        self.assertTrue(any("Go Apply" in text for _, text in sent))
        commands = [c for c in self.store.list_commands() if c.command_type == COMMAND_PREPARE]
        self.assertEqual(len(commands), 1)
        # Idempotent: a second /apply does not create a second command.
        bot.handle_update({"message": {"message_id": 2, "chat": {"id": 42}, "from": {"id": 42}, "text": "/apply wf_tg"}}, update_id="u2")
        commands = [c for c in self.store.list_commands() if c.command_type == COMMAND_PREPARE]
        self.assertEqual(len(commands), 1)


class StorageStateRoundTripTest(_StoreCase):
    def test_persist_and_load_per_host(self) -> None:
        # W19: persistence is default-on ("continue tomorrow"); the operator
        # opts OUT with GCE_APPLY_PERSIST_SESSIONS=0. The legacy "1" opt-in
        # value still means on.
        from src.workflow.apply_session import load_storage_state, persist_storage_state

        with tempfile.TemporaryDirectory() as tmp:
            os.environ["GCE_APPLY_SESSION_DIR"] = tmp
            os.environ["GCE_APPLY_PERSIST_SESSIONS"] = "1"
            try:
                state = {"cookies": [{"name": "sid", "value": "x"}], "origins": []}
                path = persist_storage_state("https://jobs.ashbyhq.com/acme/123", state)
                self.assertTrue(path)
                self.assertEqual(load_storage_state("https://jobs.ashbyhq.com/acme/999"), state)
                other = persist_storage_state("https://boards.greenhouse.io/acme/jobs/1", state)
                self.assertNotEqual(Path(path).name, Path(other).name)
                # Opt-out (="0") -> no write, no load; the default (flag unset)
                # stays on.
                os.environ["GCE_APPLY_PERSIST_SESSIONS"] = "0"
                self.assertEqual(persist_storage_state("https://jobs.ashbyhq.com/acme/123", state), "")
                self.assertIsNone(load_storage_state("https://jobs.ashbyhq.com/acme/123"))
                os.environ.pop("GCE_APPLY_PERSIST_SESSIONS")
                self.assertTrue(persist_storage_state("https://jobs.ashbyhq.com/acme/123", state))
            finally:
                os.environ.pop("GCE_APPLY_SESSION_DIR", None)
                os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)


class _FakeBridge:
    """Minimal bridge double for agent-loop tests (no Chromium)."""

    def __init__(self, storage: dict, fields: list) -> None:
        self.storage = storage
        self.fields = fields
        self.opened_storage = None
        self.closed = False

    def open(self, url, session_id="", storage_state=None, timeout_ms=30000):
        self.opened_storage = storage_state
        return {"url": url, "session_id": session_id, "fingerprint": "fp1"}

    def page_state(self):
        from src.workflow.browser_models import PageState

        return PageState(url="https://x/", fingerprint="fp1", submit_buttons=[])

    def list_fields(self):
        return self.fields

    def answer_field(self, field_id, value, timeout_ms=15000):
        return {}

    def validation_errors(self):
        return []

    def continue_(self, timeout_ms=10000):
        return {"changed": False}

    def wait_for_change(self, last_fingerprint, timeout_ms=10000):
        return {"changed": False}

    def session_info(self):
        return {"storage_state": self.storage}

    def close(self):
        self.closed = True

    def navigate(self, url, timeout_ms=30000):
        return {}


class AgentStorageCaptureTest(unittest.TestCase):
    def test_agent_captures_storage_state_before_close(self) -> None:
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider
        from src.workflow.browser_models import BrowserField

        storage = {"cookies": [{"name": "sid", "value": "v"}], "origins": []}
        bridge = _FakeBridge(storage, [BrowserField(field_id="f1", label="Full name", control="textbox", visible=True)])
        # No answers configured: the loop stops honestly after the first page.
        preparation = ApplicationBrowserAgent(bridge, FixtureAnswerProvider({})).prepare("https://x/apply")
        self.assertIsNone(bridge.opened_storage)  # nothing persisted -> nothing injected
        self.assertEqual(preparation.storage_state, storage)  # captured before close
        self.assertTrue(bridge.closed)

    def test_agent_reinjects_persisted_storage_state(self) -> None:
        from src.agents.application_browser import ApplicationBrowserAgent, FixtureAnswerProvider

        storage = {"cookies": [{"name": "sid", "value": "v"}], "origins": []}
        bridge = _FakeBridge(storage, [])
        ApplicationBrowserAgent(bridge, FixtureAnswerProvider({}), storage_state=storage).prepare("https://x/apply")
        self.assertEqual(bridge.opened_storage, storage)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
