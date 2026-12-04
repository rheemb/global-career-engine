"""W17 vault-analytics tests — vault hit-rate over durable question rows.

Covers the W17 stage file (plan 11 §1.4 v0.5 rung 1):

- ``vault_hit_rate``: per canonical key — asked / from_vault / from_profile /
  from_cache / from_user / outstanding (needs_input + ambiguous) / auto-fill
  rate / ``seeded`` flag — plus the summary (asked, auto_filled, outstanding,
  unmapped_asked, keys seen, vault-seeded keys). Human answers (user_response)
  are deliberately OUT of the numerator: they are the fallback the
  "answered once, forever" loop is supposed to shrink.
- ``vault_payload`` integration: the Settings → Answer Vault payload carries
  the report (served by /api/answer-vault unchanged).
- Read-only + failure-tolerant: an unreachable store yields an empty report,
  never an exception.
- Sensitive rows: protected answers are counted as rows (the value JSON is
  masked — analytics never needs the value).

All hermetic: temp stores, direct durable-row inserts, no browser, no network.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from src.agents.answer_vault import VaultAnswer, save_vault_answers, vault_hit_rate, vault_payload
from src.db.workflow_store import WorkflowStore
from src.workflow.domain import WorkflowStatus


def _workflow(store: WorkflowStore, workflow_id: str, *, status: WorkflowStatus = WorkflowStatus.PDF_GENERATED) -> None:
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
        status=status,
        jd=JDExtractionResult(
            status=JDExtractionStatus.SUCCESS,
            method=JDExtractionMethod.MANUAL,
            source=JDExtractionSource(original_url="https://jobs.ashbyhq.com/acme/123", ats="ashby"),
            content=JDExtractionContent(title="Data Engineer", company="Acme", plain_text="Build pipelines."),
        ),
    )
    store.ensure_case(workflow)


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)
        self.store = WorkflowStore(Path(self._tmp.name) / "s.sqlite")

    def _seed_question(
        self,
        workflow_id: str,
        question_id: str,
        *,
        canonical_key: str,
        status: str,
        source: str,
        created_at: str = "2026-10-02T00:00:00+00:00",
        answer_json: str = "",
    ) -> None:
        resolution_status = {"resolved": "RESOLVED", "needs_input": "NEEDS_INPUT", "ambiguous": "AMBIGUOUS", "blocked": "BLOCKED"}.get(status, status.upper())
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO application_questions
                (question_id, plan_id, workflow_id, question, kind, status, created_at,
                 browser_field_id, canonical_key, resolution_status, answer_source,
                 answer_value_json, required, control, options_json, resolved_at, updated_at)
                VALUES (?, 'plan1', ?, ?, 'question', ?, ?, 'f1', ?, ?, ?, ?, 1, 'select', '[]', ?, ?)
                """,
                (
                    question_id,
                    workflow_id,
                    question_id,
                    status,
                    created_at,
                    canonical_key,
                    resolution_status,
                    source,
                    answer_json,
                    created_at if status == "resolved" else "",
                    created_at,
                ),
            )


