"""W21 — v0.6 rung 2: nightly autopilot scheduler + batch execution (plan doc 12).

Hermetic: temporary database, patched ``ui_data._settings_path``, env vars
cleaned, and the JD fetchers stubbed so the live import path (intake +
``service.start``) never touches the network — the same discipline as
``tests/test_discovery_import.py``. The scheduler's clock is fake-able; no
daemon threads are started.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from src.db.workflow_store import WorkflowStore
from src.etl import jd_extraction
from src.etl.url_import import URLJobAnalysis
from src.workflow import autopilot, ui_data

URL_A = "https://jobs.amgen.com/wd/12345/apply"
URL_B = "https://boards.greenhouse.io/stripe/jobs/99"


def _fake_analysis(url: str = URL_A) -> URLJobAnalysis:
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


def _ny(hour: int, minute: int = 0) -> datetime:
    """A 2026-10-02 wall-clock time in UTC that maps to New York local."""
    return datetime(2026, 10, 2, hour + 4, minute, tzinfo=timezone.utc)  # UTC-4 (EDT)


class _NightlyCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.settings_path = Path(self.tmp.name) / "settings.json"
        patcher = mock.patch.object(ui_data, "_settings_path", return_value=self.settings_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._clean_env)
        for key in (autopilot.ENV_FLAG, autopilot.ENV_MAX_NIGHTLY):
            os.environ.pop(key, None)
        self.store = WorkflowStore(Path(self.tmp.name) / "state.sqlite")
        # Keep the import path's graph nodes off the network (same as the
        # discovery-import suite): both JD fetchers return empty text.
        for name in ("default_http_fetcher", "default_browser_fetcher"):
            p = mock.patch.object(jd_extraction, name, lambda url, **kw: "")
            p.start()
            self.addCleanup(p.stop)

    def _clean_env(self) -> None:
        for key in (autopilot.ENV_FLAG, autopilot.ENV_MAX_NIGHTLY):
            os.environ.pop(key, None)

    def _write(self, block: dict) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True)
        self.settings_path.write_text(json.dumps(block), encoding="utf-8")

    def _read(self) -> dict:
        if not self.settings_path.exists():
            return {}
        return json.loads(self.settings_path.read_text(encoding="utf-8"))

    def _seed(self, url: str, *, score: float = 90.0) -> None:
        from destination_test_support import synthetic_proof
        proof = synthetic_proof(url)
        self.store.upsert_discovery_job(
            {
                "canonical_apply_url": url,
                "profile_id": "data-engineer-us",
                "title": "Data Engineer",
                "company": "Amgen",
                "location": "Thousand Oaks, CA",
                "sources": ["linkedin"],
                "listing_urls": [url.rsplit("/", 1)[0] + "/listing"],
                "score": score,
                "posted_age_hours": 12,
                "verdict": "new",
                "destination_resolution": proof.model_dump(mode="json"),
            }
        )

    def _history(self) -> list[dict]:
        return (self._read().get("autopilot") or {}).get("history") or []


class GateMatrixTests(_NightlyCase):
    def test_disabled_gate_returns_before_anything(self) -> None:
        self._seed(URL_A)
        scheduler = autopilot.AutopilotScheduler(self.store, now_fn=lambda: _ny(3))
        self.assertEqual(scheduler.tick(), "disabled")
        self.assertEqual(self.store.count_discovery_jobs_by_verdict().get("new"), 1)
        self.assertEqual(self.store.list_commands(), [])
        self.assertEqual(self._read().get("autopilot"), None)

    def test_enabled_dry_run_records_without_importing(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"
        self._seed(URL_A)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        scheduler = autopilot.AutopilotScheduler(self.store, now_fn=lambda: _ny(3))
        self.assertEqual(scheduler.tick(), "recorded")
        self.assertEqual(self.store.count_discovery_jobs_by_verdict().get("new"), 1)
        self.assertEqual(self.store.list_commands(), [])
        entry = self._history()[0]
        self.assertEqual(entry["mode"], "dry-run")
        self.assertEqual(entry["count"], 1)
        self.assertEqual(entry["results"]["imported"], 0)
        self.assertEqual(entry["results"]["failed"], 0)
        self.assertEqual(entry["results"]["errors"], [])

    def test_enabled_live_imports_and_prepares(self) -> None:
        from src.etl import url_import as url_import_mod

        os.environ[autopilot.ENV_FLAG] = "1"
        self._seed(URL_A, score=95)
        self._seed(URL_B, score=85)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False, "max_nightly": 2})
        scheduler = autopilot.AutopilotScheduler(self.store, now_fn=lambda: _ny(3))
        with mock.patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            self.assertEqual(scheduler.tick(), "ran")
        entry = self._history()[0]
        self.assertEqual(entry["mode"], "live")
        self.assertEqual(entry["results"]["imported"], 2)
        self.assertEqual(entry["results"]["failed"], 0)
        prepares = [c for c in self.store.list_commands("pending") if c.command_type == "PREPARE_APPLICATION"]
        self.assertEqual(len(prepares), 2)
        for command in prepares:
            self.assertTrue(str(command.dedupe_key).startswith("go-apply:"))
        for row in self.store.list_discovery_jobs(tab="all", imported=None, limit=200):
            self.assertTrue(str(row.get("imported_workflow_id") or "").strip())


class ScheduleSemanticsTests(_NightlyCase):
    def test_invalid_schedule_fails_validation_and_disables_scheduler(self) -> None:
        with self.assertRaises(ValueError):
            autopilot.save_autopilot_settings({"schedule": "25:00 Nowhere/Bogus"})
        scheduler = autopilot.AutopilotScheduler(self.store, schedule="nope")
        self.assertFalse(scheduler.enabled)
        self.assertEqual(scheduler.tick(), "disabled")
        self.assertEqual(scheduler.schedule_label, "disabled")

    def test_is_due_and_backfill_semantics(self) -> None:
        scheduler = autopilot.AutopilotScheduler(self.store, schedule="02:00 America/New_York", now_fn=lambda: _ny(1))
        self.assertFalse(scheduler.is_due())  # before the schedule time
        self.assertTrue(scheduler.backfill_due())  # never ran
        later = autopilot.AutopilotScheduler(self.store, schedule="02:00 America/New_York", now_fn=lambda: _ny(3))
        self.assertTrue(later.is_due())
        autopilot.record_autopilot_run({"picked": [], "generated_at": "2026-10-02T07:30:00Z"})
        self.assertFalse(later.is_due())  # already ran today
        self.assertFalse(later.backfill_due())

    def test_backfill_runs_once_when_boot_is_late(self) -> None:
        autopilot.record_autopilot_run({"picked": [], "generated_at": "2026-10-01T01:00:00Z"})  # ~30h gap
        os.environ[autopilot.ENV_FLAG] = "1"
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        scheduler = autopilot.AutopilotScheduler(self.store, schedule="02:00 America/New_York", now_fn=lambda: _ny(1))
        self.assertFalse(scheduler.is_due())  # schedule time not reached today
        self.assertTrue(scheduler.backfill_due())
        self.assertEqual(scheduler.tick(), "recorded")

    def test_failed_run_releases_the_lock(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        calls = {"n": 0}

        def flaky() -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            return {"mode": "dry-run", "picked": 0}

        scheduler = autopilot.AutopilotScheduler(self.store, now_fn=lambda: _ny(3), run_fn=flaky)
        self.assertEqual(scheduler.tick(), "failed")
        self.assertEqual(scheduler.tick(), "recorded")  # lock was released
        self.assertEqual(calls["n"], 2)


class BatchExecutionTests(_NightlyCase):
    def test_row_failure_is_isolated_and_recorded(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"
        self._seed(URL_A, score=95)
        self._seed(URL_B, score=85)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False})

        def analyze(self: object, url: str) -> URLJobAnalysis:
            # Fail the whole row, including its listing-URL fallback candidate.
            if "stripe" in url:
                raise ValueError("unusable page")
            return _fake_analysis(url)

        from src.etl import url_import as url_import_mod

        with mock.patch.object(url_import_mod.UrlImporter, "analyze", analyze):
            outcome = autopilot.run_nightly_batch(self.store, settings=autopilot.load_autopilot_settings())
        results = outcome["results"]
        self.assertEqual(results["imported"], 1)
        self.assertEqual(results["failed"], 1)
        self.assertEqual(results["errors"][0]["canonical_apply_url"], URL_B)
        self.assertIn("unusable", results["errors"][0]["error"])

    def test_imported_rows_get_their_prepares(self) -> None:
        """Every freshly imported workflow leaves the batch with a pending
        go-apply prepare (the manual path never enqueues one itself). The
        stale-READY variant of this guard — a workflow that exists from an
        earlier night without a pending prepare — is covered at unit level by
        ``test_pre_existing_pending_prepare_is_not_duplicated``; through the
        ``new`` tab an already-imported row is never re-picked, so the
        end-to-end race is not deterministically reachable here."""
        from src.etl import url_import as url_import_mod

        self._seed(URL_A)
        os.environ[autopilot.ENV_FLAG] = "1"
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": False})
        with mock.patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            outcome = autopilot.run_nightly_batch(self.store, settings=autopilot.load_autopilot_settings())
        self.assertEqual(outcome["results"]["imported"], 1)
        self.assertEqual(outcome["results"]["prepared"], 1)
        prepares = [c for c in self.store.list_commands("pending") if c.command_type == "PREPARE_APPLICATION"]
        self.assertEqual(len(prepares), 1)
        self.assertIn(outcome["recorded"]["picked"][0], [URL_A])

    def test_pre_existing_pending_prepare_is_not_duplicated(self) -> None:
        from src.workflow.worker import WorkflowWorker, _service_for_store

        worker = WorkflowWorker(self.store, _service_for_store(self.store))
        worker.enqueue_go_apply("wf-existing")
        results = {"imported": 0, "reused": 0, "prepared": 0, "already_prepared": 0, "failed": 0, "errors": []}
        autopilot._ensure_prepared(self.store, "wf-existing", worker, results)
        self.assertEqual(results["already_prepared"], 1)
        self.assertEqual(results["prepared"], 0)
        autopilot._ensure_prepared(self.store, "wf-fresh", worker, results)
        self.assertEqual(results["prepared"], 1)
        pending = [c for c in self.store.list_commands("pending") if c.command_type == "PREPARE_APPLICATION"]
        self.assertEqual(len(pending), 2)


class HistoryResultsTests(_NightlyCase):
    def test_recorded_entry_carries_results_block(self) -> None:
        os.environ[autopilot.ENV_FLAG] = "1"
        self._seed(URL_A)
        autopilot.save_autopilot_settings({"enabled": True, "dry_run": True})
        outcome = autopilot.run_nightly_batch(self.store, settings=autopilot.load_autopilot_settings())
        self.assertEqual(outcome["ok"], True)
        history = self._history()
        self.assertEqual(len(history), 1)
        self.assertEqual(
            sorted(history[0]["results"].keys()),
            ["already_prepared", "errors", "failed", "imported", "prepared", "reused"],
        )
        self.assertEqual((self._read()["autopilot"]["last_run"])["mode"], "dry-run")


class CliRunNowTests(_NightlyCase):
    def test_run_now_blocked_when_the_gate_is_closed(self) -> None:
        self._seed(URL_A)
        with mock.patch("src.paths.state_db_path", return_value=self.store.db_path), \
                mock.patch("src.db.workflow_store.WorkflowStore", return_value=self.store), \
                redirect_stdout(io.StringIO()) as out:
            code = autopilot.main(["--run-now"])
        self.assertEqual(code, 1)
        self.assertIn("blocked", out.getvalue())
        self.assertEqual(self.store.list_commands(), [])
        self.assertEqual(self._read().get("autopilot"), None)

    def test_results_flag_prints_the_last_entry(self) -> None:
        autopilot.record_autopilot_run({"picked": ["https://a.example/1"], "generated_at": "2026-10-02T07:00:00Z"})
        with mock.patch("src.paths.state_db_path", return_value=self.store.db_path), \
                mock.patch("src.db.workflow_store.WorkflowStore", return_value=self.store), \
                redirect_stdout(io.StringIO()) as out:
            code = autopilot.main(["--results"])
        self.assertEqual(code, 0)
        entry = json.loads(out.getvalue())
        self.assertEqual(entry["picked"], ["https://a.example/1"])


class UiPayloadProjectionTests(_NightlyCase):
    def test_payload_projects_next_run_state(self) -> None:
        payload = autopilot.autopilot_settings_payload()
        self.assertEqual(payload["next_run"]["schedule_label"], "02:00")
        self.assertIsInstance(payload["next_run"]["is_due"], bool)
        self.assertIsInstance(payload["next_run"]["backfill_due"], bool)


class HttpImportContractTests(_NightlyCase):
    def test_wrapper_still_serves_the_http_route(self) -> None:
        from src.etl import url_import as url_import_mod
        from src.workflow.approval_service import ApprovalService
        from src.workflow.ui_server import build_ui_workflow_context, route_post, set_ui_workflow_context

        self._seed(URL_A)
        set_ui_workflow_context(build_ui_workflow_context(store=self.store, approval_service=ApprovalService(self.store)))
        self.addCleanup(set_ui_workflow_context, None)
        with mock.patch.object(url_import_mod.UrlImporter, "analyze", lambda self, url: _fake_analysis(url)):
            status, _ct, body = route_post("/api/discovery/jobs/import", {"canonical_apply_url": URL_A})
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
