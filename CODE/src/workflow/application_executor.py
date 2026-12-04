"""Authorized, scoped browser application execution (Phase 12).

The executor never decides to apply. It executes an immutable, authorized
:class:`ApplicationPlan` that binds:

- the case/job/job-revision,
- the **exact approved resume digest**,
- the **approved candidate-answer revision**, and
- an explicit execution grant issued by the durable approval service.

Hard rules (``target.md`` section 12):

- No approval, wrong case/URL, wrong resume digest, or an unapproved answer
  blocks the executor *before* any browser action.
- Read/fill/upload/submit are scope-distinguished; the final submit re-reads the
  grant and answer revision immediately before clicking.
- Unknown/changed questions, CAPTCHA and login barriers require human input; the
  executor never fabricates an answer.
- A submit timeout/unknown outcome enters ``RECONCILING`` and is never retried
  blindly; ``application_submissions`` is unique per plan.
- Live submit is **disabled by default**; the default mode is dry-run.

The browser itself is an injected runner (``BrowserRunner``). The default
subprocess runner drives ``src/document-processor/application-executor.mjs``.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from pydantic import BaseModel, ConfigDict, Field

from src.workflow.domain import (
    ApprovalRequest,
    ApprovalStatus,
    ApprovalType,
    ApplicationResult,
    ExecutionGrant,
    WorkflowState,
    utc_now,
)
from src.workflow.policy import APPLICATION_GRANT_ACTIONS, PolicyEngine
from src.paths import PROJECT_ROOT

EXECUTOR_VERSION = "application-executor/v1"
from src.paths import BROWSER_ROOT
DEFAULT_SCRIPT = BROWSER_ROOT / "application-executor.mjs"

EFFECT_READ = "read"
EFFECT_FILL = "fill"
EFFECT_UPLOAD = "upload"
EFFECT_SUBMIT = "submit"
EFFECT_AUTHORIZE = "authorize"
EFFECTS = (EFFECT_READ, EFFECT_FILL, EFFECT_UPLOAD, EFFECT_SUBMIT, EFFECT_AUTHORIZE)

# Grant actions that can authorize an application submission (the shared resume
# gate issues ``approve_resume``; an explicit application gate issues ``apply``).
APPLY_GRANT_ACTIONS = APPLICATION_GRANT_ACTIONS

STATUS_DRY_RUN = "DRY_RUN"
STATUS_VERIFIED = "VERIFIED"
STATUS_RECONCILING = "RECONCILING"
STATUS_NEEDS_INPUT = "NEEDS_INPUT"
STATUS_BLOCKED = "BLOCKED"
STATUS_FAILED = "FAILED"

# Statuses that mean "an application may have been submitted; do not retry".
SUBMITTED_STATUSES = frozenset({"submitted", "reconciling", "confirmed"})


class ApplicationPlanError(RuntimeError):
    """Raised when a plan cannot be built or executed safely."""


class ApplicationAuthorizationError(RuntimeError):
    """Raised when an authorization decision denies an application action."""


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class ApplicationAnswer(_FrozenModel):
    question: str
    answer: str
    source: str = "profile"
    evidence_ids: list[str] = Field(default_factory=list)


class ApplicationQuestion(_FrozenModel):
    question: str
    kind: str = "unknown"
    required: bool = True


class ApplicationPlan(_FrozenModel):
    plan_id: str
    workflow_id: str
    application_case_id: str = ""
    job_id: str = ""
    job_revision_id: str = ""
    apply_url: str
    ats: str = ""
    resume_digest: str
    answer_revision: int = 1
    target_country: str = "US"
    execution_mode: str = "AUTONOMOUS"
    answers: list[ApplicationAnswer] = Field(default_factory=list)
    dry_run: bool = True
    plan_digest: str = ""
    plan_version: int = 1
    resume_artifact_id: str = ""
    resume_artifact_digest: str = ""
    browser_context: dict[str, Any] = Field(default_factory=dict)
    prepared_fields: list[Any] = Field(default_factory=list)
    uploaded_documents: list[Any] = Field(default_factory=list)
    unresolved_questions: list[dict[str, Any]] = Field(default_factory=list)
    optional_fields_skipped: list[str] = Field(default_factory=list)
    executor_version: str = EXECUTOR_VERSION
    created_at: str = Field(default_factory=utc_now)


class ApplicationReceipt(_FrozenModel):
    receipt_id: str
    plan_id: str
    workflow_id: str = ""
    action: str = "apply_application"
    status: str = ""
    confirmation_ref: str = ""
    observed_url: str = ""
    screenshot_ref: str = ""
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)


@dataclass(frozen=True)
class AuthorizationDecision:
    allowed: bool
    reason: str
    grant_id: str = ""
    approval_id: str = ""
    requires_human_input: bool = False


def submit_authority_valid(conn: Any, plan: ApplicationPlan, decision: AuthorizationDecision) -> bool:
    """Read current shared-store authority inside the caller's transaction."""
    intent = conn.execute("SELECT * FROM application_effect_intents WHERE plan_id=?", (plan.plan_id,)).fetchone()
    marker = conn.execute("SELECT status,receipt_id FROM application_submissions WHERE plan_id=?",
                          (plan.plan_id,)).fetchone()
    approval = conn.execute("SELECT status,request_revision,superseded_at FROM approvals WHERE approval_id=?",
                            (decision.approval_id,)).fetchone()
    grant = conn.execute("SELECT used_at,revoked_at FROM execution_grants WHERE grant_id=?",
                         (decision.grant_id,)).fetchone()
    current_plan = conn.execute("SELECT plan_version,plan_digest,superseded_by FROM application_plans WHERE plan_id=?",
                                (plan.plan_id,)).fetchone()
    latest_plan = conn.execute("SELECT plan_id FROM application_plans WHERE workflow_id=? AND superseded_by='' "
                               "ORDER BY plan_version DESC,created_at DESC LIMIT 1", (plan.workflow_id,)).fetchone()
    return bool(
        intent and marker and approval and grant and current_plan and latest_plan and
        current_plan["plan_version"] == plan.plan_version and
        current_plan["plan_digest"] == plan.plan_digest and not current_plan["superseded_by"] and
        latest_plan["plan_id"] == plan.plan_id and
        intent["status"] == "prepared" and intent["effect"] == EFFECT_SUBMIT and
        intent["plan_version"] == plan.plan_version and intent["plan_digest"] == plan.plan_digest and
        intent["approval_id"] == decision.approval_id and intent["grant_id"] == decision.grant_id and
        marker["status"] == "reconciling" and not marker["receipt_id"] and
        approval["status"] == "APPROVED" and approval["request_revision"] == intent["approval_revision"] and
        not approval["superseded_at"] and not grant["used_at"] and not grant["revoked_at"]
    )


