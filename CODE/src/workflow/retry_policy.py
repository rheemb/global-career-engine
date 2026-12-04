"""Bounded retry classification and backoff (Phase 15).

The most important rule (``target.md`` sections 12-13): a possibly-submitted
application or a possibly-sent message is an **unknown external effect** and
must NEVER be retried automatically. It is reconciled instead.

Failure classes:

- ``TRANSIENT_READ``: network/extraction/model/infra failures on a read-like
  step. Safe to retry with bounded exponential backoff.
- ``RATE_LIMITED``: HTTP 429 / provider rate limits. Retried with a longer
  bounded backoff.
- ``TERMINAL_VALIDATION``: validation/policy/approval/unsupported-claim
  failures. Never retried; they need new input or a human decision.
- ``UNKNOWN_EXTERNAL_EFFECT``: a submit/send whose outcome is unknown. Never
  retried automatically.
- ``PERMANENT``: anything else; not retried by default.

The policy is deterministic (jitter is opt-in) so tests and recovery reports are
reproducible.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping, Sequence


class FailureClass(str, Enum):
    TRANSIENT_READ = "TRANSIENT_READ"
    RATE_LIMITED = "RATE_LIMITED"
    TERMINAL_VALIDATION = "TERMINAL_VALIDATION"
    UNKNOWN_EXTERNAL_EFFECT = "UNKNOWN_EXTERNAL_EFFECT"
    PERMANENT = "PERMANENT"


RETRYABLE_CLASSES: frozenset[FailureClass] = frozenset({FailureClass.TRANSIENT_READ, FailureClass.RATE_LIMITED})
NEVER_RETRY_CLASSES: frozenset[FailureClass] = frozenset(
    {FailureClass.TERMINAL_VALIDATION, FailureClass.UNKNOWN_EXTERNAL_EFFECT, FailureClass.PERMANENT}
)

# Error categories (domain.ErrorCategory values) that are transient reads.
_TRANSIENT_CATEGORIES = frozenset({"SOURCE", "EXTRACTION", "MODEL", "INFRA", "UNKNOWN"})
# Terminal categories that require a human/input change, not a retry.
_TERMINAL_CATEGORIES = frozenset({"VALIDATION", "POLICY", "APPROVAL"})

# Effects whose unknown outcome can never be auto-retried.
EXTERNAL_EFFECTS = frozenset({"submit", "send", "apply", "send_outreach", "submit_application"})
UNKNOWN_OUTCOME_STATUSES = frozenset({"reconciling", "unknown", "timeout", "pending", "unconfirmed"})

_RATE_LIMIT_MARKERS = ("429", "rate limit", "rate-limit", "too many requests", "throttl")
# Billing exhaustion can never heal by retrying: re-running the same call
# after a 402 / insufficient-credit rejection only burns the retry budget
# (and, for a brief window while balance remains, real money). The command
# fails immediately; the workflow resumes cleanly once the operator tops up.
_BILLING_MARKERS = (
    "error code: 402",
    "402 payment required",
    "402 - ",
    "insufficient balance",
    "insufficient_quota",
    "insufficient credit",
    "exceeded your current quota",
    "credit balance is too low",
    "no remaining credit",
)


@dataclass(frozen=True)
class RetryDecision:
    failure_class: FailureClass
    retryable: bool
    delay_seconds: float
    attempt: int
    max_attempts: int
    reason: str


def is_unknown_external_effect(*, effect: str = "", status: str = "", outcome: str = "") -> bool:
    """True when an external action's outcome is unknown (never auto-retry)."""
    normalized_effect = str(effect or "").strip().lower()
    normalized_status = str(status or outcome or "").strip().lower()
    if normalized_effect in EXTERNAL_EFFECTS and normalized_status in UNKNOWN_OUTCOME_STATUSES:
        return True
    return normalized_status in {"reconciling", "unconfirmed"}


