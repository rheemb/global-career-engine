"""W7 follow-up tests from operator UI feedback.

Covers: (1) nested resume diff rendering contract, (2) evidence tab shows
meaningful requirement data with short EV links (no raw hash dumps), (3) flags
for every supported market, (4) handle-manually actions on Needs Input
attention cards — durable status change + audit trail written as a user
decision, card leaves Needs Input, row updates on the grid.
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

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
    WorkflowError,
    WorkflowStatus,
)
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService
from workflow.ui_data import needs_input_payload

try:
    from playwright.sync_api import sync_playwright

    _PLAYWRIGHT = True
except Exception:  # pragma: no cover - optional dependency
    _PLAYWRIGHT = False


def fake_nodes() -> WorkflowNodes:
    def extract(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jd = JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            source=JDExtractionSource(original_url="https://example.com/job"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Requirements: Python and SQL."),
            method=JDExtractionMethod.JSON_LD,
        )
        return {"workflow": wf}

    def analyze(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jd_analysis = JDAnalysis(
            job_revision_id="rev1",
            requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)],
        )
        return {"workflow": wf}

    def match(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.candidate_match = CandidateMatch(
            job_revision_id="rev1",
            overall=MatchStatus.PARTIAL,
            entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG, matched_terms=["Python"], evidence_ids=["ev_4b15b591e604ae6734e6"])],
        )
        return {"workflow": wf}

    def jev(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": wf}

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.service = ApprovalService(self.store)

        def service_factory(job):
            return WorkflowService(fake_nodes(), store=self.store, approval_service=self.service, use_langgraph=False)

        def job_lookup(job_id):
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://example.com/job"} if job_id else None

        self.context = ui.build_ui_workflow_context(store=self.store, approval_service=self.service, service_factory=service_factory, job_lookup=job_lookup)
        ui.set_ui_workflow_context(self.context)
        self.addCleanup(ui.set_ui_workflow_context, None)

    def _start(self) -> dict:
        status, _, body = ui.route_post("/api/workflows/start", {"job_id": "job-1"})
        self.assertEqual(status, 200)
        return json.loads(body)

    def _force_attention(self, workflow_id: str, reason: str = "page blocker: LOGIN_REQUIRED") -> None:
        """Push the durable workflow into NEEDS_INPUT with a concrete stop reason."""
        state = self.store.load_graph_state(workflow_id) or {}
        wf = state["workflow"].model_copy(deep=True)
        wf.status = WorkflowStatus.NEEDS_INPUT
        wf.errors = [WorkflowError(stage="PREPARE_APPLICATION", safe_message=reason)]
        self.store.save_checkpoint(workflow_id, wf.thread_id or workflow_id, {**state, "workflow": wf})


class AttentionCardTests(_Base):
    def test_login_blocker_attention_card_carries_stop_kind(self) -> None:
        payload = self._start()
        self._force_attention(payload["workflow_id"])
        questions = needs_input_payload(self.store)["questions"]
        attention = [q for q in questions if q.get("kind") == "workflow_attention"]
        self.assertTrue(attention)
        card = attention[0]
        self.assertEqual(card["stop_kind"], "LOGIN_REQUIRED")
        self.assertEqual(card["current_stage"], "PREPARE_APPLICATION")
        self.assertIn("LOGIN_REQUIRED", card["stop_reason"])

    def test_other_stops_do_not_offer_manual_actions(self) -> None:
        payload = self._start()
        self._force_attention(payload["workflow_id"], reason="extraction returned no structured content")
        questions = needs_input_payload(self.store)["questions"]
        attention = [q for q in questions if q.get("kind") == "workflow_attention"]
        self.assertTrue(attention)
        self.assertEqual(attention[0]["stop_kind"], "")

    def test_handle_manually_patch_changes_status_and_writes_audit(self) -> None:
        payload = self._start()
        workflow_id = payload["workflow_id"]
        for action in ("SAVED", "IGNORED"):
            status, _, body = ui.route_patch(f"/api/workflows/{workflow_id}/status", {"status": action, "actor": "ui", "note": "handled manually from Needs Input"})
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)["success"])
        # Durable status + one audit event per decision, written as a user action.
        case = self.store.get_case(workflow_id)
        self.assertIsNotNone(case)
        events = self.store.list_events(workflow_id=workflow_id, limit=50)
        audit_messages = [str(e.get("payload_json") or "") for e in events if str(e.get("event_type")) == "AGENT_AUDIT"]
        self.assertTrue(any("IGNORED" in m and "handled manually" in m for m in audit_messages), audit_messages)
        # Card left Needs Input (status no longer NEEDS_INPUT).
        questions = needs_input_payload(self.store)["questions"]
        self.assertFalse([q for q in questions if q.get("workflow_id") == workflow_id])


class StatusRoundTripTests(_Base):
    def test_archive_and_come_back_later_are_valid_manual_statuses(self) -> None:
        payload = self._start()
        workflow_id = payload["workflow_id"]
        for action in ("SAVED", "IGNORED", "CANCELLED", "APPLIED"):
            status, _, body = ui.route_patch(f"/api/workflows/{workflow_id}/status", {"status": action})
            self.assertEqual(status, 200, action)
            self.assertEqual(json.loads(body)["new_status"], action)


@unittest.skipUnless(_PLAYWRIGHT, "playwright not installed")
class FollowupBrowserTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.server = ui.make_server("127.0.0.1", 0, context=self.context)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        ui.set_ui_workflow_context(None)

    def test_attention_card_actions_end_to_end(self) -> None:
        payload = self._start()
        workflow_id = payload["workflow_id"]
        self._force_attention(workflow_id, "page blocker: LOGIN_REQUIRED")
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{self.port}/#needs", wait_until="networkidle")
            page.wait_for_selector("[data-manual][data-action='APPLIED']")
            # Flags for every market render (fix 3).
            self.assertIn("#ae1c28", page.evaluate("flagSvg('NL')"))
            self.assertIn("#003399", page.evaluate("flagSvg('EU')"))
            self.assertIn("flag-letter", page.evaluate("flagSvg('FR')"))
            # Nested diff renderer contract (fix 1): L1 section > L2 entity > L3 rows.
            nested = page.evaluate(
                "renderResumeDiff({resume_diff:[{section_name:'Experience',entities:[{entity_name:'Acme',entity_title:'Data Engineer',entity_dates:'2024 — now',bullets:[{original:'Built pipelines.',tailored:'Built Python pipelines.'}]}]}]})"
            )
            self.assertIn("diff-section", nested)
            self.assertIn("diff-entity", nested)
            self.assertIn("Acme", nested)
            self.assertIn("<mark>Python </mark>", nested)
            # Evidence renderer keeps meaning, hides raw ids (fix 2).
            evidence = page.evaluate(
                "renderEvidence({candidate_matches:[{requirement_id:'REQ-002',text:'Expert at building large-scale data pipelines',kind:'REQUIRED',status:'STRONG',matched_terms:['Spark','Flink'],evidence_ids:['ev_4b15b591e604ae6734e6','ev_4dc4d22c0a3e8a2c2c23'],rationale:'Pipelines evidenced at Acme.'}],audit_log:[]})"
            )
            self.assertIn("Expert at building large-scale data pipelines", evidence)
            self.assertIn("Spark", evidence)
            self.assertIn("[EV-1] ↗", evidence)
            # Raw hash ids may live in hover-only attributes, never in visible text.
            import re

            visible = re.sub(r"<[^>]+>", "", evidence)
            self.assertNotIn("ev_4b15b591e604ae6734e6", visible)
            # Handle-manually flow: apply on my own → card leaves Needs Input.
            page.locator("[data-manual][data-action='APPLIED']").click()
            page.wait_for_function("document.querySelector('#needs-body').textContent.includes('No input required')")
            page.goto(f"http://127.0.0.1:{self.port}/#jobs", wait_until="networkidle")
            page.wait_for_selector("#rows tr[data-id]")
            badge = (page.locator("#rows tr[data-id] .badge").first.text_content() or "").lower()
            self.assertIn("applied", badge)
            browser.close()
        events = self.store.list_events(workflow_id=workflow_id, limit=50)
        audit_messages = [str(e.get("payload_json") or "") for e in events if str(e.get("event_type")) == "AGENT_AUDIT"]
        self.assertTrue(any("APPLIED" in m and "handled manually" in m for m in audit_messages), audit_messages)


if __name__ == "__main__":
    unittest.main()
