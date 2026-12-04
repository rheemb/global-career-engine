"""Deterministic, authoritative policy engine (Phase 4).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/policy.py``.

The policy engine is the only component allowed to authorize an action. It is
fully deterministic and owns no model, browser, or transport. Jev (a decision
node) may *recommend*, but policy vets the recommendation and can veto it. In
particular:

- A model-derived authorization probability is **never** a human grant. Only a
  durable :class:`~layoff_pilot.domain.ExecutionGrant` authorizes an external
  action.
- Unsupported or ambiguous resume claims block any action that could produce a
  non-read-only artifact.
- A Jev ``CONTINUE`` never overrides missing evidence, unsupported claims, or an
  absent execution grant.

The result is a serializable :class:`~layoff_pilot.domain.PolicyResult`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Sequence

from src.workflow.domain import (
    CandidateMatch,
    ClaimReport,
    ExecutionGrant,
    JevDecisionKind,
    JevDecisionRecord,
    MatchStatus,
    PolicyResult,
)

POLICY_VERSION = "policy/v1"

DECISION_CONTINUE = JevDecisionKind.CONTINUE.value
DECISION_REQUEST_APPROVAL = JevDecisionKind.REQUEST_APPROVAL.value
DECISION_DENY = JevDecisionKind.STOP.value


class ActionClass(str, Enum):
    READ_ONLY = "READ_ONLY"
    LOCAL = "LOCAL"
    EXTERNAL = "EXTERNAL"


READ_ONLY_ACTIONS: frozenset[str] = frozenset(
    {"preview", "summarize", "summarise", "read", "inspect", "analyze", "analyse", "research", "match"}
)
EXTERNAL_ACTIONS: frozenset[str] = frozenset(
    {
        "apply",
        "submit",
        "submit_application",
        "send",
        "send_outreach",
        "send_message",
        "outreach_send",
        "browser",
        "browser_submit",
        "external_action",
        "execute_external",
    }
)

# Grant actions are separated by effect so one approval can never authorize a
# different external action (decision D9):
#   * RESUME grants authorize only the reviewed resume artifact;
#   * APPLICATION grants authorize a browser submission (``apply`` /
#     ``submit_application``) — ``approve_resume`` is deliberately NOT included;
#   * OUTREACH grants authorize an outreach send.
RESUME_GRANT_ACTIONS: frozenset[str] = frozenset({"approve_resume"})

# Grant actions that may authorize a browser application submission.
APPLICATION_GRANT_ACTIONS: frozenset[str] = frozenset({"apply", "submit_application"})

# Grant actions that may authorize an outreach send (Phase 13). Draft creation
# is a separate, lower-risk effect and does not consume a send grant.
OUTREACH_GRANT_ACTIONS: frozenset[str] = frozenset(
    {"send_outreach", "send", "send_message", "outreach_send", "approve_outreach"}
)


def classify_action(action: str) -> ActionClass:
    """Classify an action name into READ_ONLY, LOCAL, or EXTERNAL."""
    normalized = str(action or "").strip().lower()
    if normalized in READ_ONLY_ACTIONS:
        return ActionClass.READ_ONLY
    if normalized in EXTERNAL_ACTIONS:
        return ActionClass.EXTERNAL
    return ActionClass.LOCAL


def is_external_action(action: str) -> bool:
    return classify_action(action) is ActionClass.EXTERNAL


@dataclass(frozen=True)
class PolicyRequest:
    """Typed inputs to a deterministic policy evaluation."""

    action: str
    jev_decision: JevDecisionRecord | None = None
    candidate_match: CandidateMatch | None = None
    claim_report: ClaimReport | None = None
    approval_grants: tuple[ExecutionGrant, ...] = field(default_factory=tuple)
    required_evidence_ok: bool | None = None


class PolicyEngine:
    """Deterministic engine that vets Jev recommendations and authorizes actions."""

    def __init__(self, policy_version: str = POLICY_VERSION) -> None:
        self.policy_version = policy_version

    def evaluate(self, request: PolicyRequest) -> PolicyResult:
        action_class = classify_action(request.action)

        # 1. C1 (W3): only the deterministic safety floor (fabricated metrics,
        # dates, employers, credentials) vetoes artifact-creating actions.
        # Unsupported/ambiguous claims are flags and ride along with a badge.
        if request.claim_report is not None and request.claim_report.blocks_approval:
            if action_class is not ActionClass.READ_ONLY:
                return self._result(
                    DECISION_DENY,
                    allowed=False,
                    reason=(
                        "veto: fabricated-content safety blocks "
                        f"({request.claim_report.safety_blocks_count} blocked, "
                        f"{request.claim_report.unsupported_count} flagged unsupported, "
                        f"{request.claim_report.ambiguous_count} ambiguous)"
                    ),
                )

        # 2. Jev hard stops are respected, never upgraded by policy.
        if request.jev_decision is not None and request.jev_decision.decision in {
            JevDecisionKind.STOP,
            JevDecisionKind.IGNORE,
        }:
            return self._result(
                DECISION_DENY,
                allowed=False,
                reason=f"veto: Jev recommendation {request.jev_decision.decision.value}",
            )

        # 3. External actions require a durable, unused execution grant.
        if action_class is ActionClass.EXTERNAL:
            if request.required_evidence_ok is False:
                return self._result(
                    DECISION_DENY,
                    allowed=False,
                    reason="veto: required candidate evidence is missing",
                )
            if request.candidate_match is not None and request.candidate_match.overall is MatchStatus.MISSING:
                return self._result(
                    DECISION_DENY,
                    allowed=False,
                    reason="veto: required requirements are MISSING evidence",
                )
            grant = self._select_grant(request.approval_grants, request.action)
            if grant is None:
                if self._has_matching_grant(request.approval_grants, request.action):
                    return self._result(
                        DECISION_DENY,
                        allowed=False,
                        reason="veto: execution grant has already been used",
                    )
                return self._result(
                    DECISION_REQUEST_APPROVAL,
                    allowed=False,
                    requires_approval=True,
                    reason="external action requires an execution grant bound to a human approval",
                )
            return self._result(
                DECISION_CONTINUE,
                allowed=True,
                reason=f"authorized external action by grant {grant.grant_id}",
            )

        # 4. Missing/unknown evidence blocks non-read-only work pending review.
        if action_class is not ActionClass.READ_ONLY:
            if request.required_evidence_ok is False:
                return self._result(
                    DECISION_REQUEST_APPROVAL,
                    allowed=False,
                    requires_approval=True,
                    reason="missing required evidence requires human review",
                )
            if request.candidate_match is not None and request.candidate_match.overall in {
                MatchStatus.MISSING,
                MatchStatus.UNKNOWN,
            }:
                return self._result(
                    DECISION_REQUEST_APPROVAL,
                    allowed=False,
                    requires_approval=True,
                    reason=f"candidate match is {request.candidate_match.overall.value}; human review required",
                )

        # 5. A Jev approval request is honored for any non-read-only action.
        if (
            request.jev_decision is not None
            and request.jev_decision.decision is JevDecisionKind.REQUEST_APPROVAL
            and action_class is not ActionClass.READ_ONLY
        ):
            return self._result(
                DECISION_REQUEST_APPROVAL,
                allowed=False,
                requires_approval=True,
                reason="Jev requested human approval",
            )

        return self._result(DECISION_CONTINUE, allowed=True, reason="policy allows this action")

    def evaluate_action(self, action: str, **kwargs: object) -> PolicyResult:
        """Convenience wrapper around :meth:`evaluate`."""
        return self.evaluate(PolicyRequest(action=action, **kwargs))  # type: ignore[arg-type]

    def evaluate_application(
        self,
        plan: object,
        *,
        approval: object,
        grant: object,
        profile: object | None = None,
        blockers: Sequence[str] = (),
    ) -> PolicyResult:
        """Deterministic authorization for a browser application submission.

        This is the authoritative barrier for Phase 12: the plan must be bound to
        an APPROVED approval, the exact approved resume digest, an unused
        application-scoped execution grant and the approved answer revision. Any
        unsatisfied precondition denies or requires human input; it never falls
        through to a browser action.
        """
        if blockers:
            return self._result(
                DECISION_REQUEST_APPROVAL,
                allowed=False,
                requires_approval=True,
                reason="application requires human input: " + ", ".join(str(item) for item in blockers),
            )
        if approval is None:
            return self._result(DECISION_DENY, allowed=False, reason="veto: no matching application approval")

        status = getattr(approval, "status", None)
        status_value = getattr(status, "value", status)
        if status_value != "APPROVED":
            return self._result(DECISION_DENY, allowed=False, reason=f"veto: approval is {status_value}")

        approval_digest = str(getattr(getattr(approval, "context", None), "artifact_digest", "") or "")
        approval_type = str(getattr(getattr(approval, "approval_type", ""), "value", getattr(approval, "approval_type", "")) or "")
        resume_digest = str(getattr(plan, "resume_digest", "") or "")
        semantic_plan_digest = str(getattr(plan, "plan_digest", "") or "")
        allowed_digests = {resume_digest}
        if approval_type == "APPLICATION_SUBMIT" and semantic_plan_digest:
            allowed_digests = {semantic_plan_digest}
        elif semantic_plan_digest:
            allowed_digests.add(semantic_plan_digest)
        if not approval_digest or approval_digest not in allowed_digests:
            return self._result(
                DECISION_DENY,
                allowed=False,
                reason="veto: approval is not bound to the exact application plan/resume digest",
            )

        if grant is None:
            return self._result(
                DECISION_REQUEST_APPROVAL,
                allowed=False,
                requires_approval=True,
                reason="veto: application requires an execution grant",
            )
        if str(getattr(grant, "used_at", "") or ""):
            return self._result(DECISION_DENY, allowed=False, reason="veto: execution grant has already been used")
        grant_digest = str(getattr(grant, "artifact_digest", "") or "")
        if grant_digest and grant_digest not in allowed_digests:
            return self._result(
                DECISION_DENY,
                allowed=False,
                reason="veto: grant artifact digest does not match the approved application plan/resume",
            )
        grant_action = str(getattr(grant, "action", "") or "")
        if grant_action and grant_action not in APPLICATION_GRANT_ACTIONS:
            return self._result(DECISION_DENY, allowed=False, reason="veto: grant is not scoped to an application action")

        if profile is not None:
            approved_revision = int(getattr(profile, "profile_version", getattr(plan, "answer_revision", 1)))
            if int(getattr(plan, "answer_revision", 1)) != approved_revision:
                return self._result(
                    DECISION_DENY,
                    allowed=False,
                    reason="veto: candidate-answer revision is stale",
                )
        return self._result(DECISION_CONTINUE, allowed=True, reason="application authorized by an exact artifact grant")

    def evaluate_outreach(
        self,
        plan: object,
        *,
        approval: object,
        grant: object | None = None,
        claim_report: ClaimReport | None = None,
        send: bool = False,
    ) -> PolicyResult:
        """Deterministic authorization for outreach drafting/sending (Phase 13).

        Drafting (``send=False``) requires an APPROVED outreach approval bound to
        the exact ``draft_digest`` but no send grant. Sending (``send=True``)
        additionally requires an unused, outreach-scoped execution grant bound to
        the same draft digest. Unsupported claims always veto.
        """
        if claim_report is not None and claim_report.blocks_approval:
            return self._result(
                DECISION_DENY,
                allowed=False,
                reason=(
                    "veto: fabricated-content safety blocks "
                    f"({claim_report.safety_blocks_count} blocked, "
                    f"{claim_report.unsupported_count} flagged unsupported)"
                ),
            )
        if approval is None:
            return self._result(DECISION_DENY, allowed=False, reason="veto: no matching outreach approval")

        status = getattr(approval, "status", None)
        status_value = getattr(status, "value", status)
        if status_value != "APPROVED":
            return self._result(DECISION_DENY, allowed=False, reason=f"veto: approval is {status_value}")

        approval_digest = str(getattr(getattr(approval, "context", None), "artifact_digest", "") or "")
        plan_digest = str(getattr(plan, "draft_digest", "") or "")
        if not approval_digest or approval_digest != plan_digest:
            return self._result(
                DECISION_DENY,
                allowed=False,
                reason="veto: approval is not bound to the exact outreach draft (recipient/channel/body/attachments)",
            )

        if not send:
            return self._result(DECISION_CONTINUE, allowed=True, reason="draft authorized by an outreach approval")

        if grant is None:
            return self._result(
                DECISION_REQUEST_APPROVAL,
                allowed=False,
                requires_approval=True,
                reason="outreach send requires an execution grant bound to a human approval",
            )
        if str(getattr(grant, "used_at", "") or ""):
            return self._result(DECISION_DENY, allowed=False, reason="veto: execution grant has already been used")
        grant_digest = str(getattr(grant, "artifact_digest", "") or "")
        if grant_digest and grant_digest != plan_digest:
            return self._result(
                DECISION_DENY,
                allowed=False,
                reason="veto: grant artifact digest does not match the approved outreach draft",
            )
        grant_action = str(getattr(grant, "action", "") or "")
        if grant_action and grant_action not in OUTREACH_GRANT_ACTIONS:
            return self._result(DECISION_DENY, allowed=False, reason="veto: grant is not scoped to an outreach send")
        return self._result(DECISION_CONTINUE, allowed=True, reason="outreach send authorized by an exact draft grant")

    @staticmethod
    def _select_grant(grants: Sequence[ExecutionGrant], action: str) -> ExecutionGrant | None:
        for grant in grants:
            if grant.used_at:
                continue
            if not grant.action or grant.action == action:
                return grant
        return None

    @staticmethod
    def _has_matching_grant(grants: Sequence[ExecutionGrant], action: str) -> bool:
        return any(not grant.action or grant.action == action for grant in grants)

    def _result(
        self,
        decision: str,
        *,
        allowed: bool,
        reason: str,
        requires_approval: bool = False,
    ) -> PolicyResult:
        return PolicyResult(
            decision=decision,
            allowed=allowed,
            requires_approval=requires_approval,
            reason=reason,
            policy_version=self.policy_version,
        )


__all__ = [
    "POLICY_VERSION",
    "DECISION_CONTINUE",
    "DECISION_REQUEST_APPROVAL",
    "DECISION_DENY",
    "ActionClass",
    "READ_ONLY_ACTIONS",
    "EXTERNAL_ACTIONS",
    "RESUME_GRANT_ACTIONS",
    "APPLICATION_GRANT_ACTIONS",
    "OUTREACH_GRANT_ACTIONS",
    "classify_action",
    "is_external_action",
    "PolicyRequest",
    "PolicyEngine",
]
