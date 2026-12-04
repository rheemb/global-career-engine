"""W14 — LLM free-text answer drafter (plan 10 §7): safe by design.

For open questions ("Why do you want to work here?", "Describe your relevant
experience") the drafter generates ONE draft from the candidate's OWN evidence
(profile, approved answers) plus the stored job description. The draft is
tagged ``source=llm_draft`` and returned as a NEEDS_INPUT resolution — it is
recorded on the durable question row so the Needs-Input card renders it
**pre-filled**, but it is never a fill value: the loop cannot auto-apply it
and a submission can never ride an unsaved draft. The operator edits/confirms
→ Save (their save becomes a normal ``user_response`` answer and the plan
version bumps on rebuild — the stale-plan guard already forces re-review).

Grounding mirrors the claim-validation posture: the model may only restate
facts present in the evidence corpus. Python validates the draft
deterministically — every multi-digit number must exist in the evidence (no
invented metrics) and content-word overlap must clear a floor — and discards
anything that fails. Sensitive classes are excluded by the ONE policy
function (``llm_resolve.is_sensitive_label``); the drafter inherits it and
never sends a sensitive question to the model.

Cost/caching (plan §7): one in-run cache keyed by canonical question — repeat
pages never re-call the model — and the persisted question row prevents a
re-call for the same question on later runs (the row already carries the
draft). Structured output flows through the same ``run_chain`` /
``invoke_structured`` boundary as the C4 choice resolver, so the W10 cost
guards apply.
"""

from __future__ import annotations

import json
import hashlib
from src.agents.answer_privacy import private_profile_context, private_values, sanitize, safe_answer_items, private_draft_category
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from src.agents.answer_resolver import QuestionResolution, ResolutionStatus
from src.agents.llm_resolve import is_sensitive_label

#: Conservative draft length cap (Q17: fixed conservative prompt for now).
MAX_DRAFT_CHARS = 1200

#: Minimum fraction of the draft's content words that must exist in the
#: evidence corpus (grounding floor — below it the draft is discarded).
MIN_OVERLAP_RATIO = 0.35

#: Controls the drafter may ever draft for; everything else (selects, files,
#: radios) belongs to the choice resolver / slot policy.
FREE_TEXT_CONTROLS = frozenset({"textbox", "textarea", "combobox"})

_CONTENT_WORD = re.compile(r"[a-z][a-z-]{3,}")
_MULTI_DIGIT = re.compile(r"\d{2,}")

#: Sentinel distinguishing "no model injected" (may build from env) from an
#: explicit ``llm=None`` (deterministic: the drafter never calls a model).
_UNSET: Any = object()


class _LLMFreeTextDraft(BaseModel):
    """Schema for the single draft model call."""

    model_config = ConfigDict(extra="forbid")

    answer: str = ""
    grounding: list[str] = Field(default_factory=list)
    confidence: float = 0.0


