"""W8 (G19) Pipeline view & operations tests.

Hermetic unit tests over the injected context harness plus one Playwright
smoke over the real loopback server. DoD: the acceptance question "why did
tailoring change only 1 bullet?" is answerable from the Pipeline view for a
historical run — no client inference anywhere.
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
            entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.STRONG, matched_terms=["Python"])],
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


class InvocationSinkTests(_Base):
    def test_sink_writes_llm_invocation_event_rows(self) -> None:
        from src.agents.observability import AgentInvocation, bind_invocation_sink, invocation_sink_scope, reset_invocation_sink, workflow_sink

        payload = self._start()
        workflow_id = payload["workflow_id"]
        sink = workflow_sink(self.store, workflow_id)
        token = bind_invocation_sink(sink)
        try:
            sink(AgentInvocation(invocation_id="inv-1", stage="resume_tailoring", agent="RESUME_TAILOR", mode="model", provider="openai", model="gpt-4o-mini", parsed_ok=True, duration_ms=1234))
            sink(AgentInvocation(invocation_id="inv-2", stage="claim_validation", agent="CLAIM_VALIDATOR", mode="deterministic", parsed_ok=False, duration_ms=5, error="boom"))
        finally:
            reset_invocation_sink(token)
        events = [e for e in self.store.list_events(workflow_id=workflow_id, limit=100) if str(e.get("event_type")) == "LLM_INVOCATION"]
        self.assertEqual(len(events), 2)
        rows = [json.loads(str(e.get("payload_json"))) for e in events]
        self.assertEqual({r["agent"] for r in rows}, {"RESUME_TAILOR", "CLAIM_VALIDATOR"})
        self.assertTrue(any(r["mode"] == "deterministic" and not r["parsed_ok"] for r in rows))

    def test_scope_manages_binding(self) -> None:
        from src.agents.observability import invocation_sink_scope, current_workflow_id

        payload = self._start()
        with invocation_sink_scope(self.store, payload["workflow_id"]):
            self.assertEqual(current_workflow_id(), payload["workflow_id"])
        self.assertEqual(current_workflow_id(), "")


class PipelinePayloadTests(_Base):
    def _seed_run(self, meaningful: int = 0) -> dict:
        """A historical run: stages executed + a draft with tailoring observability."""
        payload = self._start()
        workflow_id = payload["workflow_id"]
        # Simulate the durable tailoring outcome (persist_tailoring writes this dict).
        draft = {
            "draft_id": f"draft_{workflow_id}",
            "tailoring_observability": {
                "bullets_considered": 25,
                "bullets_changed": 1,
                "meaningful_jd_aligned_changes": meaningful,
            },
        }
        self.store.transaction  # noqa: B018 - attribute presence sanity
        import sqlite3

        try:
            with self.store.transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO resume_drafts (draft_id, workflow_id, job_revision_id, country, locale, template_version, profile_version, evidence_version, digest, retained_original, payload_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (draft["draft_id"], workflow_id, "rev1", "US", "en-US", "t1", 1, "evidence/v1", "digest", 0, json.dumps(draft), "2026-09-30T00:00:00Z"),
                )
        except sqlite3.OperationalError:
            pass  # table absent in a bare harness — verdict falls back to wording
        # A historical invocation row (as the sink would have written).
        self.store.record_workflow_events(
            workflow_id,
            [
                {
                    "event_type": "LLM_INVOCATION",
                    "stage": "resume_tailoring",
                    "agent": "RESUME_TAILOR",
                    "mode": "model",
                    "provider": "openai",
                    "model": "gpt-4o-mini",
                    "parsed_ok": True,
                    "duration_ms": 4800,
                    "error": "",
                    "invocation_id": "inv-seed",
                }
            ],
        )
        return payload

    def test_payload_answers_why_tailoring_changed_one_bullet(self) -> None:
        payload = self._seed_run()
        from src.workflow.ui_data import pipeline_payload

        p = pipeline_payload(self.store, payload["workflow_id"])
        self.assertTrue(p["ok"])
        # Stepper from node attempts (this fixture stops at the JEV gate,
        # so pre-gate stages have runs and TAILOR is present-but-pending).
        stage_ids = [s["id"] for s in p["stages"]]
        self.assertIn("TAILOR_RESUME", stage_ids)
        analyze_stage = next(s for s in p["stages"] if s["id"] == "ANALYZE_JD")
        self.assertGreaterEqual(analyze_stage["runs"], 1)
        tailor_stage = next(s for s in p["stages"] if s["id"] == "TAILOR_RESUME")
        self.assertEqual(tailor_stage["runs"], 0)
        # Invocation summary from durable rows (server-side, no client inference).
        self.assertEqual(p["invocation_summary"]["total"], 1)
        self.assertEqual(p["invocation_summary"]["model"], 1)
        # The plain-language verdict answers the acceptance question.
        verdict = p["tailoring"]["verdict"]
        self.assertIn("25", verdict)
        self.assertIn("0 changes were", verdict)
        self.assertIn("already matched", verdict)

    def test_payload_flags_and_gauge_shapes(self) -> None:
        payload = self._seed_run(meaningful=1)
        from src.workflow.ui_data import pipeline_payload

        p = pipeline_payload(self.store, payload["workflow_id"])
        self.assertIn("loop_counter", p)
        self.assertIn("alignment", p)
        self.assertIn("flags", p)
        self.assertIn("policy", p)
        self.assertTrue(p["raw_state_available"])
        self.assertEqual(p["tailoring"]["meaningful_jd_aligned_changes"], 1)

    def test_pipeline_route_unknown_workflow_404(self) -> None:
        status, _, body = ui.route_get("/api/workflows/does-not-exist/pipeline")
        self.assertEqual(status, 404)
        self.assertFalse(json.loads(body)["ok"])

    def test_capabilities_expose_agent_runtime(self) -> None:
        caps = json.loads(ui.route_get("/api/capabilities")[2])
        rt = caps.get("agent_runtime") or {}
        self.assertIn("mode", rt)
        self.assertIn("min_jd_alignment", rt)
        self.assertIn("max_alignment_loops", rt)
        self.assertIn("prompt_logging", rt)
        self.assertEqual(rt["prompt_logging"]["env"], "GCE_LLM_PROMPT_LOGGING")


@unittest.skipUnless(_PLAYWRIGHT, "playwright not installed")
class PipelineBrowserSmokeTests(_Base):
    def test_pipeline_view_renders_from_real_server(self) -> None:
        payload = self._start()
        workflow_id = payload["workflow_id"]
        self.store.record_workflow_events(
            workflow_id,
            [{"event_type": "LLM_INVOCATION", "stage": "resume_tailoring", "agent": "RESUME_TAILOR", "mode": "model", "provider": "openai", "model": "gpt-4o-mini", "parsed_ok": True, "duration_ms": 4800, "error": "", "invocation_id": "inv-x"}],
        )
        self.server = ui.make_server("127.0.0.1", 0, context=self.context)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self._stop)
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            page.goto(f"http://127.0.0.1:{self.port}/#pipeline:{workflow_id}", wait_until="networkidle")
            page.wait_for_selector("#view-pipeline .stepper .stage")
            self.assertIn("TAILOR_RESUME", page.locator("#view-pipeline .stepper").text_content())
            self.assertIn("MODE:", page.locator("#view-pipeline .pipeline-head").text_content())
            self.assertIn("RESUME_TAILOR", page.locator("#view-pipeline .inv-list").text_content())
            self.assertIn("Inspect raw JSON", page.locator("#pipeline-raw").text_content())
            browser.close()

    def _stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        ui.set_ui_workflow_context(None)


if __name__ == "__main__":
    unittest.main()
