"""Stage 3 tests: discovery import + skip path (plan doc 04 §3).

Hermetic via the proven UrlIntakeTests pattern: real service factory + real
durable intake, with ``UrlImporter.analyze`` patched (the network boundary).
Temporary databases, patched settings path, no network, no owner files.

Covers:
- happy-path import stamps source=discovery + discovery_imports + verdict matched
- Q3.1 retry: unusable canonical apply URL -> richest listing URL fallback
- all-candidates-fail -> 502, row stays new, nothing stamped
- idempotent re-import returns the existing workflow with reused: true
- batch import respects batch_import_cap (over-cap -> 400)
- unknown canonical URL -> 404
- skip flow (imported row -> 409 already-in-pipeline)
- workflows grid / drawer payload includes source: discovery for stamped rows
- no Telegram outbox rows created by a discovery import
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

import src.workflow.ui_server as ui
from src.etl import jd_extraction, url_import as url_import_mod
from src.etl.url_import import URLJobAnalysis
from src.workflow import discovery_settings, ui_data
from src.workflow.ui_server import build_ui_workflow_context, set_ui_workflow_context


DISCOVERY_APPLY_URL = "https://jobs.amgen.com/wd/12345/apply"
DISCOVERY_LISTING = "https://www.linkedin.com/jobs/view/98765"
USABLE_REASON = "Unable to extract a usable job description from this URL."


def _fake_analysis(url: str = DISCOVERY_APPLY_URL) -> URLJobAnalysis:
    return URLJobAnalysis(
        url=url,
        company="Amgen",
        title="Data Engineer",
        jd_text="Requirements: Python, SQL. Responsibilities: build pipelines. " * 5,
        skills=("python", "sql"),
        source="browser_html",
        confidence=0.9,
        extraction_status="SUCCESS",
        resolved_url=url,
    )


class DiscoveryImportTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._settings_path = Path(self._tmp.name) / "settings.json"
        patcher = patch.object(ui_data, "_settings_path", return_value=self._settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)

        from src.db.workflow_store import WorkflowStore
        from src.workflow.approval_service import ApprovalService

        self.store = WorkflowStore(Path(self._tmp.name) / "import.sqlite")
        self.ctx = build_ui_workflow_context(store=self.store, approval_service=ApprovalService(self.store))
        set_ui_workflow_context(self.ctx)
        self.addCleanup(set_ui_workflow_context, None)

        # The import runs service.start inline, and the graph's own JD node
        # would fetch the real listing URLs (browser fallback included → real
        # Playwright now that chromium exists locally). Patch BOTH module
        # fetchers so the graph path is as hermetic as UrlImporter.analyze.
        for _name in ("default_http_fetcher", "default_browser_fetcher"):
            _p = patch.object(jd_extraction, _name, lambda url, **kw: "")
            _p.start()
            self.addCleanup(_p.stop)

    # -- helpers ------------------------------------------------------------

    def _seed(self, *, url: str = DISCOVERY_APPLY_URL, listing: str = DISCOVERY_LISTING, verdict: str = "new") -> None:
        from destination_test_support import synthetic_proof
        from discovery_provenance_support import bind_synthetic_run
        from src.etl.discovery.scopes import criteria_revision

        proof = synthetic_proof(url, source=listing)
        profile = self.store.get_discovery_profile("data-engineer-us")
        self.store.upsert_discovery_job(
            {
                "canonical_apply_url": url,
                "profile_id": "data-engineer-us",
                "run_id": bind_synthetic_run(self.store, 'data-engineer-us'),
                "criteria_revision": criteria_revision(profile),
                "scope_verdict": verdict,
                "title": "Data Engineer",
                "company": "Amgen",
                "location": "Thousand Oaks, CA",
                "sources": ["linkedin"],
                "listing_urls": [listing],
                "score": 55,
                "posted_age_hours": 12,
                "verdict": verdict,
                'destination_resolution': proof.model_dump(mode='json'),
            }
        )

    def _import(self, body: dict[str, Any]) -> dict[str, Any]:
        status, _ct, payload = ui.route_post("/api/discovery/jobs/import", body)
        return {"status": status, "payload": json.loads(payload.decode("utf-8"))}

    def _skip(self, body: dict[str, Any]) -> dict[str, Any]:
        status, _ct, payload = ui.route_post("/api/discovery/jobs/skip", body)
        return {"status": status, "payload": json.loads(payload.decode("utf-8"))}

    # -- import -------------------------------------------------------------

    def test_import_happy_path_stamps_source_and_verdict(self) -> None:
        self._seed()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            result = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        self.assertEqual(result["status"], 200)
        payload = result["payload"]
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["reused"])
        self.assertEqual(payload["input_url"], DISCOVERY_APPLY_URL)
        wf_id = str(payload["workflow_id"])
        self.assertTrue(wf_id)
        self.assertTrue(payload["job_id"])
        # same server-stamped UI gates as /api/workflows/start
        self.assertEqual(payload["execution_mode"], "UI")

        job = self.store.get_discovery_job(DISCOVERY_APPLY_URL)
        self.assertEqual(job["verdict"], "matched")
        self.assertEqual(job["imported_workflow_id"], wf_id)
        self.assertIn(wf_id, self.store.list_discovery_import_workflow_ids())
        self.assertEqual(self.store.workflow_source(wf_id), "discovery")
        # the wire projection carries it too (the badge reads row.source)
        status, _ct, body = ui.route_get("/api/workflows")
        self.assertEqual(status, 200)
        grid_rows = json.loads(body.decode("utf-8"))["workflows"]
        grid_row = next(row for row in grid_rows if row.get("workflow_id") == wf_id)
        self.assertEqual(grid_row["source"], "discovery")

    def test_import_falls_back_to_listing_url_when_canonical_extraction_fails(self) -> None:
        self._seed()

        def analyze(self: Any, url: str) -> URLJobAnalysis:
            if url == DISCOVERY_APPLY_URL:
                raise ValueError(USABLE_REASON)
            return _fake_analysis(url)

        with patch.object(url_import_mod.UrlImporter, "analyze", analyze):
            result = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        self.assertEqual(result["status"], 200)
        self.assertTrue(result["payload"]["ok"])
        self.assertEqual(result["payload"]["input_url"], DISCOVERY_LISTING)
        # Q3.1 evidence recorded on the ledger row
        meta = json.loads(self.store.get_discovery_job(DISCOVERY_APPLY_URL)["meta_json"])
        self.assertEqual(meta.get("ingest_input_url"), DISCOVERY_LISTING)
        self.assertEqual(meta.get("ingest_fallback_from"), DISCOVERY_APPLY_URL)

    def test_import_fails_when_every_extraction_candidate_fails(self) -> None:
        self._seed()

        def analyze(self: Any, url: str) -> URLJobAnalysis:
            raise ValueError(USABLE_REASON)

        with patch.object(url_import_mod.UrlImporter, "analyze", analyze):
            result = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        self.assertEqual(result["status"], 502)
        self.assertFalse(result["payload"]["ok"])
        self.assertIn("Could not extract", str(result["payload"]["error"]))
        # nothing stamped; the row stays new so the operator can retry later
        self.assertEqual(self.store.get_discovery_job(DISCOVERY_APPLY_URL)["verdict"], "new")
        self.assertEqual(self.store.list_discovery_import_workflow_ids(), [])
        self.assertEqual(self.store.list_cases(), [])

    def test_idempotent_reimport_returns_existing_workflow(self) -> None:
        self._seed()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            first = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
            self.assertTrue(first["payload"]["ok"])
            self.assertFalse(first["payload"]["reused"])
            wf_id = str(first["payload"]["workflow_id"])

            second = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        self.assertEqual(second["status"], 200)
        self.assertTrue(second["payload"]["ok"])
        self.assertTrue(second["payload"]["reused"])
        self.assertEqual(second["payload"]["workflow_id"], wf_id)
        self.assertEqual(len(self.store.list_discovery_import_workflow_ids()), 1)

    def test_batch_import_respects_cap(self) -> None:
        discovery_settings.save_discovery_settings({"batch_import_cap": 2})
        urls = [f"https://jobs.example.com/apply/{i}" for i in range(4)]
        for url in urls:
            self._seed(url=url, listing=f"{url}-listing")
        result = self._import({"canonical_apply_urls": urls})
        self.assertEqual(result["status"], 400)
        self.assertFalse(result["payload"]["ok"])
        self.assertIn("exceeds the batch import cap", str(result["payload"]["error"]))
        self.assertEqual(self.store.list_cases(), [])

    def test_batch_import_within_cap_imports_each(self) -> None:
        urls = [f"https://jobs.example.com/apply/{i}" for i in range(3)]
        for url in urls:
            self._seed(url=url, listing=f"{url}-listing")
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            result = self._import({"canonical_apply_urls": urls})
        self.assertEqual(result["status"], 200)
        self.assertTrue(result["payload"]["ok"])
        self.assertEqual(result["payload"]["imported"], 3)
        for item in result["payload"]["results"]:
            self.assertTrue(item["ok"])
            self.assertFalse(item["reused"])
        self.assertEqual(len(self.store.list_discovery_import_workflow_ids()), 3)

    def test_batch_requires_urls_list(self) -> None:
        result = self._import({"canonical_apply_urls": []})
        self.assertEqual(result["status"], 400)
        self.assertFalse(result["payload"]["ok"])

    def test_unknown_canonical_url_returns_404(self) -> None:
        result = self._import({"canonical_apply_url": "https://jobs.example.com/unknown/apply"})
        self.assertEqual(result["status"], 404)
        self.assertFalse(result["payload"]["ok"])

    def test_import_requires_a_url(self) -> None:
        result = self._import({})
        self.assertEqual(result["status"], 400)
        self.assertFalse(result["payload"]["ok"])

    # -- skip ---------------------------------------------------------------

    def test_skip_flow_marks_verdict_and_reason(self) -> None:
        self._seed()
        result = self._skip({"canonical_apply_url": DISCOVERY_APPLY_URL, "reason": "not remote"})
        self.assertEqual(result["status"], 200)
        self.assertTrue(result["payload"]["ok"])
        self.assertEqual(result["payload"]["verdict"], "skipped")
        self.assertEqual(result["payload"]["skip_reason"], "not remote")
        self.assertEqual(self.store.get_discovery_job(DISCOVERY_APPLY_URL)["verdict"], "skipped")

    def test_skip_of_imported_row_is_409(self) -> None:
        self._seed()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        result = self._skip({"canonical_apply_url": DISCOVERY_APPLY_URL, "reason": "change of mind"})
        self.assertEqual(result["status"], 409)
        self.assertFalse(result["payload"]["ok"])
        # the import verdict is untouched
        self.assertEqual(self.store.get_discovery_job(DISCOVERY_APPLY_URL)["verdict"], "matched")

    def test_skip_unknown_url_returns_404(self) -> None:
        result = self._skip({"canonical_apply_url": "https://jobs.example.com/unknown/apply", "reason": "nope"})
        self.assertEqual(result["status"], 404)
        self.assertFalse(result["payload"]["ok"])

    # -- projections ----------------------------------------------------------

    def test_workflows_grid_marks_discovery_source(self) -> None:
        self._seed()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            imported = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        wf_id = str(imported["payload"]["workflow_id"])

        rows = ui_data.grid_rows(self.store, self.ctx.approval_service, page_size=50)
        row = next((r for r in rows["rows"] if r["id"] == wf_id), None)
        self.assertIsNotNone(row)
        self.assertEqual(row["source"], "discovery")

    def test_drawer_payload_marks_discovery_source(self) -> None:
        self._seed()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            imported = self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        wf_id = str(imported["payload"]["workflow_id"])

        payload = ui_data.workflow_status_payload(self.store, self.ctx.approval_service, wf_id)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["source"], "discovery")

    # -- boundaries -----------------------------------------------------------

    def test_no_telegram_outbox_rows_created_by_discovery_import(self) -> None:
        self._seed()
        with patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            self._import({"canonical_apply_url": DISCOVERY_APPLY_URL})
        self.assertEqual([r for r in self.store.list_outbox(status="pending") if r.get("channel") == "telegram"], [])
        self.assertEqual(self.store.list_outbox(status="failed"), [])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
