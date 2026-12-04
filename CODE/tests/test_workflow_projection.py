"""Workflow grid + drawer browser test (offline loopback). W10 (doc 06
§6.0): merged from test_grid_browser.py after the /api/grid routes were
retired; the test name now describes the behavior it pins.

Skips when Playwright is unavailable. Blocks every non-loopback request to prove
the UI is fully offline (no CDN, no external asset). No real Telegram.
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
)
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService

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
        wf.jd_analysis = JDAnalysis(job_revision_id="rev1", requirements=[JDRequirement(requirement_id="R1", text="Python", kind=RequirementKind.REQUIRED)])
        return {"workflow": wf}

    def match(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.candidate_match = CandidateMatch(job_revision_id="rev1", overall=MatchStatus.UNKNOWN, entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.UNKNOWN)])
        return {"workflow": wf}

    def jev(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": wf}

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


@unittest.skipUnless(_PLAYWRIGHT, "playwright not installed")
class GridBrowserTests(unittest.TestCase):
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
        self.server = ui.make_server("127.0.0.1", 0, context=self.context)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        ui.set_ui_workflow_context(None)

    def _start_workflow(self) -> dict:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/workflows/start",
            data=json.dumps({"job_id": "job-1"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def test_grid_renders_and_drawer_opens_offline(self) -> None:
        payload = self._start_workflow()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()

            blocked: list[str] = []

            def block(route):
                if "127.0.0.1" not in route.request.url:
                    blocked.append(route.request.url)
                    route.abort()
                else:
                    route.continue_()

            page.route("**/*", block)
            page.goto(f"http://127.0.0.1:{self.port}/#jobs", wait_until="networkidle")
            page.wait_for_selector("#rows tr[data-id]")
            self.assertEqual(page.locator("#rows tr[data-id]").count(), 1)

            page.locator("#rows tr[data-id] .company").first.click()
            page.wait_for_selector("#drawer[open]")
            page.wait_for_selector("#drawer[aria-busy=\"false\"]")
            page.locator('[data-tab="resume"]').click()
            self.assertIn("diff", page.locator("#panel-resume").text_content().lower())
            self.assertIn("alignment", page.locator("#panel-resume").text_content().lower())

            page.locator('[data-tab="activity"]').click()
            self.assertTrue(page.locator("#audit-body li").count() >= 1)
            browser.close()

        self.assertEqual(blocked, [])
        telegram_rows = [r for r in self.store.list_outbox() if r["channel"] == "telegram"]
        self.assertEqual(telegram_rows, [])
        self.assertEqual(payload["execution_mode"], "UI")


if __name__ == "__main__":
    unittest.main()
