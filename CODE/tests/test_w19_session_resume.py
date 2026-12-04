"""W19 per-tenant session resume tests — "continue tomorrow" (v0.5 rung 3).

Covers the W19 stage file (plan 11 §1.4 v0.5 rung 3; clone map: LinkedIn Easy
Apply "per-tenant storage-state resume"):

- ``tenant_key``: host + first path segment — Ashby per-company isolation,
  Workday tenant-host uniqueness, bare-host fallback when there is no path.
- Persistence default-on with ``GCE_APPLY_PERSIST_SESSIONS=0`` opt-out (the
  legacy opt-in value ``1`` still means on).
- Tenant-keyed persist/load round-trip; W15 legacy host-key file still
  resumes (migration path).
- The two-run preparation integration: first run saves the captured session
  and records ``session_saved`` on the tape; second run injects the same
  state (per-tenant isolation), reports ``resumed``, records
  ``session_resumed`` (with the honest-limits note), and carries ``session_info``
  booleans — values never in any tape row or payload.
- ``_apply_sessions_health`` projects ``resume_supported`` / ``saved_sessions``.
- ``saved_sessions_health`` tolerates a missing directory.

All hermetic: temp stores and session dirs, fake transports, no Chromium, no
network. Cookie/localStorage values are asserted absent everywhere.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from src.db.workflow_store import WorkflowStore
from src.workflow.apply_session import (
    EVENT_TYPE,
    persist_storage_state,
    load_storage_state,
    saved_sessions_health,
    session_age_days,
    session_info,
    sessions_dir,
    tenant_key,
)


def _state(name: str = "sid") -> dict:
    return {"cookies": [{"name": name, "value": "v-" + name}], "origins": []}


class TenantKeyTests(unittest.TestCase):
    def test_workday_locale_and_site_presentation_aliases_share_the_host_session(self):
        plain='https://acme.wd5.myworkdayjobs.com/External/job/Role_R-123/apply'
        localized='https://acme.wd5.myworkdayjobs.com/en-US/External/job/Role_R-123/apply'
        self.assertEqual(tenant_key(plain),tenant_key(localized))
        self.assertNotEqual(tenant_key(plain),tenant_key(plain.replace('acme.','other.')))
    def test_ashby_company_path_isolated(self) -> None:
        acme = tenant_key("https://jobs.ashbyhq.com/acme/123")
        beta = tenant_key("https://jobs.ashbyhq.com/beta/456")
        self.assertNotEqual(acme, beta)
        self.assertEqual(acme, "jobs.ashbyhq.com::acme")

    def test_workday_tenant_host_unique_by_host(self) -> None:
        self.assertEqual(
            tenant_key("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Data-Engineer"),
            "acme.wd5.myworkdayjobs.com",
        )
        self.assertNotEqual(
            tenant_key("https://acme.wd5.myworkdayjobs.com/en-US/External/job/Data-Engineer"),
            tenant_key("https://globex.wd5.myworkdayjobs.com/en-US/External/job/Data-Engineer"),
        )

    def test_bare_host_falls_back_to_host_key(self) -> None:
        self.assertEqual(tenant_key("https://jobs.example.com"), "jobs.example.com")
        self.assertEqual(tenant_key("https://jobs.example.com/"), "jobs.example.com")

    def test_bad_url_yields_empty_key(self) -> None:
        self.assertEqual(tenant_key(""), "")
        self.assertEqual(tenant_key("not a url"), "")


class _SessionDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self._old_dir = os.environ.pop("GCE_APPLY_SESSION_DIR", None)
        self._old_flag = os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)
        os.environ["GCE_APPLY_SESSION_DIR"] = self._tmp.name
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        if self._old_dir is None:
            os.environ.pop("GCE_APPLY_SESSION_DIR", None)
        else:
            os.environ["GCE_APPLY_SESSION_DIR"] = self._old_dir
        if self._old_flag is None:
            os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)
        else:
            os.environ["GCE_APPLY_PERSIST_SESSIONS"] = self._old_flag


class PersistenceFlagTests(_SessionDirCase):
    def test_persistence_is_default_on(self) -> None:
        path = persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state())
        self.assertTrue(path, "default-on persistence must save without any flag")

    def test_opt_out_with_zero(self) -> None:
        os.environ["GCE_APPLY_PERSIST_SESSIONS"] = "0"
        self.assertEqual(persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state()), "")
        self.assertIsNone(load_storage_state("https://jobs.ashbyhq.com/acme/123"))

    def test_opt_out_accepts_other_false_words(self) -> None:
        for word in ("false", "no", "off"):
            os.environ["GCE_APPLY_PERSIST_SESSIONS"] = word
            self.assertEqual(persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state()), "")
            self.assertIsNone(load_storage_state("https://jobs.ashbyhq.com/acme/123"))

    def test_legacy_opt_in_value_one_still_means_on(self) -> None:
        os.environ["GCE_APPLY_PERSIST_SESSIONS"] = "1"
        self.assertTrue(persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state()))


class TenantRoundTripTests(_SessionDirCase):
    def test_workday_loads_freshest_same_host_legacy_alias_without_cross_employer_leakage(self):
        host='acme.wd5.myworkdayjobs.com'
        for suffix,stamp,label in [('External','2026-10-01T00:00:00+00:00','old'),('en-US','2026-10-22T00:00:00+00:00','new')]:
            path=sessions_dir()/f'{host}__{suffix}.json'
            path.write_text(json.dumps({'host':host+'::'+suffix,'saved_at':stamp,'storage_state':_state(label)}),encoding='utf8')
        self.assertEqual(load_storage_state('https://'+host+'/External/job/Role_R-123'),_state('new'))
        self.assertIsNone(load_storage_state('https://other.wd5.myworkdayjobs.com/en-US/External/job/Role_R-123'))
    def test_persist_load_round_trip_per_tenant(self) -> None:
        path = persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state("acme"))
        self.assertTrue(path.endswith("jobs.ashbyhq.com__acme.json") or "ashby" in path)
        self.assertEqual(load_storage_state("https://jobs.ashbyhq.com/acme/999"), _state("acme"))
        # Different employer on the shared Ashby host: isolated.
        self.assertIsNone(load_storage_state("https://jobs.ashbyhq.com/beta/1"))
        # Same tenant, different posting: same session.
        self.assertEqual(load_storage_state("https://jobs.ashbyhq.com/acme/other"), _state("acme"))

    def test_legacy_host_key_file_still_resumes(self) -> None:
        # Simulate a W15-era per-host save (before tenant keys existed).
        host_file = sessions_dir() / "jobs.ashbyhq.com.json"
        host_file.parent.mkdir(parents=True, exist_ok=True)
        host_file.write_text(
            json.dumps({"host": "jobs.ashbyhq.com", "saved_at": "2026-10-01T00:00:00+00:00", "storage_state": _state("legacy")}),
            encoding="utf-8",
        )
        self.assertEqual(load_storage_state("https://jobs.ashbyhq.com/acme/123"), _state("legacy"))
        # A fresh tenant save wins over the legacy file afterwards.
        persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state("fresh"))
        self.assertEqual(load_storage_state("https://jobs.ashbyhq.com/acme/123"), _state("fresh"))

    def test_fresh_session_wins_over_stale_file(self) -> None:
        persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state("old"))
        persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state("new"))
        self.assertEqual(load_storage_state("https://jobs.ashbyhq.com/acme/123"), _state("new"))

    def test_saved_sessions_health_lists_tenant_rows_and_tolerates_missing_dir(self) -> None:
        self.assertEqual(saved_sessions_health(), [])  # empty dir
        persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state())
        rows = saved_sessions_health()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tenant"], "jobs.ashbyhq.com::acme")
        self.assertGreaterEqual(rows[0]["age_days"], 0.0)
        os.environ["GCE_APPLY_SESSION_DIR"] = str(Path(self._tmp.name) / "does-not-exist")
        self.assertEqual(saved_sessions_health(), [])

    def test_session_age_days_unknown_for_missing_file(self) -> None:
        self.assertEqual(session_age_days(Path(self._tmp.name) / "nope.json"), -1.0)


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")

    def _workflow(self, workflow_id: str) -> None:
        from src.workflow.domain import (
            ExecutionMode,
            InitiatorSource,
            JDExtractionContent,
            JDExtractionMethod,
            JDExtractionResult,
            JDExtractionSource,
            JDExtractionStatus,
            TargetCountry,
            WorkflowInitiator,
            WorkflowState,
        )

        workflow = WorkflowState(
            workflow_id=workflow_id,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            destination_country_code="US",
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="test"),
            job_id="job-1",
            job_revision_id="job-1-1",
            jd=JDExtractionResult(
                status=JDExtractionStatus.SUCCESS,
                method=JDExtractionMethod.MANUAL,
                source=JDExtractionSource(original_url="https://careers.example.com/apply", ats="generic"),
                content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Build pipelines."),
            ),
        )
        self.store.ensure_case(workflow)

    def _tape_messages(self, workflow_id: str) -> list[str]:
        rows = self.store.list_events(workflow_id=workflow_id)
        messages = []
        for row in rows:
            if str(row.get("event_type") or "") != EVENT_TYPE:
                continue
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            messages.append(str(payload.get("message") or ""))
        return messages


class _RecordingBridge:
    """Records the injected storage state; returns one from session_info."""

    def __init__(self, storage: dict) -> None:
        self.storage = storage
        self.opened_storage: dict | None = None

    def open(self, url, session_id="", storage_state=None, timeout_ms=30000):
        self.opened_storage = storage_state
        return {"url": url, "session_id": session_id, "fingerprint": "fp1"}

    def page_state(self):
        from src.workflow.browser_models import PageState

        return PageState(url="https://careers.example.com/apply", fingerprint="fp1", submit_buttons=[], headings=["Application"], buttons=["Continue"])

    def list_fields(self):
        return []

    def answer_field(self, field_id, value, timeout_ms=15000):
        return {}

    def validation_errors(self):
        return []

    def continue_(self, timeout_ms=10000):
        return {"changed": False}

    def wait_for_change(self, last_fingerprint, timeout_ms=10000):
        return {"changed": False}

    def session_info(self):
        return {"storage_state": self.storage}

    def close(self):
        return {}


class PreparationResumeTests(_StoreCase):
    """The two-run integration over the real ApplicationPreparationService."""

    def _service(self):
        from src.workflow.application_preparation import ApplicationPreparationService

        bridge_holder: dict = {}

        def factory(_workflow):
            return bridge_holder["bridge"]

        service = ApplicationPreparationService(
            self.store,
            bridge_factory=factory,
            profile_provider=lambda _wf: None,
            job_lookup=lambda _job: {"company": "Acme", "title": "Data Engineer", "url": "https://careers.example.com/apply"},
            notify=False,
        )
        from destination_test_support import synthetic_proof
        proof = synthetic_proof('https://careers.example.com/apply')
        service.job_lookup = lambda _: {'company': 'Acme', 'title': 'Data Engineer',
            'url': proof.apply_url, 'destination_resolution': proof.model_dump(mode='json')}
        return service, bridge_holder

    def _tape_messages(self, workflow_id: str) -> list[str]:
        rows = self.store.list_events(workflow_id=workflow_id)
        messages = []
        for row in rows:
            if str(row.get("event_type") or "") != EVENT_TYPE:
                continue
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            messages.append(str(payload.get("message") or ""))
        return messages

    def setUp(self) -> None:
        super().setUp()
        self._dir_tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._dir_tmp.cleanup)
        self._old_dir = os.environ.pop("GCE_APPLY_SESSION_DIR", None)
        self._old_flag = os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)
        os.environ["GCE_APPLY_SESSION_DIR"] = self._dir_tmp.name
        self.addCleanup(self._restore_env)

    def _restore_env(self) -> None:
        if self._old_dir is None:
            os.environ.pop("GCE_APPLY_SESSION_DIR", None)
        else:
            os.environ["GCE_APPLY_SESSION_DIR"] = self._old_dir
        if self._old_flag is None:
            os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)
        else:
            os.environ["GCE_APPLY_PERSIST_SESSIONS"] = self._old_flag

    def test_two_run_resume_round_trip(self) -> None:
        self._workflow("wf_w19_a")
        service, holder = self._service()
        storage = _state("acme")

        # Run 1 (cold): no persisted session; the run captures and saves one.
        holder["bridge"] = _RecordingBridge(storage)
        first = service.prepare("wf_w19_a")
        self.assertFalse(first.session_info.get("resumed"))
        self.assertTrue(first.session_info.get("saved"))
        self.assertEqual(load_storage_state("https://careers.example.com/apply"), storage)
        tape1 = self._tape_messages("wf_w19_a")
        self.assertFalse(any(m.startswith("session_resumed") for m in tape1))
        self.assertTrue(any(m.startswith("session_saved") for m in tape1))
        self.assertTrue(any("session_saved" in m and "re-enters signed-in" in m for m in tape1))

        # Run 2 (warm): the saved session is injected; the tape + result say so.
        holder["bridge"] = _RecordingBridge(storage)
        second = service.prepare("wf_w19_a")
        self.assertTrue(second.session_info.get("resumed"))
        self.assertEqual(holder["bridge"].opened_storage, storage, "the persisted tenant session must be injected at open()")
        tape2 = self._tape_messages("wf_w19_a")
        self.assertTrue(any(m.startswith("session_resumed") for m in tape2))
        self.assertTrue(any("storage_state restores cookies/localStorage only" in m for m in tape2), "the honest-limits note must travel with the resume event")

    def test_tape_and_result_never_carry_storage_values(self) -> None:
        self._workflow("wf_w19_b")
        service, holder = self._service()
        holder["bridge"] = _RecordingBridge(_state())
        result = service.prepare("wf_w19_b")
        blob = json.dumps(self._tape_messages("wf_w19_b")) + json.dumps(result.session_info)
        self.assertNotIn("v-sid", blob, "cookie values must never reach tape or payloads")

    def test_opt_out_disables_save_and_resume(self) -> None:
        os.environ["GCE_APPLY_PERSIST_SESSIONS"] = "0"
        self._workflow("wf_w19_c")
        service, holder = self._service()
        holder["bridge"] = _RecordingBridge(_state())
        result = service.prepare("wf_w19_c")
        self.assertFalse(result.session_info.get("saved"))
        self.assertIsNone(load_storage_state("https://careers.example.com/apply"))
        tape = self._tape_messages("wf_w19_c")
        self.assertFalse(any(m.startswith("session_saved") for m in tape))


class HealthProjectionTests(_StoreCase):
    def test_health_carries_resume_fields(self) -> None:
        from src.workflow import ui_data

        self._workflow("wf_w19_d")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            old = os.environ.pop("GCE_APPLY_SESSION_DIR", None)
            flag = os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)
            os.environ["GCE_APPLY_SESSION_DIR"] = tmp
            try:
                persist_storage_state("https://jobs.ashbyhq.com/acme/123", _state())
                health = ui_data.health_payload(self.store, None)
            finally:
                if old is None:
                    os.environ.pop("GCE_APPLY_SESSION_DIR", None)
                else:
                    os.environ["GCE_APPLY_SESSION_DIR"] = old
                if flag is None:
                    os.environ.pop("GCE_APPLY_PERSIST_SESSIONS", None)
                else:
                    os.environ["GCE_APPLY_PERSIST_SESSIONS"] = flag
        sessions = health.get("apply_sessions") or {}
        self.assertTrue(sessions.get("resume_supported"))
        rows = sessions.get("saved_sessions") or []
        self.assertEqual([r["tenant"] for r in rows], ["jobs.ashbyhq.com::acme"])

    def test_session_info_tolerates_plain_preparation(self) -> None:
        from src.agents.application_browser import BrowserPreparation

        prep = BrowserPreparation(status="READY_FOR_FINAL_REVIEW")
        prep.storage_state = _state()
        info = session_info(prep, url="https://jobs.ashbyhq.com/acme/1")
        self.assertEqual(info, {"resumed": False, "saved": True, "saved_path": info["saved_path"]})
        self.assertTrue(info["saved_path"].endswith(".json"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
