"""W7 (G17, G18, G23) UI-fidelity unit tests.

Hermetic: temp SQLite + injected context (same harness as test_grid_api.py).
Covers the new read-only proof endpoint (audit 03 §A.2.3), the CSS split being
served (audit cross-cutting "tokens duplicated"), server-side sort forwarding
(§A.1.1), the UE-1 capabilities contract (§A.4), and the index.html tab/asset
wiring the smoke test relies on.
"""

from __future__ import annotations

import json
import tempfile
import unittest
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
)
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService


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
            requirements=[
                JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED),
                JDRequirement(requirement_id="R2", text="Airflow", kind=RequirementKind.PREFERRED),
            ],
        )
        return {"workflow": wf}

    def match(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.candidate_match = CandidateMatch(
            job_revision_id="rev1",
            overall=MatchStatus.PARTIAL,
            entries=[
                RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG, matched_terms=["Python"], evidence_ids=["EV-001"]),
                RequirementMatch(requirement_id="R2", status=MatchStatus.MISSING, rationale="No Airflow evidence."),
            ],
        )
        return {"workflow": wf}

    def jev(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": wf}

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


class W7UiFidelityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.service = ApprovalService(self.store)
        self.router = HumanInteractionRouter(self.store, telegram_enabled=True)  # enabled, but UI never triggers it

        def service_factory(job):
            return WorkflowService(fake_nodes(), store=self.store, approval_service=self.service, use_langgraph=False)

        def job_lookup(job_id):
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": "https://example.com/job"} if job_id else None

        self.context = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.service,
            router=self.router,
            service_factory=service_factory,
            job_lookup=job_lookup,
        )
        ui.set_ui_workflow_context(self.context)
        self.addCleanup(ui.set_ui_workflow_context, None)

    def _start(self) -> dict:
        status, _, body = ui.route_post("/api/workflows/start", {"job_id": "job-1"})
        self.assertEqual(status, 200)
        return json.loads(body)

    # --- Proof endpoint (A.2.3) -------------------------------------------

    def test_proof_endpoint_returns_structured_sections(self) -> None:
        payload = self._start()
        workflow_id = payload["workflow_id"]
        status, _, body = ui.route_get(f"/api/workflows/{workflow_id}/proof")
        self.assertEqual(status, 200)
        proof = json.loads(body)
        self.assertTrue(proof["ok"])
        self.assertEqual(proof["schema"], "proof-panel/v1")
        # mockup-1's four sections, mirroring durable state (never fabricated).
        self.assertIn("source", proof)
        self.assertIn("base_resume", proof)
        self.assertIn("extracted", proof)
        self.assertIn("alignment", proof)
        self.assertEqual(proof["source"]["url"], "https://example.com/job")
        self.assertEqual(proof["source"]["company"], "Acme")
        self.assertEqual(proof["extracted"]["requirements"][0]["matched_terms"], ["Python"])
        self.assertEqual(proof["extracted"]["requirements"][0]["evidence_ids"], ["EV-001"])
        self.assertIsNone(proof["alignment"])  # alignment never fabricated
        # Projection reuses the artifact preview boundary (previews.py).
        self.assertIn("artifact_preview", proof)
        self.assertTrue(proof["artifact_preview"]["notes"])

    def test_proof_endpoint_unknown_workflow_is_404(self) -> None:
        status, _, body = ui.route_get("/api/workflows/does-not-exist/proof")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body)["ok"])

    # --- Static asset split (cross-cutting) --------------------------------

    def test_split_stylesheets_are_served(self) -> None:
        for name in ("tokens.css", "layout.css", "components.css"):
            status, content_type, _ = ui.route_get(f"/static/styles/{name}")
            self.assertEqual(status, 200, name)
            self.assertIn("text/css", content_type)
        status, _, _ = ui.route_get("/static/styles.css")
        self.assertEqual(status, 404)  # dead file retired

    def test_index_html_wires_tabs_and_split_assets(self) -> None:
        html = ui.UI_ROOT.joinpath("index.html").read_text(encoding="utf-8")
        self.assertIn("styles/tokens.css", html)
        self.assertIn("styles/layout.css", html)
        self.assertIn("styles/components.css", html)
        self.assertNotIn('href="/static/styles.css', html)
        self.assertIn('role="tab"', html)
        self.assertIn('aria-controls="panel-proof"', html)
        self.assertIn('data-sort="role"', html)
        self.assertIn('id="review-selected"', html)
        self.assertIn('class="rail"', html)
        self.assertNotIn("rail wide", html)  # G17: text rail retired
        self.assertIn('data-sort="role"', html)  # aria-sort is set at runtime by app.js
        self.assertIn('id="column-options"', html)

    # --- Sort forwarding (A.1.1) -------------------------------------------

    def test_workflows_endpoint_forwards_sort_params(self) -> None:
        self._start()
        status, _, body = ui.route_get("/api/workflows", query="sort=role&dir=asc")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["workflows"][0]["role"], "Data Engineer")
        self.assertIn("is_job", payload["workflows"][0])
        self.assertIn("status_detail", payload["workflows"][0])
        self.assertIn("updated_at", payload["workflows"][0])
        # base_resume is now a whitelisted sort key (W7 grid header).
        status, _, _ = ui.route_get("/api/workflows", query="sort=base_resume&dir=desc")
        self.assertEqual(status, 200)

    # --- UE-1 contract (A.4 / G23) ------------------------------------------

    def test_capabilities_expose_ats_mode(self) -> None:
        caps = json.loads(ui.route_get("/api/capabilities")[2])
        self.assertIn("ats_mode", caps)
        self.assertIn("llm", caps)  # the disabled-with-reason signal source

    def test_ats_mode_roundtrip_via_settings(self) -> None:
        status, _, body = ui.route_post("/api/settings/ats-mode", {"enabled": True})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ats_mode"])
        caps = json.loads(ui.route_get("/api/capabilities")[2])
        self.assertTrue(caps["ats_mode"])


if __name__ == "__main__":
    unittest.main()
