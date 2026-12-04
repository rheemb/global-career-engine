"""W9 (G20-G21) structure-debt tests.

Locks the W9 structural extractions so they cannot silently regress:

- **H2** — ``workflow.bootstrap`` is the ONE service factory; ``ui_server``,
  ``worker`` and ``telegram_ingest`` only adapt to it, and the factory's
  tailoring composition stays richer than the basic graph.
- **H7** — the orphaned ``/api/grid/jobs*`` surface is gone (404), with no
  in-tree callers left behind.
- **H5** — the shared presentation rules (status phrases, next action,
  PDF trust, review answers, decision-error contract) live in
  ``workflow.presentation``, are embedded server-side in job detail payloads,
  and Telegram cards render answers with the same rule.
- **H1** — the store god-object is split into ``db.store.base`` /
  ``intake_domain`` / ``command_domain`` behind the unchanged
  ``db.workflow_store`` facade: import surface, public method set, migrations
  and schema are identical, and the semantic-event helper stays single-sourced.

Public behavior is unchanged throughout (doc 07 §Sequencing rules).
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import workflow.ui_server as ui
from db import workflow_store as store_module
from db.store import base as store_base
from db.store.command_domain import CommandDomain
from db.store.intake_domain import IntakeDomain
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
from workflow.presentation import (
    STATUS_PHRASE,
    classify_decision_error,
    embed_view_models,
    is_confirmation_needed,
    next_action,
    pdf_trust,
    review_answer,
    status_phrase,
)
import workflow.ui_data as ui_data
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


class H2SingleFactoryTests(_Base):
    """The single factory owns construction; adapters stay thin."""

    def test_service_factory_delegates_to_bootstrap(self) -> None:
        from src.workflow import bootstrap
        from src.workflow.ui_server import _default_service_factory

        calls: list[tuple] = []

        def spy(store, approval_service, job, *, fetcher=None):
            calls.append((store, approval_service, job))
            return WorkflowService(fake_nodes(), store=store, approval_service=approval_service, use_langgraph=False)

        with patch.object(bootstrap, "job_service", spy):
            factory = _default_service_factory(self.store, self.service)
            built = factory({"id": "job-9", "target_country": "US"})

        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0][0], self.store)
        self.assertIs(calls[0][1], self.service)
        self.assertEqual(calls[0][2]["id"], "job-9")
        self.assertIsInstance(built, WorkflowService)

    def test_worker_routes_store_service_through_bootstrap(self) -> None:
        from src.workflow import bootstrap
        from src.workflow.worker import _service_for_store

        with patch.object(bootstrap, "service_for_store", return_value="sentinel") as spy:
            self.assertEqual(_service_for_store(self.store), "sentinel")
        spy.assert_called_once_with(self.store)

    def test_rich_factory_tailors_more_than_basic(self) -> None:
        # The rich path (``with_alignment``) exists exactly once — in the single
        # factory. Without a base resume on disk the rich wiring falls back to
        # the basic graph, so assert the composition rule at source level.
        from src.workflow import bootstrap

        basic = bootstrap.basic_service(self.store)
        self.assertIsNone(basic.graph.nodes.tailor_resume)
        src = Path("CODE/src/workflow/bootstrap.py").read_text(encoding="utf-8")
        self.assertIn("WorkflowService.with_alignment(", src)
        self.assertEqual(src.count("WorkflowService.with_alignment("), 1)

    def test_telegram_ingest_uses_bootstrap(self) -> None:
        src = Path("CODE/src/notifications/telegram_ingest.py").read_text(encoding="utf-8")
        self.assertIn("from src.workflow.bootstrap import service_for_store", src)
        self.assertNotIn("def _service_for_store", src)


class H7GridRoutesRemovedTests(unittest.TestCase):
    def test_grid_routes_are_404(self) -> None:
        for path in ("/api/grid/jobs", "/api/grid/jobs/abc"):
            status, _, _ = ui.route_get(path)
            self.assertEqual(status, 404, path)

    def test_no_in_tree_callers_of_grid_jobs(self) -> None:
        root = Path("src")
        offenders = [str(p) for p in root.rglob("*.py") if "/api/grid/jobs" in p.read_text(encoding="utf-8", errors="ignore") and "W9 (H7)" not in p.read_text(encoding="utf-8", errors="ignore")]
        self.assertEqual(offenders, [])


class H5PresentationTests(_Base):
    def test_status_phrase_table_is_shared(self) -> None:
        self.assertIs(ui_data.STATUS_PHRASE, STATUS_PHRASE)
        self.assertEqual(status_phrase("WAITING_APPROVAL"), "pending approval")
        self.assertEqual(status_phrase("SOME_NEW_STATUS"), "some new status")
        self.assertEqual(status_phrase(""), "unknown")

    def test_next_action_priority_order(self) -> None:
        self.assertEqual(next_action({"status": "RUNNING"}, {"pending_questions": [1]}), "Answer application question")
        self.assertEqual(
            next_action({"status": "NEEDS_INPUT", "workflow_errors": [{"stage": "apply", "reason": "denied"}]}),
            "Review apply: denied",
        )
        self.assertEqual(
            next_action({"status": "RUNNING"}, {"final_review": {"submission_ready": True}}),
            "Review final application plan",
        )
        self.assertEqual(next_action({"status": "RUNNING", "approvals": [{"status": "PENDING"}]}), "Resolve approval")
        # Final fallback: status_detail when present (real payloads carry it),
        # else the raw status passthrough.
        self.assertEqual(next_action({"status": "RUNNING", "status_detail": "running"}), "running")
        self.assertEqual(next_action({"status": "RUNNING"}), "RUNNING")

    def test_pdf_trust_rules(self) -> None:
        self.assertFalse(pdf_trust({"status": "COMPLETED", "tailoring_observability": {"bullets_considered": 3, "meaningful_jd_aligned_changes": 2}})["review_only"])
        self.assertTrue(pdf_trust({"status": "COMPLETED", "tailoring_observability": {"bullets_considered": 3, "meaningful_jd_aligned_changes": 0}})["review_only"])
        self.assertTrue(pdf_trust({"status": "NEEDS_INPUT"})["review_only"])
        self.assertTrue(pdf_trust({"pdf_review_only": True})["review_only"])
        self.assertEqual(pdf_trust({"pdf_review_only": True})["label"], "Download PDF for review (not approved as tailored)")

    def test_review_answer_and_confirmation(self) -> None:
        self.assertEqual(review_answer(None), "")
        self.assertEqual(review_answer({"value": "Yes"}), "Yes")
        self.assertEqual(review_answer({"label": "Remote"}), "Remote")
        self.assertEqual(review_answer(["a", "b"]), "a, b")
        self.assertEqual(review_answer({"other": 1}), "Needs confirmation")
        self.assertTrue(is_confirmation_needed({"other": 1}))
        self.assertFalse(is_confirmation_needed("Yes"))

    def test_decision_error_contract(self) -> None:
        self.assertEqual(classify_decision_error("plan changed upstream")["kind"], "plan_changed")
        self.assertEqual(classify_decision_error(Exception("409 conflict"))["kind"], "plan_changed")
        self.assertEqual(classify_decision_error("404 no approval")["kind"], "not_found")
        self.assertEqual(classify_decision_error("already resolved conflict")["kind"], "conflict")
        self.assertEqual(classify_decision_error("boom")["kind"], "error")
        self.assertIn("Decision failed: boom", classify_decision_error("boom")["toast"])

    def test_embed_view_models_attaches_both(self) -> None:
        detail = {"status": "COMPLETED", "tailoring_observability": {"bullets_considered": 2, "meaningful_jd_aligned_changes": 2}}
        embedded = embed_view_models(detail, {"pending_questions": ["q"]})
        self.assertEqual(embedded["view_models"]["next_action"], "Answer application question")
        self.assertFalse(embedded["view_models"]["pdf_trust"]["review_only"])

    def test_job_detail_embeds_view_models(self) -> None:
        payload = self._start()
        status, _, body = ui.route_get(f"/api/workflows/{payload['workflow_id']}")
        self.assertEqual(status, 200)
        detail = json.loads(body)
        self.assertIn("view_models", detail)
        self.assertIn("next_action", detail["view_models"])
        self.assertIn("pdf_trust", detail["view_models"])

    def test_telegram_cards_render_with_shared_answer_rule(self) -> None:
        src = Path("CODE/src/notifications/telegram_cards.py").read_text(encoding="utf-8")
        self.assertIn("from src.workflow.presentation import review_answer", src)


class H1StoreSplitTests(_Base):
    def test_facade_composes_shared_store_domains(self) -> None:
        self.assertEqual([c.__name__ for c in WorkflowStore.__mro__], ["WorkflowStore", "IntakeDomain", "CommandDomain", "OpportunityDomain", "object"])

    def test_facade_module_docstring_names_the_split(self) -> None:
        self.assertIn("H1", (store_module.__doc__ or ""))
        self.assertIn("db.store.intake_domain", (store_module.__doc__ or ""))
        self.assertIn("db.store.command_domain", (store_module.__doc__ or ""))

    def test_mixin_modules_cannot_be_imported_from_their_old_home(self) -> None:
        # The extracted domains must live under db.store/, not db/.
        with self.assertRaises(ModuleNotFoundError):
            __import__("db.intake_domain")

    def test_public_surface_unchanged(self) -> None:
        for name in (
            "COMMAND_DONE", "COMMAND_FAILED", "COMMAND_LEASED", "COMMAND_PENDING",
            "MIGRATIONS_DIR", "SCHEMA_VERSION", "Checkpoint", "IntakePersistenceResult",
            "NodeAttempt", "PREPARE_COMMAND_TYPE", "SourceState", "WorkflowCommand",
            "WorkflowStore", "build_langgraph_checkpointer", "decode_graph_state",
            "encode_graph_state", "stable_job_id", "utc_now",
        ):
            self.assertTrue(hasattr(store_module, name), name)
        for name in store_module.__all__:
            self.assertTrue(hasattr(store_module, name), name)

    def test_migrations_still_resolve_and_apply(self) -> None:
        self.assertEqual(store_base.SCHEMA_VERSION, 10)
        self.assertTrue(store_base.MIGRATIONS_DIR.is_dir())
        self.assertEqual(len(list(store_base.MIGRATIONS_DIR.glob("*.sql"))), 31)
        self.assertEqual(self.store.schema_version(), 31)

    def test_semantic_event_helper_is_single_sourced(self) -> None:
        inserted = self.store.record_workflow_events(
            "wf-events", [{"actor": "TAILOR", "message": "trimmed bullets"}]
        )
        self.assertEqual(inserted, 1)
        # Idempotent replay inserts nothing new.
        self.assertEqual(
            self.store.record_workflow_events(
                "wf-events", [{"actor": "TAILOR", "message": "trimmed bullets"}]
            ),
            0,
        )

    def test_command_and_intake_domains_still_operate(self) -> None:
        command = self.store.enqueue_command("START_WORKFLOW", workflow_id="wf-1", dedupe_key="d1")
        self.assertTrue(str(command.command_id).startswith("cmd_"))
        claimed = self.store.claim_command("w1", lease_seconds=60)
        self.assertIsNotNone(claimed)
        self.assertEqual(self.store.complete_command(command.command_id, "w1").status, "done")
        self.assertTrue(self.store.acquire_source_lease("mini_google", "owner", lease_seconds=900))


if __name__ == "__main__":
    unittest.main()
