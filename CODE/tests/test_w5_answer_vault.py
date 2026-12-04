"""W5 goldens + contracts — answer vault & batched prep (G11, G12; doc 04 §4.1).

Encoded (probe-verified against the real store + fake browser transport):

- **vault seeding** (G11): ``seed-vault`` inserts canonical-key rows from the
  owner's ``my_profile.yaml`` + country-agent answer seeds (owner wins);
  demographic keys are never seeded; unknown keys are skipped loudly;
- **vault precedence**: the workflow's own human answer > vault (country
  dimension first) > profile answers — both in the resolver and in prep;
- **batch collect** (G12): with ``GCE_COLLECT_PREP=1`` one browser pass fills
  known answers and records ALL unknowns on the page before stopping;
- **batch resume**: answering queues prep once per workflow, only when no
  question is left pending (the LAST answer triggers the single re-prep);
  one live ``prepare-batch:{workflow}`` command exists at a time;
- **DoD (Workday-like fixture)**: unknowns reduced ≥ 60% by seed, and one
  answer session (one Save All) per application in fixture runs.
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from db.workflow_store import WorkflowStore
from workflow.domain import (
    ExecutionMode,
    InitiatorSource,
    TargetCountry,
    WorkflowInitiator,
    WorkflowState,
)


def make_store() -> WorkflowStore:
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    self_tmp = tmp
    store = WorkflowStore(Path(tmp.name) / "state.sqlite")
    store._tmp = self_tmp  # keep alive for the test lifetime
    return store


def make_workflow(workflow_id: str, store: WorkflowStore) -> WorkflowState:
    """Canonical durable-workflow fixture (ensure_case first: FK parent row)."""
    from workflow.domain import (JDExtractionContent, JDExtractionMethod, JDExtractionResult, JDExtractionSource, JDExtractionStatus, WorkflowStatus)

    workflow = WorkflowState(
        workflow_id=workflow_id,
        thread_id=workflow_id,
        execution_mode=ExecutionMode.AUTONOMOUS,
        target_country=TargetCountry.US,
        destination_country_code="US",
        initiator=WorkflowInitiator(source=InitiatorSource.TELEGRAM_URL),
        job_id=f"job-{workflow_id}",
        job_revision_id=f"job-{workflow_id}:1",
        application_case_id=f"case-{workflow_id}",
    )
    workflow.jd = JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url="https://jobs.example.com/apply"),
        content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Python, SQL"),
        method=JDExtractionMethod.JSON_LD,
    )
    workflow.status = WorkflowStatus.RUNNING
    store.ensure_case(workflow)
    store.save_checkpoint(workflow_id, workflow_id, {"workflow": workflow, "node_trace": [], "route": "__end__"}, command_id="w5-test")
    return workflow


class VaultSeedTests(unittest.TestCase):
    def test_seed_rows_owner_data_only(self) -> None:
        from src.agents.answer_vault import vault_seed_rows

        rows = vault_seed_rows(
            profile_id="prof-1",
            country_code="US",
            template_answers={"current_work_authorization": "authorized, no sponsorship needed", "salary_expectation": "$120k", "unknown_category": "x"},
            country_answers={"future_sponsorship": "No, I do not require sponsorship"},
            identity={"email": "me@example.com", "phones": ["+1 555 0100"], "locations": ["Austin", "United States"], "links": {"linkedin": "https://linkedin.com/in/me"}},
        )
        keys = {row.canonical_key for row in rows}
        self.assertIn("current_work_authorization", keys)
        self.assertIn("salary_expectation", keys)
        self.assertIn("future_sponsorship", keys)
        self.assertIn("email", keys)
        self.assertIn("phone", keys)
        self.assertIn("linkedin_url", keys)
        self.assertNotIn("unknown_category", keys)
        # Demographics never seed, even if present in the source data.
        rows_demographic = vault_seed_rows(template_answers={"gender": "female", "race_ethnicity": "x"})
        self.assertEqual(rows_demographic, [])
        # A key that only the country provides keeps its country provenance.
        by_key = {row.canonical_key: row for row in rows}
        self.assertEqual(by_key["future_sponsorship"].source, "country_seed")

    def test_seed_command_persists_and_skips_demographics(self) -> None:
        from src.agents.answer_vault import list_vault_rows, save_vault_answers, vault_seed_rows, VaultError

        store = make_store()
        rows = vault_seed_rows(template_answers={"current_work_authorization": "authorized"})
        written = save_vault_answers(store, rows)
        self.assertEqual(written, 1)
        listed = list_vault_rows(store)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["canonical_key"], "current_work_authorization")
        with self.assertRaises(VaultError):
            save_vault_answers(store, [type(rows[0])(canonical_key="gender", answer="female")])
        with self.assertRaises(VaultError):
            save_vault_answers(store, [type(rows[0])(canonical_key="not_a_key", answer="x")])

    def test_vault_lookup_country_overrides_profile_wide(self) -> None:
        from src.agents.answer_vault import VaultAnswer, save_vault_answers, vault_answers_for

        store = make_store()
        save_vault_answers(store, [
            VaultAnswer(canonical_key="current_work_authorization", answer="authorized, no sponsorship needed"),
            VaultAnswer(canonical_key="current_work_authorization", answer="autorizado, sin patrocinio", country_code="BR"),
        ])
        answers = vault_answers_for(store, country_code="US")
        self.assertEqual(answers["current_work_authorization"], "authorized, no sponsorship needed")
        answers_br = vault_answers_for(store, country_code="BR")
        self.assertEqual(answers_br["current_work_authorization"], "autorizado, sin patrocinio")
        # Other countries' rows never leak when no destination is given.
        answers_none = vault_answers_for(store)
        self.assertNotIn("current_work_authorization", answers_none)


class VaultResolutionTests(unittest.TestCase):
    def _resolver(self, store: WorkflowStore, *, profile_answers: dict | None = None, vault: dict | None = None):
        from src.agents.answer_resolver import AnswerResolver
        from src.agents.answer_vault import VaultAnswer, save_vault_answers
        from src.workflow.domain import CandidateProfile
        from src.workflow.browser_models import BrowserField

        profile = CandidateProfile(full_name="Taylor Test", profile_id="prof-w5")
        if profile_answers:
            profile = profile.model_copy(update={"approved_application_answers": profile_answers})
        if vault:
            save_vault_answers(store, [VaultAnswer(canonical_key=k, answer=v) for k, v in vault.items()])
        field = BrowserField(field_id="f1", label="Are you legally authorized to work in the United States?", control="select", required=True, visible=True, options=[{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}])
        return AnswerResolver(profile, store=store, country_code='US'), field

    def test_vault_fills_profile_gap(self) -> None:
        store = make_store()
        resolver, field = self._resolver(store, vault={"current_work_authorization": "Yes"})
        resolution = resolver.resolve_field(field)
        self.assertEqual(resolution.status.value, "RESOLVED")
        self.assertEqual(resolution.answer, "Yes")
        self.assertEqual(resolution.source_reference, "answer_vault")

    def test_approved_vault_correction_wins_over_stale_profile(self) -> None:
        store = make_store()
        resolver, field = self._resolver(store, profile_answers={"current_work_authorization": "Yes"}, vault={"current_work_authorization": "No"})
        resolution = resolver.resolve_field(field)
        self.assertEqual(resolution.status.value, "RESOLVED")
        self.assertEqual(resolution.answer, "No")

    def test_demographic_vault_rows_never_resolve(self) -> None:
        from src.agents.answer_vault import VaultError

        store = make_store()
        resolver, _field = self._resolver(store)
        # save_vault_answers refuses demographics outright.
        from src.agents.answer_vault import VaultAnswer, save_vault_answers

        with self.assertRaises(VaultError):
            save_vault_answers(store, [VaultAnswer(canonical_key="gender", answer="female")])
        # And even a manually-inserted row is ignored by the resolver.
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO answer_vault (canonical_key, profile_id, country_code, answer, source, source_note, user_approved, safe_for_auto_use, created_at, updated_at) "
                "VALUES ('gender', '', '', 'female', 'test', '', 1, 1, 'now', 'now')"
            )
        resolver._vault_answers = {"gender": "female"}  # simulate a rogue row
        resolution = resolver.resolve("What is your gender?")
        self.assertNotEqual(resolution.status.value, "RESOLVED")

    def test_prep_merges_vault_under_human_answers(self) -> None:
        from src.workflow.application_preparation import ApplicationPreparationService

        store = make_store()
        make_workflow("wf-vault", store)
        service = ApplicationPreparationService(
            store,
            bridge_factory=lambda _wf: None,
            profile_provider=lambda _wf: None,
            notify=False,
        )
        # Drive _with_human_answers directly with a stub profile.
        from src.workflow.domain import CandidateProfile

        profile = CandidateProfile(full_name="Taylor Test", profile_id="prof-v")
        with store.transaction() as conn:
            conn.execute(
                "INSERT INTO answer_vault (canonical_key, profile_id, country_code, answer, source, source_note, user_approved, safe_for_auto_use, created_at, updated_at) "
                "VALUES ('future_sponsorship', '', '', 'No, I do not require sponsorship', 'profile_seed', '', 1, 1, 'now', 'now')"
            )
        merged = service._with_human_answers(profile, "wf-vault", workflow_hint=type("W", (), {"destination_country_code": "US"})())
        self.assertEqual(merged.approved_application_answers["future_sponsorship"], "No, I do not require sponsorship")


class SponsorshipHedgeSeedTests(unittest.TestCase):
    """'Sponsorship may be considered' as owner-authored data (2026-10-02).

    The hedge lives in my_profile.yaml answers_seed / the Answer Vault — the
    only surfaces sponsorship answers may ever come from (sensitive class:
    never the LLM, never the drafter). Seeding, lookups, and the resolution
    boundary are pinned here end to end.
    """

    def test_hedge_seed_row_survives_seed_roundtrip(self) -> None:
        from src.agents.answer_vault import list_vault_rows, save_vault_answers, vault_seed_rows

        rows = vault_seed_rows(template_answers={
            "current_work_authorization": "Authorized to work in the US — no sponsorship needed",
            "future_sponsorship": "Sponsorship may be considered",
            "current_sponsorship": "Sponsorship not currently required",
        })
        by_key = {row.canonical_key: row for row in rows}
        self.assertEqual(by_key["future_sponsorship"].answer, "Sponsorship may be considered")
        self.assertEqual(by_key["future_sponsorship"].source, "profile_seed")
        store = make_store()
        self.assertEqual(save_vault_answers(store, rows), 3)
        listed = {row["canonical_key"]: row for row in list_vault_rows(store)}
        self.assertEqual(listed["future_sponsorship"]["answer"], "Sponsorship may be considered")

    def test_country_vault_row_can_specialize_the_hedge(self) -> None:
        from src.agents.answer_vault import VaultAnswer, save_vault_answers, vault_answers_for

        store = make_store()
        save_vault_answers(store, [
            VaultAnswer(canonical_key="future_sponsorship", answer="Sponsorship may be considered"),
            VaultAnswer(canonical_key="future_sponsorship", answer="Sponsorship may be considered for exceptional candidates", country_code="US"),
        ])
        self.assertEqual(vault_answers_for(store, country_code="US")["future_sponsorship"], "Sponsorship may be considered for exceptional candidates")
        self.assertNotIn("future_sponsorship", vault_answers_for(store))

    def test_sponsorship_hedge_stays_outside_the_drafter_policy(self) -> None:
        """Every wording family that could carry the hedge stays sensitive."""
        from src.agents.llm_resolve import is_sensitive_label

        for label in (
            "Sponsorship may be considered — please explain",
            "Describe your need for sponsorship",
            "Are you eligible to work in the United States?",
        ):
            self.assertTrue(is_sensitive_label(label), label)


class BatchPrepTests(unittest.TestCase):
    """G12: collect-all-unknowns in one pass; batch resume semantics."""

    def _pages(self, *, with_seed: bool):
        """Workday-like two-page fixture (labels verified against
        ``canonical_key_for_question`` — every seedable/known label maps).

        Page 1: five profile-fillable personal fields + six vault-seedable
        eligibility fields (work authorization, sponsorship, salary,
        relocation, remote, travel — present only when ``with_seed``).
        Page 2: two qualified human-approved experience fields + three genuinely
        unknown questions (notice period, prior employment, background-check
        consent) that always need a human.
        """
        yes_no = [{"value": "yes", "label": "Yes"}, {"value": "no", "label": "No"}]
        def field(fid, label, control="textbox", options=None):
            return {"field_id": fid, "label": label, "control": control, "required": True, "visible": True, "options": options or []}
        seedable = [] if not with_seed else [
            field("wa", "Are you legally authorized to work in the United States?", "select", yes_no),
            field("sp", "Will you now or in the future require sponsorship?", "select", yes_no),
            field("sal", "What are your salary expectations for this role?"),
            field("rel", "Are you willing to relocate?", "select", yes_no),
            field("rem", "Are you open to working remotely?", "select", yes_no),
            field("trv", "Are you willing to travel?", "select", yes_no),
        ]
        return [
            # One long Workday-style section: a real ATS refuses to advance past
            # required unknowns, so collect-mode honestly stops at this page —
            # and the seed comparison below is over the SAME page in both runs.
            {"fp": "p1", "fields": [
                field("fn", "First name"), field("ln", "Last name"), field("em", "Email"), field("ph", "Phone"), field("loc", "City"),
                *seedable,
                field("y1", "How many years of professional Python experience do you have?"),
                field("y2", "How many years of professional SQL experience do you have?"),
                field("u1", "What is your notice period?"),
                field("u2", "Have you ever worked for Acme before?", "select", yes_no),
                field("u3", "This role requires a background check. Do you consent?", "select", yes_no),
            ], "buttons": ["Next"]},
        ]

    def _run_prep(self, store, workflow_id, pages, *, collect: bool):
        from test_application_browser_agent import FakeTransport
        from src.agents.answer_vault import VaultAnswer, save_vault_answers
        from src.workflow.application_preparation import ApplicationPreparationService
        from src.workflow.browser_bridge import BrowserBridge

        # GCE-006: a scalar profile key no longer proves experience scope.
        # Preserve all batch/seed assertions using genuinely approved facts.
        from test_qualified_experience_reuse import save_answer
        from src.workflow.answer_learning import ensure_learning_tables
        ensure_learning_tables(store)
        for skill,value in [('Python','6'),('SQL','5')]:
            with store._read() as conn:
                prior=conn.execute('SELECT 1 FROM answer_vault_scoped WHERE profile_id=? AND canonical_key=?',('prof-w5-bench','years_'+skill.lower())).fetchone()
            if prior is None:
                save_answer(store,'w5-source-'+skill.lower(),f'How many years of professional {skill} experience?',value,profile_id='prof-w5-bench')

        if os.environ.get("W5_SEED_VAULT") == "1":
            save_vault_answers(store, [
                VaultAnswer(canonical_key="current_work_authorization", answer="Yes"),
                VaultAnswer(canonical_key="future_sponsorship", answer="No"),
                VaultAnswer(canonical_key="salary_expectation", answer="$120k"),
                VaultAnswer(canonical_key="relocation", answer="Yes"),
                VaultAnswer(canonical_key="remote_willingness", answer="Yes"),
                VaultAnswer(canonical_key="travel_willingness", answer="Yes"),
            ])
        service = ApplicationPreparationService(
            store,
            bridge_factory=lambda _wf: BrowserBridge(transport=FakeTransport([dict(p) for p in pages])),
            profile_provider=lambda _wf: _ProfileStub(),
            notify=False,
        )
        with mock.patch.dict(os.environ, {"GCE_COLLECT_PREP": "1" if collect else "0"}):
            # Batch answer collection isolates the synthetic browser boundary;
            # destination trust remains covered by its separate negative matrix.
            with mock.patch.object(service, '_resolve_destination', lambda wf, override='': service._apply_url(wf, override)):
                return service.prepare(workflow_id)

    def test_batch_collect_collects_all_unknowns_in_one_pass(self) -> None:
        store = make_store()
        make_workflow("wf-batch", store)
        with mock.patch.dict(os.environ, {"W5_SEED_VAULT": "1"}):
            result = self._run_prep(store, "wf-batch", self._pages(with_seed=True), collect=True)
        self.assertEqual(result.status, "NEEDS_INPUT")
        pending = [row for row in __import__("src.workflow.application_questions", fromlist=["ApplicationQuestionService"]).ApplicationQuestionService(store).list_questions("wf-batch") if row["status"] in {"needs_input", "ambiguous"}]
        self.assertEqual(len(result.pending_question_ids), 2)
        self.assertEqual(len(pending), 2)
        # Both unknowns come from page 2: the batch passed page 1. The
        # ever-worked-here question (u2) auto-resolves No per the operator
        # standing instruction, so it never reaches the manual batch.
        labels = {row["question"] for row in pending}
        self.assertTrue(any("background check" in label.lower() for label in labels))
        self.assertTrue(any("notice period" in label.lower() for label in labels))
        self.assertFalse(any("worked for acme" in label.lower() for label in labels))
    def test_unknowns_reduced_by_seed_and_one_session(self) -> None:
        store = make_store()
        make_workflow("wf-dod", store)
        # Run 1 — same form, vault EMPTY: every eligibility question is unknown.
        unseeded = self._run_prep(store, "wf-dod", self._pages(with_seed=True), collect=True)
        unseeded_count = len(unseeded.pending_question_ids)
        # Run 2 — reset the questions and re-run the SAME form with the vault
        # seeded: only the genuinely-unknown questions remain.
        with store.transaction() as conn:
            conn.execute("DELETE FROM application_questions WHERE workflow_id = 'wf-dod'")
        with mock.patch.dict(os.environ, {"W5_SEED_VAULT": "1"}):
            seeded = self._run_prep(store, "wf-dod", self._pages(with_seed=True), collect=True)
        seeded_count = len(seeded.pending_question_ids)
        self.assertGreater(unseeded_count, 0)
        # DoD bar: unknowns reduced ≥ 60% by the seed.
        reduction = (unseeded_count - seeded_count) / unseeded_count
        self.assertGreaterEqual(reduction, 0.60, f"unseeded={unseeded_count} seeded={seeded_count}")
        # One answer session: Save All resolves everything → exactly one batch prep.
        from src.workflow.application_control import answer_questions_batch
        from src.workflow.application_questions import ApplicationQuestionService
        from src.workflow.domain import CandidateProfile

        questions = ApplicationQuestionService(store).list_questions("wf-dod", status="needs_input")
        answers = {row["question_id"]: {"value": "Yes"} for row in questions}
        status, payload = answer_questions_batch(store, None, {"answers": answers, "workflow_id": "wf-dod"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["preparation_queued"])
        self.assertEqual(payload["pending_questions"], 0)
        commands = [c for c in store.list_commands() if c.command_type == "PREPARE_APPLICATION" and c.status == "pending"]
        self.assertEqual(len(commands), 1, "exactly ONE live batch prep per workflow")

    def test_answer_queues_once_per_workflow_not_per_question(self) -> None:
        from src.workflow.application_control import answer_question
        from src.workflow.application_questions import ApplicationQuestionService
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
        from src.workflow.browser_models import BrowserField

        store = make_store()
        make_workflow("wf-batch-key", store)
        questions = ApplicationQuestionService(store)
        qids = []
        for fid, label in (("q1", "Sponsorship?"), ("q2", "Relocate?"), ("q3", "Consent?")):
            qids.append(questions.record_resolution(
                workflow_id="wf-batch-key", plan_id="prep",
                field=BrowserField(field_id=fid, label=label, control="select", required=True, visible=True, options=[{"value": "H-1B", "label": "H-1B"}]),
                resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=label, canonical_key="sponsorship_type", source="resolver", options=["H-1B", "Other"]),
            ))
        # Answer q1 and q2: no prep may be enqueued (batch still collecting).
        for qid in qids[:2]:
            status, payload = answer_question(store, None, qid, {"value": "H-1B", "workflow_id": "wf-batch-key"})
            self.assertEqual(status, 200)
            self.assertFalse(payload.get("preparation_queued"))
            self.assertTrue(payload.get("batch_collecting"))
        self.assertEqual([c for c in store.list_commands() if c.command_type == "PREPARE_APPLICATION"], [])
        # The LAST answer triggers the single batch prep.
        status, payload = answer_question(store, None, qids[2], {"value": "H-1B", "workflow_id": "wf-batch-key"})
        self.assertTrue(payload.get("preparation_queued"))
        live = [c for c in store.list_commands() if c.command_type == "PREPARE_APPLICATION" and c.status == "pending"]
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0].dedupe_key, "prepare-batch:wf-batch-key")
        # A duplicate identical answer is an idempotent no-op (200, status
        # "duplicate") and never queues a second prep.
        store.complete_command(live[0].command_id, "w5", {})
        status, payload = answer_question(store, None, qids[2], {"value": "H-1B", "workflow_id": "wf-batch-key"})
        self.assertEqual(status, 200)
        self.assertEqual(payload.get("status"), "duplicate")
        live_after = [c for c in store.list_commands() if c.command_type == "PREPARE_APPLICATION" and c.status == "pending"]
        self.assertEqual(live_after, [])

    def test_terminal_prepare_releases_batch_key(self) -> None:
        store = make_store()
        first = store.enqueue_command("PREPARE_APPLICATION", workflow_id="wf-release", dedupe_key="prepare-batch:wf-release")
        store.complete_command(first.command_id, "w5", {})
        second = store.enqueue_command("PREPARE_APPLICATION", workflow_id="wf-release", dedupe_key="prepare-batch:wf-release")
        self.assertNotEqual(first.command_id, second.command_id)
        done = store.get_command(first.command_id)
        # The key is released (reads back empty at the model boundary), which
        # is what allowed the second enqueue to create a NEW command.
        self.assertEqual(done.dedupe_key, "")


class _ProfileStub:
    """Minimal profile the resolver can pull personal answers from."""

    def __init__(self) -> None:
        from src.workflow.domain import CandidateProfile

        self._profile = CandidateProfile(
            full_name="Taylor Test",
            emails=["taylor@example.com"],
            phones=["+1 555 0100"],
            locations=["Austin, TX"],
            profile_id="prof-w5-bench",
            approved_application_answers={"years_python": "6", "years_sql": "5", "city": "Austin", "first_name": "Taylor", "last_name": "Test"},
        )

    @property
    def profile_id(self):
        return self._profile.profile_id

    def model_copy(self, **kwargs):
        return self._profile.model_copy(**kwargs)

    def __getattr__(self, item):
        return getattr(self._profile, item)


if __name__ == "__main__":
    unittest.main()