class VaultHitRateTests(_StoreCase):
    def test_empty_store_reports_zeros(self) -> None:
        report = vault_hit_rate(self.store)
        self.assertEqual(report["keys"], [])
        summary = report["summary"]
        self.assertEqual(summary["asked"], 0)
        self.assertIsNone(summary["hit_rate"])
        self.assertEqual(summary["keys_seen"], 0)

    def test_per_key_counts_rates_and_summary(self) -> None:
        _workflow(self.store, "wf_vr1")
        # future_sponsorship: 3 asked — 1 vault, 1 human, 1 outstanding.
        self._seed_question("wf_vr1", "q_sp_vault", canonical_key="future_sponsorship", status="resolved", source="answer_vault")
        self._seed_question("wf_vr1", "q_sp_user", canonical_key="future_sponsorship", status="resolved", source="user_response")
        self._seed_question("wf_vr1", "q_sp_open", canonical_key="future_sponsorship", status="needs_input", source="")
        # remote_willingness: 2 asked — 1 profile, 1 outstanding; NOT seeded.
        self._seed_question("wf_vr1", "q_re_profile", canonical_key="remote_willingness", status="resolved", source="candidate_profile")
        self._seed_question("wf_vr1", "q_re_open", canonical_key="remote_willingness", status="ambiguous", source="")
        # salary_expectation: 2 asked — both cached model resolutions.
        self._seed_question("wf_vr1", "q_sa_c1", canonical_key="salary_expectation", status="resolved", source="llm_batch")
        self._seed_question("wf_vr1", "q_sa_c2", canonical_key="salary_expectation", status="resolved", source="llm_batch")
        # unmapped question: counted in the summary, never in the per-key list.
        self._seed_question("wf_vr1", "q_unmapped", canonical_key="", status="resolved", source="candidate_profile")

        report = vault_hit_rate(self.store)
        by_key = {k["canonical_key"]: k for k in report["keys"]}
        self.assertEqual(set(by_key), {"future_sponsorship", "remote_willingness", "salary_expectation"})

        sp = by_key["future_sponsorship"]
        self.assertEqual((sp["asked"], sp["from_vault"], sp["from_user"], sp["outstanding"]), (3, 1, 1, 1))
        self.assertEqual((sp["auto_filled"], sp["hit_rate"]), (1, 0.333))

        re_key = by_key["remote_willingness"]
        self.assertEqual((re_key["asked"], re_key["from_profile"], re_key["outstanding"]), (2, 1, 1))
        self.assertEqual(re_key["hit_rate"], 0.5)
        self.assertFalse(re_key["seeded"])

        sa = by_key["salary_expectation"]
        self.assertEqual((sa["asked"], sa["from_cache"], sa["hit_rate"]), (2, 2, 1.0))

        summary = report["summary"]
        self.assertEqual(summary["asked"], 8)
        self.assertEqual(summary["auto_filled"], 4)  # 1 vault + 1 profile + 2 cache
        self.assertEqual(summary["from_user"], 1)
        self.assertEqual(summary["outstanding"], 2)  # needs_input + ambiguous
        self.assertEqual(summary["unmapped_asked"], 1)
        self.assertEqual(summary["hit_rate"], 0.5)
        self.assertEqual(summary["keys_seen"], 3)

    def test_seeded_flags_and_payload_integration(self) -> None:
        _workflow(self.store, "wf_vr2")
        self._seed_question("wf_vr2", "q_sp_vault2", canonical_key="future_sponsorship", status="resolved", source="answer_vault")
        self._seed_question("wf_vr2", "q_re_open2", canonical_key="remote_willingness", status="needs_input", source="")

        save_vault_answers(self.store, [VaultAnswer(canonical_key="future_sponsorship", answer="Sponsorship may be considered")])

        report = vault_hit_rate(self.store)
        by_key = {k["canonical_key"]: k for k in report["keys"]}
        self.assertTrue(by_key["future_sponsorship"]["seeded"])
        self.assertFalse(by_key["remote_willingness"]["seeded"])
        self.assertEqual(report["summary"]["vault_seeded_keys"], 1)

        payload = vault_payload(self.store)
        self.assertEqual(payload["hit_rate"]["summary"]["asked"], 2)
        self.assertEqual(payload["hit_rate"]["summary"]["vault_seeded_keys"], 1)

    def test_sensitive_protected_rows_are_counted_as_rows(self) -> None:
        _workflow(self.store, "wf_vr3")
        self._seed_question(
            "wf_vr3",
            "q_sp_protected",
            canonical_key="future_sponsorship",
            status="resolved",
            source="answer_vault",
            answer_json='{"protected": true}',
        )
        report = vault_hit_rate(self.store)
        by_key = {k["canonical_key"]: k for k in report["keys"]}
        self.assertEqual(by_key["future_sponsorship"]["from_vault"], 1)
        self.assertEqual(by_key["future_sponsorship"]["hit_rate"], 1.0)

    def test_unreachable_store_yields_empty_report(self) -> None:
        class _BrokenStore:
            def transaction(self):
                raise RuntimeError("store unavailable")

        report = vault_hit_rate(_BrokenStore())
        self.assertEqual(report["keys"], [])
        self.assertEqual(report["summary"]["asked"], 0)

    def test_vault_hit_rate_also_works_with_none_store(self) -> None:
        report = vault_hit_rate(None)
        self.assertEqual(report["keys"], [])
        self.assertIsNone(report["summary"]["hit_rate"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
