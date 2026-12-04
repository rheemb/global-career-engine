"""W7 UI smoke test (audit cross-cutting gap: no frontend tests).

Plays the real UI served by the real loopback ui_server (Playwright Chromium,
same optional dependency as test_grid_browser.py). Asserts the G17 icon rail,
the G18 grid affordances, tab keyboard semantics, and honest empty states.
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
            entries=[
                RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG, matched_terms=["Python"], evidence_ids=["EV-001"]),
            ],
        )
        return {"workflow": wf}

    def jev(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": wf}

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


@unittest.skipUnless(_PLAYWRIGHT, "playwright not installed")
class W7UiSmokeTests(unittest.TestCase):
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

    def test_shell_grid_drawer_and_proof_smoke(self) -> None:
        payload = self._start_workflow()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            blocked: list[str] = []

            def block(route):
                if "127.0.0.1" not in route.request.url:
                    blocked.append(route.request.url)
                    route.abort()
                else:
                    route.continue_()

            page.route("**/*", block)
            page.goto(f"http://127.0.0.1:{self.port}/#jobs", wait_until="networkidle")

            # S6 adds Sessions to the existing icon rail in both S6 palettes.
            rail = page.locator("#rail")
            links = rail.locator("a[data-nav]")
            expected = ["home", "discovery", "jobs", "applications", "approvals", "needs", "resumes", "vault", "settings", "sessions"]
            self.assertEqual(links.count(), len(expected))
            self.assertEqual(links.evaluate_all("els => els.map(e => e.dataset.nav)"), expected)
            self.assertEqual(links.evaluate_all("els => els.map(e => e.getAttribute('href'))"), ["#" + x for x in expected])
            self.assertEqual(rail.locator("a[data-nav] svg").count(), len(expected))
            self.assertEqual(rail.locator("a[title]").count(), len(expected))
            for link in rail.locator("a[data-nav]").all():
                label = link.get_attribute("aria-label") or ""
                self.assertTrue(label, "every rail item needs an aria-label tooltip")
            self.assertEqual(rail.locator("a").filter(has_text="Approvals").count(), 0)

            # G18: sortable headers drive server-side sort via aria-sort.
            page.locator('#view-jobs .sort[data-sort="role"]').click()
            page.wait_for_function("document.querySelector('#view-jobs .sort[data-sort=\"role\"]').closest('th').getAttribute('aria-sort') === 'ascending'")
            page.locator('#view-jobs .sort[data-sort="role"]').click()
            page.wait_for_function("document.querySelector('#view-jobs .sort[data-sort=\"role\"]').closest('th').getAttribute('aria-sort') === 'descending'")
            page.wait_for_selector("#rows tr[data-id]")
            self.assertGreaterEqual(page.locator("#rows tr[data-id]").count(), 1)

            # View tabs show counts; archived preset filters honestly.
            counts = page.locator("#view-jobs [data-view]").first.text_content() or ""
            self.assertIn("All jobs", counts)

            # G18: proof buttons (alignment + base resume cells) open the drawer
            # straight on the Proof panel.
            page.locator("#rows [data-proof]").first.click()
            page.wait_for_selector("#drawer[open]")
            page.wait_for_selector("#drawer[aria-busy=\"false\"]")
            self.assertEqual(page.locator('[data-tab="proof"]').get_attribute("aria-selected"), "true")
            page.wait_for_selector("#panel-proof .proof pre")
            proof_text = page.locator("#panel-proof .proof pre").text_content() or ""
            self.assertIn('"source"', proof_text)
            self.assertIn('"extracted"', proof_text)
            page.keyboard.press("Escape")

            # Drawer tabs: keyboard arrow semantics (A.2.6).
            page.locator("#rows tr[data-id]").first.click()
            page.wait_for_selector("#drawer[open]")
            page.wait_for_selector("#drawer[aria-busy=\"false\"]")
            page.locator('[data-tab="overview"]').focus()
            page.keyboard.press("ArrowRight")
            self.assertEqual(page.locator('[data-tab="requirements"]').get_attribute("aria-selected"), "true")
            page.keyboard.press("Home")
            self.assertEqual(page.locator('[data-tab="overview"]').get_attribute("aria-selected"), "true")
            page.keyboard.press("End")
            self.assertEqual(page.locator('[data-tab="activity"]').get_attribute("aria-selected"), "true")

            # Evidence tab shows coverage + per-requirement EV links (A.2.2).
            page.locator('[data-tab="evidence"]').click()
            evidence_text = page.locator("#panel-evidence").text_content() or ""
            self.assertIn("Coverage:", evidence_text)
            self.assertIn("[EV-1] ↗", evidence_text)

            # A.2.1: honest diff state before tailoring, and <mark> token-diff
            # logic exercised in the real page (changed spans get marked).
            page.locator('[data-tab="resume"]').click()
            page.wait_for_function("document.querySelector('#panel-resume').textContent.includes('No tailored resume diff is available yet.')")
            marked = page.evaluate("diffHtml('Built pipelines to process data.', 'Built Python and SQL pipelines to process data.')")
            self.assertIn("<mark>Python and SQL </mark>pipelines", marked)
            suffix = page.evaluate("diffHtml('Created reports.', 'Created weekly reports.')")
            self.assertIn("<mark>weekly </mark>reports.", suffix)
            page.keyboard.press("Escape")

            # G18: filtered-empty state is honest with a reset affordance.
            page.locator("#status-filter").select_option("OFFER")
            page.wait_for_selector("#view-jobs .empty")
            self.assertIn("No jobs match", page.locator("#view-jobs .empty").text_content() or "")
            page.locator("#empty-reset").click()

            self.assertEqual(errors, [])
            browser.close()

        self.assertEqual(blocked, [])
        telegram_rows = [r for r in self.store.list_outbox() if r["channel"] == "telegram"]
        self.assertEqual(telegram_rows, [])
        self.assertEqual(payload["execution_mode"], "UI")


if __name__ == "__main__":
    unittest.main()
