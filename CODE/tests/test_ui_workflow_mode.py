"""Phase 9 tests for the UI workflow mode and approval path.

Hermetic: temporary SQLite stores, fake workflow nodes, and injected spies. No
network, no models, no Telegram, no browser.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import workflow.ui_server as ui
from db.workflow_store import WorkflowStore
from workflow.approval_service import ApprovalService
from workflow.domain import (
    CandidateMatch,
    JDAnalysis,
    JDExtractionContent,
    JDExtractionMethod,
    JDExtractionResult,
    JDExtractionSource,
    JDExtractionStatus,
    JDRequirement,
    JevDecisionKind,
    JevDecisionRecord,
    MatchStatus,
    RequirementKind,
    RequirementMatch,
)
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService


def fake_nodes() -> WorkflowNodes:
    def extract(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd = JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            source=JDExtractionSource(original_url="https://example.com/job"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Requirements: Python and SQL."),
            method=JDExtractionMethod.JSON_LD,
        )
        return {"workflow": workflow}

    def analyze(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jd_analysis = JDAnalysis(
            job_revision_id="rev1",
            requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)],
        )
        return {"workflow": workflow}

    def match(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.candidate_match = CandidateMatch(
            job_revision_id="rev1",
            overall=MatchStatus.UNKNOWN,
            entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.UNKNOWN)],
        )
        return {"workflow": workflow}

    def jev(state):
        workflow = state["workflow"].model_copy(deep=True)
        workflow.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": workflow}

    # No tailor/claims/align/track: Phase 9 must stop honestly before Phase 10/11.
    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


def _body(response) -> dict:
    return json.loads(response[2].decode("utf-8"))


class UIBuildContextDatabaseTests(unittest.TestCase):
    def test_build_context_ignores_stale_project_database(self) -> None:
        from src.ui import server

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            legacy_db = root / "project" / "db" / "state.sqlite"
            legacy_db.parent.mkdir(parents=True)
            legacy_db.touch()
            expected_db = root / "operational" / "state.sqlite"
            expected_db.parent.mkdir(parents=True)
            with patch.dict(os.environ, {"GCE_STATE_DB_PATH": str(expected_db)}), patch.object(
                server, "_project_root", return_value=root / "project"
            ):
                context = server.build_context()
            self.assertEqual(Path(context.store.db_path), expected_db)

    def test_project_dotenv_loads_before_database_path_resolution(self) -> None:
        from src import paths

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected_db = root / "operational" / "state.sqlite"
            env_file = root / "config" / ".env"
            env_file.parent.mkdir()
            env_file.write_text(f"GCE_NEXT_STATE_DB_PATH={expected_db.as_posix()}\n", encoding="utf-8")
            with patch.dict(os.environ, {"GCE_STATE_DB_PATH": ""}), patch.object(paths, "RUNTIME_ROOT", root):
                os.environ.pop("GCE_STATE_DB_PATH", None)
                paths.load_project_env()
                self.assertEqual(Path(paths.workflow_db_path()), expected_db)


class _UIWorkflowCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "state.sqlite"
        self.notifier = MagicMock()
        self._build_context(self.db_path)

    def tearDown(self) -> None:
        ui.set_ui_workflow_context(None)

    def _build_context(self, db_path: Path) -> None:
        store = WorkflowStore(db_path)
        approval_service = ApprovalService(store)
        router = HumanInteractionRouter(store, telegram_notifier=self.notifier, telegram_enabled=False, auto_deliver=True)

        def service_factory(job):
            return WorkflowService(fake_nodes(), store=store, approval_service=approval_service, use_langgraph=False)

        def job_lookup(job_id):
            if not job_id:
                return None
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://example.com/job"}

        self.store = store
        self.approval_service = approval_service
        self.context = ui.UIWorkflowContext(
            store=store,
            approval_service=approval_service,
            router=router,
            service_factory=service_factory,
            job_lookup=job_lookup,
        )
        ui.set_ui_workflow_context(self.context)

    def start(self, job_id: str = "job-1", **extra) -> dict:
        response = ui.route_post("/api/workflows/start", {"job_id": job_id, **extra})
        return _body(response)

    def status(self, workflow_id: str) -> dict:
        return _body(ui.route_get(f"/api/workflows/{workflow_id}"))

    def test_health_reports_the_database_actually_used_by_ui(self) -> None:
        payload = _body(ui.route_get("/api/health"))
        self.assertEqual(payload["database"]["path"], str(self.db_path))

    def resolve(self, workflow_id: str, approval_id: str, action: str, **extra):
        response = ui.route_post(
            f"/api/workflows/{workflow_id}/approvals/{approval_id}/resolve",
            {"action": action, **extra},
        )
        return response, _body(response)

    def run_queued(self, workflow_id: str):
        response = ui.route_post(f"/api/workflows/{workflow_id}/run", {})
        return response, _body(response)


class StartAndModeTests(_UIWorkflowCase):
    def test_start_stamps_ui_mode(self) -> None:
        payload = self.start()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["execution_mode"], "UI")
        self.assertEqual(payload["status"], "WAITING_APPROVAL")
        self.assertEqual(payload["pending_approval_count"], 1)
        self.assertEqual(self.store.get_case(payload["workflow_id"])["execution_mode"], "UI")

    def test_body_mode_cannot_spoof_ui(self) -> None:
        payload = self.start(execution_mode="AUTONOMOUS", target_country="EU")
        self.assertEqual(payload["execution_mode"], "UI")
        self.assertEqual(payload["target_country"], "EU")
        self.assertEqual(self.store.get_case(payload["workflow_id"])["execution_mode"], "UI")

    def test_existing_workflow_mode_cannot_be_flipped(self) -> None:
        payload = self.start()
        workflow_id = payload["workflow_id"]
        approval_id = payload["approvals"][0]["approval_id"]
        self.resolve(workflow_id, approval_id, "approve", execution_mode="AUTONOMOUS")
        self.run_queued(workflow_id)
        self.assertEqual(self.store.get_case(workflow_id)["execution_mode"], "UI")
        self.assertEqual(self.approval_service.get_row(approval_id)["execution_mode"], "UI")

    def test_progress_survives_refresh_and_restart(self) -> None:
        payload = self.start()
        workflow_id = payload["workflow_id"]
        approval_id = payload["approvals"][0]["approval_id"]

        # Simulate a restart: a brand-new context/store over the same database.
        self._build_context(self.db_path)
        reloaded = self.status(workflow_id)
        self.assertEqual(reloaded["workflow_id"], workflow_id)
        self.assertEqual(reloaded["status"], "WAITING_APPROVAL")
        self.assertEqual(reloaded["approvals"][0]["approval_id"], approval_id)


class ResolutionTests(_UIWorkflowCase):
    def _start_and_ids(self):
        payload = self.start()
        return payload["workflow_id"], payload["approvals"][0]["approval_id"]

    def test_approve_queues_resume_then_run_stops_honestly(self) -> None:
        workflow_id, approval_id = self._start_and_ids()
        response, resolved = self.resolve(workflow_id, approval_id, "approve")
        self.assertEqual(response[0], 200)
        self.assertEqual(resolved["resolution"]["status"], "resolved")
        self.assertGreaterEqual(resolved["queued_command_count"], 1)

        response, run = self.run_queued(workflow_id)
        self.assertEqual(response[0], 200)
        self.assertEqual(run["status"], "NEEDS_INPUT")
        self.assertEqual(run["disabled_stage"], "TAILOR_RESUME")
        self.assertEqual(run["executed"][0]["executed"], True)
        self.assertEqual(self.approval_service.get_row(approval_id)["status"], "APPROVED")

    def test_hold_has_no_command_and_is_resumable(self) -> None:
        workflow_id, approval_id = self._start_and_ids()
        _, held = self.resolve(workflow_id, approval_id, "hold")
        self.assertEqual(held["resolution"]["status"], "held")
        self.assertEqual(held["queued_command_count"], 0)
        self.assertEqual(self.approval_service.get_row(approval_id)["status"], "HELD")

        _, approved = self.resolve(workflow_id, approval_id, "approve")
        self.assertEqual(approved["resolution"]["status"], "resolved")
        self.assertGreaterEqual(approved["queued_command_count"], 1)

    def test_edit_supersedes_approval(self) -> None:
        workflow_id, approval_id = self._start_and_ids()
        with self.store.transaction() as conn:
            row = conn.execute('SELECT available_actions_json FROM approvals WHERE approval_id=?', (approval_id,)).fetchone()
            actions = json.loads(row['available_actions_json'])
            conn.execute('UPDATE approvals SET available_actions_json=? WHERE approval_id=?', (json.dumps(actions + ['EDIT']), approval_id))
        _, edited = self.resolve(workflow_id, approval_id, "edit")
        self.assertEqual(edited["resolution"]["status"], "resolved")
        self.assertEqual(self.approval_service.get_row(approval_id)["status"], "SUPERSEDED")
        self.assertGreaterEqual(edited["queued_command_count"], 1)

    def test_unknown_approval_and_bad_action_are_rejected(self) -> None:
        workflow_id, _approval_id = self._start_and_ids()
        response, payload = self.resolve(workflow_id, "does-not-exist", "approve")
        self.assertEqual(response[0], 404)
        self.assertEqual(payload["resolution"]["status"], "not_found")

        response = ui.route_post(
            f"/api/workflows/{workflow_id}/approvals/whatever/resolve", {"action": "explode"}
        )
        self.assertEqual(response[0], 400)

    def test_honest_artifact_preview(self) -> None:
        workflow_id, _approval_id = self._start_and_ids()
        payload = self.status(workflow_id)
        preview = payload["artifact_preview"]
        self.assertFalse(preview["tailored_resume_available"])
        self.assertFalse(preview["alignment_available"])
        self.assertTrue(any("Phase 10" in note for note in preview["notes"]))
        self.assertTrue(any("Phase 11" in note for note in preview["notes"]))


class TelegramZeroTests(_UIWorkflowCase):
    def test_full_lifecycle_sends_zero_telegram(self) -> None:
        payload = self.start()
        workflow_id = payload["workflow_id"]
        approval_id = payload["approvals"][0]["approval_id"]
        self.status(workflow_id)
        self.resolve(workflow_id, approval_id, "approve")
        self.run_queued(workflow_id)
        self.resolve(workflow_id, "missing", "approve")
        ui.route_get("/api/workflows")

        self.assertEqual(self.notifier.call_count, 0)
        telegram_rows = [row for row in self.store.list_outbox() if row["channel"] == "telegram"]
        self.assertEqual(telegram_rows, [])

    def test_ui_reminder_projection_has_no_telegram_intent(self) -> None:
        payload = self.start()
        approval = self.approval_service.get(payload["approvals"][0]["approval_id"])
        intent = self.context.router.route_approval(approval)
        self.assertFalse(intent.telegram)
        self.assertEqual(intent.channel, "ui")
        self.assertEqual(self.notifier.call_count, 0)
        self.assertEqual(self.store.list_outbox(), [])

class CompatibilityTests(_UIWorkflowCase):
    def test_workflows_list_and_capabilities_still_work(self) -> None:
        payload = self.start()
        listing = _body(ui.route_get("/api/workflows"))
        self.assertTrue(listing["ok"])
        self.assertEqual(len(listing["workflows"]), 1)
        self.assertEqual(listing["workflows"][0]["workflow_id"], payload["workflow_id"])

        caps = _body(ui.route_get("/api/capabilities"))
        self.assertTrue(caps["ok"])
        self.assertTrue(caps["tailoring"])
        self.assertTrue(caps["alignment"])

    def test_unknown_workflow_status_is_404(self) -> None:
        response = ui.route_get("/api/workflows/does-not-exist")
        self.assertEqual(response[0], 404)
        self.assertFalse(_body(response)["ok"])


if __name__ == "__main__":
    unittest.main()
