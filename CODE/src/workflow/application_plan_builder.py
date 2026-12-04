"""Immutable prepared-application plan builder (Phase 3)."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.workflow.application_executor import ApplicationAnswer, ApplicationPlan, ApplicationPlanError
from src.workflow.application_questions import answer_from_row
from src.workflow.domain import WorkflowState, utc_now


class PlannedField(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    question_id: str = ""
    field_id: str = ""
    label: str = ""
    canonical_key: str = ""
    answer: Any = None
    source: str = ""
    control: str = ""
    required: bool = True
    validation_state: str = ""
    # W6 (C4): resolution strategy (vault|exact|containment|llm_batch|profile)
    # and the option-set fingerprint at resolution time — a changed option set
    # invalidates an llm_batch choice and forces re-resolution via the
    # stale-plan guard.
    strategy: str = ""
    options_hash: str = ""
    fact_references: list[dict[str, Any]] = Field(default_factory=list)
    source_decision: dict[str, Any] = Field(default_factory=dict)


class UploadedDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    field_id: str = ""
    label: str = ""
    artifact_id: str = ""
    digest: str = ""
    ref: str = ""
    kind: str = "resume_pdf"
    resume_version_id: str = ''
    tailored_digest: str = ''
    approval_id: str = ''


class FinalReviewQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    label: str
    canonical_key: str = ""
    value: Any = None
    source: str = ""
    status: str = ""
    required: bool = True


class FinalReviewRepresentation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    workflow_id: str
    job_id: str = ""
    company: str = ""
    role: str = ""
    application_url: str
    resume: str = ""
    resume_digest: str = ""
    questions: list[FinalReviewQuestion] = Field(default_factory=list)
    unresolved_count: int = 0
    plan_id: str
    plan_version: int
    plan_digest: str
    submission_ready: bool = False


def canonical_plan_payload(plan: ApplicationPlan) -> dict[str, Any]:
    data = plan.model_dump(mode="json")
    return {
        "workflow_id": data.get("workflow_id", ""),
        "application_case_id": data.get("application_case_id", ""),
        "job_id": data.get("job_id", ""),
        "job_revision_id": data.get("job_revision_id", ""),
        "apply_url": data.get("apply_url", ""),
        "ats": data.get("ats", ""),
        "resume_digest": data.get("resume_digest", ""),
        "answer_revision": data.get("answer_revision", 1),
        "target_country": data.get("target_country", ""),
        "answers": sorted(data.get("answers") or [], key=lambda item: (item.get("question", ""), str(item.get("answer", "")))),
        "prepared_fields": sorted(data.get("prepared_fields") or [], key=lambda item: (item.get("question_id", ""), item.get("field_id", ""))),
        "uploaded_documents": sorted(data.get("uploaded_documents") or [], key=lambda item: (item.get("field_id", ""), item.get("digest", ""))),
        "unresolved_questions": sorted(data.get("unresolved_questions") or [], key=lambda item: item.get("question_id", "")),
        "optional_fields_skipped": sorted(data.get("optional_fields_skipped") or []),
        "plan_version": data.get("plan_version", 1),
        **({"final_observation": data["browser_context"]["final_observation"]} if (data.get("browser_context") or {}).get("final_observation") else {}),
        **({"icims_review": data["browser_context"]["icims_review"]} if (data.get("browser_context") or {}).get("icims_review") else {}),
        **({"lever_review": data["browser_context"]["lever_review"]} if (data.get("browser_context") or {}).get("lever_review") else {}),
    }


def plan_digest_for_payload(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


@dataclass
class ApplicationPlanBuilder:
    store: Any

    def build(
        self,
        workflow: WorkflowState,
        *,
        apply_url: str,
        resume_artifact_id: str,
        profile: Any = None,
        browser_context: dict[str, Any] | None = None,
        ats: str = "",
        dry_run: bool = True,
        require_resume_binding: bool = False,
    ) -> ApplicationPlan:
        artifact = self._artifact(resume_artifact_id)
        if artifact is None:
            raise ApplicationPlanError(f"unknown resume artifact: {resume_artifact_id}")
        if str(artifact.get("kind") or "") != "resume_pdf":
            raise ApplicationPlanError("an approved resume PDF is required; review-only drafts cannot be applied")
        if str(artifact.get("workflow_id") or "") != workflow.workflow_id:
            raise ApplicationPlanError("resume artifact belongs to a different workflow")
        if require_resume_binding:
            from src.workflow.resume_provenance import verify_resume_binding

            valid, reason = verify_resume_binding(self.store, workflow, artifact)
            if not valid:
                raise ApplicationPlanError(reason)
        resume_digest = str(artifact.get("digest") or "")
        if not resume_digest:
            raise ApplicationPlanError("resume artifact has no digest")

        # Previous option-set revisions are retained for the audit/history,
        # not executable questions in the newest immutable review plan.
        questions = [q for q in self._questions(workflow.workflow_id)
                      if str(q.get('status') or '') != 'superseded']
        from src.workflow.answer_learning import experience_resolution_provenance
        learned_provenance=experience_resolution_provenance(self.store,workflow.workflow_id)
        # G4 session 2 (Lever live): every walk re-captures the SAME question
        # under a fresh field_id, so an already-answered question (with its
        # committed human_application_answers row) can re-enter the plan as
        # NEEDS_INPUT. Re-link: a needs row whose question TEXT + control
        # matches an earlier RESOLVED row inherits that answer — the plan
        # reflects what the operator actually approved, not a re-ask.
        # S8-B04/P1-4: the re-link key includes the observed page context, so
        # an identical question that is still unanswered on ANOTHER page is
        # never silently resolved from this page's answer.
        def _page_ctx(row: dict[str, Any]) -> str:
            return " ".join(str(row.get("page_context") or "").lower().split())

        _resolved_by_text: dict[tuple[str, str, str], dict[str, Any]] = {}
        for q in questions:
            if str(q.get("status") or "") == "resolved" and q.get("question"):
                _resolved_by_text[(str(q.get("question")), str(q.get("control") or ""), _page_ctx(q))] = q
        for q in questions:
            if str(q.get("status") or "") != "resolved" and int(q.get("required") or 0) == 1:
                prior = _resolved_by_text.get((str(q.get("question") or ""), str(q.get("control") or ""), _page_ctx(q)))
                if prior is not None:
                    q.update({
                        "status": "resolved",
                        "resolution_status": "RESOLVED",
                        "answer_value_json": prior.get("answer_value_json") or "",
                        "answer_source": prior.get("answer_source") or "user_response",
                        "options_json": prior.get("options_json") or q.get("options_json") or "[]",
                    })
        unresolved_required = [q for q in questions if q.get("status") != "resolved" and int(q.get("required") or 0) == 1]
        prepared_fields: list[PlannedField] = []
        answers: list[ApplicationAnswer] = []
        optional_skipped: list[str] = []
        for row in questions:
            if row.get("status") == "resolved":
                value = answer_from_row(row)
                if isinstance(value, dict) and value.get("protected") is True:
                    if profile is not None and row.get("canonical_key"):
                        from src.agents.answer_resolver import _profile_value

                        value, _source = _profile_value(profile, str(row.get("canonical_key") or ""))
                    else:
                        value = None
                    if value in (None, "") and row.get("answer_source") == "vault":
                        from src.agents.answer_vault import vault_answers_for
                        from src.agents.answer_resolver import DEMOGRAPHIC_KEYS
                        from src.workflow.domain import application_country_code

                        key = str(row.get("canonical_key") or "")
                        if key in DEMOGRAPHIC_KEYS:
                            candidate = vault_answers_for(
                                self.store, profile_id=str(getattr(profile, "profile_id", "") or ""),
                                country_code=application_country_code(workflow),
                            ).get(key)
                            offered = json.loads(row.get("options_json") or "[]")
                            if candidate and candidate in offered:
                                value = candidate
                    if isinstance(value, dict) and value.get("protected") is True:
                        value = None
                    if value in (None, "", []):
                        if int(row.get("required") or 0) == 1:
                            unresolved_required.append({
                                **row,
                                "status": "needs_input",
                                "resolution_status": "NEEDS_INPUT",
                                "reason": "protected answer requires explicit confirmation",
                            })
                        continue
                if isinstance(value, dict):
                    # AnswerResolver may store structured profile values. Only
                    # approved scalar choices are executable browser answers.
                    value = next((value[key] for key in ("value", "label", "answer", "text", "name") if value.get(key) not in (None, "")), None)
                    if isinstance(value, (dict, list)):
                        value = None
                    if value is None:
                        if int(row.get("required") or 0):
                            unresolved_required.append({**row, "status": "needs_input", "reason": "answer requires a specific option"})
                        continue
                # W6 (C4): the resolution strategy rides in answer_source
                # (vault|exact|containment|llm_batch|profile|user_response) so
                # the plan records HOW each answer was obtained.
                source_decision={}
                if learned_provenance.get(row['question_id'],{}).get('source_decision') and str(row.get('canonical_key') or '').startswith('years_'):
                    with self.store._read() as conn:
                        human=conn.execute('SELECT answer_id FROM human_application_answers WHERE question_id=? ORDER BY created_at DESC LIMIT 1',(row['question_id'],)).fetchone()
                    if human:
                        from src.workflow.passport import answer_revision_ref
                        source_decision=answer_revision_ref(self.store,human[0]).model_dump(mode='json')
                prepared_fields.append(PlannedField(
                    question_id=row["question_id"], field_id=row.get("browser_field_id") or "",
                    label=row.get("question") or "", canonical_key=row.get("canonical_key") or "",
                    answer=value, source=row.get("answer_source") or "", control=row.get("control") or "",
                    required=bool(row.get("required")), validation_state=row.get("resolution_status") or "",
                    strategy=str(row.get("answer_source") or ""),
                    fact_references=learned_provenance.get(row['question_id'],{}).get('fact_references',[]),
                    source_decision=source_decision,
                ))
                answers.append(ApplicationAnswer(question=row.get("canonical_key") or row.get("question") or "", answer=str(value), source=row.get("answer_source") or "profile"))
            elif not int(row.get("required") or 0):
                optional_skipped.append(row.get("question") or row["question_id"])
        try:
            binding = json.loads(artifact.get('metadata_json') or '{}').get('resume_binding') or {}
        except (ValueError, AttributeError):
            binding = {}
        if not isinstance(binding, dict) or binding.get('status') != 'bound':
            binding = {}
        uploaded = [UploadedDocument(
            field_id=str((browser_context or {}).get("resume_field_id") or ""),
            label=str((browser_context or {}).get("resume_field_label") or "Resume"),
            artifact_id=resume_artifact_id,
            digest=resume_digest,
            ref=str(artifact.get("ref") or ""),
            kind=str(artifact.get("kind") or "resume_pdf"),
            resume_version_id=str(binding.get('resume_version_id') or ''),
            tailored_digest=str(binding.get('tailored_digest') or ''),
            approval_id=str(binding.get('approval_id') or ''),
        )]
        plan_version = self._next_version(workflow.workflow_id)
        plan_id = _det_id("plan", workflow.workflow_id, workflow.job_revision_id, resume_digest, str(plan_version))
        plan = ApplicationPlan(
            plan_id=plan_id,
            workflow_id=workflow.workflow_id,
            application_case_id=workflow.application_case_id,
            job_id=workflow.job_id,
            job_revision_id=workflow.job_revision_id,
            apply_url=apply_url,
            ats=ats,
            resume_digest=resume_digest,
            answer_revision=workflow.candidate_profile_version,
            target_country=workflow.target_country.value,
            execution_mode=workflow.execution_mode.value,
            answers=answers,
            dry_run=dry_run,
            plan_version=plan_version,
            resume_artifact_id=resume_artifact_id,
            resume_artifact_digest=resume_digest,
            browser_context=dict(browser_context or {}),
            prepared_fields=prepared_fields,
            uploaded_documents=uploaded,
            unresolved_questions=[dict(q) for q in unresolved_required],
            optional_fields_skipped=optional_skipped,
        )
        digest = plan_digest_for_payload(canonical_plan_payload(plan))
        plan = plan.model_copy(update={"plan_digest": digest})
        self.persist(plan)
        return plan

    def persist(self, plan: ApplicationPlan) -> None:
        now = utc_now()
        with self.store.transaction() as conn:
            previous = conn.execute(
                "SELECT plan_id FROM application_plans WHERE workflow_id = ? AND superseded_by = '' ORDER BY plan_version DESC, created_at DESC LIMIT 1",
                (plan.workflow_id,),
            ).fetchone()
            if previous is not None and previous["plan_id"] != plan.plan_id:
                conn.execute("UPDATE approvals SET status='SUPERSEDED',updated_at=? WHERE workflow_id=? AND approval_type='APPLICATION_SUBMIT' AND status IN ('PENDING','HELD','APPROVED')",(now,plan.workflow_id))
                conn.execute("UPDATE execution_grants SET revoked_at=?,revoked_reason='application plan superseded' WHERE workflow_id=? AND used_at='' AND revoked_at='' AND approval_id IN (SELECT approval_id FROM approvals WHERE workflow_id=? AND approval_type='APPLICATION_SUBMIT' AND status='SUPERSEDED')",(now,plan.workflow_id,plan.workflow_id))
                conn.execute("UPDATE application_plans SET superseded_by = ? WHERE plan_id = ?", (plan.plan_id, previous["plan_id"]))
            conn.execute(
                """
                INSERT OR REPLACE INTO application_plans
                (plan_id, workflow_id, application_case_id, job_id, job_revision_id, apply_url, ats,
                 resume_digest, answer_revision, target_country, dry_run, plan_digest, payload_json,
                 created_at, plan_version, resume_artifact_digest, superseded_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    plan.plan_id, plan.workflow_id, plan.application_case_id, plan.job_id,
                    plan.job_revision_id, plan.apply_url, plan.ats, plan.resume_digest,
                    int(plan.answer_revision), plan.target_country, 1 if plan.dry_run else 0,
                    plan.plan_digest, plan.model_dump_json(), plan.created_at or now,
                    int(plan.plan_version), plan.resume_artifact_digest,
                ),
            )
        try:
            self.store.record_workflow_events(plan.workflow_id, [{"event_type": "application_plan_built", "plan_id": plan.plan_id, "plan_version": plan.plan_version, "plan_digest": plan.plan_digest}])
        except Exception:  # noqa: BLE001
            pass

    def get_plan(self, plan_id: str) -> ApplicationPlan | None:
        with self.store._read() as conn:
            row = conn.execute("SELECT payload_json FROM application_plans WHERE plan_id = ?", (plan_id,)).fetchone()
        if row is None:
            return None
        return ApplicationPlan.model_validate_json(row["payload_json"])

    def latest_plan(self, workflow_id: str) -> ApplicationPlan | None:
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT payload_json FROM application_plans WHERE workflow_id = ? ORDER BY plan_version DESC, created_at DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
        if row is None:
            return None
        return ApplicationPlan.model_validate_json(row["payload_json"])

    def final_review(self, plan: ApplicationPlan, *, company: str = "", role: str = "") -> FinalReviewRepresentation:
        questions = [FinalReviewQuestion(
            label=f.label, canonical_key=f.canonical_key, value=f.answer,
            source=f.source, status=f.validation_state or "RESOLVED", required=f.required,
        ) for f in plan.prepared_fields]
        resume = ""
        if plan.uploaded_documents:
            resume = plan.uploaded_documents[0].ref.split("\\")[-1].split("/")[-1]
        return FinalReviewRepresentation(
            workflow_id=plan.workflow_id,
            job_id=plan.job_id,
            company=company,
            role=role,
            application_url=plan.apply_url,
            resume=resume,
            resume_digest=plan.resume_digest,
            questions=questions,
            unresolved_count=len(plan.unresolved_questions),
            plan_id=plan.plan_id,
            plan_version=plan.plan_version,
            plan_digest=plan.plan_digest,
            submission_ready=not plan.unresolved_questions,
        )

    def _artifact(self, artifact_id: str) -> dict[str, Any] | None:
        with self.store._read() as conn:
            row = conn.execute("SELECT * FROM artifact_manifest WHERE artifact_id = ?", (artifact_id,)).fetchone()
        return dict(row) if row else None

    def _questions(self, workflow_id: str) -> list[dict[str, Any]]:
        with self.store._read() as conn:
            rows = conn.execute("SELECT * FROM application_questions WHERE workflow_id = ? ORDER BY created_at, question_id", (workflow_id,)).fetchall()
        return [dict(row) for row in rows]

    def _next_version(self, workflow_id: str) -> int:
        with self.store._read() as conn:
            row = conn.execute("SELECT MAX(plan_version) AS v FROM application_plans WHERE workflow_id = ?", (workflow_id,)).fetchone()
        return int(row["v"] or 0) + 1


def bind_submit_approval_context(plan: ApplicationPlan) -> dict[str, Any]:
    return {
        "artifact_digest": plan.plan_digest,
        "artifact_refs": [plan.plan_id],
        "extra": {"plan_id": plan.plan_id, "plan_version": plan.plan_version, "plan_digest": plan.plan_digest, "resume_digest": plan.resume_digest},
    }


__all__ = [
    "ApplicationPlanBuilder",
    "FinalReviewQuestion",
    "FinalReviewRepresentation",
    "PlannedField",
    "UploadedDocument",
    "bind_submit_approval_context",
    "canonical_plan_payload",
    "plan_digest_for_payload",
]