def classify_failure(
    *,
    category: str = "",
    status: str = "",
    stage: str = "",
    effect: str = "",
    message: str = "",
) -> FailureClass:
    """Classify a failure into one of :class:`FailureClass`."""
    if is_unknown_external_effect(effect=effect, status=status):
        return FailureClass.UNKNOWN_EXTERNAL_EFFECT

    normalized_category = str(category or "").strip().upper()
    lowered = str(message or "").lower()
    if any(marker in lowered for marker in _BILLING_MARKERS):
        return FailureClass.PERMANENT
    if any(marker in lowered for marker in _RATE_LIMIT_MARKERS):
        return FailureClass.RATE_LIMITED
    if normalized_category in _TERMINAL_CATEGORIES:
        return FailureClass.TERMINAL_VALIDATION
    if normalized_category in _TRANSIENT_CATEGORIES:
        return FailureClass.TRANSIENT_READ
    return FailureClass.PERMANENT


def backoff_delay(
    attempt: int,
    *,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    failure_class: FailureClass = FailureClass.TRANSIENT_READ,
    jitter: float = 0.0,
    random_fn: Callable[[], float] | None = None,
) -> float:
    """Bounded exponential backoff; optional symmetric jitter."""
    attempt = max(1, int(attempt))
    base = float(base_delay) * (2.0 if failure_class is FailureClass.RATE_LIMITED else 1.0)
    delay = min(base * (2 ** (attempt - 1)), float(max_delay))
    if jitter and jitter > 0:
        source = random_fn() if random_fn is not None else 0.5
        spread = min(1.0, max(0.0, float(source))) * 2.0 - 1.0
        delay = delay * (1.0 + spread * float(jitter))
    return round(max(0.0, delay), 3)


def retry_decision(
    *,
    failure_class: FailureClass | None = None,
    category: str = "",
    status: str = "",
    stage: str = "",
    effect: str = "",
    message: str = "",
    attempt: int = 1,
    max_attempts: int = 5,
    base_delay: float = 1.0,
    max_delay: float = 60.0,
    jitter: float = 0.0,
    random_fn: Callable[[], float] | None = None,
) -> RetryDecision:
    """Return a bounded, classified retry decision for a failed step."""
    resolved = failure_class or classify_failure(
        category=category, status=status, stage=stage, effect=effect, message=message
    )
    attempt = max(1, int(attempt))
    max_attempts = max(1, int(max_attempts))
    if resolved in NEVER_RETRY_CLASSES:
        reason = {
            FailureClass.UNKNOWN_EXTERNAL_EFFECT: "unknown external outcome; reconcile instead of retrying",
            FailureClass.TERMINAL_VALIDATION: "terminal validation/policy failure; new input required",
            FailureClass.PERMANENT: "permanent failure; not retryable",
        }[resolved]
        return RetryDecision(resolved, False, 0.0, attempt, max_attempts, reason)
    if attempt >= max_attempts:
        return RetryDecision(resolved, False, 0.0, attempt, max_attempts, "retry budget exhausted")
    delay = backoff_delay(
        attempt,
        base_delay=base_delay,
        max_delay=max_delay,
        failure_class=resolved,
        jitter=jitter,
        random_fn=random_fn,
    )
    return RetryDecision(resolved, True, delay, attempt, max_attempts, "transient failure; bounded retry")


def summarize_failures(records: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """Count failure classes across attempt/diagnostic records."""
    counts: dict[str, int] = {item.value: 0 for item in FailureClass}
    for record in records:
        klass = classify_failure(
            category=str(record.get("category") or ""),
            status=str(record.get("status") or ""),
            effect=str(record.get("effect") or ""),
            message=str(record.get("message") or record.get("safe_message") or ""),
        )
        counts[klass.value] += 1
    return counts


__all__ = [
    "FailureClass",
    "RETRYABLE_CLASSES",
    "NEVER_RETRY_CLASSES",
    "EXTERNAL_EFFECTS",
    "UNKNOWN_OUTCOME_STATUSES",
    "RetryDecision",
    "is_unknown_external_effect",
    "classify_failure",
    "backoff_delay",
    "retry_decision",
    "summarize_failures",
]
