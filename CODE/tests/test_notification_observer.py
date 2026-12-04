"""Phase 8 tests for progress-event observation.

Hermetic: temporary SQLite store only. Verifies the observer is independent of
approval callbacks, creates zero intents for UI mode, dedupes by outbox key, and
never enqueues an approval action.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from db.workflow_store import WorkflowStore
from notifications.observer import OBSERVED_EVENTS, NotificationObserver
from workflow.domain import ExecutionMode
from workflow.worker import _notify_resume_pdf_ready, _notify_workflow_attention


class _Base(unittest.TestCase):
    def new_store(self) -> WorkflowStore:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return WorkflowStore(Path(tmp.name) / "state.sqlite")


class ObserverTests(_Base):
    def setUp(self) -> None:
        notifications = patch.dict('os.environ', {'GCE_TELEGRAM_NOTIFICATIONS_ENABLED': '1'})
        notifications.start()
        self.addCleanup(notifications.stop)

    def test_autonomous_needs_input_enqueues_attention_notice(self) -> None:
        class RecordingStore:
            def __init__(self) -> None:
                self.payload = None

            def load_graph_state(self, workflow_id: str) -> dict:
                workflow = SimpleNamespace(
                    execution_mode=ExecutionMode.AUTONOMOUS,
                    status="NEEDS_INPUT",
                    errors=[SimpleNamespace(stage="VALIDATE_CLAIMS", safe_message="unsupported claims")],
                    current_stage="VALIDATE_CLAIMS",
                )
                return {"workflow": workflow}

            def enqueue_outbox(self, channel: str, payload: dict, *, dedupe_key: str = "", workflow_id: str = "") -> str:
                self.payload = payload
                return "outbox-attention"

        store = RecordingStore()
        _notify_workflow_attention(store, "wf-attention")
        self.assertEqual(store.payload["event_type"], "workflow_attention")
        self.assertIn("VALIDATE_CLAIMS", store.payload["summary"])

    def test_ui_needs_input_enqueues_attention_when_enabled(self) -> None:
        class RecordingStore:
            def __init__(self) -> None:
                self.payload = None

            def load_graph_state(self, workflow_id: str) -> dict:
                return {"workflow": SimpleNamespace(execution_mode=ExecutionMode.UI, status="NEEDS_INPUT", errors=[], current_stage="")}

            def enqueue_outbox(self, channel: str, payload: dict, *, dedupe_key: str = "", workflow_id: str = "") -> str:
                self.payload = payload
                return "outbox-attention"

        store = RecordingStore()
        _notify_workflow_attention(store, "wf-ui-attention")
        self.assertEqual(store.payload["event_type"], "workflow_attention")

    def test_pdf_ready_notification_is_queued_for_autonomous_workflow(self) -> None:
        class RecordingStore:
            def __init__(self) -> None:
                self.payload = None

            def load_graph_state(self, workflow_id: str) -> dict:
                return {"workflow": SimpleNamespace(execution_mode=ExecutionMode.AUTONOMOUS)}

            def enqueue_outbox(self, channel: str, payload: dict, *, dedupe_key: str = "", workflow_id: str = "") -> str:
                self.payload = payload
                return "outbox-1"

        store = RecordingStore()
        _notify_resume_pdf_ready(store, "wf-ready")
        self.assertEqual(store.payload["event_type"], "resume_pdf_ready")
        self.assertEqual(store.payload["workflow_id"], "wf-ready")
        self.assertIn("PDF is ready", store.payload["summary"])
        self.assertIn("resume_pdf_ready", OBSERVED_EVENTS)

    def test_ui_mode_enqueues_when_notifications_enabled(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store)
        result = observer.observe(
            event_type="jd_extracted",
            workflow_id="wf-1",
            execution_mode=ExecutionMode.UI,
            summary="JD extracted",
        )
        self.assertTrue(result)
        self.assertEqual(len(store.list_outbox()), 1)

    def test_autonomous_notable_event_enqueues_progress_intent(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store)
        outbox_id = observer.observe(
            event_type="resume_tailored",
            workflow_id="wf-1",
            execution_mode=ExecutionMode.AUTONOMOUS,
            summary="3 bullets tailored",
            correlation_id="rev-1",
        )
        self.assertTrue(outbox_id)
        rows = store.list_outbox()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["channel"], "telegram")
        import json

        payload = json.loads(rows[0]["payload_json"])
        self.assertEqual(payload["kind"], "progress")
        self.assertEqual(payload["approval_id"], "")
        self.assertEqual(payload["event_type"], "resume_tailored")

    def test_duplicate_event_is_deduped(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store)
        for _ in range(3):
            observer.observe(
                event_type="jd_extracted",
                workflow_id="wf-1",
                execution_mode=ExecutionMode.AUTONOMOUS,
                summary="JD extracted",
                correlation_id="upd-1",
            )
        self.assertEqual(len(store.list_outbox()), 1)

    def test_disabled_observer_enqueues_nothing(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store, enabled=False)
        result = observer.observe(
            event_type="jd_extracted",
            workflow_id="wf-1",
            execution_mode=ExecutionMode.AUTONOMOUS,
            summary="JD extracted",
        )
        self.assertIsNone(result)
        self.assertEqual(store.list_outbox(), [])

    def test_unobserved_event_is_ignored(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store)
        result = observer.observe(
            event_type="internal_debug",
            workflow_id="wf-1",
            execution_mode=ExecutionMode.AUTONOMOUS,
            summary="noise",
        )
        self.assertIsNone(result)
        self.assertEqual(store.list_outbox(), [])
        self.assertIn("jd_extracted", OBSERVED_EVENTS)

    def test_batch_observation_returns_outbox_ids(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store)
        ids = observer.observe_events(
            [
                {"event_type": "job_created", "workflow_id": "wf-1", "execution_mode": "AUTONOMOUS", "summary": "found"},
                {"event_type": "jd_extracted", "workflow_id": "wf-1", "execution_mode": "UI", "summary": "ui"},
                {"event_type": "alignment_ready", "workflow_id": "wf-2", "execution_mode": "AUTONOMOUS", "summary": "aligned"},
            ]
        )
        self.assertEqual(len(ids), 3)
        self.assertEqual(len(store.list_outbox()), 3)

    def test_observer_never_creates_commands_or_resolves(self) -> None:
        store = self.new_store()
        observer = NotificationObserver(store)
        observer.observe(
            event_type="workflow_completed",
            workflow_id="wf-1",
            execution_mode=ExecutionMode.AUTONOMOUS,
            summary="done",
        )
        self.assertEqual(store.list_commands(), [])


if __name__ == "__main__":
    unittest.main()
