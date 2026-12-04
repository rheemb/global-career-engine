from __future__ import annotations

from typing import Any, Protocol

from src.workflow.compat import DecisionRoute, JEVDecision, JobContext
from src.workflow.domain import JevDecisionKind, JevDecisionRecord


# Jev is a decision node, not an executor. It may only recommend one of the
# bounded decisions in ``domain.JevDecisionKind`` and it owns no execution tools
# (no browser, no message transport, no artifact mutation).
BOUNDED_DECISIONS: frozenset[str] = frozenset(kind.value for kind in JevDecisionKind)
EXECUTION_TOOLS: tuple[str, ...] = ()

_ROUTE_TO_BOUNDED: dict[DecisionRoute, JevDecisionKind] = {
    "proceed": JevDecisionKind.CONTINUE,
    "human_review": JevDecisionKind.REQUEST_APPROVAL,
    "skip": JevDecisionKind.STOP,
    # Retry is a typed operational outcome handled by orchestration; Jev defers
    # by recommending SAVE rather than executing a retry itself.
    "retry": JevDecisionKind.SAVE,
}


def to_bounded_decision(decision: JEVDecision) -> JevDecisionKind:
    """Map a legacy route to the bounded Jev decision vocabulary."""
    return _ROUTE_TO_BOUNDED.get(decision.route, JevDecisionKind.REQUEST_APPROVAL)


def to_decision_record(decision: JEVDecision, *, policy_version: str = "") -> JevDecisionRecord:
    """Project a legacy decision onto the versioned typed decision record."""
    confidence = decision.confidence
    if confidence is not None:
        confidence = max(0.0, min(1.0, float(confidence)))
    risk = decision.risk_score
    if risk is not None:
        risk = float(risk)
    return JevDecisionRecord(
        decision=to_bounded_decision(decision),
        rationale=decision.reason,
        confidence=confidence,
        risk_score=risk,
        policy_version=policy_version,
    )


class JEVClient(Protocol):
    owns_execution: bool
    execution_tools: tuple[str, ...]

    def evaluate_action(self, job: JobContext, action: str, extra: dict[str, Any] | None = None) -> JEVDecision:
        ...

    def recommend(
        self,
        job: JobContext,
        action: str,
        extra: dict[str, Any] | None = None,
        *,
        policy_version: str = "",
    ) -> JevDecisionRecord:
        ...


class TypeSafeJEVUnavailable(RuntimeError):
    pass


def _load_typesafe_classifier() -> Any:
    try:
        from langchain_typesafe import TypeSafeClassifier
    except ImportError as exc:
        raise TypeSafeJEVUnavailable(
            "langchain-typesafe is not installed. Install the global-career-engine 'llm' extra and set TYPESAFE_API_KEY."
        ) from exc
    return TypeSafeClassifier()


def _question_schema() -> dict[str, Any]:
    try:
        from langchain_typesafe import Choice, Noul, Score
    except ImportError:
        return {
            "route": {"kind": "choice", "criteria": ["proceed", "human_review", "skip", "retry"]},
            "authorized": {"kind": "noul"},
            "risk": {"kind": "score"},
        }

    return {
        "route": Choice(
            instructions="Choose the safest next route for this job-search workflow action.",
            criteria={
                "proceed": "The action is low-risk, authorized, and has enough context to run now.",
                "human_review": "A person should approve or adjust the action before it runs.",
                "skip": "The action should not run because it is unsafe, invalid, or not useful.",
                "retry": "The action may be valid, but more data or a transient retry is needed first.",
            },
        ),
        "authorized": Noul(
            instructions="Is this action sufficiently authorized by the user or an existing human approval?"
        ),
        "risk": Score(
            instructions="How risky is this action if executed automatically?",
            criteria=[
                "Low risk: draft, read-only, or reversible local update.",
                "Medium risk: changes workflow state or creates artifacts needing review.",
                "High risk: external side effect, browser action, job application, message sending, or irreversible update.",
            ],
        ),
    }


def _read_attr(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


class TypeSafeJEVClient:
    """Typed decision adapter around TypeSafe's LangChain Runnable classifier."""

    owns_execution = False
    execution_tools = EXECUTION_TOOLS

    def __init__(self, classifier: Any | None = None) -> None:
        self.classifier = classifier if classifier is not None else _load_typesafe_classifier()

    def evaluate_action(self, job: JobContext, action: str, extra: dict[str, Any] | None = None) -> JEVDecision:
        response = self.classifier.invoke(
            {
                "state": {"job": job.as_state(), "action": action, "extra": extra or {}},
                "questions": _question_schema(),
            }
        )

        route_answer = _read_attr(_read_attr(response, "choices", {}), "route", {})
        authorized_answer = _read_attr(_read_attr(response, "nouls", {}), "authorized", {})
        risk_answer = _read_attr(_read_attr(response, "scores", {}), "risk", {})

        route = _read_attr(route_answer, "choice", "human_review")
        if route not in {"proceed", "human_review", "skip", "retry"}:
            route = "human_review"

        authorized_probability = _read_attr(authorized_answer, "noul", None)
        authorized = bool(authorized_probability is not None and authorized_probability >= 0.5)

        return JEVDecision(
            route=route,  # type: ignore[arg-type]
            authorized=authorized,
            confidence=_read_attr(route_answer, "confidence", None),
            risk_score=_read_attr(risk_answer, "score", None),
            reason=f"TypeSafe route={route}, authorized_probability={authorized_probability}",
            request_id=str(_read_attr(response, "request_id", "")),
            raw=response,
        )

    def recommend(
        self,
        job: JobContext,
        action: str,
        extra: dict[str, Any] | None = None,
        *,
        policy_version: str = "",
    ) -> JevDecisionRecord:
        return to_decision_record(
            self.evaluate_action(job, action, extra=extra),
            policy_version=policy_version,
        )


class ConservativeJEVClient:
    """Offline fallback that never auto-approves workflow-changing actions."""

    owns_execution = False
    execution_tools = EXECUTION_TOOLS

    def evaluate_action(self, job: JobContext, action: str, extra: dict[str, Any] | None = None) -> JEVDecision:
        read_only = action in {"preview", "summarize", "read", "inspect"}
        route: DecisionRoute = "proceed" if read_only else "human_review"
        return JEVDecision(
            route=route,
            authorized=read_only,
            confidence=1.0,
            risk_score=0 if read_only else 1,
            reason="offline conservative fallback",
        )

    def recommend(
        self,
        job: JobContext,
        action: str,
        extra: dict[str, Any] | None = None,
        *,
        policy_version: str = "",
    ) -> JevDecisionRecord:
        return to_decision_record(
            self.evaluate_action(job, action, extra=extra),
            policy_version=policy_version,
        )