class FreeTextDrafter:
    """Evidence-grounded free-text drafts — NEEDS_INPUT resolutions only."""

    def __init__(
        self,
        *,
        llm: Any = _UNSET,
        profile: Any = None,
        jd_text: str = "",
        max_chars: int = MAX_DRAFT_CHARS,
    ) -> None:
        self._llm_given = llm is not _UNSET
        self._llm = None if llm is _UNSET else llm
        self.profile = profile
        self.jd_text = str(jd_text or "")
        self.max_chars = max(1, int(max_chars))
        self._cache: dict[str, str] = {}
        self.model_calls = 0

    # --- public -------------------------------------------------------------

    @private_profile_context
    def draft(
        self,
        question_text: str,
        *,
        control: str = "",
        options: list[str] | None = None,
        canonical_key: str = "",
        confidence: float = 0.0,
    ) -> QuestionResolution:
        """A NEEDS_INPUT resolution for ``question_text``, with a draft when safe.

        The returned resolution ALWAYS has ``status=NEEDS_INPUT`` — callers may
        check ``source == "llm_draft"`` to know a reviewable draft is attached
        (``answer`` holds the draft text). No draft: ``source=""`` and the
        honest reason.
        """
        question = str(question_text or "").strip()
        # 1. THE sensitive gate — the single policy function, inherited. A
        # sensitive question never reaches the model in any code path.
        if is_sensitive_label(question) or private_draft_category(question, canonical_key):
            return self._needs(question, "sensitive question: human input only (policy exclusion)", canonical_key)
        # 2. Structural gates: never a question that has options (the select
        # resolver owns those), and free-text controls only.
        if [str(o) for o in (options or []) if str(o).strip()]:
            return self._needs(question, "options present: the choice resolver owns this field", canonical_key)
        if control and control not in FREE_TEXT_CONTROLS:
            return self._needs(question, "not a free-text question; the drafter does not own this control", canonical_key)
        # 3. Deterministic mode (explicit llm=None) — no draft, honest stop.
        if self._llm_given and self._llm is None:
            return self._needs(question, "drafter is disabled (deterministic mode)", canonical_key)
        cache_key = " ".join(str(sanitize(question)).lower().split())
        if not cache_key:
            return self._needs(question, "empty question", canonical_key)
        cache_key = hashlib.sha256((cache_key + "\n" + self._evidence_text()).encode()).hexdigest()
        # 4. In-run cache: the same canonical question is drafted once per run.
        cached = self._cache.get(cache_key)
        if cached is not None:
            return self._resolution(question, cached, canonical_key, confidence)
        model = self._model()
        if model is None:
            return self._needs(question, "no LLM provider configured for the drafter", canonical_key)
        evidence = self._evidence_text()
        if not evidence.strip():
            return self._needs(question, "no candidate evidence available to ground a draft", canonical_key)
        # 5. ONE structured model call (same boundary as the choice resolver).
        prompt = self._prompt(str(sanitize(question)), evidence)
        parsed = self._invoke(model, prompt)
        if parsed is None:
            return self._needs(question, "draft model call failed; human input required", canonical_key)
        answer = str(parsed.answer or "").strip()
        if sanitize(answer) != answer:
            return self._needs(question, "draft contains private data; human input required", canonical_key)
        # 6. Deterministic grounding validation — the model cannot be trusted
        # to police itself; invented metrics or ungrounded prose are discarded.
        ok, why = self._validate_grounding(answer)
        if not ok:
            return self._needs(question, f"draft rejected: {why}", canonical_key)
        self._cache[cache_key] = answer
        return self._resolution(question, answer, canonical_key, confidence)

    # --- internals ----------------------------------------------------------

    def _model(self) -> Any:
        if self._llm is not None:
            return self._llm
        try:
            from src.agents.llm import build_llm

            return build_llm()
        except Exception:  # noqa: BLE001 - provider problems are an honest stop
            return None

    def _invoke(self, model: Any, prompt: str) -> _LLMFreeTextDraft | None:
        self.model_calls += 1

        def _chain(_inputs: Any) -> Any:
            from src.agents.llm import invoke_structured

            return invoke_structured(model, prompt, _LLMFreeTextDraft, stage="answer_drafter")

        try:
            from src.agents.observability import run_chain

            parsed, _invocation = run_chain(_chain, prompt, stage="answer_drafter", agent="answer_drafter")
            return parsed if isinstance(parsed, _LLMFreeTextDraft) else None
        except Exception:  # noqa: BLE001 - a broken model call degrades honestly
            return None

    def _prompt(self, question: str, evidence: str) -> str:
        return (
            "You are drafting a job-application answer for a candidate, in their voice.\n"
            "Rules:\n"
            "- Use ONLY facts present in the candidate evidence and job description below.\n"
            "- Never invent employers, dates, metrics, numbers, tools, or claims.\n"
            "- First person, professional, specific, concise.\n"
            f"- At most {self.max_chars} characters.\n"
            "- If the evidence cannot support a substantive answer, return an empty answer.\n\n"
            f"Question: {question}\n\n"
            f"Candidate evidence and job description:\n{evidence}\n\n"
            'Return JSON: {"answer": str, "grounding": [str], "confidence": float} '
            "where grounding lists the evidence lines each claim restates."
        )

    def _evidence_text(self) -> str:
        """The candidate's own facts (profile + approved answers) plus the JD."""
        lines: list[str] = []
        profile = self.profile
        if profile is not None:
            headline = str(getattr(profile, "headline", "") or "")
            if headline:
                lines.append(f"Headline: {headline}")
            for skill in list(getattr(profile, "skills", []) or [])[:30]:
                lines.append(f"Skill: {skill}")
            for job in list(getattr(profile, "employment", []) or [])[:10]:
                summary = str(getattr(job, "summary", "") or "")
                lines.append(
                    f"Employment: {getattr(job, 'employer', '')} — {getattr(job, 'title', '')}"
                    f" ({getattr(job, 'start_date', '')} to {getattr(job, 'end_date', '')})"
                    + (f": {summary}" if summary else "")
                )
            for edu in list(getattr(profile, "education", []) or [])[:6]:
                lines.append(f"Education: {getattr(edu, 'institution', '')} — {getattr(edu, 'degree', '')}")
            for cert in list(getattr(profile, "certifications", []) or [])[:10]:
                lines.append(f"Certification: {cert}")
            for project in list(getattr(profile, "projects", []) or [])[:8]:
                lines.append(f"Project: {getattr(project, 'name', '')}" + (f": {getattr(project, 'summary', '') or ''}" if str(getattr(project, "summary", "") or "") else ""))
            for key, value in safe_answer_items(profile):
                lines.append(f"Approved answer ({key}): {value}")
        # A job describes the employer's needs, not the candidate's experience.
        private = private_values(profile)
        lines = [str(sanitize(line, private=private)) for line in lines]
        # Labels and redaction markers are not candidate facts either.
        if not any(re.search(r"[A-Za-z0-9]", line.partition(":")[2]
                             .replace("[REDACTED]", "").replace(" to ", " "))
                   for line in lines):
            return ""
        if self.jd_text:
            lines.append("Job description (excerpt): " + self.jd_text[:2000])
        return str(sanitize("\n".join(line for line in lines if line and line.strip()), private=private_values(profile)))

    def _validate_grounding(self, answer: str) -> tuple[bool, str]:
        if not answer:
            return False, "the model returned an empty draft"
        if len(answer) > self.max_chars:
            return False, f"draft exceeds the {self.max_chars}-character cap"
        corpus = self._evidence_text()
        # No invented numbers: every multi-digit run in the draft must exist
        # in the evidence corpus (metrics, dates, percentages included).
        corpus_digits = set(_MULTI_DIGIT.findall(corpus))
        for number in _MULTI_DIGIT.findall(answer):
            if number not in corpus_digits:
                return False, f"invented or unverified number ({number}) — drafts may only restate evidence"
        # Grounding floor: enough of the draft's content words must exist in
        # the corpus for the answer to count as a restatement, not a invention.
        corpus_words = set(_CONTENT_WORD.findall(corpus.lower()))
        answer_words = set(_CONTENT_WORD.findall(answer.lower()))
        if not answer_words:
            return False, "draft has no substantive content"
        overlap = sum(1 for word in answer_words if word in corpus_words)
        if overlap / len(answer_words) < MIN_OVERLAP_RATIO:
            return False, "draft is not grounded in the candidate's evidence"
        return True, ""

    def _resolution(self, question: str, answer: str, canonical_key: str, confidence: float) -> QuestionResolution:
        return QuestionResolution(
            status=ResolutionStatus.NEEDS_INPUT,
            question_text=question,
            canonical_key=canonical_key,
            confidence=max(0.0, min(1.0, float(confidence or 0.0))),
            answer=answer,
            source="llm_draft",
            source_reference="free_text_drafter",
            reason="llm draft prepared for human review — edit and save to continue",
            sensitive=False,
            options=[],
        )

    def _needs(self, question: str, reason: str, canonical_key: str) -> QuestionResolution:
        return QuestionResolution(
            status=ResolutionStatus.NEEDS_INPUT,
            question_text=question,
            canonical_key=canonical_key,
            answer=None,
            source="",
            reason=reason,
            sensitive=is_sensitive_label(question) or private_draft_category(question, canonical_key),
            options=[],
        )


__all__ = [
    "FREE_TEXT_CONTROLS",
    "FreeTextDrafter",
    "MAX_DRAFT_CHARS",
    "MIN_OVERLAP_RATIO",
]
