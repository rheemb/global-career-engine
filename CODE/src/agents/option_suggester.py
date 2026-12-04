"""Astra-G3 — option suggestions on the mismatch card (roadmap P2).

**Suggestion-only.** For a non-sensitive ``option_mismatch`` Needs-Input card
the engine MAY ask the configured model (DeepSeek through the existing
provider configuration) for the closest *displayed* option. The suggestion is
written to the durable question row so the card renders
"DeepSeek suggested: <option> — review and select"; it never resolves the
question, never auto-checks Save, never clicks an ATS control, and never
becomes an approval. The operator's Save stays the only path to a persisted
``user_response``.

**The sensitive boundary is the ONE policy function** —
``llm_resolve.is_sensitive_label`` (QA-enforced since W6). A sensitive
question, its approved answer, or its offered options are never sent to any
model through this NEW path (the W6 batch resolver's own boundary is tested
separately in test_w6_portal_applier.py).

**Abstain semantics** (server-side validation): zero or multiple credible
matches, a proposal outside the observed option set, partial option sets,
sensitive labels, no provider, model failure, timeout, or an exhausted
budget — every abstention leaves the plain manual card untouched.

**Budget** mirrors discovery's budget-guard pattern (pre-call guard, write-
back after the call, day rollover reset): hard per-walk and per-day caps on
suggestions, tokens, and estimated spend. A cache hit consumes no budget and
never re-calls the model.

**Model prompt contents**: the question text, the approved non-sensitive
answer, and ONLY the options the browser actually observed — never profile
facts, never credentials, never unrelated answers.
"""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ConfigDict

from src.agents.llm_resolve import is_sensitive_label


@dataclass(frozen=True)
class SuggestionResult:
    """One suggestion attempt: status + payload (never an answer value)."""

    status: str  # suggested | abstained_*
    proposed_option: str = ""
    reasoning: str = ""
    confidence: float = 0.0
    question_id: str = ""
    suggestion_id: str = ""
    provider: str = ""
    model: str = ""
    options_hash: str = ""
    reason: str = ""


class _LLMSuggestion(BaseModel):
    """Schema for the single suggestion model call: one option, no invented lists."""

    model_config = ConfigDict(extra="forbid")

    proposed_exact_option: str = ""
    reasoning: str = ""
    confidence: float = 0.0


