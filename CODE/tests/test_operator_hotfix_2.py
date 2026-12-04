"""Hotfix 2 regression tests (operator acceptance, second round).

Hermetic: temporary SQLite stores, seeded registries, stub services. No
network, no browser, no Telegram transport, no models.

Covers: country/region visibility (US/NL/EU), NL/EU base-resume and profile
projection, preparation-after-PDF enqueue and skip reasons, worker command
claiming with a canonical DB path, and the Needs Input projection round-trip.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from db.workflow_store import WorkflowStore
from workflow import application_control, ui_data
from workflow.approval_service import ApprovalService
from workflow.domain import (
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    ErrorCategory,
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowError,
    WorkflowState,
    WorkflowStatus,
    display_country,
    resume_country_code,
    workflow_destination_code,
    workflow_region,
)


def _mk_workflow(
    store: WorkflowStore,
    workflow_id: str,
    *,
    target: str = "US",
    destination: str = "",
    domain: str = "",
    profile_id: str = "",
    source: str = "",
    job_id: str = "",
) -> WorkflowState:
    wf = WorkflowState(
        workflow_id=workflow_id,
        execution_mode=ExecutionMode.UI,
        target_country=TargetCountry(target),
        destination_country_code=destination,
        initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        job_id=job_id or f"job-{workflow_id}",
        job_revision_id=f"job-{workflow_id}:1",
        selected_profile_domain=domain,
        selected_profile_id=profile_id,
        profile_selection_source=source,
    )
    store.ensure_case(wf)
    store.save_checkpoint(workflow_id, workflow_id, {"workflow": wf, "node_trace": []})
    return wf


def _seed_registry(root: Path, country: str, domain: str, profile_id: str = "") -> str:
    from ingestion.registry import BaseResumeRegistry

    root.mkdir(parents=True, exist_ok=True)
    resume_file = root / f"{country}_{domain}_v1.pdf"
    resume_file.write_bytes(b"%PDF-1.4 fake base resume")
    registry = BaseResumeRegistry(root)
    version = registry.register(str(resume_file), country_code=country, domain_id=domain, filename=str(resume_file))
    return profile_id or version.profile_id


class CountryHelperTests(unittest.TestCase):
    def test_us_job(self) -> None:
        wf = WorkflowState(
            workflow_id="w",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.US,
            destination_country_code="US",
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        )
        self.assertEqual(workflow_destination_code(wf), "US")
        self.assertEqual(workflow_region(wf), "US")
        self.assertEqual(display_country(wf), "US")
        self.assertEqual(resume_country_code(wf), "US")

    def test_nl_job_keeps_specific_country(self) -> None:
        wf = WorkflowState(
            workflow_id="w",
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.EU,
            destination_country_code="NL",
            initiator=WorkflowInitiator(source=InitiatorSource.UI, actor_id="ui"),
        )
        self.assertEqual(display_country(wf), "NL")
        self.assertEqual(workflow_region(wf), "EU")
        self.assertEqual(resume_country_code(wf), "NL")

    def test_region_only_eu_job_never_invents_a_country(self) -> None:
        wf = WorkflowState(
            workflow_id="w",
            execution_mode=ExecutionMode.AUTONOMOUS,
            target_country=TargetCountry.EU,
            initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL, actor_id="u"),
        )
        self.assertEqual(workflow_destination_code(wf), "")
        self.assertEqual(display_country(wf), "EU")
        # Documented default for region-only workflows (was previously silent).
        self.assertEqual(resume_country_code(wf), "DE")


class CountryProjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self.approvals = ApprovalService(self.store)

    def test_grid_shows_destination_region_and_selected_domain(self) -> None:
        _mk_workflow(self.store, "wf-us", target="US", destination="US", domain="data_engineering")
        _mk_workflow(self.store, "wf-nl", target="EU", destination="NL", domain="data_engineering")
        _mk_workflow(self.store, "wf-eu", target="EU", destination="", domain="analytics")

        grid = ui_data.grid_rows(self.store, self.approvals)
        by_id = {row["id"]: row for row in grid["rows"]}
        self.assertEqual(by_id["wf-us"]["country"], "US")
        self.assertEqual(by_id["wf-nl"]["country"], "NL")
        self.assertEqual(by_id["wf-nl"]["region"], "EU")
        self.assertEqual(by_id["wf-nl"]["destination_country_code"], "NL")
        self.assertEqual(by_id["wf-nl"]["domain"], "data_engineering")
        # Region-only workflow honestly shows the region, never an invented country.
        self.assertEqual(by_id["wf-eu"]["country"], "EU")
        self.assertEqual(by_id["wf-eu"]["domain"], "analytics")

    def test_graph_level_needs_input_is_visible_without_application_question(self) -> None:
        wf = _mk_workflow(self.store, "wf-claims-stop", target="US", destination="US", domain="data_engineering")
        wf.status = WorkflowStatus.NEEDS_INPUT
        wf.current_stage = "VALIDATE_CLAIMS"
        wf.errors = [WorkflowError(
            stage="VALIDATE_CLAIMS",
            category=ErrorCategory.VALIDATION,
            safe_message="unsupported claims remain after two tailoring attempts",
        )]
        self.store.save_checkpoint(wf.workflow_id, wf.workflow_id, {"workflow": wf, "node_trace": ["VALIDATE_CLAIMS"]})

        payload = ui_data.needs_input_payload(self.store)

        attention = next(item for item in payload["questions"] if item["workflow_id"] == wf.workflow_id)
        self.assertEqual(attention["kind"], "workflow_attention")
        self.assertEqual(attention["status"], "NEEDS_INPUT")
        self.assertIn("unsupported claims", attention["reason"])
        self.assertEqual(attention["question_id"], "")

    def test_workflow_view_exposes_country_and_profile(self) -> None:
        _mk_workflow(
            self.store, "wf-nl", target="EU", destination="NL",
            domain="data_engineering", profile_id="p-nl", source="auto",
        )
        view = ui_data.workflow_status_payload(self.store, self.approvals, "wf-nl")
        self.assertEqual(view["country"], "NL")
        self.assertEqual(view["region"], "EU")
        self.assertEqual(view["destination_country_code"], "NL")
        self.assertEqual(view["target_country"], "EU")
        self.assertEqual(view["selected_profile_domain"], "data_engineering")
        self.assertEqual(view["selected_profile_id"], "p-nl")
        self.assertEqual(view["profile_selection_source"], "auto")

    def test_approvals_and_needs_input_carry_country(self) -> None:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus
        from workflow.application_questions import ApplicationQuestionService
        from workflow.browser_models import BrowserField, OptionItem

        wf = _mk_workflow(self.store, "wf-nl", target="EU", destination="NL", domain="data_engineering")
        request = ApprovalRequest(
            approval_id="appr_wf-nl_1",
            workflow_id=wf.workflow_id,
            job_id=wf.job_id,
            application_case_id="case-1",
            approval_type=ApprovalType.RESUME,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.EU,
            requested_action="approve_tailored_resume",
            context=ApprovalContext(summary="review", artifact_digest="sha256:x", policy_version="policy/v1"),
        )
        self.approvals.create_request(request)
        field = BrowserField(
            field_id="f1", label="Sponsorship?", control="select", required=True,
            options=[OptionItem(label="H-1B", value="H-1B")],
        )
        ApplicationQuestionService(self.store).record_resolution(
            workflow_id=wf.workflow_id, plan_id="prep", field=field,
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT, question_text="Sponsorship?",
                canonical_key="sponsorship_type", source="resolver", options=["H-1B"],
            ),
        )
        approvals = ui_data.approvals_payload(self.store, self.approvals)
        self.assertEqual(approvals["approvals"][0]["country"], "NL")
        self.assertEqual(approvals["approvals"][0]["selected_profile_domain"], "data_engineering")
        needs = ui_data.needs_input_payload(self.store)
        self.assertEqual(needs["questions"][0]["country"], "NL")
        self.assertEqual(needs["questions"][0]["region"], "EU")
        app = ui_data.application_payload(self.store, self.approvals, wf.workflow_id)
        self.assertEqual(app["country"], "NL")
        self.assertEqual(app["selected_profile_domain"], "data_engineering")

    def test_nl_base_resume_resolves_through_grid(self) -> None:
        import workflow.artifacts as artifacts

        registry_root = Path(self._tmp.name) / "registries"
        profile_id = _seed_registry(registry_root, "NL", "data_engineering")
        _mk_workflow(self.store, "wf-nl", target="EU", destination="NL", domain="data_engineering")
        with patch.object(artifacts, "DATA_REGISTRY_ROOT", registry_root), patch.object(
            artifacts, "CONFIG_REGISTRY_ROOT", registry_root / "missing"
        ), patch.object(WorkflowStore, "latest_resume_draft", lambda self, wf_id: {"draft": True}):
            grid = ui_data.grid_rows(self.store, self.approvals)
            row = next(r for r in grid["rows"] if r["id"] == "wf-nl")
            self.assertEqual(row["base_resume"], profile_id)
            status = ui_data.base_resume_status(self.store, "wf-nl")
            self.assertEqual(status["state"], "used")
            self.assertEqual(status["profile_id"], profile_id)

    def test_missing_base_resume_is_explicit_not_blank_silent(self) -> None:
        import workflow.artifacts as artifacts

        registry_root = Path(self._tmp.name) / "registries"
        registry_root.mkdir(parents=True, exist_ok=True)
        _mk_workflow(self.store, "wf-nl", target="EU", destination="NL", domain="data_engineering")
        with patch.object(artifacts, "DATA_REGISTRY_ROOT", registry_root), patch.object(
            artifacts, "CONFIG_REGISTRY_ROOT", registry_root / "missing"
        ), patch.object(WorkflowStore, "latest_resume_draft", lambda self, wf_id: {"draft": True}):
            status = ui_data.base_resume_status(self.store, "wf-nl")
            self.assertEqual(status["state"], "missing")
            self.assertEqual(status["country"], "NL")
            self.assertEqual(status["domain"], "data_engineering")

    def test_eu_region_uses_documented_default_for_lookup(self) -> None:
        import workflow.artifacts as artifacts

        registry_root = Path(self._tmp.name) / "registries"
        profile_id = _seed_registry(registry_root, "DE", "analytics")
        _mk_workflow(self.store, "wf-eu", target="EU", destination="", domain="analytics")
        with patch.object(artifacts, "DATA_REGISTRY_ROOT", registry_root), patch.object(
            artifacts, "CONFIG_REGISTRY_ROOT", registry_root / "missing"
        ), patch.object(WorkflowStore, "latest_resume_draft", lambda self, wf_id: {"draft": True}):
            grid = ui_data.grid_rows(self.store, self.approvals)
            row = next(r for r in grid["rows"] if r["id"] == "wf-eu")
            # Country still honestly shows EU; lookup uses the documented default.
            self.assertEqual(row["country"], "EU")
            self.assertEqual(row["base_resume"], profile_id)


class ProfilePersistenceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self.approvals = ApprovalService(self.store)

    def _selected(self, workflow_id: str) -> tuple[str, str, str]:
        state = self.store.load_graph_state(workflow_id) or {}
        wf = state.get("workflow")
        return (
            str(getattr(wf, "selected_profile_domain", "")),
            str(getattr(wf, "selected_profile_id", "")),
            str(getattr(wf, "profile_selection_source", "")),
        )

    def test_selection_survives_approval_resume_and_finalize_status(self) -> None:
        from workflow.worker import _set_workflow_status

        _mk_workflow(
            self.store, "wf-nl", target="EU", destination="NL",
            domain="data_engineering", profile_id="p-nl-1", source="auto",
        )
        request = ApprovalRequest(
            approval_id="appr_wf-nl_1",
            workflow_id="wf-nl",
            job_id="job-wf-nl",
            application_case_id="case-1",
            approval_type=ApprovalType.RESUME,
            execution_mode=ExecutionMode.UI,
            target_country=TargetCountry.EU,
            requested_action="approve_tailored_resume",
            context=ApprovalContext(summary="review", artifact_digest="sha256:x", policy_version="policy/v1"),
        )
        # Preserve the exact selected NL profile while supplying supported
        # package material; no approval/readiness assertion is bypassed.
        from src.agents.resume_tailoring import ResumeDraft,DraftSection,DraftBullet,draft_digest
        from src.workflow.domain import ResumeVersion,ResumeKind,utc_now
        wf=self.store.load_graph_state('wf-nl')['workflow']
        draft=ResumeDraft(draft_id='nl-persistence',workflow_id=wf.workflow_id,job_revision_id=wf.job_revision_id,country='NL',profile_version=wf.candidate_profile_version,sections=[DraftSection(name='Experience',bullets=[DraftBullet(text='Built Python services')])])
        draft=draft.model_copy(update={'digest':draft_digest(draft.sections,draft.claims,country=draft.country,template_version=draft.template_version)})
        wf.resume_versions=[ResumeVersion(version_id='nl-version',workflow_id=wf.workflow_id,job_revision_id=wf.job_revision_id,kind=ResumeKind.TAILORED,digest=draft.digest)]
        self.store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf,'node_trace':[]})
        with self.store.transaction() as conn:conn.execute('INSERT INTO resume_drafts (draft_id,workflow_id,job_revision_id,digest,payload_json,created_at) VALUES (?,?,?,?,?,?)',(draft.draft_id,wf.workflow_id,wf.job_revision_id,draft.digest,draft.model_dump_json(),utc_now()))
        request=request.model_copy(update={'context':request.context.model_copy(update={'artifact_digest':draft.digest})})
        base=Path(self._tmp.name)/'nl-base.txt';base.write_text('Built Python services',encoding='utf8')
        from s5_test_support import render_fixture
        fixtures={'ARTIFACT_ROOT':Path(self._tmp.name)/'artifacts','resolve_base_resume':lambda *args:base,'_base_text':lambda *args:'Built Python services','_original_bullets':lambda *args:['Built Python services'],'_tracked_layout':lambda *args:{},'_build_template_resume_html':lambda *args:'<html>Synthetic NL resume</html>','render_pdf':lambda html,path:render_fixture(html,path,b'%PDF-1.4 synthetic NL fixture')}
        from contextlib import ExitStack
        with ExitStack() as stack:
            for name,value in fixtures.items():stack.enter_context(patch('src.workflow.artifacts.'+name,value))
            stored=self.approvals.create_request(request)
            outcome = self.approvals.resolve(stored.approval_id, "APPROVE", actor_id="ui", source="ui")
        self.assertEqual(outcome.status, "resolved")
        # Simulate the resume-command round-trip: status writes + checkpoints.
        self.store.set_workflow_status("wf-nl", WorkflowStatus.RUNNING, actor="worker")
        _set_workflow_status(self.store, "wf-nl", WorkflowStatus.PDF_GENERATED)
        self.assertEqual(self._selected("wf-nl"), ("data_engineering", "p-nl-1", "auto"))
        view = ui_data.workflow_status_payload(self.store, self.approvals, "wf-nl")
        self.assertEqual(view["selected_profile_domain"], "data_engineering")
        self.assertEqual(view["country"], "NL")

    def test_resolve_profile_id_for_us_nl_and_de(self) -> None:
        import workflow.artifacts as artifacts
        from agents.profile_selection import resolve_profile_id

        registry_root = Path(self._tmp.name) / "registries"
        us_id = _seed_registry(registry_root, "US", "data_engineering")
        nl_id = _seed_registry(registry_root, "NL", "data_engineering")
        de_id = _seed_registry(registry_root, "DE", "analytics")
        with patch.object(artifacts, "DATA_REGISTRY_ROOT", registry_root), patch.object(
            artifacts, "CONFIG_REGISTRY_ROOT", registry_root / "missing"
        ):
            self.assertEqual(resolve_profile_id("US", "data_engineering"), us_id)
            self.assertEqual(resolve_profile_id("NL", "data_engineering"), nl_id)
            self.assertEqual(resolve_profile_id("DE", "analytics"), de_id)
            # A region is not a registry country: never resolve silently.
            self.assertEqual(resolve_profile_id("EU", "analytics"), "")


class PrepAfterPdfTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self._env = patch.dict(os.environ, {}, clear=False)
        self._env.start()
        self.addCleanup(self._env.stop)

    def _mk_with_jd(self, workflow_id: str, url: str) -> WorkflowState:
        from workflow.domain import JDExtractionContent, JDExtractionMethod, JDExtractionResult, JDExtractionSource, JDExtractionStatus

        wf = _mk_workflow(self.store, workflow_id, target="EU", destination="NL", domain="data_engineering")
        updated = wf.model_copy(deep=True)
        updated.jd = JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            source=JDExtractionSource(original_url=url, resolved_url=url),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Python and SQL."),
            method=JDExtractionMethod.HTML,
        )
        self.store.save_checkpoint(workflow_id, workflow_id, {"workflow": updated, "node_trace": []})
        return updated

    def _prep_commands(self, workflow_id: str):
        return [c for c in self.store.list_commands() if c.command_type == "PREPARE_APPLICATION" and c.workflow_id == workflow_id]

    def _prep_events(self, workflow_id: str):
        return [
            json.loads(e["payload_json"])
            for e in self.store.list_events(workflow_id=workflow_id)
            if e["event_type"] == "AGENT_AUDIT"
        ]

    def test_enabled_with_url_enqueues_prepare_and_records_event(self) -> None:
        from workflow.worker import _maybe_queue_preparation

        os.environ["GCE_ENABLE_APPLICATION_PREP"] = "1"
        self._mk_with_jd("wf-prep", "https://example.com/jobs/1")
        message = _maybe_queue_preparation(self.store, "wf-prep")
        self.assertEqual(message, "Application preparation queued")
        self.assertEqual(len(self._prep_commands("wf-prep")), 1)
        # Idempotent: a second finalize does not duplicate the command or event.
        _maybe_queue_preparation(self.store, "wf-prep")
        self.assertEqual(len(self._prep_commands("wf-prep")), 1)
        messages = [e.get("message") for e in self._prep_events("wf-prep")]
        self.assertIn("Application preparation queued", messages)

    def test_disabled_records_explicit_event_without_enqueue(self) -> None:
        from workflow.worker import _maybe_queue_preparation

        os.environ.pop("GCE_ENABLE_APPLICATION_PREP", None)
        self._mk_with_jd("wf-prep", "https://example.com/jobs/1")
        message = _maybe_queue_preparation(self.store, "wf-prep")
        self.assertEqual(message, "Application preparation disabled by configuration")
        self.assertEqual(self._prep_commands("wf-prep"), [])
        messages = [e.get("message") for e in self._prep_events("wf-prep")]
        self.assertIn("Application preparation disabled by configuration", messages)

    def test_no_url_records_skip_without_enqueue(self) -> None:
        from workflow.worker import _maybe_queue_preparation

        os.environ["GCE_ENABLE_APPLICATION_PREP"] = "1"
        wf = _mk_workflow(self.store, "wf-nourl", target="US", destination="US")
        updated = wf.model_copy(deep=True)
        updated.jd = None
        updated.job_id = ""
        self.store.save_checkpoint("wf-nourl", "wf-nourl", {"workflow": updated, "node_trace": []})
        message = _maybe_queue_preparation(self.store, "wf-nourl")
        self.assertEqual(message, "Application preparation skipped: no application URL")
        self.assertEqual(self._prep_commands("wf-nourl"), [])

    def test_answer_question_requeues_preparation(self) -> None:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus
        from workflow.application_questions import ApplicationQuestionService
        from workflow.browser_models import BrowserField, OptionItem

        _mk_workflow(self.store, "wf-ans", target="EU", destination="NL")
        field = BrowserField(
            field_id="f1", label="Sponsorship?", control="select", required=True,
            options=[OptionItem(label="H-1B", value="H-1B"), OptionItem(label="Other", value="Other")],
        )
        question_id = ApplicationQuestionService(self.store).record_resolution(
            workflow_id="wf-ans", plan_id="prep", field=field,
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT, question_text="Sponsorship?",
                canonical_key="sponsorship_type", source="resolver", options=["H-1B", "Other"],
            ),
        )
        status, payload = application_control.answer_question(
            self.store, None, question_id,
            {"value": "H-1B", "workflow_id": "wf-ans", "canonical_key": "sponsorship_type"},
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload.get("preparation_queued"))
        queued = [c for c in self.store.list_commands() if c.command_type == "PREPARE_APPLICATION"]
        self.assertEqual(len(queued), 1)

    def test_prepare_without_service_fails_explicitly(self) -> None:
        from workflow.worker import WorkflowWorker

        class StubService:
            def start_workflow(self, workflow):
                return {"workflow": workflow}

            def resume_workflow(self, state, decision):
                return state

        _mk_workflow(self.store, "wf-prep", target="US", destination="US")
        worker = WorkflowWorker(self.store, StubService())
        with self.assertRaisesRegex(RuntimeError, "no application preparation service configured"):
            worker._execute_prepare(
                self.store.enqueue_command("PREPARE_APPLICATION", workflow_id="wf-prep", payload={})
            )

    def test_worker_start_reconciles_existing_pdf_generated_workflows(self) -> None:
        from workflow.worker import _reconcile_pdf_generated_preparation

        _mk_workflow(self.store, "wf-old-pdf", target="EU", destination="NL")
        self.store.set_workflow_status("wf-old-pdf", WorkflowStatus.PDF_GENERATED)
        with patch.dict(os.environ, {"GCE_ENABLE_APPLICATION_PREP": "1"}), patch(
            "workflow.worker._prep_apply_url", return_value="https://jobs.example.com/apply"
        ):
            self.assertEqual(_reconcile_pdf_generated_preparation(self.store), 1)
            self.assertEqual(_reconcile_pdf_generated_preparation(self.store), 1)
        queued = [c for c in self.store.list_commands() if c.command_type == "PREPARE_APPLICATION"]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0].workflow_id, "wf-old-pdf")

    def test_blocked_claim_validation_renders_review_only_pdf(self) -> None:
        from workflow import worker as worker_mod

        wf = _mk_workflow(self.store, "wf-blocked", target="US", destination="US")
        state = self.store.load_graph_state("wf-blocked")
        blocked = wf.model_copy(update={"status": WorkflowStatus.NEEDS_INPUT, "current_stage": "VALIDATE_CLAIMS"})
        self.store.save_checkpoint("wf-blocked", "wf-blocked", {**state, "workflow": blocked})
        calls: list[bool] = []

        def fake_generate(_store, workflow_id, *, review_only=False):
            calls.append(review_only)
            return {"ok": True, "pdf_path": "x.review.pdf", "review_only": review_only}

        with patch.object(WorkflowStore, "latest_resume_draft", return_value={"sections": []}), patch(
            "src.workflow.artifacts.generate_resume_pdf", side_effect=fake_generate
        ):
            self.assertTrue(worker_mod._render_blocked_resume_review(self.store, "wf-blocked"))
        self.assertEqual(calls, [True])
        events = [e["event_type"] for e in self.store.list_events(workflow_id="wf-blocked")]
        self.assertIn("AGENT_AUDIT", events)

    def test_review_render_skipped_when_not_claim_blocked(self) -> None:
        from workflow import worker as worker_mod

        _mk_workflow(self.store, "wf-ok", target="US", destination="US")
        with patch.object(WorkflowStore, "latest_resume_draft", return_value={"sections": []}):
            self.assertFalse(worker_mod._render_blocked_resume_review(self.store, "wf-ok"))


class WorkerClaimAndDbTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")

    def test_worker_uses_canonical_db_path(self) -> None:
        from paths import workflow_db_path
        from workflow.worker import _default_state_db_path

        self.assertEqual(_default_state_db_path(), workflow_db_path())

    def test_blocked_resume_does_not_publish_pdf_or_prepare_application(self) -> None:
        from types import SimpleNamespace
        from workflow import worker as worker_mod

        command = SimpleNamespace(command_id="cmd-blocked", command_type=worker_mod.COMMAND_RESUME, workflow_id="wf-blocked")
        result = SimpleNamespace(status="NEEDS_INPUT", workflow_id="wf-blocked")
        with patch.object(worker_mod.WorkflowStore, "claim_command", return_value=command), patch.object(
            worker_mod, "_service_for_command", return_value=object()
        ), patch.object(worker_mod, "_application_executor_from_env", return_value=None), patch.object(
            worker_mod, "_application_preparation_from_env", return_value=None
        ), patch.object(
            worker_mod.WorkflowWorker, "process_claimed", return_value=(result, command)
        ), patch.object(
            worker_mod, "_finalize_workflow"
        ) as finalize, patch("src.workflow.agent_control.is_paused", return_value=False):
            self.assertEqual(worker_mod._run_worker_iteration(self.store), worker_mod.COMMAND_RESUME)
            finalize.assert_not_called()

    def test_db_description_reports_paths_without_secrets(self) -> None:
        from paths import describe_state_db, log_state_db_startup

        info = describe_state_db()
        self.assertIn("path", info)
        self.assertNotIn("token", json.dumps(info).lower())
        lines: list[str] = []
        log_state_db_startup(lines.append, "Test")
        self.assertTrue(any("DB path:" in line for line in lines))

    def test_start_url_command_is_claimed_and_creates_workflow(self) -> None:
        from workflow.worker import COMMAND_START_URL, WorkflowWorker

        class StubService:
            def __init__(self) -> None:
                self.started: list = []

            def start_workflow(self, workflow):
                self.started.append(workflow)
                return {"workflow": workflow, "node_trace": ["LOAD"], "route": "__end__"}

            def resume_workflow(self, state, decision):
                return state

        service = StubService()
        worker = WorkflowWorker(self.store, service, worker_id="w-claim")
        command = worker.enqueue_url_start(
            "https://careers.acme.com/jobs/1", target_country="EU", destination_country_code="NL", actor_id="u", update_id="7"
        )
        self.assertEqual(command.command_type, COMMAND_START_URL)
        self.assertEqual(command.status, "pending")
        result = worker.process_one()
        self.assertIsNotNone(result)
        self.assertEqual(self.store.get_command(command.command_id).status, "done")
        self.assertEqual(len(service.started), 1)
        self.assertEqual(service.started[0].target_country.value, "EU")
        self.assertEqual(service.started[0].destination_country_code, "NL")
        # The worker loop claims every Phase 6 command type by predicate.
        self.assertEqual(len(self.store.list_cases()), 1)
        self.assertEqual(len(self.store.list_jobs()), 1)

    def test_telegram_status_and_pending_show_queued_worker_commands(self) -> None:
        from notifications.telegram_cards import format_pending, format_status
        from workflow.worker import WorkflowWorker

        class StubService:
            def start_workflow(self, workflow):
                return {"workflow": workflow}

            def resume_workflow(self, state, decision):
                return state

        worker = WorkflowWorker(self.store, StubService())
        worker.enqueue_url_start(
            "https://jobs.ashbyhq.com/vultr/fd485b8b-fe77-4215-8b6e-4229c76bbc71",
            target_country="EU",
            actor_id="u",
            update_id="vultr-1",
        )
        status = application_control.agent_status(self.store, None)
        self.assertEqual(status["pending_commands"], 1)
        self.assertEqual(status["command_samples"][0]["command_type"], "START_URL_WORKFLOW")
        self.assertIn("DB path:", format_status(status))
        self.assertIn("START_URL_WORKFLOW pending attempts=0", format_status(status))

        pending = application_control.pending_actions(self.store, None)
        self.assertEqual(pending["pending_commands"], 1)
        rendered = format_pending(pending)
        self.assertIn("Queued worker commands: 1", rendered)
        self.assertIn("START_URL_WORKFLOW pending attempts=0", rendered)
        self.assertNotIn("Nothing pending.", rendered)


class NeedsInputRoundTripTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")
        self.approvals = ApprovalService(self.store)
        import workflow.ui_server as ui
        from workflow.human_interaction import HumanInteractionRouter

        self.ctx = ui.build_ui_workflow_context(
            store=self.store,
            approval_service=self.approvals,
            router=HumanInteractionRouter(self.store, telegram_enabled=False),
        )
        ui.set_ui_workflow_context(self.ctx)
        self.addCleanup(lambda: ui.set_ui_workflow_context(None))
        self.ui = ui

    def _seed_question(self, workflow_id: str = "wf-ni") -> str:
        from agents.answer_resolver import QuestionResolution, ResolutionStatus
        from workflow.application_questions import ApplicationQuestionService
        from workflow.browser_models import BrowserField, OptionItem

        _mk_workflow(self.store, workflow_id, target="EU", destination="NL")
        field = BrowserField(
            field_id="f1", label="Sponsorship?", control="select", required=True,
            options=[OptionItem(label="H-1B", value="H-1B"), OptionItem(label="Other", value="Other")],
        )
        return ApplicationQuestionService(self.store).record_resolution(
            workflow_id=workflow_id, plan_id="prep", field=field,
            resolution=QuestionResolution(
                status=ResolutionStatus.NEEDS_INPUT, question_text="Sponsorship?",
                canonical_key="sponsorship_type", source="resolver", options=["H-1B", "Other"],
            ),
        )

    def test_pending_question_visible_then_resolved(self) -> None:
        question_id = self._seed_question()
        status, _, body = self.ui.route_get("/api/needs-input")
        payload = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["questions"]), 1)
        self.assertEqual(payload["questions"][0]["country"], "NL")
        home = json.loads(self.ui.route_get("/api/home")[2])
        self.assertEqual(home["needs_attention"]["pending_questions"], 1)

        status, _, body = self.ui.route_post(
            f"/api/needs-input/{question_id}/answer",
            {"value": "H-1B", "workflow_id": "wf-ni", "canonical_key": "sponsorship_type"},
        )
        self.assertEqual(status, 200)
        payload = json.loads(self.ui.route_get("/api/needs-input")[2])
        self.assertEqual(payload["questions"], [])
        home = json.loads(self.ui.route_get("/api/home")[2])
        self.assertEqual(home["needs_attention"]["pending_questions"], 0)


if __name__ == "__main__":
    unittest.main()