@dataclass(frozen=True)
class ApplicationExecutionResult:
    status: str
    plan_id: str
    receipt_id: str = ""
    confirmation_ref: str = ""
    #: W12 (T8): the page's own confirmation words (read-only, ≤300 chars).
    confirmation_text: str = ""
    reason: str = ""
    effects: tuple[str, ...] = ()
    browser_called: bool = False


class BrowserRunner(Protocol):
    def run(self, plan: dict[str, Any], *, submit: bool) -> dict[str, Any]:
        ...


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _canonical_digest(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _plan_payload(plan: ApplicationPlan) -> dict[str, Any]:
    uploads = list(plan.uploaded_documents or [])
    resume = next((item for item in uploads if str((item.get("kind") if isinstance(item, dict) else getattr(item, "kind", "")) or "").lower() == "resume_pdf"), None)
    resume_ref = str((resume.get("ref") if isinstance(resume, dict) else getattr(resume, "ref", "")) or "") if resume is not None else ""
    # G4 session 3 (TRI/Lever live, 2026-10-12): the plan stores the approved
    # PDF as a RELATIVE artifact ref, so the executor's `file_input exists →
    # fs.existsSync(resume_path)` check always failed and the submit walk
    # blocked honestly on 'unavailable for upload'. Resolve the ref through
    # the SAME GCE_BROWSER_UPLOAD_ROOTS allowlist the preparation agent uses
    # (contract-bound: only approved-PDF files under an allowlisted root may
    # ever be attached; a file outside the roots or missing → absolute path
    # stays as-is/no path and the executor keeps its honest block).
    import os as _os

    if resume_ref and not _os.path.isabs(resume_ref):
        roots_raw = str(_os.environ.get("GCE_BROWSER_UPLOAD_ROOTS", "") or "")
        rel = resume_ref.replace("\\", "/").lstrip("/")
        basename = rel.split("/")[-1]
        for root in [r.strip() for r in roots_raw.split(";") if r.strip()]:
            # The rendered PDFs live under the root's data/ (or data/artifacts)
            # subtree; refs have historically carried '\', 'artifacts\', or
            # bare basenames — try the exact relative path first, then the
            # known layouts. Contract stays bound: the file must exist under
            # an allowlisted root, else the executor keeps its honest block.
            candidates = [_os.path.join(root, rel), _os.path.join(root, basename)]
            for prefix in ("data", _os.path.join("data", "artifacts"), "artifacts"):
                candidates.append(_os.path.join(root, prefix, basename))
                candidates.append(_os.path.join(root, prefix, rel))
            for candidate in candidates:
                if _os.path.isfile(candidate):
                    resume_ref = candidate
                    break
            if _os.path.isfile(resume_ref):
                break
    return {
        "apply_url": plan.apply_url,
        "ats": plan.ats,
        "resume_digest": plan.resume_digest,
        "answer_revision": plan.answer_revision,
        "target_country": plan.target_country,
        "answers": [{"question": a.question, "answer": a.answer} for a in plan.answers],
        "prepared_fields": [field.model_dump(mode="json") if hasattr(field, "model_dump") else field for field in plan.prepared_fields],
        "resume_path": resume_ref,
    }


def build_application_plan(
    workflow: WorkflowState,
    *,
    apply_url: str,
    resume_digest: str,
    profile: Any = None,
    answers: dict[str, str] | None = None,
    answer_revision: int | None = None,
    ats: str = "",
    dry_run: bool = True,
) -> ApplicationPlan:
    """Build an immutable plan; unapproved/unknown answers are never invented."""
    if not str(apply_url or "").strip():
        raise ApplicationPlanError("apply_url is required")
    from src.etl.jd_extraction import is_safe_public_url

    if not is_safe_public_url(apply_url):
        raise ApplicationPlanError(f"apply_url is not a safe public http(s) URL: {apply_url}")
    if not str(resume_digest or "").strip():
        raise ApplicationPlanError("resume_digest is required")

    approved_answers = dict(getattr(profile, "approved_application_answers", {}) or {}) if profile is not None else {}
    selected = dict(answers or approved_answers)
    revision = int(answer_revision if answer_revision is not None else getattr(profile, "profile_version", 1) or 1)

    plan_answers: list[ApplicationAnswer] = []
    for question, answer in selected.items():
        if profile is not None and str(approved_answers.get(question, "")) != str(answer):
            raise ApplicationPlanError(f"answer for {question!r} is not in the approved profile answers")
        plan_answers.append(ApplicationAnswer(question=str(question), answer=str(answer)))

    plan_id = _det_id("plan", workflow.workflow_id, workflow.job_revision_id, resume_digest, str(revision))
    digest = _canonical_digest(
        {
            "apply_url": apply_url,
            "resume_digest": resume_digest,
            "answer_revision": revision,
            "answers": sorted((a.question, a.answer) for a in plan_answers),
            "target_country": workflow.target_country.value,
        }
    )
    return ApplicationPlan(
        plan_id=plan_id,
        workflow_id=workflow.workflow_id,
        application_case_id=workflow.application_case_id,
        job_id=workflow.job_id,
        job_revision_id=workflow.job_revision_id,
        apply_url=apply_url,
        ats=ats,
        resume_digest=resume_digest,
        answer_revision=revision,
        target_country=workflow.target_country.value,
        execution_mode=workflow.execution_mode.value,
        answers=plan_answers,
        dry_run=dry_run,
        plan_digest=digest,
    )


# ---------------------------------------------------------------------------
# Subprocess browser runner (live submit disabled unless explicitly enabled)
# ---------------------------------------------------------------------------


class SubprocessBrowserRunner:
    """Run ``application-executor.mjs`` once; parse a single JSON line."""

    def __init__(
        self,
        script_path: str | Path | None = None,
        *,
        timeout: float = 120.0,
        allow_live: bool = False,
        node_bin: str = "node",
    ) -> None:
        self.script_path = Path(script_path) if script_path else DEFAULT_SCRIPT
        self.timeout = float(timeout)
        self.allow_live = bool(allow_live)
        self.node_bin = node_bin

    def run(self, plan: dict[str, Any], *, submit: bool) -> dict[str, Any]:
        if submit and not self.allow_live:
            return {"status": "blocked", "reason": "live submit is disabled"}
        if not self.script_path.exists():
            return {"status": "failed", "reason": f"executor script not found: {self.script_path}"}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump(plan, handle)
            plan_path = handle.name
        command = [self.node_bin, str(self.script_path), "--plan", plan_path]
        if submit:
            command.append("--submit")
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001
            return {"status": "uncertain" if submit else "failed", "reason": f"executor subprocess failed: {exc}"}
        finally:
            Path(plan_path).unlink(missing_ok=True)
        raw = (result.stdout or "").strip().splitlines()
        if not raw:
            return {"status": "uncertain" if submit else "failed", "reason": (result.stderr or "no executor output").strip()[:300]}
        try:
            return json.loads(raw[-1])
        except json.JSONDecodeError:
            return {"status": "uncertain" if submit else "failed", "reason": "invalid executor output"}


# ---------------------------------------------------------------------------
# Executor
# ---------------------------------------------------------------------------


class ApplicationExecutor:
    """Authorize and (dry-run by default) execute an application plan."""

    def __init__(
        self,
        *,
        store: Any = None,
        approval_service: Any = None,
        profile: Any = None,
        browser: BrowserRunner | None = None,
        policy: PolicyEngine | None = None,
        dry_run: bool = True,
        live_enabled: bool = False,
        executor_version: str = EXECUTOR_VERSION,
    ) -> None:
        self.store = store
        self.approval_service = approval_service
        self.profile = profile
        self.browser = browser
        self.policy = policy if policy is not None else PolicyEngine()
        self.dry_run = bool(dry_run)
        self.live_enabled = bool(live_enabled)
        self.executor_version = executor_version

    # --- authorization ------------------------------------------------------

    def authorize(
        self,
        plan: ApplicationPlan,
        *,
        approval_service: Any = None,
        profile: Any = None,
        approval_id: str = "",
        retire_changed: bool = False,
    ) -> AuthorizationDecision:
        service = approval_service or self.approval_service
        profile = profile if profile is not None else self.profile
        if service is None:
            return AuthorizationDecision(False, "no approval service configured")

        approval = self._select_approval(service, plan, approval_id)
        if approval is None:
            return AuthorizationDecision(False, "no matching application approval for this case/job")
        if approval.workflow_id != plan.workflow_id:
            return AuthorizationDecision(False, "approval belongs to a different workflow", approval_id=approval.approval_id)
        if plan.job_id and approval.job_id and approval.job_id != plan.job_id:
            return AuthorizationDecision(False, "approval belongs to a different job", approval_id=approval.approval_id)
        if plan.application_case_id and approval.application_case_id and approval.application_case_id != plan.application_case_id:
            return AuthorizationDecision(False, "approval belongs to a different case", approval_id=approval.approval_id)
        if approval.status is not ApprovalStatus.APPROVED:
            return AuthorizationDecision(
                False,
                f"approval is {approval.status.value}; an approved application is required",
                approval_id=approval.approval_id,
            )
        approval_kind = str(getattr(approval.approval_type, "value", approval.approval_type))
        if approval_kind not in {"APPLICATION","APPLICATION_SUBMIT"}:
            return AuthorizationDecision(False,"approval is not an application gate",approval_id=approval.approval_id)
        if approval_kind == "APPLICATION_SUBMIT":
            from src.workflow.approval_readiness import readiness
            from src.workflow.application_plan_builder import canonical_plan_payload, plan_digest_for_payload

            if plan_digest_for_payload(canonical_plan_payload(plan)) != plan.plan_digest:
                return AuthorizationDecision(False, "Plan digest differs from its current payload.", approval_id=approval.approval_id)
            check=readiness(self.store,service.get_row(approval.approval_id) or {},retire_changed=retire_changed)
            if not check["ready"]:return AuthorizationDecision(False,"; ".join(check["blockers"]),approval_id=approval.approval_id)
        allowed_approval_digests = {plan.resume_digest}
        if plan.plan_digest:
            allowed_approval_digests.add(plan.plan_digest)
        if approval_kind == "APPLICATION_SUBMIT" and plan.plan_digest:
            allowed_approval_digests = {plan.plan_digest}
        if not approval.context.artifact_digest or approval.context.artifact_digest not in allowed_approval_digests:
            return AuthorizationDecision(
                False,
                "approval is not bound to the exact application plan/resume digest",
                approval_id=approval.approval_id,
            )

        grant = self._select_grant(service, plan, approval.approval_id)
        if grant is None:
            return AuthorizationDecision(False, "no unused execution grant for this resume digest/URL", approval_id=approval.approval_id)

        answer_decision = self._check_answers(plan, profile)
        if answer_decision is not None:
            return AuthorizationDecision(False, answer_decision, approval_id=approval.approval_id)

        # Deterministic policy is authoritative over the plan.
        policy_result = self.policy.evaluate_application(plan, approval=approval, grant=grant, profile=profile)
        if not policy_result.allowed:
            return AuthorizationDecision(
                False,
                policy_result.reason,
                approval_id=approval.approval_id,
                requires_human_input=policy_result.requires_approval,
            )
        return AuthorizationDecision(True, "authorized by grant", grant_id=grant.grant_id, approval_id=approval.approval_id)

    def _select_approval(self, service: Any, plan: ApplicationPlan, approval_id: str) -> ApprovalRequest | None:
        if approval_id:
            return service.get(approval_id)
        rows = service.list_approvals(workflow_id=plan.workflow_id, status="APPROVED")
        candidates: list[ApprovalRequest] = []
        for row in rows:
            if str(row.get("approval_type")) not in {ApprovalType.APPLICATION.value, "APPLICATION_SUBMIT"}:
                continue
            approval = service.get(str(row["approval_id"]))
            if approval is not None and approval.context.artifact_digest in {plan.plan_digest,plan.resume_digest}:
                if approval.job_id and plan.job_id and approval.job_id!=plan.job_id:continue
                if approval.application_case_id and plan.application_case_id and approval.application_case_id!=plan.application_case_id:continue
                if approval.approval_type is ApprovalType.APPLICATION_SUBMIT and approval.context.artifact_digest!=plan.plan_digest:continue
                candidates.append(approval)
        # Prefer an APPLICATION_SUBMIT/APPLICATION approval, then the newest.
        candidates.sort(key=lambda item: (getattr(item.approval_type, "value", item.approval_type) not in {"APPLICATION_SUBMIT", ApprovalType.APPLICATION.value}, item.created_at, item.approval_id))
        applications = [item for item in candidates if getattr(item.approval_type, "value", item.approval_type) in {"APPLICATION_SUBMIT", ApprovalType.APPLICATION.value}]
        finals=[item for item in applications if item.approval_type is ApprovalType.APPLICATION_SUBMIT and item.context.artifact_digest==plan.plan_digest]
        pool = finals or applications or candidates
        return pool[-1] if pool else None

    def _select_grant(self, service: Any, plan: ApplicationPlan, approval_id: str = "") -> ExecutionGrant | None:
        grants = service.active_grants(plan.workflow_id)
        for grant in grants:
            if approval_id and grant.approval_id != approval_id:continue
            if grant.artifact_digest and grant.artifact_digest not in {plan.resume_digest, plan.plan_digest}:
                continue
            if grant.action and grant.action not in APPLY_GRANT_ACTIONS:
                continue
            if grant.target and not self._target_matches(grant.target, plan):
                continue
            return grant
        return None

    @staticmethod
    def _target_matches(target: str, plan: ApplicationPlan) -> bool:
        value = str(target or "").strip().lower()
        if not value:
            return True
        return (
            plan.apply_url.lower() in value
            or value in plan.apply_url.lower()
            or (plan.job_id and plan.job_id.lower() in value)
            or (plan.plan_digest and plan.plan_digest.lower() in value)
            or (plan.plan_id and plan.plan_id.lower() in value)
        )

    @staticmethod
    def _check_answers(plan: ApplicationPlan, profile: Any) -> str | None:
        if profile is None:
            return None
        if int(plan.answer_revision) != int(getattr(profile, "profile_version", plan.answer_revision)):
            return "candidate-answer revision is stale"
        approved = dict(getattr(profile, "approved_application_answers", {}) or {})
        for answer in plan.answers:
            if str(approved.get(answer.question, "")) == answer.answer:
                continue
            try:
                from src.agents.answer_resolver import _profile_value  # noqa: PLC2701 - shared canonical validation helper

                value, _source = _profile_value(profile, answer.question)
            except Exception:  # noqa: BLE001
                value = None
            if value is not None and str(value) == answer.answer:
                continue
            if str(approved.get(answer.question, "")) != answer.answer:
                return f"answer for {answer.question!r} is not in the approved profile answers"
        return None

    # --- execution ----------------------------------------------------------

    def execute(
        self,
        plan: ApplicationPlan,
        *,
        approval_service: Any = None,
        profile: Any = None,
        submit: bool = False,
        approval_id: str = "",
    ) -> ApplicationExecutionResult:
        self._persist_plan(plan)

        existing = self._existing_submission(plan.plan_id)
        if existing is not None and existing["status"] in SUBMITTED_STATUSES:
            self._record_attempt(plan, EFFECT_SUBMIT, "duplicate_blocked", {"existing": existing["status"]})
            status = STATUS_VERIFIED if existing["status"] == "confirmed" else STATUS_RECONCILING
            return ApplicationExecutionResult(
                status=status,
                plan_id=plan.plan_id,
                receipt_id=existing.get("receipt_id", ""),
                reason="an application submission already exists; reconcile instead of resubmitting",
                browser_called=False,
            )

        from src.agents.ats_flow.icims import ICIMS_HANDOFF, is_icims_plan

        if is_icims_plan(plan):
            return ApplicationExecutionResult(status=STATUS_BLOCKED, plan_id=plan.plan_id, reason=ICIMS_HANDOFF)

        from src.agents.ats_flow.lever import LEVER_HANDOFF, is_lever_plan, valid_lever_review

        lever = is_lever_plan(plan)
        if lever:
            if not valid_lever_review(plan):
                return ApplicationExecutionResult(
                    status=STATUS_BLOCKED, plan_id=plan.plan_id,
                    reason="Lever requires a fresh dedicated review of the exact hosted application. Prepare it again",
                )
            if submit:
                return ApplicationExecutionResult(
                    status=STATUS_BLOCKED, plan_id=plan.plan_id,
                    reason=LEVER_HANDOFF,
                )

        from src.agents.ats_flow.ashby import ASHBY_HANDOFF, is_ashby_plan, valid_ashby_review

        ashby = is_ashby_plan(plan)
        if ashby:
            if not valid_ashby_review(plan):
                return ApplicationExecutionResult(
                    status=STATUS_BLOCKED, plan_id=plan.plan_id,
                    reason="Ashby requires a fresh dedicated review of the exact hosted application. Prepare it again",
                )
            if submit:
                return ApplicationExecutionResult(
                    status=STATUS_BLOCKED, plan_id=plan.plan_id,
                    reason=ASHBY_HANDOFF,
                )

        material_artifact = None
        if plan.resume_artifact_id and self.store is not None:
            from src.workflow.resume_provenance import verify_resume_binding

            material_artifact = next((
                row for row in self.store.list_artifacts(plan.workflow_id)
                if row["artifact_id"] == plan.resume_artifact_id and row["digest"] == plan.resume_digest
            ), None)
            workflow = (self.store.load_graph_state(plan.workflow_id) or {}).get("workflow")
            valid, reason = (
                verify_resume_binding(self.store, workflow, material_artifact, retire_changed=True)
                if workflow is not None else (False, "The workflow for the reviewed resume is unavailable.")
            )
            if not valid:
                self._record_attempt(plan, EFFECT_AUTHORIZE, "blocked", {"reason": reason})
                return ApplicationExecutionResult(status=STATUS_BLOCKED, plan_id=plan.plan_id, reason=reason, browser_called=False)

        decision = self.authorize(plan, approval_service=approval_service, profile=profile, approval_id=approval_id,
                                  retire_changed=True)
        if not decision.allowed:
            status = STATUS_NEEDS_INPUT if decision.requires_human_input else STATUS_BLOCKED
            self._record_attempt(plan, EFFECT_AUTHORIZE, "blocked", {"reason": decision.reason})
            return ApplicationExecutionResult(status=status, plan_id=plan.plan_id, reason=decision.reason, browser_called=False)
        self._record_attempt(plan, EFFECT_AUTHORIZE, "allowed", {"grant_id": decision.grant_id})

        live_submit = bool(submit and self.live_enabled and not self.dry_run)

        # Revalidate immediately before any browser action / final submit.
        recheck = self.authorize(plan, approval_service=approval_service, profile=profile, approval_id=decision.approval_id,
                                 retire_changed=True)
        if not recheck.allowed:
            self._record_attempt(plan, EFFECT_AUTHORIZE, "blocked", {"reason": recheck.reason})
            return ApplicationExecutionResult(
                status=STATUS_BLOCKED, plan_id=plan.plan_id, reason=f"revalidation failed: {recheck.reason}", browser_called=False
            )

        if lever:
            return ApplicationExecutionResult(
                status=STATUS_DRY_RUN, plan_id=plan.plan_id,
                reason=LEVER_HANDOFF,
            )

        service=approval_service or self.approval_service
        selected=service.get(decision.approval_id) if service else None
        if live_submit:
            # Legacy APPLICATION remains a supported durable type/action, but a
            # read/fill grant cannot stand in for a current final-plan decision.
            from src.workflow.approval_readiness import context,readiness
            row=service.get_row(decision.approval_id) or {}
            extra=context(row).get('extra') or {}
            if not selected or extra.get('plan_id')!=plan.plan_id or selected.context.artifact_digest!=plan.plan_digest:
                return ApplicationExecutionResult(status=STATUS_BLOCKED,plan_id=plan.plan_id,reason='Live submission requires a current final-plan-bound approval; legacy read/fill grants are insufficient',browser_called=False)
            check=readiness(self.store,row,retire_changed=True)
            if not check['ready']:return ApplicationExecutionResult(status=STATUS_BLOCKED,plan_id=plan.plan_id,reason='; '.join(check['blockers']),browser_called=False)
        effective_profile = profile if profile is not None else self.profile
        if live_submit and effective_profile is None:
            self._record_attempt(plan, EFFECT_AUTHORIZE, "blocked", {"reason": "live submit requires a candidate profile"})
            return ApplicationExecutionResult(
                status=STATUS_BLOCKED, plan_id=plan.plan_id, reason="live submit requires a candidate profile", browser_called=False
            )
        service=approval_service or self.approval_service
        selected=service.get(decision.approval_id) if service else None
        claim_id=''
        if selected and (selected.approval_type is ApprovalType.APPLICATION_SUBMIT or live_submit) and self.store is not None:
            # Stable claim survives concurrent entry points and process death. It is
            # an internal execution record, never a submission/receipt assertion.
            claim_id=_det_id('s5exec',plan.plan_id,selected.approval_id,'submit' if live_submit else 'dry_run')
            with self.store.transaction() as conn:
                claim=conn.execute("INSERT OR IGNORE INTO application_attempts (attempt_id,plan_id,workflow_id,effect,status,detail_json,created_at) VALUES (?,?,?,?,?,?,?)",(claim_id,plan.plan_id,plan.workflow_id,EFFECT_AUTHORIZE,'claimed','{}',utc_now()))
                if claim.rowcount!=1:
                    claim=conn.execute("UPDATE application_attempts SET status='claimed' WHERE attempt_id=? AND status='released_no_effect'",(claim_id,))
            if claim.rowcount!=1:
                return ApplicationExecutionResult(status=STATUS_BLOCKED,plan_id=plan.plan_id,reason='This approval execution is already claimed; inspect its recorded outcome, do not retry automatically',browser_called=False)
        if live_submit:
            # The existing SQLite transaction is the actuation authority.
            # durable intent is committed before the browser can receive a
            # submit command; a crash after this point requires reconciliation.
            if not self._claim_submit_intent(plan, recheck):
                return ApplicationExecutionResult(
                    status=STATUS_BLOCKED, plan_id=plan.plan_id,
                    reason="Submit intent is missing, repeated, or its plan/approval/grant revision is stale; reconcile or review again",
                    browser_called=False,
                )
        runner = self._runner()
        if live_submit and not self._intent_dispatch_ready(plan, recheck):
            import sys; print('DEBUG A: intent_dispatch_ready False', file=sys.stderr)
            return ApplicationExecutionResult(status=STATUS_BLOCKED, plan_id=plan.plan_id,
                                              reason="Submit authority or reconciliation changed before browser admission",
                                              browser_called=False)
        try:
            payload = _plan_payload(plan)
            if live_submit:
                payload["_submit_authority"] = {
                    "db_path": str(self.store.db_path),
                    "plan_id": plan.plan_id,
                    "workflow_id": plan.workflow_id,
                    "plan_version": plan.plan_version,
                    "plan_digest": plan.plan_digest,
                    "approval_id": recheck.approval_id,
                    "grant_id": recheck.grant_id,
                    "intent_id": _det_id("intent", plan.plan_id, recheck.approval_id, recheck.grant_id),
                }
            if material_artifact:
                payload["resume_path"] = str(Path(material_artifact["ref"]).resolve())
            raw = runner.run(payload, submit=live_submit)
        except Exception as exc:  # noqa: BLE001
            # W15 RECONCILING drill: the runner died mid-attempt.
            # mode the outcome is genuinely unknown (the click may already
            # have happened), so the crash lands on the provisional
            # reconciling marker with its own receipt — a retry then
            # reconciles from the store and never re-drives the browser.
            # Dry-run/read attempts are simply FAILED.
            if live_submit:
                receipt = self._record_receipt(plan, action="submit_application", status="reconciling", raw={"reason": str(exc)})
                self._record_submission(plan, status="reconciling", receipt_id=receipt.receipt_id)
                status = STATUS_RECONCILING
                reason = "submit attempt crashed mid-run; outcome unknown; reconcile before any retry"
                receipt_id = receipt.receipt_id
            else:
                status, reason, receipt_id = STATUS_FAILED, str(exc), ""
            self._record_attempt(plan, EFFECT_SUBMIT if live_submit else EFFECT_READ, "failed", {"error": str(exc)})
            return self._align_submission_result(plan, ApplicationExecutionResult(
                status=status, plan_id=plan.plan_id, reason=reason, receipt_id=receipt_id, browser_called=True)) if live_submit else ApplicationExecutionResult(status=status, plan_id=plan.plan_id, reason=reason, receipt_id=receipt_id, browser_called=True)

        if material_artifact and raw.get("status") == "blocked" and raw.get("code") == "upload_digest_mismatch":
            from src.workflow.resume_provenance import retire_changed_material

            binding = json.loads(material_artifact["metadata_json"])["resume_binding"]
            retire_changed_material(self.store, plan.workflow_id, binding)
        computed = self._interpret(plan, raw, live_submit=live_submit, grant_id=recheck.grant_id)
        if (claim_id and computed.status in {STATUS_FAILED, STATUS_NEEDS_INPUT, STATUS_BLOCKED}
                and str(raw.get('status') or '').lower() in {'failed', 'error', 'needs_input', 'captcha', 'login', 'blocked_question', 'blocked', 'disabled'}
                and 'submit' not in (raw.get('effects') or [])):
            # Existing explicit retry of a proved pre-submit failure stays safe;
            # crashes/unknown/submit-attempted paths never release this claim.
            with self.store.transaction() as conn:
                conn.execute("UPDATE application_attempts SET status='released_no_effect' WHERE attempt_id=? AND status='claimed'",(claim_id,))
                if live_submit:
                    conn.execute("UPDATE application_effect_intents SET status='released_no_effect' "
                                 "WHERE plan_id=? AND grant_id=? AND status='prepared'",
                                 (plan.plan_id, recheck.grant_id))
        return self._align_submission_result(plan, computed) if live_submit else computed

    def _align_submission_result(self, plan: ApplicationPlan, result: ApplicationExecutionResult) -> ApplicationExecutionResult:
        """Report a concurrent terminal reconciliation without replacing it."""
        row = self._existing_submission(plan.plan_id)
        if row is None or row["status"] not in {"confirmed", "failed", "skipped"}:
            return result
        status = STATUS_VERIFIED if row["status"] == "confirmed" else STATUS_FAILED if row["status"] == "failed" else STATUS_BLOCKED
        if result.status == status and result.receipt_id == row.get("receipt_id", ""):
            return result
        return ApplicationExecutionResult(
            status=status, plan_id=plan.plan_id, receipt_id=row.get("receipt_id", ""),
            reason="Submission was reconciled concurrently; inspect its retained receipt",
            effects=result.effects, browser_called=result.browser_called,
        )

    def _claim_submit_intent(self, plan: ApplicationPlan, decision: AuthorizationDecision) -> bool:
        """Atomically validate current authority and record one pre-submit intent."""
        if self.store is None or not (decision.approval_id and decision.grant_id and plan.plan_digest):
            return False
        intent_id = _det_id("intent", plan.plan_id, decision.approval_id, decision.grant_id)
        try:
            with self.store.transaction() as conn:
                current = conn.execute(
                    "SELECT plan_id, plan_version, plan_digest, superseded_by FROM application_plans WHERE plan_id=?",
                    (plan.plan_id,),
                ).fetchone()
                if (current is None or current["superseded_by"] or
                    current["plan_version"] != plan.plan_version or current["plan_digest"] != plan.plan_digest):
                    return False
                latest = conn.execute(
                    "SELECT plan_id FROM application_plans WHERE workflow_id=? AND superseded_by='' "
                    "ORDER BY plan_version DESC, created_at DESC LIMIT 1", (plan.workflow_id,),
                ).fetchone()
                if latest is None or latest["plan_id"] != plan.plan_id:
                    return False
                approval = conn.execute(
                    "SELECT workflow_id, status, approval_type, artifact_digest, request_revision, "
                    "superseded_at FROM approvals WHERE approval_id=?", (decision.approval_id,),
                ).fetchone()
                if (approval is None or approval["workflow_id"] != plan.workflow_id or
                    approval["status"] != "APPROVED" or
                    approval["approval_type"] not in ("APPLICATION", "APPLICATION_SUBMIT") or
                    approval["artifact_digest"] != plan.plan_digest or
                    approval["request_revision"] != plan.plan_version or approval["superseded_at"]):
                    return False
                grant = conn.execute(
                    "SELECT approval_id, workflow_id, artifact_digest, used_at, revoked_at "
                    "FROM execution_grants WHERE grant_id=?", (decision.grant_id,),
                ).fetchone()
                if (grant is None or grant["approval_id"] != decision.approval_id or
                    grant["workflow_id"] != plan.workflow_id or
                    grant["artifact_digest"] != plan.plan_digest or grant["used_at"] or grant["revoked_at"]):
                    return False
                prior = conn.execute("SELECT * FROM application_effect_intents WHERE plan_id=? OR grant_id=?",
                                     (plan.plan_id, decision.grant_id)).fetchall()
                if prior:
                    if (len(prior) != 1 or prior[0]["status"] != "released_no_effect" or
                        prior[0]["intent_id"] != intent_id or prior[0]["plan_version"] != plan.plan_version or
                        prior[0]["plan_digest"] != plan.plan_digest or
                        prior[0]["approval_revision"] != approval["request_revision"]):
                        return False
                if conn.execute("SELECT 1 FROM application_submissions WHERE workflow_id=? AND status IN "
                                "('submitted','confirmed','reconciling')", (plan.workflow_id,)).fetchone():
                    return False
                if prior:
                    conn.execute("UPDATE application_effect_intents SET status='prepared' WHERE intent_id=? AND status='released_no_effect'",
                                 (intent_id,))
                else:
                    conn.execute(
                        "INSERT INTO application_effect_intents "
                        "(intent_id,plan_id,workflow_id,plan_version,plan_digest,approval_id,approval_revision,grant_id,effect,status,created_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (intent_id, plan.plan_id, plan.workflow_id, plan.plan_version, plan.plan_digest,
                         decision.approval_id, approval["request_revision"], decision.grant_id,
                         EFFECT_SUBMIT, "prepared", utc_now()),
                    )
                # The marker and intent form one durable pre-dispatch fact.
                # A crash here leaves neither or both, never an orphan intent.
                now = utc_now()
                conn.execute(
                    "INSERT INTO application_submissions "
                    "(plan_id,workflow_id,status,receipt_id,created_at,updated_at) "
                    "VALUES (?,?,'reconciling','',?,?) "
                    "ON CONFLICT(plan_id) DO UPDATE SET status='reconciling', receipt_id='', updated_at=excluded.updated_at",
                    (plan.plan_id, plan.workflow_id, now, now),
                )
            return True
        except Exception:
            # A missing migration, locked store, or ambiguous write must never
            # turn into a browser dispatch.
            return False

    def _intent_dispatch_ready(self, plan: ApplicationPlan, decision: AuthorizationDecision) -> bool:
        """Check the journal and current authority at browser admission."""
        if self.store is None:
            return False
        try:
            with self.store.transaction() as conn:
                return submit_authority_valid(conn, plan, decision)
        except Exception:
            return False

    def _interpret(
        self,
        plan: ApplicationPlan,
        raw: dict[str, Any],
        *,
        live_submit: bool,
        grant_id: str,
    ) -> ApplicationExecutionResult:
        status = str(raw.get("status") or "").lower()
        effects = tuple(str(item) for item in (raw.get("effects") or []))
        for effect in effects:
            self._record_attempt(plan, effect, "attempted", {})

        if status in {"needs_input", "captcha", "login", "blocked_question"}:
            if live_submit and "submit" not in effects:
                self._record_proved_no_submit(plan)
            kind = str(raw.get("kind") or ("captcha" if status == "captcha" else "login" if status == "login" else "unknown"))
            question = str(raw.get("question") or raw.get("reason") or "human input required")
            self._record_question(plan, question, kind)
            self._record_attempt(plan, EFFECT_SUBMIT if live_submit else EFFECT_READ, "needs_input", {"kind": kind, "question": question})
            return ApplicationExecutionResult(
                status=STATUS_NEEDS_INPUT,
                plan_id=plan.plan_id,
                reason=f"{kind}: {question}",
                effects=effects,
                browser_called=True,
            )

        if status in {"blocked", "disabled"}:
            if live_submit and "submit" not in effects:
                self._record_proved_no_submit(plan)
            self._record_attempt(plan, EFFECT_SUBMIT if live_submit else EFFECT_READ, "blocked", {"reason": raw.get("reason", "")})
            return ApplicationExecutionResult(status=STATUS_BLOCKED, plan_id=plan.plan_id, reason=str(raw.get("reason") or "blocked"), browser_called=True)

        if status in {"failed", "error"}:
            if live_submit and "submit" not in effects:
                self._record_proved_no_submit(plan)
            elif live_submit:
                self._record_submission(plan, status="reconciling", receipt_id="")
                return ApplicationExecutionResult(status=STATUS_RECONCILING, plan_id=plan.plan_id, reason="submit was attempted; verify externally before retry", effects=effects, browser_called=True)
            self._record_attempt(plan, EFFECT_SUBMIT if live_submit else EFFECT_READ, "failed", {"reason": raw.get("reason", "")})
            return ApplicationExecutionResult(status=STATUS_FAILED, plan_id=plan.plan_id, reason=str(raw.get("reason") or "failed"), browser_called=True)

        if not live_submit or status in {"dry_run", "preview"}:
            receipt = self._record_receipt(plan, action="apply_application", status="dry_run", raw=raw)
            return ApplicationExecutionResult(
                status=STATUS_DRY_RUN,
                plan_id=plan.plan_id,
                receipt_id=receipt.receipt_id,
                reason="dry-run completed; no submit performed",
                effects=effects,
                browser_called=True,
            )

        confirmation = str(raw.get("confirmation_ref") or "")
        confirmation_text = str(raw.get("confirmation_text") or "")[:300]
        if status in {"submitted", "confirmed"} and confirmation:
            receipt = self._record_receipt(plan, action="submit_application", status="confirmed", raw=raw)
            self._record_submission(plan, status="confirmed", receipt_id=receipt.receipt_id)
            self._consume_grant(grant_id)
            return ApplicationExecutionResult(
                status=STATUS_VERIFIED,
                plan_id=plan.plan_id,
                receipt_id=receipt.receipt_id,
                confirmation_ref=confirmation,
                confirmation_text=confirmation_text,
                reason="submission confirmed",
                effects=effects,
                browser_called=True,
            )

        # Submitted but outcome is unknown/timeout, or explicitly uncertain.
        receipt = self._record_receipt(plan, action="submit_application", status="reconciling", raw=raw)
        self._record_submission(plan, status="reconciling", receipt_id=receipt.receipt_id)
        self._consume_grant(grant_id)
        return ApplicationExecutionResult(
            status=STATUS_RECONCILING,
            plan_id=plan.plan_id,
            receipt_id=receipt.receipt_id,
            reason=str(raw.get("reason") or "submit outcome unknown; reconcile before any retry"),
            effects=effects,
            browser_called=True,
        )

    def _runner(self) -> BrowserRunner:
        if self.browser is not None:
            return self.browser
        return SubprocessBrowserRunner(allow_live=self.live_enabled)

    def _consume_grant(self, grant_id: str) -> bool:
        if not grant_id or self.approval_service is None:
            return False
        return bool(self.approval_service.consume_grant(grant_id))

    # --- persistence (migration 006) ---------------------------------------

    def _persist_plan(self, plan: ApplicationPlan) -> None:
        if self.store is None:
            return
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO application_plans
                (plan_id, workflow_id, application_case_id, job_id, job_revision_id, apply_url, ats,
                 resume_digest, answer_revision, target_country, dry_run, plan_digest, payload_json, created_at,
                 plan_version, resume_artifact_digest, superseded_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    plan.plan_id,
                    plan.workflow_id,
                    plan.application_case_id,
                    plan.job_id,
                    plan.job_revision_id,
                    plan.apply_url,
                    plan.ats,
                    plan.resume_digest,
                    int(plan.answer_revision),
                    plan.target_country,
                    1 if plan.dry_run else 0,
                    plan.plan_digest,
                    plan.model_dump_json(),
                    plan.created_at,
                    int(plan.plan_version),
                    plan.resume_artifact_digest or plan.resume_digest,
                ),
            )

    def _record_attempt(self, plan: ApplicationPlan, effect: str, status: str, detail: dict[str, Any]) -> str:
        attempt_id = _det_id("atmp", plan.plan_id, effect, status, utc_now())
        if self.store is None:
            return attempt_id
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO application_attempts
                (attempt_id, plan_id, workflow_id, effect, status, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    plan.plan_id,
                    plan.workflow_id,
                    effect,
                    status,
                    json.dumps(detail, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                ),
            )
        return attempt_id

    def _record_question(self, plan: ApplicationPlan, question: str, kind: str) -> str:
        question_id = _det_id("aq", plan.plan_id, kind, question)
        if self.store is None:
            return question_id
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO application_questions
                (question_id, plan_id, workflow_id, question, kind, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'needs_input', ?)
                """,
                (question_id, plan.plan_id, plan.workflow_id, question, kind, utc_now()),
            )
        return question_id

    def _record_submission(self, plan: ApplicationPlan, *, status: str, receipt_id: str) -> None:
        if self.store is None:
            return
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT INTO application_submissions (plan_id, workflow_id, status, receipt_id, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(plan_id) DO UPDATE SET status = excluded.status, receipt_id = excluded.receipt_id, updated_at = excluded.updated_at
                WHERE application_submissions.status NOT IN ('confirmed','failed','skipped')
                """,
                (plan.plan_id, plan.workflow_id, status, receipt_id, now, now),
            )

    def _record_proved_no_submit(self, plan: ApplicationPlan) -> None:
        """Release a pre-dispatch intent only with an explicit no-submit result."""
        if self.store is None:
            return
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute("UPDATE application_submissions SET status='not_submitted', receipt_id='', updated_at=? "
                         "WHERE plan_id=? AND status='reconciling'", (now, plan.plan_id))
            conn.execute("UPDATE application_effect_intents SET status='released_no_effect' "
                         "WHERE plan_id=? AND status='prepared'", (plan.plan_id,))

    def _existing_submission(self, plan_id: str) -> dict[str, Any] | None:
        if self.store is None:
            return None
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM application_submissions WHERE plan_id = ?", (plan_id,)).fetchone()
        return dict(row) if row else None

    def _record_receipt(
        self,
        plan: ApplicationPlan,
        *,
        action: str,
        status: str,
        raw: dict[str, Any],
    ) -> ApplicationReceipt:
        receipt = ApplicationReceipt(
            receipt_id=_det_id("rcpt", plan.plan_id, action, status, utc_now()),
            plan_id=plan.plan_id,
            workflow_id=plan.workflow_id,
            action=action,
            status=status,
            confirmation_ref=str(raw.get("confirmation_ref") or ""),
            observed_url=str(raw.get("observed_url") or raw.get("final_url") or ""),
            screenshot_ref=str(raw.get("screenshot_ref") or ""),
            detail={"reason": str(raw.get("reason") or ""), "effects": list(raw.get("effects") or [])},
        )
        if self.store is None:
            return receipt
        with self.store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO application_receipts
                (receipt_id, plan_id, workflow_id, action, status, confirmation_ref, observed_url, screenshot_ref, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt.receipt_id,
                    receipt.plan_id,
                    receipt.workflow_id,
                    receipt.action,
                    receipt.status,
                    receipt.confirmation_ref,
                    receipt.observed_url,
                    receipt.screenshot_ref,
                    json.dumps(receipt.detail, ensure_ascii=False, sort_keys=True),
                    receipt.created_at,
                ),
            )
        return receipt

    # --- convenience --------------------------------------------------------

    def application_result(self, result: ApplicationExecutionResult) -> ApplicationResult:
        return ApplicationResult(
            status=result.status,
            confirmation_ref=result.confirmation_ref,
            submitted_at=utc_now() if result.status in {STATUS_VERIFIED, STATUS_RECONCILING} else "",
            notes=result.reason,
        )