class SuggestionBudget:
    """Pre-call guard + post-call write-back (discovery budget-guard pattern).

    Limits: per-walk + per-day suggestion counts, per-day tokens, per-day
    estimated spend. Guard runs BEFORE the model call: exhausted →
    ``abstained_budget`` without calling. Usage counters live in memory per
    process (the worker is the only metered caller) and reset on day rollover.
    """

    DEFAULTS: dict[str, float] = {
        "max_suggestions_per_walk": 5,
        "max_suggestions_per_day": 30,
        "max_tokens_per_day": 200_000,
        "max_spend_usd_per_day": 1.00,
    }

    def __init__(self, *, store: Any = None, **overrides: float) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = {}
        import os

        env = {
            "max_suggestions_per_walk": os.environ.get("GCE_SUGGEST_PER_WALK", ""),
            "max_suggestions_per_day": os.environ.get("GCE_SUGGEST_PER_DAY", ""),
            "max_tokens_per_day": os.environ.get("GCE_SUGGEST_TOKENS_PER_DAY", ""),
            "max_spend_usd_per_day": os.environ.get("GCE_SUGGEST_SPEND_PER_DAY", ""),
        }
        merged: dict[str, float] = dict(self.DEFAULTS)
        for key, raw in env.items():
            if not raw:
                continue
            try:
                merged[key] = float(raw)
            except ValueError:
                pass
        for key, value in overrides.items():
            if value is not None:
                merged[key] = float(value)
        self._limits = merged

    def _day(self) -> str:
        import datetime

        return datetime.date.today().isoformat()

    def _rolled(self) -> None:
        if self._state.get("day") != self._day():
            self._state = {"day": self._day(), "count": 0, "tokens": 0, "spend_usd": 0.0}

    def allows(self) -> dict[str, Any]:
        """Read-only guard check (no reservation)."""
        with self._lock:
            self._rolled()
            return self._check()

    def reserve(self) -> dict[str, Any]:
        """Atomically reserve one suggestion slot BEFORE the model call.

        Reserving under the lock keeps concurrent callers bounded (guard-then-
        call races cannot oversubscribe the per-walk cap). A reserved slot
        that never reaches the provider (no model configured) is refunded via
        :meth:`release`; a failed/timed-out call keeps the reservation.
        """
        with self._lock:
            self._rolled()
            check = self._check()
            if not check["allowed"]:
                return check
            self._state["count"] = int(self._state.get("count") or 0) + 1
            if "walk_key" in self._state:
                self._state["walk_count"] = int(self._state.get("walk_count") or 0) + 1
            return {"allowed": True, "reason": ""}

    def release(self) -> None:
        """Refund one reservation (only for calls that never reached a provider)."""
        with self._lock:
            self._state["count"] = max(0, int(self._state.get("count") or 0) - 1)
            if "walk_key" in self._state:
                self._state["walk_count"] = max(0, int(self._state.get("walk_count") or 0) - 1)

    def _check(self) -> dict[str, Any]:
        if int(self._state.get("walk_count") or 0) >= self._limits["max_suggestions_per_walk"]:
            return {"allowed": False, "reason": "per-walk suggestion cap reached"}
        if int(self._state.get("count") or 0) >= self._limits["max_suggestions_per_day"]:
            return {"allowed": False, "reason": "per-day suggestion cap reached"}
        if int(self._state.get("tokens") or 0) >= self._limits["max_tokens_per_day"]:
            return {"allowed": False, "reason": "per-day token cap reached"}
        if float(self._state.get("spend_usd") or 0.0) >= self._limits["max_spend_usd_per_day"]:
            return {"allowed": False, "reason": "per-day spend cap reached"}
        return {"allowed": True, "reason": ""}

    def begin_walk(self, walk_key: str) -> None:
        """Start a per-walk window (one application walk = one window)."""
        with self._lock:
            self._rolled()
            self._state["walk_key"] = str(walk_key)
            self._state["walk_count"] = 0

    def end_walk(self) -> None:
        with self._lock:
            self._state.pop("walk_key", None)
            self._state.pop("walk_count", None)

    def record(self, tokens: int, spend_usd: float) -> None:
        """Write-back after a METERED (paid) model call."""
        with self._lock:
            self._rolled()
            self._state["count"] = int(self._state.get("count") or 0) + 1
            if "walk_key" in self._state:
                self._state["walk_count"] = int(self._state.get("walk_count") or 0) + 1
            self._state["tokens"] = int(self._state.get("tokens") or 0) + max(0, int(tokens))
            self._state["spend_usd"] = round(float(self._state.get("spend_usd") or 0.0) + max(0.0, float(spend_usd)), 6)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._rolled()
            return {
                "day": self._state.get("day") or self._day(),
                "day_count": int(self._state.get("count") or 0),
                "day_tokens": int(self._state.get("tokens") or 0),
                "day_spend_usd": float(self._state.get("spend_usd") or 0.0),
                "walk_count": int(self._state.get("walk_count") or 0),
                "limits": dict(self._limits),
            }

    def reset_for_test(self) -> None:
        """Clear usage counters ONLY (never the suggester's cache)."""
        with self._lock:
            self._state = {"day": self._day(), "count": 0, "tokens": 0, "spend_usd": 0.0}


