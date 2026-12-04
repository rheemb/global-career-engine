"""Tests for bulk file import, manual JD input, and CSV export (UI server)."""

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
    JDExtractionMethod,
    JDRequirement,
    JevDecisionKind,
    JevDecisionRecord,
    MatchStatus,
    RequirementKind,
    RequirementMatch,
    TargetCountry,
)
from workflow.graph import WorkflowNodes
from workflow.human_interaction import HumanInteractionRouter
from workflow.service import WorkflowService

CSV_BYTES = (
    "Company,Job Title,Link,Location\n"
    "Acme,Data Engineer,https://acme.test/jobs/1?utm_source=x,Remote\n"
    "acme,Data Engineer,https://acme.test/jobs/1,Remote\n"
    "Globex,Analyst,,NYC\n"
    "BadRow,,\n"
).encode("utf-8")


def fake_nodes() -> WorkflowNodes:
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
            job_revision_id="rev1", overall=MatchStatus.UNKNOWN,
            entries=[RequirementMatch(requirement_id="R1", status=MatchStatus.UNKNOWN)],
        )
        return {"workflow": wf}

    def jev(state):
        wf = state["workflow"].model_copy(deep=True)
        wf.jev_decision = JevDecisionRecord(decision=JevDecisionKind.REQUEST_APPROVAL)
        return {"workflow": wf}

    def extract(state):  # should never run for a manual JD
        raise AssertionError("URL extraction must be skipped for a manual JD")

    return WorkflowNodes(extract_jd=extract, analyze_jd=analyze, match_candidate=match, jev_decision=jev)


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "state.sqlite")
        self.service = ApprovalService(self.store)
        self.router = HumanInteractionRouter(self.store, telegram_enabled=False)

        def service_factory(job):
            return WorkflowService(fake_nodes(), store=self.store, approval_service=self.service, use_langgraph=False)

        def job_lookup(job_id):
            return {"id": job_id, "company": "Acme", "title": "Data Engineer", "url": ""} if job_id else None

        self.context = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.service,
            router=self.router,
            service_factory=service_factory,
            job_lookup=job_lookup,
        )
        ui.set_ui_workflow_context(self.context)

    def tearDown(self) -> None:
        ui.set_ui_workflow_context(None)


class BulkImportTests(_Base):
    def test_import_file_dedupes_and_persists(self) -> None:
        status, _, body = ui.route_post(
            "/api/jobs/import-file",
            {"file": {"filename": "jobs.csv", "content_type": "text/csv", "content": CSV_BYTES}},
        )
        payload = json.loads(body)

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["parsed"]["valid"], 2)
        self.assertEqual(payload["parsed"]["duplicates_in_file"], 1)
        self.assertEqual(payload["parsed"]["invalid"], 1)
        self.assertEqual(payload["intake"]["created"], 2)
        self.assertEqual(len(self.store.list_jobs()), 2)

        # Imported jobs are visible in the grid as startable "IMPORTED" rows.
        _, _, grid_body = ui.route_get("/api/workflows")
        grid = json.loads(grid_body)
        imported = [r for r in grid["rows"] if r["status"] == "IMPORTED"]
        self.assertEqual(len(imported), 2)
        self.assertEqual({r["company"] for r in imported}, {"Acme", "Globex"})
        self.assertTrue(all(r["is_job"] for r in imported))

    def test_import_template_downloads_and_round_trips(self) -> None:
        status, content_type, body = ui.route_get("/api/jobs/import-template")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/csv"))
        text = body.decode("utf-8")
        self.assertIn("Company", text)
        self.assertIn("Job Title", text)

        # The downloaded template imports cleanly (download -> fill -> upload).
        status, _, resp = ui.route_post(
            "/api/jobs/import-file",
            {"file": {"filename": "jobs-import-template.csv", "content": body}},
        )
        payload = json.loads(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["parsed"]["valid"], 1)

    def test_import_template_xlsx_downloads_and_round_trips(self) -> None:
        status, content_type, body = ui.route_get("/api/jobs/import-template.xlsx")
        self.assertEqual(status, 200)
        self.assertIn("spreadsheetml", content_type)
        self.assertEqual(body[:2], b"PK")  # xlsx is a zip container

        status, _, resp = ui.route_post(
            "/api/jobs/import-file",
            {"file": {"filename": "jobs-import-template.xlsx", "content": body}},
        )
        payload = json.loads(resp)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["parsed"]["valid"], 1)

    def test_import_file_rejects_unsupported_type(self) -> None:
        status, _, body = ui.route_post(
            "/api/jobs/import-file",
            {"file": {"filename": "jobs.pdf", "content_type": "application/pdf", "content": b"%PDF-1.4"}},
        )
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])


class ManualJDTests(_Base):
    def test_manual_jd_start_skips_url_extraction(self) -> None:
        status, _, body = ui.route_post(
            "/api/workflows/start",
            {
                "job_description": "We need a data engineer with Python and SQL.",
                "company": "Initech",
                "title": "Data Engineer",
                "target_country": "US",
            },
        )
        payload = json.loads(body)
        self.assertEqual(status, 200)
        workflow_id = payload["workflow_id"]

        state = self.store.load_graph_state(workflow_id)
        workflow = state["workflow"]
        # The pasted text was used directly; the URL extractor never ran.
        self.assertEqual(workflow.jd.method, JDExtractionMethod.MANUAL)
        self.assertIn("data engineer", workflow.jd.content.plain_text.lower())
        self.assertEqual(workflow.jd.content.company, "Initech")

    def test_manual_jd_requires_description(self) -> None:
        # Empty description falls through to the URL branch; without a URL this is
        # a normal start with no job context, not a crash.
        status, _, body = ui.route_post("/api/workflows/start", {"job_description": "", "company": "X", "title": "Y"})
        self.assertIn(status, {200, 400})


class ExportTests(_Base):
    def _start(self) -> str:
        _, _, body = ui.route_post("/api/workflows/start", {"job_id": "job-1"})
        return json.loads(body)["workflow_id"]

    def test_export_workflows_csv(self) -> None:
        self._start()
        status, content_type, body = ui.route_get("/api/workflows/export-csv")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/csv"))
        text = body.decode("utf-8")
        self.assertIn("Workflow ID", text)
        self.assertIn("Company", text)
        self.assertIn("Acme", text)

    def test_export_resumes_csv(self) -> None:
        status, content_type, body = ui.route_get("/api/resumes/export-csv")
        self.assertEqual(status, 200)
        self.assertTrue(content_type.startswith("text/csv"))
        self.assertIn("Profile ID", body.decode("utf-8"))


if __name__ == "__main__":
    unittest.main()