# ---------------------------------------------------------------------------
# Workflow graph node builders (additive)
# ---------------------------------------------------------------------------


def build_application_nodes(
    executor: ApplicationExecutor,
    *,
    plans: Any,
    profile: Any = None,
    approval_service: Any = None,
) -> tuple[Callable[[dict[str, Any]], dict[str, Any]], Callable[[dict[str, Any]], dict[str, Any]], Callable[[dict[str, Any]], dict[str, Any]]]:
    """Return ``(authorize_node, apply_node, verify_node)`` for the shared graph.

    ``plans`` is either a mapping ``workflow_id -> ApplicationPlan`` or a callable
    ``(workflow) -> ApplicationPlan``. The nodes never build a plan or decide to
    apply; they only authorize/execute the injected immutable plan.
    """

    def _plan_for(workflow: WorkflowState) -> ApplicationPlan | None:
        if callable(plans):
            return plans(workflow)
        return plans.get(workflow.workflow_id) if hasattr(plans, "get") else None

    def authorize_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"]
        plan = _plan_for(workflow)
        if plan is None:
            raise ApplicationAuthorizationError("no application plan bound to this workflow")
        decision = executor.authorize(plan, approval_service=approval_service, profile=profile)
        if not decision.allowed:
            raise ApplicationAuthorizationError(decision.reason)
        updated = workflow.model_copy(deep=True)
        if decision.grant_id:
            updated = updated.model_copy(update={"active_approval_id": decision.approval_id or updated.active_approval_id})
        return {"workflow": updated}

    def apply_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"]
        plan = _plan_for(workflow)
        if plan is None:
            raise ApplicationAuthorizationError("no application plan bound to this workflow")
        result = executor.execute(plan, approval_service=approval_service, profile=profile, submit=True)
        updated = workflow.model_copy(deep=True)
        updated.application_result = executor.application_result(result)
        return {"workflow": updated, "application_execution": result}

    def verify_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"]
        result = state.get("application_execution")
        updated = workflow.model_copy(deep=True)
        status = str(getattr(getattr(updated, "application_result", None), "status", "")).upper()
        # Dry-run / needs-input are honest stops, not completed applications.
        if status in {STATUS_DRY_RUN, STATUS_NEEDS_INPUT, STATUS_BLOCKED, STATUS_FAILED}:
            updated.application_result = ApplicationResult(
                status="PENDING",
                notes=f"{status}: {(getattr(result, 'reason', '') or 'no submit performed')}",
            )
        return {"workflow": updated}

    return authorize_node, apply_node, verify_node


__all__ = [
    "EXECUTOR_VERSION",
    "EFFECT_READ",
    "EFFECT_FILL",
    "EFFECT_UPLOAD",
    "EFFECT_SUBMIT",
    "EFFECT_AUTHORIZE",
    "APPLY_GRANT_ACTIONS",
    "STATUS_DRY_RUN",
    "STATUS_VERIFIED",
    "STATUS_RECONCILING",
    "STATUS_NEEDS_INPUT",
    "STATUS_BLOCKED",
    "STATUS_FAILED",
    "ApplicationPlanError",
    "ApplicationAuthorizationError",
    "ApplicationAnswer",
    "ApplicationQuestion",
    "ApplicationPlan",
    "ApplicationReceipt",
    "AuthorizationDecision",
    "ApplicationExecutionResult",
    "BrowserRunner",
    "SubprocessBrowserRunner",
    "ApplicationExecutor",
    "build_application_plan",
    "build_application_nodes",
]