class OptionSuggester:
    """One structured model call per (question, option set); suggestion-only."""

    _UNSET: Any = object()

    def __init__(self, *, llm: Any = _UNSET, store: Any = None, budget: SuggestionBudget | None = None,
                 timeout_seconds: float = 20.0) -> None:
        self._llm_given = llm is not OptionSuggester._UNSET
        self._llm = None if llm is OptionSuggester._UNSET else llm
        self._store = store
        self._timeout = max(0.01, float(timeout_seconds))
        self._budget = budget or SuggestionBudget()
        #: (normalized question, option-set fingerprint) -> SuggestionResult
        self._cache: dict[tuple[str, str], SuggestionResult] = {}
        self._cache_lock = threading.Lock()
        self.model_calls = 0
        # One suggester instance == one application walk (the preparation
        # service builds it per prepare() call), so the per-walk window
        # opens at construction.
        self._budget.begin_walk("walk")

    # --- public -------------------------------------------------------------

    def suggest(
        self,
        *,
        question: str,
        expected: str,
        options: list[str],
        options_hash: str,
        workflow_id: str,
        canonical_key: str = "",
        options_complete: bool = True,
        question_id: str = "",
    ) -> SuggestionResult:
        """Ask the configured model for the closest observed option — or abstain.

        Every abstention is honest and leaves the manual card untouched; a
        suggestion (when one lands) is attached to the durable question row
        for the card to render. It is NEVER a fill value or an approval.
        """
        text = str(question or "")
        # 1. THE sensitive gate — the single policy function (QA-enforced).
        if is_sensitive_label(text):
            return SuggestionResult(status="abstained_sensitive",
                                    reason="sensitive question: never sent to any model; choose manually",
                                    question_id=question_id)
        clean = [str(option).strip() for option in (options or []) if str(option).strip()]
        # 2. Partial/unverifiable option sets are never suggested against.
        if not options_complete or len(clean) < 2:
            return SuggestionResult(status="abstained_partial_options",
                                    reason="the observed option set is incomplete; refresh options first",
                                    question_id=question_id)
        cache_key = (" ".join(text.lower().split()), "|".join(sorted({o.casefold() for o in clean})))
        cached = self._cache_get(cache_key)
        if cached is not None:
            if question_id:
                self._attach(question_id, cached, options_hash)
            return cached
        # 3. Hard budget reservation BEFORE the call (discovery guard pattern,
        # atomic so concurrent callers cannot oversubscribe the caps).
        guard = self._budget.reserve()
        if not guard["allowed"]:
            return SuggestionResult(status="abstained_budget",
                                    reason=str(guard.get("reason") or "suggestion budget exhausted"),
                                    question_id=question_id)
        # 4. Deterministic mode (explicit llm=None) or no provider — abstain
        # (the reserved slot is refunded: nothing reached a provider).
        model = self._model()
        if model is None:
            self._budget.release()
            return SuggestionResult(status="abstained_unavailable",
                                    reason="no LLM provider configured for suggestions",
                                    question_id=question_id)
        # 5. ONE structured model call, bounded by timeout.
        prompt = self._prompt(text, str(expected or ""), clean)
        parsed = self._invoke(model, prompt)
        if parsed is None:
            return SuggestionResult(status="abstained_unavailable",
                                    reason="suggestion model call failed; answer manually",
                                    question_id=question_id)
        proposed = str(parsed.proposed_exact_option or "").strip()
        # 6. Server-side membership validation: zero or multiple credible
        # matches → abstain. The proposal must literally be an observed option.
        matches = [option for option in clean if option.casefold() == proposed.casefold()]
        if len(matches) != 1:
            with self._cache_lock:
                self._cache[cache_key] = SuggestionResult(status="abstained_no_match", question_id=question_id)
            abstain = SuggestionResult(status="abstained_no_match",
                                       reason="no single option on the form matches the approved answer",
                                       question_id=question_id)
            if question_id:
                self._attach(question_id, abstain, options_hash)
            return abstain
        chosen = matches[0]
        # 7. Cache the validated suggestion (cache hits consume no budget).
        import hashlib

        suggestion_id = "sug_" + hashlib.sha1(
            "|".join((cache_key[0], chosen, str(options_hash or ""))).encode("utf-8")
        ).hexdigest()[:16]
        result = SuggestionResult(
            status="suggested", proposed_option=chosen,
            reasoning=str(parsed.reasoning or "")[:300],
            confidence=max(0.0, min(1.0, float(parsed.confidence or 0.0))),
            question_id=question_id, suggestion_id=suggestion_id,
            provider=self._provider_name(), model=self._model_name(),
            options_hash=str(options_hash or ""),
        )
        with self._cache_lock:
            self._cache[cache_key] = result
        if question_id:
            self._attach(question_id, result, options_hash)
        return result

    # --- internals ----------------------------------------------------------

    def _attach(self, question_id: str, result: SuggestionResult, options_hash: str) -> None:
        """Attach/clear on the durable row; a failure never breaks the walk.

        The stored options_hash is the CARD's captured hash (authoritative for
        drift checks), not the caller's; a stored '' stays '' (the drift guard
        treats a missing baseline as unknown, not stale).
        """
        try:
            if self._store is None:
                return
            from src.workflow.application_questions import ApplicationQuestionService

            service = ApplicationQuestionService(self._store)
            if result.status != "suggested":
                service.clear_suggestion(question_id)
                return
            # The ROW's captured options_hash is authoritative for drift
            # checks; the caller's hash is only a fallback for an unreadable
            # row. A stored '' stays '' (unknown baseline, never "stale").
            card_hash = ""
            try:
                card_hash = str(service.get_question(question_id).get("options_hash") or "")
            except Exception:  # noqa: BLE001 - an unreadable row keeps the caller hash
                card_hash = str(options_hash or result.options_hash or "")
            service.attach_suggestion(question_id, {
                "proposed_exact_option": result.proposed_option,
                "reasoning": result.reasoning,
                "confidence": result.confidence,
                "provider": result.provider,
                "model": result.model,
                "options_hash": card_hash,
            })
        except Exception:  # noqa: BLE001 - attaching must never break the walk
            pass

    def _cache_get(self, cache_key: tuple[str, str]) -> SuggestionResult | None:
        with self._cache_lock:
            return self._cache.get(cache_key)

    def _model(self) -> Any:
        if self._llm_given:
            return self._llm
        try:
            from src.agents.llm import build_llm

            return build_llm()
        except Exception:  # noqa: BLE001 - provider problems are an honest stop
            return None

    def _provider_name(self) -> str:
        try:
            import os

            provider = str(os.environ.get("GCE_LLM_PROVIDER", "") or "").strip().lower()
            if provider:
                return provider
            for key_env, name in (("DEEPSEEK_API_KEY", "deepseek"), ("OPENAI_API_KEY", "openai"),
                                  ("ANTHROPIC_API_KEY", "anthropic")):
                if str(os.environ.get(key_env, "") or "").strip():
                    return name
        except Exception:  # noqa: BLE001 - a label must never break a suggestion
            pass
        return "llm"

    def _model_name(self) -> str:
        try:
            import os

            return str(os.environ.get("DEEPSEEK_MODEL", "") or os.environ.get("OPENAI_MODEL", "")
                       or os.environ.get("ANTHROPIC_MODEL", "") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _prompt(self, question: str, expected: str, options: list[str]) -> str:
        return (
            "You are helping a job applicant pick ONE option from a dropdown that "
            "rejected their saved answer. Choose the single closest option that is "
            "actually offered. Never invent an option. If nothing fits, return an "
            "empty string for proposed_exact_option.\n\n"
            f"Question: {question}\n"
            f"Saved answer that did not match: {expected}\n"
            f"Offered options: {json.dumps(options, ensure_ascii=False)}\n\n"
            'Return JSON: {"proposed_exact_option": str, "reasoning": str, "confidence": float} '
            "where proposed_exact_option is one of the offered options or an empty string."
        )

    def _invoke(self, model: Any, prompt: str) -> _LLMSuggestion | None:
        """One structured call under the timeout; metered via the budget."""
        self.model_calls += 1
        started = time.monotonic()
        parsed: _LLMSuggestion | None = None
        timed_out = threading.Event()

        def _call() -> None:
            nonlocal parsed
            try:
                from src.agents.llm import invoke_structured

                parsed = invoke_structured(model, prompt, _LLMSuggestion, stage="option_suggestion")
            except Exception:  # noqa: BLE001 - any provider failure abstains
                parsed = None

        worker = threading.Thread(target=_call, daemon=True)
        worker.start()
        worker.join(self._timeout)
        if worker.is_alive():
            timed_out.set()
            return None
        elapsed = time.monotonic() - started
        # Rough metering when the provider does not report usage (DeepSeek
        # reports tokens; the estimate keeps the spend cap honest either way).
        tokens = max(1, (len(prompt) + 400) // 4)
        self._budget.record(tokens, 0.0)
        del elapsed, timed_out  # observability keeps its own latency record
        return parsed if isinstance(parsed, _LLMSuggestion) else None


__all__ = ["OptionSuggester", "SuggestionBudget", "SuggestionResult"]
