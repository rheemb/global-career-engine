"""Constrained application-browser agent (Phase 2).

The agent runs a deterministic OBSERVE -> ACT -> OBSERVE loop over bounded
browser tools. It owns page structure, control interaction, multi-step
traversal, and stop conditions. It does NOT own candidate facts, answer
values, policy, or grants: values come from an injected answer provider
(fixture values in Phase 2; the AnswerResolver in Phase 3).

Safety: the agent has no submit capability. Continue/Next controls are
actuated through the ``continue`` tool, which refuses submit-like controls
server-side; reaching a final-submit control yields READY_FOR_FINAL_REVIEW
without any click. CAPTCHA/login/verification yield BLOCKED, never bypassed.
"""

from __future__ import annotations

import hashlib
import itertools
import logging
import os
import re
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from src.workflow.account_access import Route, decide_route, registration_knowledge, registration_refusal
from src.workflow.account_attempts import AttemptLog
from src.workflow.browser_bridge import BrowserBridge, BrowserToolError, EventSink
from src.workflow.browser_models import BrowserField, PageState

logger = logging.getLogger("agents.application_browser")

STATUS_READY = "READY_FOR_FINAL_REVIEW"
STATUS_NEEDS_INPUT = "NEEDS_INPUT"
STATUS_BLOCKED = "BLOCKED"
STATUS_FAILED = "FAILED"

FILLABLE_CONTROLS = frozenset({
    "textbox", "textarea", "select", "multiselect", "combobox", "listbox",
    "radio", "checkbox", "toggle", "file_upload",
})


class NeedsInputForField(Exception):
    """The answer provider cannot supply a value for this field."""

    def __init__(self, field: BrowserField, reason: str = "") -> None:
        super().__init__(reason or f"no approved answer for field: {field.label or field.field_id}")
        self.field = field
        self.reason = reason


class AnswerProvider(Protocol):
    def __call__(self, field: BrowserField, state: PageState) -> Any:
        ...


def _norm(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def _is_review_page(state: PageState, fields: list) -> bool:
    """A read-only Review summary is never editable history (defect 2)."""
    from src.agents.ats_flow import classify_application_section

    return classify_application_section(
        [_norm(h) for h in _active_headings(state)], buttons=list(state.buttons or []), fields=fields,
    ) == 'review'


def _active_headings(state: PageState) -> list[str]:
    active = getattr(state, 'active_headings', None)
    return list(active if active is not None else (getattr(state, 'headings', []) or []))

def is_verification_field(field: BrowserField) -> bool:
    text = _norm(" ".join((field.label, field.group_label or "", field.name or "", field.placeholder or "")))
    return any(term in text for term in ("verification code", "security code", "one-time code", "one time code", "one-time passcode", "otp", "2fa", "two-factor code", "authentication code"))

def _field_key(field: BrowserField) -> str:
    """Stable question identity within a page: normalized text|control|name."""
    return f"{_norm(field.group_label or field.label)}|{field.control}|{field.name or ''}"


def _identity_key(field: BrowserField) -> str:
    """Page-entry identity that survives a populated dropdown's label change (defect 3).

    A populated combo-like control's accessible label mutates to its selected
    value. Without a group label, the label-based key drifted and the same
    questionnaire page became a new context on reopen. Named combo-like controls
    key on their stable name (plus group label when present), as ``_signature``
    does; every other control keeps ``_field_key`` so stored contexts stay valid.
    """
    if field.name and field.control in {"combobox", "select", "multiselect", "listbox"}:
        return f"{_norm(field.group_label or '')}|{field.control}|{field.name}"
    return _field_key(field)


def _signature(field: BrowserField) -> str:
    # W23g (GE): questionnaire combos MUTATE their label on selection (the
    # aria-label reflects the chosen value: "State Arizona Required"), so a
    # label-based signature made the just-filled control look brand-new on
    # re-observe — the walk re-asked every combo it had just answered and
    # stopped on its own needs. For named combo-like controls the name
    # attribute is the stable identity (radios keep the label+name form —
    # one signature per option).
    # W23g (GE live :48): Workday questionnaire combos on one page can SHARE
    # one name attribute and one aria-label ("Select One Required") — the
    # fieldset legend (group_label, the question text) is the only per-question
    # identity. A name-only signature collapsed all 7 AQ combos into one:
    # the first fill marked the rest "already filled" and they were skipped
    # (live: Save threw required-field errors on exactly the untouched
    # questions). group_label is static per question — only the BUTTON label
    # mutates on selection, and it is not part of this signature.
    if field.name and field.control in {"combobox", "select", "multiselect", "listbox"}:
        return "|".join([field.control, _norm(field.name), _norm(field.group_label or ""), field.frame])
    if field.control == 'radio' and (field.group_label or field.name):
        # One selection per QUESTION, not one global 'Yes'/'No' signature.
        return '|'.join(['radio', _norm(field.group_label or ''), _norm(field.name or ''), field.frame])
    if field.group_label and field.group_label != field.label:
        return '|'.join([_norm(field.group_label), _norm(field.label), field.control, _norm(field.name or ''), field.frame])
    return "|".join([_norm(field.label), field.control, _norm(field.name or ""), field.frame])


def _echo_matches(echoed: str, basename: str) -> bool:
    """W12: case-insensitive basename match (mirror of ats-helpers.mjs)."""
    echoed_base = str(echoed or "").replace("\\", "/").split("/")[-1].strip().lower()
    file_base = str(basename or "").replace("\\", "/").split("/")[-1].strip().lower()
    if not echoed_base or not file_base:
        return False
    stem = file_base.rsplit(".", 1)[0]
    return echoed_base == file_base or (bool(stem) and stem in echoed_base)


@dataclass
class AnswerNeed:
    label: str
    field_id: str
    control: str
    reason: str
    #: W23g: only a REQUIRED unknown blocks the walk (GE: the optional
    #: Suffix dropdown parked the whole run before Save). Optional unknowns
    #: stay visible/answerable but the page's own validation is the floor.
    required: bool = True


@dataclass
class FilledField:
    field_id: str
    label: str
    control: str
    value: Any


@dataclass
class BrowserPreparation:
    status: str
    filled: list[FilledField] = field(default_factory=list)
    discovered: int = 0
    steps: int = 0
    #: W6 (G15): the wizard step the loop is on (doc 04 §4.1.5 observability).
    current_step: int = 0
    needs: list[AnswerNeed] = field(default_factory=list)
    blocker: str = ""
    reason: str = ""
    final_fingerprint: str = ""
    submitted: bool = False
    events: list[dict[str, Any]] = field(default_factory=list)
    #: W11: browser storage state captured at session close (cookies +
    # localStorage only) so a later run for the same ATS tenant can re-enter
    # signed-in. Never logged; persisted only when session persistence is on.
    storage_state: dict[str, Any] | None = None
    #: W19: this run re-entered with a persisted tenant session (set by the
    # preparation service; visibility only — never affects the safety spine).
    resumed_session: bool = False
    #: S8-B07: an honest Phase 8B stop was made at a Phase 8C section boundary
    #: (Voluntary Disclosures / Self-Identification). Questions phase is done;
    #: the next section is left unforwarded for the operator/next phase.
    #: S8-C04/E: True only when the ACTIVE Review state was independently
    #: verified (Review section proven, required questions and validation
    #: blockers resolved). READY without this flag means the questionnaire is
    #: complete with a submit control observed but no separate Review title.
    at_boundary: bool = False
    review_verified: bool = False
    icims_review: dict[str, Any] = field(default_factory=dict)
    lever_review: dict[str, Any] = field(default_factory=dict)


class FixtureAnswerProvider:
    """Deterministic label -> value answers for Phase 2 browser tests only."""

    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = {_norm(k): v for k, v in answers.items()}

    def __call__(self, field: BrowserField, state: PageState) -> Any:
        key = _norm(field.label)
        if key in self.answers:
            return self.answers[key]
        if field.group_label and _norm(field.group_label) in self.answers:
            # Radio/checkbox groups share one question across options; the
            # value names the option to select.
            return self.answers[_norm(field.group_label)]
        if field.group and _norm(field.group) in self.answers:
            return self.answers[_norm(field.group)]
        raise NeedsInputForField(field)


class ResolverAnswerProvider:
    """Phase 3 provider: answer values come only from AnswerResolver outputs."""

    def __init__(self, resolver: Any, *, question_service: Any = None, workflow_id: str = "", plan_id: str = "", resume_path: str = "", resume_digest: str = "", resume_upload_authority: Callable[..., tuple[bool, str]] | None = None, page_resolver: Any = None, job_country: str = "", city: str = "", drafter: Any = None, suggester: Any = None) -> None:
        self.resolver = resolver
        self.question_service = question_service
        self.workflow_id = workflow_id
        if hasattr(self.resolver, 'workflow_id'):
            self.resolver.workflow_id = workflow_id
        self.plan_id = plan_id
        self.resume_path = resume_path
        self.resume_digest = resume_digest
        self.resume_upload_authority = resume_upload_authority
        self.employment = list(getattr(getattr(resolver, 'profile', None), 'employment', []) or [])
        self.education = list(getattr(getattr(resolver, 'profile', None), 'education', []) or [])
        self.resolutions: list[Any] = []
        self.question_ids: dict[str, str] = {}
        self._qualified_bindings: dict[str, Any] = {}
        # W6 (C4): optional page-batch resolver (one model call per page).
        self.page_resolver = page_resolver
        self.job_country = str(job_country or "")
        self.city = str(city or "")
        self.llm_resolved: dict[str, Any] = {}
        self.page_resolutions: dict[str, Any] = {}
        # S8-B02: the walk's current questionnaire page context. Every
        # production recording path persists it, so identical wording on
        # different pages stays in distinct rows (P1-1).
        self.page_context = ""
        # W14 (plan 10 §7): optional free-text drafter — produces reviewable
        # drafts on the NEEDS_INPUT path; NEVER a fill value (the loop cannot
        # auto-apply one; the operator's Save creates the user_response).
        self.drafter = drafter
        # Astra-G3: optional suggestion-only mismatch suggester. Attached
        # suggestions are card metadata — never a fill value or an approval.
        self.suggester = suggester

    def set_page_context(self, context: str) -> None:
        """S8-B02: the walk sets the current questionnaire page before fills."""
        normalized = " ".join(str(context or "").lower().split())
        if normalized != self.page_context:
            self.llm_resolved.clear()
            self.page_resolutions.clear()
        self.page_context = normalized
        if hasattr(self.resolver, 'page_context'):
            self.resolver.page_context = normalized

    def __call__(self, field: BrowserField, state: PageState) -> Any:
        self._qualified_bindings.pop(field.field_id,None)
        if field.control == "file_upload" and self.resume_path:
            return self.resume_path
        resolution = self.resolver.resolve_field(field, state)
        page_result = self.page_resolutions.get(field.field_id)
        if (page_result is not None and page_result.strategy == 'needs_input' and not resolution.sensitive
                and getattr(resolution.status, 'value', resolution.status) != 'RESOLVED'):
            resolution = resolution.model_copy(update={'reason': page_result.reason})
        self.resolutions.append(resolution)
        if self.question_service is not None and self.workflow_id:
            try:
                question_id = self.question_service.record_resolution(
                    workflow_id=self.workflow_id,
                    plan_id=self.plan_id,
                    field=field,
                    resolution=resolution,
                    context=self.page_context,
                )
                self.question_ids[field.field_id] = question_id
            except Exception:  # noqa: BLE001 - resolution must remain available
                if getattr(resolution,'fact_references',None):
                    # A qualified reusable answer without its durable source
                    # binding is not an executable browser value.
                    from src.agents.answer_resolver import ResolutionStatus
                    self.resolutions.append(resolution.model_copy(update={'status':ResolutionStatus.NEEDS_INPUT,
                        'answer':None,'reason':'qualified source provenance could not be persisted','issue_kind':'scope_conflict'}))
                    raise NeedsInputForField(field,'qualified source provenance could not be persisted')
        status = getattr(resolution.status, "value", resolution.status)
        if status != "RESOLVED":
            # W6 (C4): a page-batch resolution for this field counts as an
            # approved answer — it was validated against the field's own
            # options and cached to the vault by the resolver. It is recorded
            # durably with source=llm_batch so the plan builder can pin the
            # strategy (a change in resolutions = a new plan version).
            page_value = self.llm_resolved.get(field.field_id)
            if page_value not in (None, "") and not resolution.sensitive and resolution.issue_kind != 'scope_conflict':
                self.llm_resolved.pop(field.field_id, None)
                from src.agents.answer_resolver import ResolutionStatus
                page_result = self.page_resolutions.pop(field.field_id, None)
                resolved = resolution.model_copy(update={
                    "status": ResolutionStatus.RESOLVED,
                    "answer": page_value,
                    "source": getattr(page_result, 'strategy', 'llm_batch'),
                    "source_reference": getattr(page_result, 'reason', '') or "page_batch_choice",
                    "confidence": max(0.9, float(resolution.confidence or 0.0)),
                })
                self.resolutions.append(resolved)
                if self.question_service is not None and self.workflow_id:
                    try:
                        question_id = self.question_service.record_resolution(
                            workflow_id=self.workflow_id,
                            plan_id=self.plan_id,
                            field=field,
                            resolution=resolved,
                            context=self.page_context,
                        )
                        self.question_ids[field.field_id] = question_id
                    except Exception:  # noqa: BLE001 - resolution must remain available
                        pass
                return page_value
            # W14 (plan 10 §7): free-text questions get an evidence-grounded
            # DRAFT recorded on the durable question row (source=llm_draft) so
            # the Needs-Input card renders pre-filled — then the honest stop.
            # The draft itself never reaches the loop as a value.
            if self.drafter is not None:
                try:
                    draft = self.drafter.draft(
                        resolution.question_text or field.label or field.name or field.field_id,
                        control=field.control,
                        options=list(getattr(resolution, "options", []) or []),
                        canonical_key=str(resolution.canonical_key or ""),
                        confidence=float(resolution.confidence or 0.0),
                    )
                except Exception:  # noqa: BLE001 - the drafter must never break the walk
                    draft = None
                if draft is not None and str(getattr(draft, "source", "") or "") == "llm_draft":
                    self.resolutions.append(draft)
                    if self.question_service is not None and self.workflow_id:
                        try:
                            question_id = self.question_service.record_resolution(
                                workflow_id=self.workflow_id,
                                plan_id=self.plan_id,
                                field=field,
                                resolution=draft,
                                context=self.page_context,
                            )
                            self.question_ids[field.field_id] = question_id
                        except Exception:  # noqa: BLE001 - recording must not break the stop
                            pass
                    raise NeedsInputForField(field, draft.reason or "llm draft prepared for human review")
            raise NeedsInputForField(field, resolution.reason or status)
        if resolution.fact_references:
            self._qualified_bindings[field.field_id]=resolution
        return resolution.answer

    def validate_before_fill(self, field: BrowserField, state: PageState, value: Any) -> bool:
        previous=self._qualified_bindings.get(field.field_id)
        if previous is None:return True
        current=self.resolver.resolve_field(field,state)
        if current.status.value!='RESOLVED' or current.answer!=value or current.fact_references!=previous.fact_references:
            from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
            need=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=previous.question_text,
                canonical_key=previous.canonical_key,reason='qualified experience source changed before actuation',
                required=field.required,issue_kind='scope_conflict')
            self.resolutions.append(need)
            if self.question_service is not None:
                self.question_service.record_resolution(workflow_id=self.workflow_id,plan_id=self.plan_id,field=field,resolution=need,context=self.page_context)
            raise NeedsInputForField(field,need.reason)
        return True

    def record_workday_source_selection(self, field: BrowserField, value: str, strategy: str,
                                        state: PageState) -> None:
        if self.question_service is None or not self.workflow_id:
            return
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus, _question_text

        resolution = QuestionResolution(
            status=ResolutionStatus.RESOLVED, question_text=_question_text(field),
            canonical_key='how_heard', answer=value, source='workday_source_policy',
            source_reference=f'owned source selection: {strategy}', required=field.required,
            options=[value], ats='workday',
        )
        self.question_service.reconcile_verified_field(
            self.workflow_id, field, resolution, context=self.page_context, state=state,
        )
        self.question_service.record_resolution(
            workflow_id=self.workflow_id, plan_id=self.plan_id, field=field,
            resolution=resolution, context=self.page_context,
        )

    def source_for(self, field: BrowserField) -> str:
        from src.agents.answer_resolver import _question_text

        question = _question_text(field)
        for resolution in reversed(self.resolutions):
            if resolution.question_text == question:
                return str(resolution.source or resolution.expected_source or 'approved_answer')
        return 'approved_answer'

    def record_needs_for(self, field: Any, reason: str, *, options: list[str] | None = None,
                         expected: Any = None, source: str = '', complete: bool = True,
                         validation_message: str = '', context: str = '') -> bool:
        """W23g (GE): a fill-time option miss demotes the question to needs.

        The resolver may approve a value that this control does not offer
        (prose work-authorization answers on a Yes/No questionnaire combo —
        options are unknowable while the popup is closed). The question row
        was already recorded as RESOLVED; flip it back to an answerable
        needs-input so the operator can answer the REAL question text. Only
        ``user_response`` rows are protected by the service's upsert — an
        engine-recorded resolution is always demotable.
        """
        if self.question_service is None or not self.workflow_id:
            return
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus, _question_text

        # Keep the row's canonical key (the upsert would otherwise blank it);
        # the text-matched human replay does not need it, but reusable-answer
        # saves do.
        key = ""
        try:
            for row in self.question_service.list_questions(self.workflow_id):
                if str(row.get("browser_field_id") or "") == str(getattr(field, "field_id", "")):
                    key = str(row.get("canonical_key") or "")
                    break
        except Exception:  # noqa: BLE001 - a missing key only disables reuse
            key = ""
        resolution = QuestionResolution(
            status=ResolutionStatus.NEEDS_INPUT,
            question_text=_question_text(field),
            canonical_key=key,
            reason=str(reason or "approved answer does not match this control's options"),
            required=bool(getattr(field, "required", False)),
            options=[str(o) for o in (options or [])],
            expected_answer=expected, expected_source=source,
            mismatch=True, options_complete=complete,
            validation_message=validation_message,
        )
        question_id = self.question_service.record_resolution(
            workflow_id=self.workflow_id,
            plan_id=self.plan_id,
            field=field,
            resolution=resolution,
            context=context,
        )
        self.question_ids[getattr(field, "field_id", "")] = question_id
        self._request_suggestion(question_id, resolution)
        # False = the row stayed RESOLVED (protected user_response): the
        # caller must not raise a blocking need for a question the UI shows
        # as already answered.
        try:
            row = self.question_service.get_question(question_id)
        except Exception:  # noqa: BLE001 - unknown status: let the need stand
            return True
        status = str((row or {}).get("status") or "")
        return status in {"needs_input", "ambiguous", ""}

    def _request_suggestion(self, question_id: str, resolution: Any) -> None:
        """Astra-G3: advisory DeepSeek suggestion for a non-sensitive mismatch.

        Best-effort and budget-gated inside the suggester: any abstention or
        failure leaves the plain manual card. The suggestion is card metadata
        only — it never blocks, never auto-selects, never becomes an answer.
        """
        suggester = getattr(self, "suggester", None)
        if suggester is None or not question_id:
            return
        try:
            suggester.suggest(
                question=str(resolution.question_text or ""),
                expected=str(resolution.expected_answer if resolution.expected_answer is not None else ""),
                options=[str(o) for o in (resolution.options or [])],
                options_hash="",
                workflow_id=str(self.workflow_id or ""),
                canonical_key=str(resolution.canonical_key or ""),
                options_complete=bool(resolution.options_complete),
                question_id=str(question_id),
            )
        except Exception:  # noqa: BLE001 - suggestions never break the walk
            pass

    def record_validation_for(self, field: BrowserField, message: str, *, expected: Any = None,
                              source: str = '', context: str = '') -> bool:
        """A verified page error is a new, editable question, not a silent stop."""
        if self.question_service is None or not self.workflow_id:
            return False
        from src.agents.answer_resolver import QuestionResolution, ResolutionStatus, _question_text

        key = ''
        try:
            for row in reversed(self.question_service.list_questions(self.workflow_id)):
                if row.get('question') == _question_text(field) and row.get('control') == field.control:
                    key = str(row.get('canonical_key') or '')
                    if expected is None:
                        human = self.question_service._human_answer(str(row['question_id']))
                        if human is not None:
                            expected = json.loads(str(human['value_json']))
                            source = 'user_response'
                    break
        except Exception:  # noqa: BLE001 - missing provenance never hides error
            pass
        result = self.question_service.record_resolution(
            workflow_id=self.workflow_id, plan_id=self.plan_id, field=field,
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,
                                          question_text=_question_text(field), canonical_key=key,
                                          reason='page rejected the entered value', issue_kind='validation_error',
                                          validation_message=str(message)[:300], expected_answer=expected,
                                          expected_source=source, required=field.required,
                                          options=[str(o.label or o.value) for o in field.options],
                                          options_complete=field.options_complete),
            context=(context or self.page_context),
        )
        self.question_ids[field.field_id] = result
        return str(self.question_service.get_question(result).get('status') or '') in {'needs_input', 'ambiguous'}

    def prepare_page(self, fields: Any, state: Any, fingerprint: str = "") -> None:
        """W6 (C4): one batched resolution pass for this page's leftover selects.

        Called by the agent before the per-field walk. Non-select/radio fields,
        sensitive labels, and already-resolvable fields are filtered by the
        resolver itself; results land in ``llm_resolved`` keyed by field_id.
        """
        if self.page_resolver is None:
            return
        self.llm_resolved.clear()
        self.page_resolutions.clear()
        candidates = []
        approved = {}
        for field in fields:
            if field.control not in {"select", "radio", "combobox", "listbox", "multiselect"}:
                continue
            options = [str(opt.label or opt.value) for opt in field.options if not opt.disabled]
            if not options:
                continue
            # Use the normal resolver's current vault/profile precedence and
            # scope checks before exposing anything to an optional model.
            result = self.resolver.resolve_field(field)
            if getattr(result.status, 'value', result.status) == 'RESOLVED' or result.sensitive or result.issue_kind == 'scope_conflict':
                continue
            key = result.canonical_key or field.group_label or field.label or field.name or field.field_id
            if result.expected_answer not in (None, ''):
                approved[key] = result.expected_answer
            else:
                from src.agents.answer_resolver import _profile_value
                value, _ = _profile_value(self.resolver.profile, key)
                if value not in (None, ''):
                    approved[key] = value
            candidates.append({
                "field_id": field.field_id,
                "label": field.group_label or field.label or field.name or field.field_id,
                "options": options,
                'control': field.control,
                'options_complete': field.options_complete,
            })
        if not candidates:
            return
        context: dict[str, str] = {}
        if self.job_country:
            context["country"] = self.job_country
        context['workflow_id'] = self.workflow_id
        context['page_context'] = self.page_context
        if self.city:
            context["city"] = self.city
        for resolution in self.page_resolver.resolve_page(candidates, approved_answers=approved, chain_context=context):
            self.page_resolutions[resolution.field_id] = resolution
            if resolution.strategy in {"vault", "exact", "containment", "llm_batch", "formatted"} and resolution.value:
                self.llm_resolved[resolution.field_id] = resolution.value


# Plan 8: bounded polling for a sign-in panel that paints after the header toggle.
SIGNIN_PANEL_POLL_ATTEMPTS = 10
SIGNIN_PANEL_POLL_MS = 1000

class ApplicationBrowserAgent:
    """Bounded observe/act/observe driver over :class:`BrowserBridge` tools."""

    def __init__(
        self,
        bridge: BrowserBridge,
        answers: AnswerProvider,
        *,
        max_steps: int = 25,
        max_field_attempts: int = 2,
        max_stall_retries: int = 3,
        event_sink: EventSink | None = None,
        session_id: str = "",
        collect_mode: bool = False,
        #: W11: browser storage state captured at session close (cookies +
        # localStorage only) so a later run for the same ATS host can re-enter
        # signed-in. Never logged; persisted only when session persistence is on.
        storage_state: dict[str, Any] | None = None,
        current_url: str = "",
        account_only: bool = False,
        application_guard: Any = None,
        #: Durable record of account creation. Creation is refused without it, and an
        # uncertain creation blocks any later creation for the same tenant.
        attempt_log: AttemptLog | None = None,
        attempt_tenant: str = "",
        #: S8-C/D: authorized Phase 8C disclosure flow. False (default) keeps
        # the 8B-only boundary: the walk stops honestly before Voluntary
        # Disclosures / Self-Identification. True processes those sections
        # through the SAME actuators and answer policy (explicit approved
        # answers only) and continues to the verified Review boundary.
        include_disclosures: bool = False,
    ) -> None:
        self.bridge = bridge
        self.answers = answers
        self._reset_needs: dict[str, AnswerNeed] = {}
        self._saved_employment_expected: dict = {}
        self.max_steps = max(1, int(max_steps))
        self.max_field_attempts = max(1, int(max_field_attempts))
        # W6 (G15): consecutive no-change continue attempts tolerated before
        # stopping honestly (doc 04 §4.1.5: 3 stall-retries).
        self.max_stall_retries = max(1, int(max_stall_retries))
        self.event_sink = event_sink
        self.session_id = session_id
        # W5 (G12) collect mode: fill known answers, record every unknown, and
        # stop BEFORE advancing — one browser pass surfaces a whole page-set's
        # unknowns instead of stopping at the first one (N round-trips → 1).
        self.collect_mode = bool(collect_mode)
        # W11: storage state for session persistence (see BrowserPreparation.storage_state).
        self.storage_state = storage_state
        # Account-only run (Workday): stop once signed in, before any form is filled.
        self.account_only = bool(account_only)
        self.application_guard = application_guard
        self.attempt_log = attempt_log
        self.attempt_tenant = str(attempt_tenant or "")
        self.include_disclosures = bool(include_disclosures)
        # S8-C01: observed application sections in walk order (active-page
        # evidence only — nav/sidebar mentions never add an entry).
        self._sections_seen: list[str] = []
        self._review_date_mismatch = None
        self._review_date_repair_used = False
        self._account_confirmed_recorded = False
        # W12 (T7): the application URL for adapter detection (set by prepare()).
        self.current_url = str(current_url or "")
        # W13: Workday router bookkeeping — bounded self-action per page state
        # (reset when the page changes); a run that re-enters with a saved
        # storage state is a resume, so its first apply-choice click is a
        # replay (W7), not a first recording.
        self._workday_attempts: dict[str, int] = {}
        self._workday_visits: dict[str, int] = {}
        self._workday_route_fp = ""
        # W23g: LOGIN_REQUIRED seen on first paint is not proof — GE's SPA
        # paints a signed-out skeleton ("sign in … loading") for ~3 s before
        # the session-aware header swaps in (live: two runs blocked in 12 s
        # on the skeleton). One bounded wait per fingerprint, then re-read.
        self._blocker_waited_fp = ""
        # W23f (Q9): cumulative per-state visit counts — unlike
        # _workday_attempts (cleared on every fingerprint change), these
        # survive navigation, so a multi-page sign-in cycle trips the bounded
        # wall stop instead of racing the step budget (Cvshealth: posting ->
        # modal -> sign_in -> ... -> step budget exhausted (25) -> FAILED).
        self._workday_visits: dict[str, int] = {}
        # W23g (GE Rehearsal B): one render wait per fingerprint for a
        # chrome-only classified page (still hydrating) — before any action
        # or visit count.
        self._wd_render_waited_fp = ""
        # G4 (Material): one cold-SPA hydration wait per fingerprint for a
        # page that renders zero editable fields (see the loop-time guard).
        self._cold_render_waited_fp = ""
        # Plan rule: one sign-in credential attempt per tenant per run.
        self._workday_sign_in_submissions = 0
        self._workday_choice_replayed = bool(storage_state)
        self._workday_manual_selected = False
        self._workday_uploads_done: set[str] = set()
        self._history_done = False
        self._history_rechecked = False
        self._workday_auth_submitted = ""
        self._workday_signin_entry_pending = False
        self._workday_signin_alternative_selected = False
        self._workday_signin_alternative_waited = False
        self._workday_auth_outcome_waited = False
        self._workday_auth_probe_used = False
        self._workday_email_route_selected = False
        self._workday_shell_signin_used = False
        self._workday_post_manual_auth_waited_fp = ""
        self._workday_activation_used = False
        self._workday_manual_fallback_used = False
        self._workday_apply_url = ""
        self._workday_exact_manual_url = ""
        self._workday_flow_stage = "JOB_DESCRIPTION"
        self._workday_flow_states: list[str] = []
        self._workday_experience_needs = False
        credentials = getattr(answers, "portal_credentials", None) or {}
        from src.workflow.account_access import account_tenant_identity
        scoped_tenants = {account_tenant_identity(key) for key in str(credentials.get('registration_tenants') or '').split(',') if key.strip()}
        self._workday_registration_requires_absence = bool(scoped_tenants)
        legacy_permission = str(credentials.get('allow_account_creation') or '').strip().lower() in {'1', 'true', 'yes', 'on'}
        self._workday_account_creation_authorized = (
            account_tenant_identity(self.attempt_tenant) in scoped_tenants if scoped_tenants else legacy_permission)
        self._workday_retry_existing_account = False
        self._workday_activation_resume = False
        self._workday_activation_resume_url = ""
        self._workday_waiting_for_verification = False
        self._workday_account_action = ""
        self._workday_modal_choice_needs_human = False
        self._workday_account_validation_stopped = False
        self._workday_selected_modal_choice = ""
        self._workday_manual_choice_clicked = False
        self._workday_choice_waited_fp = ""
        # S8-B01/B02: questionnaire page context (also readable by direct
        # _fill_round callers, which never run prepare()). prepare() resets
        # all three per walk; a conditional reveal never recomputes them.
        self._page_context = ""
        self._page_ctx_pending = False
        self._page_anchor = ""
        self._page_entry_keys: set[str] = set()
        self.events: list[dict[str, Any]] = []

    # --- events ---------------------------------------------------------

    def _emit(self, name: str, payload: dict[str, Any] | None = None) -> None:
        event = {"event": name, **(payload or {})}
        self.events.append(event)
        if self.event_sink is not None:
            try:
                self.event_sink(name, dict(event))
            except Exception:  # noqa: BLE001 - observability never breaks the run
                pass

    # --- main loop ------------------------------------------------------

    def prepare(self, url: str) -> BrowserPreparation:
        preparation = BrowserPreparation(status=STATUS_FAILED)
        self._round_page_changed=False
        self._continue_auth_reobserve_used=False
        self._workday_owned_draft_resume_used=False
        preparation.current_step = 0
        preparation.events = self.events
        self.current_url = str(url or self.current_url)
        from src.etl.url_trust import is_trusted_ats_url

        if is_trusted_ats_url(url, "lever"):
            from src.agents.ats_flow.lever_preparation import prepare_lever

            return prepare_lever(self, preparation, url)
        if is_trusted_ats_url(url, "ashby"):
            from src.agents.ats_flow.ashby_preparation import prepare_ashby

            return prepare_ashby(self, preparation, url)
        if is_trusted_ats_url(url, "icims"):
            from src.agents.ats_flow.icims import icims_route
            from src.agents.ats_flow.lever_preparation import prepare_owned_native

            return prepare_owned_native(self, preparation, url, vendor="icims", title="iCIMS", parse=icims_route)
        # G4 (session 2): a fresh walk resets the per-fingerprint single-shot
        # bookings (hydration waits, entry clicks, wall settles) — the agent
        # object can be reused across walks; stale bookings from a previous
        # walk must never suppress this walk's waits.
        self._blocker_waited_fp = ""
        self._render_waited_fp = ""
        self._apply_entry_fp = ""
        self._cold_render_waited_fp = ""
        self._wd_render_waited_fp = ""
        self._workday_choice_waited_fp = ""
        self._workday_attempts.clear()
        self._workday_sign_in_submissions = 0
        self._workday_visits.clear()
        self._workday_route_fp = ""
        self._workday_auth_submitted = ""
        self._workday_signin_entry_pending = False
        self._workday_signin_alternative_selected = False
        self._workday_signin_alternative_waited = False
        self._workday_auth_outcome_waited = False
        self._workday_post_manual_auth_waited_fp = ""
        self._workday_auth_probe_used = False
        self._workday_email_route_selected = False
        self._workday_shell_signin_used = False
        self._review_date_repair_used = False
        self._review_date_mismatch = None
        self._workday_manual_fallback_used = False
        self._workday_activation_used = False
        self._workday_account_validation_stopped = False
        # G4 session 2 (cookie banner): one overlay dismissal per fingerprint.
        self._overlay_dismissed_fp: set[str] = set()
        # S8-B01/B02: reset the questionnaire page context per walk (see
        # __init__ for the fields). Empty means "no context observed".
        self._page_context = ""
        self._page_ctx_pending = False
        self._page_anchor = ""
        self._page_entry_keys = set()
        self._history_done = False
        self._history_rechecked = False
        self._reset_needs = {}
        self._saved_employment_expected = {}
        try:
            opened = self.bridge.open(url, session_id=self.session_id, storage_state=self.storage_state) if self.storage_state else self.bridge.open(url, session_id=self.session_id)
        except BrowserToolError as exc:
            return self._fail(preparation, f"open failed: {exc}", code=exc.code)
        self._emit("browser_session_started", {"session_id": opened.get("session_id", ""), "url": opened.get("url", url)})
        self._emit("page_opened", {"url": opened.get("url", url)})
        if opened.get("unverified_lever") or is_trusted_ats_url(opened.get("url", ""), "lever"):
            preparation.status = STATUS_NEEDS_INPUT
            preparation.reason = "Lever redirect or embedded page requires fresh verification of the exact hosted application."
            return self._finish(preparation, capture_storage=False)

        if opened.get("unverified_icims") or is_trusted_ats_url(opened.get("url", ""), "icims"):
            preparation.status = STATUS_NEEDS_INPUT
            preparation.reason = "iCIMS requires fresh verification of the exact hosted application."
            return self._finish(preparation, capture_storage=False)

        filled: dict[str, FilledField] = {}
        attempts: dict[str, int] = {}
        invalid_rounds = 0
        stall_retries = 0
        activation_tried = False
        fingerprint = str(opened.get("fingerprint") or "")

        for step in range(1, self.max_steps + 1):
            preparation.steps = step
            preparation.current_step = step
            fields: list[BrowserField] | None = None
            try:
                state = self.bridge.page_state()
            except BrowserToolError as exc:
                return self._fail(preparation, f"snapshot failed: {exc}", code=exc.code)
            self._emit("page_snapshotted", {"url": state.url, "fingerprint": state.fingerprint})
            if getattr(state, "unverified_lever", False) or is_trusted_ats_url(state.url, "lever"):
                preparation.status = STATUS_NEEDS_INPUT
                preparation.reason = "Lever redirect or embedded page requires fresh verification of the exact hosted application."
                return self._finish(preparation, capture_storage=False)
            if getattr(state, "unverified_icims", False) or is_trusted_ats_url(state.url, "icims"):
                preparation.status = STATUS_NEEDS_INPUT
                preparation.reason = "iCIMS requires fresh verification of the exact hosted application."
                return self._finish(preparation, capture_storage=False)

            fingerprint = state.fingerprint or fingerprint
            # S8-B07/C01 / plan §8: section from ACTIVE page evidence (a nav /
            # sidebar label mentioning another section is never sufficient
            # proof). An 8B-only walk stops honestly at Voluntary Disclosures /
            # Self-Identification — it never fills that section, never answers
            # its questions, and never manufactures another entry route. An
            # authorized 8C run (include_disclosures) processes those sections
            # through the same actuators and answer policy instead.
            from src.agents.ats_flow import classify_application_section, phase_8c_boundary

            section = classify_application_section(
                [_norm(h) for h in _active_headings(state)],
            )
            if section != "unknown" and (not self._sections_seen or self._sections_seen[-1] != section):
                self._sections_seen.append(section)
                self._emit("application_section", {"section": section, "url": str(state.url)})
            if phase_8c_boundary([_norm(h) for h in _active_headings(state)]):
                if not self.include_disclosures:
                    self._emit("phase_8c_boundary_observed", {"headings": list(getattr(state, "headings", []) or [])[:4], "url": str(state.url)})
                    preparation.at_boundary = True
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = "Application Questions complete; next section (disclosures/self-identification) is deferred to Phase 8C"
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                self._emit("phase_8c_section_entered", {"section": section, "headings": list(getattr(state, "headings", []) or [])[:4], "url": str(state.url)})

            # W13 (plan 10 §4): the Workday state machine (W1–W4, W7) routes
            # apply entry, apply-choice, and sign-in/create-account walls
            # through the same bounded tools BEFORE the honest blocker branch;
            # anything unclassified or unactuable falls through to it
            # unchanged. Only Workday-owned URLs fetch field evidence here —
            # every other ATS keeps the exact pre-W13 loop (W6 activation-link
            # and blocker semantics included): the generic loop is the floor.
            if str(state.fingerprint or "") != self._workday_route_fp:
                self._workday_route_fp = str(state.fingerprint or "")
                self._workday_attempts.clear()
            if self._workday_adapter_owns():
                try:
                    router_fields = self.bridge.list_fields()
                except BrowserToolError as exc:
                    return self._fail(preparation, f"list_fields failed: {exc}", code=exc.code)
                routed = self._workday_route(state, router_fields, preparation)
                # A handled account wall can be a terminal takeover rather
                # than navigation. Preserve its reason and close exactly once.
                # FAILED is the initial state, not a router terminal result.
                if preparation.status in {STATUS_BLOCKED, STATUS_NEEDS_INPUT, STATUS_READY}:
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                if routed:
                    # A route action can advance to a new questionnaire page:
                    # the next observation recomputes the page context (S8-B02).
                    self._page_ctx_pending = True
                    self._history_done = False
                    self._history_rechecked = False
                    continue

            if state.blockers:
                blocker = state.blockers[0]
                otp_blocker = all(item.kind == "VERIFICATION_REQUIRED" for item in state.blockers)
                can_handle_otp = bool(getattr(self.answers, "handles_verification_blocker", False))
                # After account creation, a tenant may leave the browser at a
                # "check your email" or sign-in wall while activation is
                # pending. Try one sender/recipient/host-correlated link only
                # when no code field is present; otherwise the OTP path below
                # owns the verification step.
                activation_handler = getattr(self.answers, "handle_activation", None)
                activation_wait = (
                    self._workday_adapter_owns()
                    and self._workday_auth_submitted == "create_account"
                    and blocker.kind in {"LOGIN_REQUIRED", "VERIFICATION_REQUIRED"}
                    and not self._workday_activation_used
                    and not any(is_verification_field(f) and f.visible and not f.disabled for f in (fields or []))
                    and callable(activation_handler)
                )
                if activation_wait:
                    self._workday_activation_used = True
                    self._emit("activation_link_attempt", {"blocker": blocker.kind})
                    try:
                        if activation_handler(self.bridge):
                            continue
                    except Exception:  # noqa: BLE001 - the honest blocker remains the floor
                        pass
                # G4 session 2 (live TRI): the auth-field check needs REAL field
                # evidence; at first paint ``fields`` is not yet fetched. Fetch
                # it ONCE here, and dismiss consent banners first — a banner
                # overlay both hides the real fields and intercepts clicks.
                if fields is None:
                    try:
                        fields = self.bridge.list_fields()
                    except BrowserToolError as exc:
                        return self._fail(preparation, f"list_fields failed: {exc}", code=exc.code)
                dismiss_fp = str(state.fingerprint or "")
                if dismiss_fp and dismiss_fp not in self._overlay_dismissed_fp:
                    self._overlay_dismissed_fp.add(dismiss_fp)
                    try:
                        dismissed = self.bridge.dismiss_overlays()
                        if dismissed.get("dismissed"):
                            self._emit("overlay_dismissed", {"banners": dismissed.get("dismissed", []), "fingerprint": dismissed.get("fingerprint", "")})
                            state = self.bridge.page_state()
                            fields = self.bridge.list_fields()
                            if not state.blockers:
                                fingerprint = state.fingerprint or fingerprint
                                continue  # banner gone; restart the iteration on clean evidence
                    except Exception:  # noqa: BLE001 - dismissal is enhancement; honest blocker if it fails
                        pass
                # W23g (GE first-paint guard): a login wall observed while the
                # page is still hydrating must settle before it counts — the
                # skeleton's "sign in" chrome is not a wall. One wait per
                # fingerprint; a genuinely signed-out page keeps its (stable)
                # fingerprint, so the honest stop stays the floor.
                if blocker.kind == "LOGIN_REQUIRED":
                    # G4 session 2 (live TRI walk-4):
                    #   a) On an ATS-owned host (or in an in-flow path) with NO
                    #      password/OTP field, "login" wording is footer noise —
                    #      SKIP the whole blocker body and go to the fill/entry
                    #      flow below.
                    #   b) Otherwise: ONE bounded wait per fingerprint, then a
                    #      re-read; only a wall that SURVIVES its own fingerprint
                    #      reaches the honest blocker finish (nonWorkday floor).
                    from urllib.parse import urlparse as _urlparse

                    from src.etl.url_trust import classify_trusted_ats_host

                    _url = str(getattr(state, "url", "") or "")
                    _path = _urlparse(_url).path.lower()
                    _ats_host = classify_trusted_ats_host(_url) in {"lever", "greenhouse", "ashby", "icims"}
                    _has_auth_field = any(
                        str(getattr(f, "input_type", "") or "").lower() == "password"
                        or any(marker in _norm(" ".join([getattr(f, "label", "") or "", getattr(f, "name", "") or ""])) for marker in ("verification", "one-time", "otp", "security code"))
                        for f in (fields or [])
                    )
                    _in_flow = any(seg in _path for seg in ("/job/", "/apply/", "/en-us/"))
                    if (_ats_host or _in_flow) and not _has_auth_field:
                        state_blockers_skipped = True
                        self._emit("guest_flow_chrome_ignored", {"kind": blocker.kind, "hint": blocker.hint})
                    else:
                        state_blockers_skipped = False
                        block_fp2 = str(state.fingerprint or "")
                        if block_fp2 and block_fp2 != self._blocker_waited_fp:
                            self._blocker_waited_fp = block_fp2
                            self._emit("router_render_waited", {"fingerprint": block_fp2, "reason": "login_blocker_settle"})
                            try:
                                self.bridge.wait_for_change(block_fp2)
                            except Exception:  # noqa: BLE001 - timeout: act on what is there
                                pass
                            continue
                        # same fingerprint again after its one settle: the wall
                        # survived its own fingerprint → honest BLOCKED finish.
                        self._emit("blocker_settled", {"fingerprint": block_fp2})
                        self._emit("blocker_detected", {"kind": blocker.kind, "hint": blocker.hint})
                        preparation.status = STATUS_BLOCKED
                        preparation.blocker = blocker.kind
                        preparation.reason = f"page blocker: {blocker.kind}"
                        preparation.final_fingerprint = fingerprint
                        preparation.filled = list(filled.values())
                        return self._finish(preparation)
                elif otp_blocker and can_handle_otp:
                    # W5: OTP page with a reader present. Fields were already
                    # fetched above. If the page shows NO visible verification
                    # field ("check your email" variant), the honest stop is
                    # BLOCKED (WAITING_OTP-adjacent; WorkdayHonestStopTest).
                    if not any(is_verification_field(f) and f.visible and not f.disabled for f in fields):
                        self._emit("blocker_detected", {"kind": blocker.kind, "hint": blocker.hint})
                        preparation.status = STATUS_BLOCKED
                        preparation.blocker = blocker.kind
                        preparation.reason = f"page blocker: {blocker.kind}"
                        preparation.final_fingerprint = fingerprint
                        preparation.filled = list(filled.values())
                        return self._finish(preparation)
                    fields = None  # let the OTP fill path below take over
                elif otp_blocker and not can_handle_otp:
                    # W5 ("check your email" variant): no OTP reader present —
                    # the honest WAITING_OTP-adjacent stop, distinct from a
                    # generic takeover (WorkdayHonestStopTest).
                    self._emit("blocker_detected", {"kind": blocker.kind, "hint": blocker.hint})
                    preparation.status = STATUS_BLOCKED
                    preparation.blocker = blocker.kind
                    preparation.reason = "page blocker: " + blocker.kind
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                elif not otp_blocker:
                    # Non-OTP-class, non-login blockers (CAPTCHA etc.) keep the
                    # honest floor.
                    self._emit("blocker_detected", {"kind": blocker.kind, "hint": blocker.hint})
                    preparation.status = STATUS_BLOCKED
                    preparation.blocker = blocker.kind
                    preparation.reason = f"page blocker: {blocker.kind}"
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
            else:
                state_blockers_skipped = False

            if fields is None:
                try:
                    fields = self.bridge.list_fields()
                except BrowserToolError as exc:
                    return self._fail(preparation, f"list_fields failed: {exc}", code=exc.code)
            visible = [f for f in fields if f.visible and not f.disabled]
            owned_history=any(getattr(f,'history_section',None) in {'employment','education'} for f in visible)
            application_guard_verified = False
            if (self.application_guard is not None and self._workday_adapter_owns()
                    and '/apply' in str(state.url).split('?', 1)[0].lower()
                    and not any(f.input_type == 'password' or is_verification_field(f) for f in visible)):
                try:
                    refusal = self.application_guard(self.bridge, state)
                except Exception:
                    refusal = 'authenticated application preflight could not be verified'
                if refusal:
                    preparation.status = STATUS_BLOCKED
                    preparation.blocker = 'APPLICATION_PREFLIGHT_REQUIRED'
                    preparation.reason = str(refusal)
                    preparation.filled = list(filled.values())
                    preparation.final_fingerprint = state.fingerprint
                    return self._finish(preparation)
                application_guard_verified = True
            if (
                self._workday_adapter_owns()
                and (owned_history or any(_norm(h) in {'my experience', 'work experience', 'education'} for h in _active_headings(state)))
                and (not getattr(self, '_history_done', False) or (owned_history and getattr(self,'_last_history_status','')!='complete'))
                and not _is_review_page(state, visible)
            ):
                # Phase 8A: one shared, section-scoped Work Experience/Education pass.
                # Absent sections are a clean no-op; missing or conflicting facts stop
                # with record-scoped Needs Input instead of guessing.
                from src.agents.ats_flow.workday import workday_replaces_saved_employment
                from src.workflow.workday_duplicate import same_workday_posting
                from src.workflow.workday_history import WorkdayHistoryFiller

                repair_saved = (application_guard_verified
                                and same_workday_posting(self.current_url, state.url)
                                and workday_replaces_saved_employment(state.url))
                try:
                    outcome = WorkdayHistoryFiller(
                        self.bridge,
                        answers=self.answers,
                        employment=getattr(self.answers, 'employment', None) or [],
                        education=getattr(self.answers, 'education', None) or [],
                        repair_saved_employment=repair_saved,
                        retouch_saved_employment=repair_saved and self._history_rechecked,
                        emit=self._emit,
                    ).run()
                except (BrowserToolError, AttributeError) as exc:
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = f'Workday work history needs review: {str(exc)[:150]}'
                    preparation.final_fingerprint = state.fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                if outcome.status == 'needs_input':
                    for need in outcome.needs:
                        preparation.needs.append(AnswerNeed(label=need.label[:160], field_id=need.field_id,
                                                            control=need.control, reason=need.reason,
                                                            required=need.required))
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = ('Workday work history needs input: '
                                          + '; '.join(n.reason for n in outcome.needs[:3]))[:180]
                    preparation.final_fingerprint = state.fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                if owned_history and outcome.status!='complete':
                    preparation.status=STATUS_NEEDS_INPUT
                    preparation.reason='Owned Workday history controls are present but their inventory is not verified; stopped before generic filling'
                    preparation.final_fingerprint=state.fingerprint
                    return self._finish(preparation)
                self._history_done = True
                self._last_history_status=outcome.status
                self._history_verified_fields=getattr(outcome,'verified_fields',{})
                if repair_saved:
                    proof = self._history_verified_fields.get('employment', {})
                    self._saved_employment_expected = (
                        proof if len(proof) == outcome.counts.get('employment_records') else {}
                    )
                self._emit('workday_history_complete', {'status': outcome.status, 'actions': outcome.actions})
                state = self.bridge.page_state()
                fields = self.bridge.list_fields()
                visible = [f for f in fields if f.visible and not f.disabled]
            preparation.discovered = max(preparation.discovered, len(visible))
            self._emit("fields_discovered", {"count": len(visible), "url": str(getattr(state, "url", "") or "")})
            if (self._workday_adapter_owns() and not _is_review_page(state, visible)
                    and any(_norm(h) == 'my experience' for h in _active_headings(state))):
                attachment_need = self._saved_resume_inventory_need()
                if attachment_need:
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = attachment_need
                    preparation.needs.append(AnswerNeed('Resume attachments', '', 'file_upload', attachment_need))
                    preparation.final_fingerprint = state.fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
            # G4 (Material live, 2026-10-10): the tenant wizard is a cold SPA —
            # a fresh open renders ZERO editable fields for ~2–8 s while the
            # 10-button chrome is already up. The loop then spent all 25 steps
            # snapshot → continue(Next reloads the same wizard) → re-observe 0
            # fields → FAILED without ever meeting the resume slot a bridge
            # probe re-verified manually (upload → Next → My Information with
            # 25 labeled fields). One bounded hydration wait per fingerprint
            # when the page shows nothing editable; the wait is the fix, the
            # visit-count stop stays the floor.
            cold_render_waited = False
            cold_render_fingerprint = ""
            if not any(
                f.control in {"textbox", "textarea", "select", "multiselect", "combobox", "listbox", "radio", "checkbox", "toggle", "file_upload"}
                for f in visible
            ):
                hydrate_fp = str(state.fingerprint or "")
                if hydrate_fp and hydrate_fp != self._cold_render_waited_fp:
                    cold_render_fingerprint = hydrate_fp
                    self._cold_render_waited_fp = hydrate_fp
                    cold_render_waited = True
                    self._emit("cold_page_render_wait", {"fingerprint": hydrate_fp})
                    try:
                        self.bridge.wait_for_change(hydrate_fp)
                    except Exception:  # noqa: BLE001 - timeout: act on what is there
                        pass
                    state = self.bridge.page_state()
                    fields = self.bridge.list_fields()
                    visible = [f for f in fields if f.visible and not f.disabled]
                    preparation.discovered = max(preparation.discovered, len(visible))
                    self._emit("fields_discovered", {"count": len(visible), "after_cold_wait": True, "url": str(getattr(state, "url", "") or "")})
            # S8-B01/B02: the questionnaire page context is computed BEFORE the
            # fills; a conditional reveal inside the page must never recompute it.
            if self._page_ctx_pending or not self._page_context:
                if (self._workday_adapter_owns() and not _is_review_page(state, visible)
                        and (any('application questions' in _norm(h) for h in _active_headings(state))
                             or (self.include_disclosures and phase_8c_boundary([_norm(h) for h in _active_headings(state)])))):
                    try:
                        state, visible = self._settle_questionnaire_entry(state, visible)
                        fingerprint = state.fingerprint or fingerprint
                    except BrowserToolError:
                        preparation.status = STATUS_BLOCKED
                        preparation.reason = 'questionnaire field ownership did not stabilize; no personal answer requested'
                        return self._finish(preparation)
                previous_context = self._page_context
                advancing = self._page_ctx_pending
                self._refresh_page_context(state, visible)
                def unanswered(f: BrowserField) -> bool:
                    if f.control == 'radio':
                        return not any(peer.checked for peer in visible if peer.control == 'radio' and _signature(peer) == _signature(f))
                    return not f.checked if f.control in {'checkbox', 'toggle'} else f.value in (None, '')
                unfilled = [f for f in visible if f.required and not f.readonly and f.control in FILLABLE_CONTROLS
                            and f.control != 'file_upload' and unanswered(f)]
                personal_or_history = any(_norm(h) in {'my information', 'my experience', 'work experience', 'education'}
                                          for h in _active_headings(state))
                if advancing and previous_context and previous_context == self._page_context and unfilled and not personal_or_history:
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = 'questionnaire page identity is ambiguous after navigation; confirm the active page before continuing'
                    preparation.needs.append(AnswerNeed(label='Questionnaire page identity', field_id='', control='unknown',
                                                         reason=preparation.reason))
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)

            if (self._workday_adapter_owns() and getattr(self,'_last_history_status','')=='complete'
                    and any(_norm(h) in {'my experience','work experience','education'} for h in _active_headings(state))):
                service=self._question_service()
                reconcile=getattr(service,'reconcile_verified_history',None)
                if callable(reconcile):
                    count=reconcile(str(getattr(self.answers,'workflow_id','') or ''),self._page_context,visible,
                                    getattr(self,'_history_verified_fields',{}))
                    if count:
                        self._emit('history_observations_verified',{'count':count})

            # Page-scoped human lookup and formatter caching must see the
            # freshly established context, before any model preparation.
            prepare_page = getattr(self.answers, "prepare_page", None)
            if callable(prepare_page):
                try:
                    prepare_page(visible, state, fingerprint)
                except Exception as exc:  # batch errors stay observable and leave normal needs
                    self._emit("page_resolution_failed", {"error": str(exc)[:200]})

            progressed = False
            page_changed_during_fill=False
            for _round in range(5):
                try:
                    acted = self._fill_round(visible, state, filled, attempts, preparation)
                except BrowserToolError as exc:
                    return self._fail(preparation, f"field action failed: {exc}", code=exc.code)
                if getattr(self,'_round_page_changed',False):
                    self._round_page_changed=False
                    page_changed_during_fill=True
                    break
                if not acted:
                    break
                progressed = True
                # Re-observe: answers may reveal conditional fields without
                # any navigation (new fingerprint, new field signatures).
                try:
                    state = self.bridge.page_state()
                    fields = self.bridge.list_fields()
                except BrowserToolError as exc:
                    return self._fail(preparation, f"re-observe failed: {exc}", code=exc.code)
                visible = [f for f in fields if f.visible and not f.disabled]
                preparation.discovered = max(preparation.discovered, len(visible))
                self._emit("fields_discovered", {"count": len(visible), "url": str(getattr(state, "url", "") or "")})
                fingerprint = state.fingerprint or fingerprint
                # S8-B05/P2: fields that appear only after an answer are
                # conditional children of THIS page (not a new page). Journal
                # them under the page anchor so a reopened draft — where the
                # child is already visible at entry — keeps the same page
                # context instead of hashing a different page.
                try:
                    current_keys = {
                        _field_key(f) for f in visible
                        if f.control in FILLABLE_CONTROLS and not f.readonly
                    }
                    entry_keys = set(getattr(self, "_page_entry_keys", set()) or set())
                    revealed = current_keys - entry_keys
                    anchor = str(getattr(self, "_page_anchor", "") or "")
                    workflow_id = str(getattr(self.answers, "workflow_id", "") or "")
                    if revealed and anchor and workflow_id:
                        service = self._question_service()
                        if service is not None:
                            service.record_revealed_fields(workflow_id, anchor, revealed)
                except Exception:  # noqa: BLE001 - the journal never breaks the walk
                    pass
                # S8-C05: a parent answer hiding its conditional child retires
                # that child's actionable need (same page, no navigation) while
                # the service row stays as audit history. Only journaled
                # revealed children qualify — any other vanished field keeps
                # its need so rerenders never silently drop a blocker.
                try:
                    anchor_now = str(getattr(self, "_page_anchor", "") or "")
                    entry_keys = set(getattr(self, "_page_entry_keys", set()) or set())
                    now_keys = {
                        _field_key(f) for f in visible
                        if f.control in FILLABLE_CONTROLS and not f.readonly
                    }
                    service_now = self._question_service()
                    workflow_now = str(getattr(self.answers, "workflow_id", "") or "")
                    journaled: set[str] = set()
                    if service_now is not None and workflow_now and anchor_now:
                        journaled = set(service_now.revealed_field_keys(workflow_now, anchor_now) or set())
                    # Pair-based (text|control): a rerendered field id never
                    # reads as a hide, while a parent answer hiding its child
                    # — whether the child was journaled as revealed or was
                    # entry-visible — retires that child's actionable need.
                    # Anything still visible is never hidden; navigation
                    # recomputes the entry set, so only this page qualifies.
                    def _pair(key: str) -> tuple[str, str]:
                        parts = key.split("|")
                        return (parts[0], parts[1]) if len(parts) >= 2 else (key, "")
                    entry_pairs = {_pair(key) for key in entry_keys}
                    journaled_pairs = {_pair(key) for key in journaled}
                    now_pairs = {_pair(key) for key in now_keys}
                    pending_resets = {(_norm(need.label), need.control) for need in self._reset_needs.values()}
                    hidden_text_control = (entry_pairs | journaled_pairs) - now_pairs - pending_resets
                    if hidden_text_control:
                        kept: list[AnswerNeed] = []
                        retired = 0
                        for need in preparation.needs:
                            if (_norm(need.label), need.control) in hidden_text_control:
                                retired += 1
                                continue
                            kept.append(need)
                        if retired:
                            preparation.needs[:] = kept
                            self._emit("conditional_need_retired", {"count": retired})
                        if service_now is not None and workflow_now and hidden_text_control:
                            service_now.supersede_hidden_conditional_needs(
                                workflow_now, str(getattr(self, "_page_context", "") or ""),
                                hidden_text_control,
                            )
                except Exception:  # noqa: BLE001 - retirement never breaks the walk
                    pass

            if page_changed_during_fill:
                self._page_ctx_pending=True
                self._history_done=False
                self._history_rechecked=False
                continue  # Observe the new step and establish its context before resolving any more controls.

            try:
                issues = self.bridge.validation_errors()
            except BrowserToolError:
                issues = []
            if issues:
                self._emit("validation_failed", {"issues": [i.message for i in issues][:5]})
                invalid_rounds += 1
                # W12 (T9, plan 10 §2.8): ONE deterministic format-only retry —
                # the same approved answer re-expressed the way the page asks
                # (digits-only phone, no country code). Never a different
                # answer; never a second retry; never on sensitive fields.
                if invalid_rounds == 1 and self._reformat_once(visible, state, filled, preparation):
                    try:
                        issues = self.bridge.validation_errors()
                    except BrowserToolError:
                        issues = []
                    if not issues:
                        invalid_rounds = 0
                        progressed = True
                if invalid_rounds >= 2:
                    record_validation = getattr(self.answers, 'record_validation_for', None)
                    if callable(record_validation):
                        for issue in issues:
                            matches = [f for f in visible if f.field_id == issue.field_id] if issue.field_id else [
                                f for f in visible if issue.label and issue.label in {f.label, f.group_label}]
                            if len(matches) != 1:
                                continue
                            target = matches[0]
                            previous = filled.get(self._scoped_sig(_signature(target)))
                            source_for = getattr(self.answers, 'source_for', None)
                            source = source_for(target) if callable(source_for) else 'approved_answer'
                            if record_validation(target, issue.message,
                                                 expected=previous.value if previous else None, source=source,
                                                 context=self._page_context):
                                if not any(n.field_id == target.field_id for n in preparation.needs):
                                    preparation.needs.append(AnswerNeed(label=target.group_label or target.label,
                                                                        field_id=target.field_id, control=target.control,
                                                                        reason=issue.message, required=target.required))
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = "validation errors persist: " + "; ".join(
                        (f"{lbl}: {i.message}" if (lbl := getattr(i, "label", "") or "") else i.message)
                        for i in issues[:3]
                    )
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
            else:
                invalid_rounds = 0

            # W23g (GE): only REQUIRED unknowns stop the run — an optional
            # dropdown ("Suffix") must not park a page that can otherwise Save.
            blocking_needs = [n for n in preparation.needs if getattr(n, "required", True)]
            if self._reset_needs or (blocking_needs and not progressed):
                blocking_needs.extend(need for need in self._reset_needs.values() if need not in blocking_needs)
                preparation.status = STATUS_NEEDS_INPUT
                # W23g: name the blockers — the bare sentence repeated across
                # runs and the tape's dedupe hid WHICH field kept stopping.
                _named = "; ".join(
                    f"{(n.label or n.field_id)[:60]} ({n.reason[:40]})" for n in blocking_needs[:3]
                )
                preparation.reason = f"unknown application questions require human input: {_named}"[:180]
                preparation.final_fingerprint = fingerprint
                preparation.filled = list(filled.values())
                return self._finish(preparation)

            if self.collect_mode and blocking_needs:
                # W5 (G12): batch stop — every unknown on this page is already
                # recorded; snapshot what was filled and hand the whole set to
                # the human in one grouped card.
                preparation.status = STATUS_NEEDS_INPUT
                preparation.reason = "batched unknowns collected for one answer session"
                preparation.final_fingerprint = fingerprint
                preparation.filled = list(filled.values())
                return self._finish(preparation)

            country_conflict = self._personal_country_conflict(visible, state)
            if country_conflict:
                preparation.status = STATUS_NEEDS_INPUT
                preparation.reason = country_conflict
                preparation.needs.append(AnswerNeed('Country selection', '', 'combobox', country_conflict))
                preparation.final_fingerprint = fingerprint
                preparation.filled = list(filled.values())
                return self._finish(preparation)

            # Re-observe once before leaving a history page, then rerun the
            # same idempotent filler. An early absence or partial section
            # inventory is not cached for the rest of the wizard.
            if (self._workday_adapter_owns() and not self._history_rechecked
                    and any(_norm(h) in {'my experience', 'work experience', 'education'} for h in _active_headings(state))):
                self._history_rechecked = True
                self._history_done = False
                self._emit('workday_history_final_reobserve', {'url': state.url})
                try:
                    self.bridge.wait_for_change(state.fingerprint, timeout_ms=1500)
                except BrowserToolError:
                    pass
                continue

            # Advance one step. The continue tool never clicks submit-like
            # controls; it reports readiness instead.
            try:
                result = self.bridge.continue_()
            except BrowserToolError as exc:
                if (self._workday_adapter_owns() and not self._continue_auth_reobserve_used
                        and exc.code in {'browser_error','control_obscured','timeout','click_not_actuated_or_uncertain'}):
                    from src.agents.ats_flow import classify_workday_page,WorkdayPage
                    try:
                        observed=self.bridge.page_state()
                        controls=self.bridge.list_fields()
                        auth=classify_workday_page(observed,controls)==WorkdayPage.SIGN_IN
                    except BrowserToolError:
                        auth=False
                    if auth:
                        self._continue_auth_reobserve_used=True
                        self._page_ctx_pending=True
                        self._history_done=False
                        self._history_rechecked=False
                        filled.clear()
                        self._emit('continue_auth_wall_observed',{'code':exc.code})
                        continue  # The normal router retains its credential budget and ownership checks.
                if exc.code == "no_continue_control":
                    # W23d (Rehearsal A): the ATS apply-entry control is neither
                    # a continue nor a submit control, so the generic loop used
                    # to dead-end on every posting page ("Apply for this Job" on
                    # Ashby). Two designed seams, both bounded: the W12 adapter's
                    # read-only entry labels through the W13 Node router-only
                    # allowEntryApply guard (final-submit refusal intact), and
                    # one hydration wait for a cold page that rendered nothing yet.
                    if self._click_apply_entry(state, visible):
                        stall_retries = 0
                        continue
                    # A Workday footer may hydrate late even when unrelated step
                    # buttons are visible; other ATSes already had their bounded
                    # cold-render wait above, so avoid a duplicate wait there.
                    if (self._workday_adapter_owns() or not cold_render_waited) and str(state.fingerprint or "") != cold_render_fingerprint and self._wait_initial_render(state):
                        stall_retries = 0
                        continue
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = "no continue control and form is not submittable"
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                return self._fail(preparation, f"continue failed: {exc}", code=exc.code)
            if result.get("ready_for_final_review"):
                self._emit("ready_for_final_review", {"submit_buttons": result.get("submit_buttons", [])})
                # S8-C04/E: a submit-like control is never sufficient proof of
                # readiness. Independently verify the actual Review state
                # before reporting READY; anything short stops honestly.
                verified, verify_reason, review_proven = self._verify_final_review(filled)
                if not verified:
                    mismatch = self._review_date_mismatch
                    edit = getattr(self.bridge, 'edit_review_question', None)
                    if mismatch and not self._review_date_repair_used and callable(edit):
                        self._review_date_repair_used = True
                        try:
                            if edit(mismatch).get('clicked'):
                                self._emit('saved_date_repair_entered', {'question_id': mismatch['question_id']})
                                self._page_ctx_pending = True
                                filled.clear()
                                attempts.clear()
                                continue
                        except BrowserToolError:
                            pass
                    if mismatch:
                        preparation.status = STATUS_BLOCKED
                        preparation.blocker = 'SAVED_VALUE_MISMATCH'
                        preparation.reason = verify_reason
                        preparation.final_fingerprint = fingerprint
                        preparation.filled = list(filled.values())
                        return self._finish(preparation)
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = verify_reason
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                preparation.status = STATUS_READY
                preparation.review_verified = review_proven
                # W12 (T7): adapter hints refine the readiness report only —
                # the submit decision stays with the approval-gated executor.
                from src.agents.ats_flow import hints_for

                hints = hints_for(self.current_url or "", state, visible)
                submit_label = str((result.get("submit_buttons") or [""])[0] or "")
                adapter_confirms = bool(hints and submit_label and any(
                    submit_label.lower() == str(lbl).lower() for lbl in (hints.submit_labels or ())
                ))
                sections = ", ".join(self._sections_seen) if self._sections_seen else "unsectioned"
                outcome = "verified final review" if review_proven else "questionnaire complete (Review title not observed)"
                preparation.reason = (
                    f"{outcome} ({len(filled)} filled; sections: {sections}; {verify_reason}); "
                    f"{hints.adapter} submit control ({submit_label!r}) was not actuated"
                    if adapter_confirms
                    else f"{outcome} ({len(filled)} filled; sections: {sections}; {verify_reason}); "
                    "submission control was not actuated"
                )
                preparation.final_fingerprint = str(result.get("fingerprint") or fingerprint)
                preparation.filled = list(filled.values())
                return self._finish(preparation)
            if result.get("changed"):
                self._emit("page_changed", {"clicked": result.get("clicked", ""), "fingerprint": result.get("fingerprint", ""), "url": str(getattr(state, "url", "") or "")})
                fingerprint = str(result.get("fingerprint") or fingerprint)
                # A confirmed advance is page-begin evidence (S8-B02): the next
                # observation computes the NEW page's questionnaire context.
                self._page_ctx_pending = True
                self._history_done = False
                self._history_rechecked = False
                # W6 (G15): wait for the navigation/DOM mutation to land before
                # re-collecting — the phase-2 loop's missing primitive. A wait
                # failure is non-fatal (the next re-observe still validates).
                try:
                    waited = self.bridge.wait_for_change(fingerprint)
                    if str(waited.get("fingerprint") or ""):
                        fingerprint = str(waited["fingerprint"])
                except Exception:  # noqa: BLE001 - includes BrowserToolError on fakes
                    pass
                stall_retries = 0
            else:
                stall_retries += 1
                self._emit("next_step", {"clicked": result.get("clicked", ""), "changed": False, "stall_retries": stall_retries, "url": str(getattr(state, "url", "") or "")})
                if stall_retries >= self.max_stall_retries:
                    # G15: bounded stall retries instead of spinning to the
                    # step budget — the page is not going to change.
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = f"page did not change after {stall_retries} continue attempts"
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)
                if not progressed and not preparation.needs:
                    # No change and nothing left to answer: stop rather than spin.
                    preparation.status = STATUS_NEEDS_INPUT
                    preparation.reason = "page did not change after continue"
                    preparation.final_fingerprint = fingerprint
                    preparation.filled = list(filled.values())
                    return self._finish(preparation)

        preparation.status = STATUS_FAILED
        preparation.reason = f"step budget exhausted ({self.max_steps})"
        preparation.final_fingerprint = fingerprint
        preparation.filled = list(filled.values())
        return self._finish(preparation)

    # --- W13 (plan 10 §4): the Workday state-machine router ----------------

    _WORKDAY_CHOICE_HINTS = ("apply manually",)
    _WORKDAY_WELCOME_MARKERS = ("welcome back", "you previously", "continue your application", "resume your application", "saved application")
    _WORKDAY_ATTEMPT_LIMIT = 2
    _WORKDAY_ENTRY_EXHAUSTED = "apply entry controls exhausted without entering the flow"
    _WORKDAY_WALL_EXHAUSTED = "sign-in wall: navigation did not progress; stopping for a human"
    #: W23f (Q9): total visits of ONE classified state per run that still
    #: count as legitimate progress (entry wall + sign-in form = 2; a tenant
    #: bounce-back re-entry = 2). The third visit means the state machine is
    #: cycling — stop for a human instead of racing the step budget.
    _WORKDAY_REVISIT_LIMIT = 3
    _WORKDAY_LOOP_EXHAUSTED = (
        "workday navigation loop: revisited {state} without progress; stopping for a human"
    )

    def _workday_adapter_owns(self) -> bool:
        """True when the Workday adapter owns this run's URL (router gate)."""
        from src.agents.ats_flow import detect_adapter

        try:
            adapter = detect_adapter(self.current_url)
        except Exception:  # noqa: BLE001 - adapter drift is a skip, never a break
            return False
        return adapter is not None and adapter.name == "workday"

    def _record_workday_state(self, page: Any, state: PageState) -> None:
        """Record redacted, monotone Workday journey state evidence."""
        name = str(getattr(page, "value", page) or "").lower()
        headings = " ".join(_norm(value) for value in getattr(state, "headings", []) or [])
        if name in {"job_description", "apply_modal"}:
            stage = "JOB_DESCRIPTION" if name == "job_description" else "APPLY_MANUALLY"
        elif name in {"sign_in", "create_account"}:
            stage = "CREATE_ACCOUNT" if name == "create_account" else "SIGN_IN"
        elif name in {"otp_wait", "waiting_verification"}:
            stage = "WAITING_VERIFICATION"
        elif "my information" in headings:
            stage = "MY_INFORMATION"
        elif "my experience" in headings:
            stage = "MY_EXPERIENCE"
        elif "application questions" in headings:
            stage = "APPLICATION_QUESTIONS"
        elif name == "review" or "review" in headings:
            stage = "REVIEW"
        else:
            return
        sequence = ["JOB_DESCRIPTION", "SIGN_IN", "CREATE_ACCOUNT", "WAITING_VERIFICATION",
                    "APPLY_MANUALLY", "MY_INFORMATION", "MY_EXPERIENCE", "APPLICATION_QUESTIONS", "REVIEW"]
        current_index = sequence.index(self._workday_flow_stage) if self._workday_flow_stage in sequence else -1
        if sequence.index(stage) < current_index and stage != "WAITING_VERIFICATION":
            return
        self._workday_flow_stage = stage
        if stage not in self._workday_flow_states:
            self._workday_flow_states.append(stage)
        self._emit("workday_stage", {"stage": stage, "evidence": name})

    def _navigate_to_workday_manual(self, state: PageState) -> bool:
        """Resume the exact posting on the same Workday tenant after activation."""
        if self._resume_owned_workday_draft():
            return True
        target = str(self._workday_activation_resume_url or self._workday_exact_manual_url or "")
        if not target:
            return False
        try:
            from src.agents.ats_flow import workday_manual_route_matches

            result = self.bridge.navigate(target)
            if not workday_manual_route_matches(target, str((result or {}).get('url') or '')):
                return False
        except Exception:  # noqa: BLE001 - resume fails closed
            return False
        self._emit("workday_manual_resume", {"path": "/apply/applyManually"})
        self._workday_auth_submitted = ""
        self._workday_manual_fallback_used = True
        return True

    def _classify_workday_auth_stop(self, state: PageState, fields: list[BrowserField]) -> str:
        """Classify auth outcomes without exposing account data or trying signup."""
        text = _norm(" ".join([
            *(getattr(state, "headings", []) or []), *(getattr(state, "buttons", []) or []),
            *(getattr(state, "validation_messages", []) or []),
        ]))
        if any(word in text for word in ("captcha", "robot check", "human verification")):
            self._workday_account_validation_stopped = True
            return "Workday CAPTCHA challenge; complete it manually before resuming."
        if any(word in text for word in ("sso", "single sign-on", "single sign on", "identity provider")):
            self._workday_account_validation_stopped = True
            return "Workday requires SSO; automatic sign-in and account creation are stopped."
        if any(word in text for word in ("locked", "too many attempts", "temporarily disabled", "account lockout")):
            self._workday_account_validation_stopped = True
            return "Workday sign-in indicates a locked account; no retry or account creation was attempted."
        if any(word in text for word in ("duplicate", "already exists", "already registered", "account exists")):
            self._workday_account_validation_stopped = True
            return "Workday reported a possible duplicate account; account creation is stopped."
        if any(word in text for word in ("invalid password", "incorrect password", "password is incorrect", "wrong password")):
            self._workday_account_validation_stopped = True
            return "Workday rejected the password; account creation is not used as a fallback."
        if any(word in text for word in ("account not found", "no account found", "email not recognized", "user not found")):
            self._workday_retry_existing_account = True
            return "Workday explicitly reported account-not-found; Create Account is available only when locally authorized."
        if any(word in text for word in ("activate", "check your email", "verify your email", "verification required")):
            self._workday_waiting_for_verification = True
            if self._workday_auth_submitted == "create_account":
                self._confirm_account_created()
            self._record_workday_state("WAITING_VERIFICATION", state)
            return "Workday account activation is required; waiting for the verified email link."

        self._workday_account_validation_stopped = True
        if self._workday_auth_submitted == "create_account":
            return "Workday Create Account outcome is ambiguous; account status must be verified before any retry."
        return "Workday sign-in outcome is ambiguous; stopped without creating an account."

    def _account_route(self, observed: str) -> Route:
        """The shared decision table's route for the observed page, given local authorization and the attempt log."""
        log_state = "missing" if self._attempt_log_missing() else self.attempt_log.status(self.attempt_tenant)
        knowledge = registration_knowledge(authorized=self._workday_account_creation_authorized, log_state=log_state)
        return decide_route(knowledge, observed)

    def _attempt_log_missing(self) -> bool:
        return self.attempt_log is None or not self.attempt_tenant

    def _account_creation_refusal(self) -> str:
        """'' when the shared decision table allows a Create Account submit, else the reason."""
        return registration_refusal(self._account_route("create_account"), log_missing=self._attempt_log_missing())

    def _record_account_attempt(self, event: str, note: str = "") -> None:
        if self.attempt_log is not None and self.attempt_tenant:
            self.attempt_log.record(self.attempt_tenant, event, note)

    def _confirm_account_created(self) -> None:
        if self._account_confirmed_recorded:
            return
        self._account_confirmed_recorded = True
        self._record_account_attempt("create_confirmed", "verification or application access reached after Create Account")

    @staticmethod
    def _workday_explicit_create_form(state: PageState, fields: list[BrowserField]) -> bool:
        """An actual signup form, not a header link or background signup form."""
        visible = [fld for fld in fields if fld.visible and not fld.disabled]
        dialog = [fld for fld in visible if fld.active_dialog]
        if dialog and any(fld.input_type == "password" for fld in dialog):
            visible = dialog
        return (
            any(_norm(heading) == "create account" for heading in state.headings)
            and any(_norm(button) == "create account" for button in state.buttons)
            and any(fld.input_type == "password" and any(
                marker in _norm(" ".join([fld.label, fld.group_label or "", fld.name or ""]))
                for marker in ("verify password", "verify new password", "confirm password", "repeat password")
            ) for fld in visible)
        )

    def _workday_route(self, state: PageState, fields: list[BrowserField], preparation: BrowserPreparation) -> bool:
        """Route one Workday page (W1–W4, W7); True re-enters the main loop.

        Evidence classification + bounded action via the existing bridge
        tools; ``False`` falls through to the untouched blocker branch — the
        generic loop is the floor. The router never supplies answers beyond
        provider-gated credentials and never clicks submit-like controls
        (the Node guard stays authoritative).
        """
        from src.agents.ats_flow import (
            WORKDAY_CREATE_BUTTON_MARKERS,
            WORKDAY_SIGNIN_BUTTON_MARKERS,
            WorkdayPage,
            classify_workday_page,
        )

        if not self._workday_adapter_owns():
            return False
        try:
            page = classify_workday_page(state, fields)
        except Exception:  # noqa: BLE001 - abstain-on-drift
            return False
        # W23g (GE Rehearsal B): a chrome-only shell (no headings, no input
        # controls — site chrome only) is a page still hydrating, not a wall:
        # GE's freshly-opened apply page classified as an entry-only sign-in
        # mid-load and tripped the cycle stop before content ever rendered.
        # One bounded wait per fingerprint, BEFORE the visit count (the wait
        # itself never consumes a visit); then re-observe.
        if not _active_headings(state) and not any(
            getattr(fld, "visible", True) and str(getattr(fld, "control", "")) != "button"
            for fld in fields
        ):
            shell_fp = str(state.fingerprint or "")
            if shell_fp != self._wd_render_waited_fp:
                self._wd_render_waited_fp = shell_fp
                self._emit("router_render_waited", {"fingerprint": shell_fp})
                try:
                    self.bridge.wait_for_change(shell_fp)
                except Exception:  # noqa: BLE001 - timeout: act on what is there (honest stops stay the floor)
                    pass
                return True
            if (self.account_only and page is WorkdayPage.UNKNOWN
                    and not self._workday_shell_signin_used
                    and sum(_norm(b)=='sign in' for b in state.buttons)==1):
                # Account access may open the observed public header after the
                # bounded hydration wait. Candidate preparation still abstains
                # on a heading-less wizard; this cannot fill or create accounts.
                self._workday_shell_signin_used = True
                clicked=self._workday_click(state,fields,['Sign In'],'sign in')
                self._workday_signin_entry_pending=bool(clicked)
                return bool(clicked)
            if (not self.account_only and page is WorkdayPage.UNKNOWN
                    and callable(self.application_guard) and not self._workday_manual_fallback_used):
                # A stable public posting shell can lack Apply even though its
                # saved draft exists. Verify exact authenticated clearance before
                # the existing same-posting manual route, never guess absence.
                self._workday_manual_fallback_used = True
                try:
                    refusal=self.application_guard(self.bridge,state)
                except Exception:
                    refusal='exact application clearance could not be verified'
                if refusal:
                    preparation.status=STATUS_BLOCKED
                    preparation.blocker='APPLICATION_CLEARANCE_REQUIRED'
                    preparation.reason=str(refusal)
                    return False
                return self._workday_open_manual_fallback(state,page,preparation)

        if self.account_only and page in {WorkdayPage.FORM, WorkdayPage.REVIEW}:
            # Account-only run: the account is signed in. Stop before any form.
            if self._workday_auth_submitted == "create_account":
                self._confirm_account_created()
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "ACCOUNT_READY"
            preparation.reason = "Workday account is signed in; account-only run stopped before the application form"
            return False
        if page in {WorkdayPage.FORM, WorkdayPage.REVIEW}:
            if self._workday_auth_submitted and page is WorkdayPage.FORM:
                current_path = str(getattr(state, "url", "") or "").split("?", 1)[0].rstrip("/").lower()
                manual_path = str(self._workday_exact_manual_url or "").split("?", 1)[0].rstrip("/").lower()
                if manual_path and current_path != manual_path and not self._workday_manual_fallback_used:
                    return self._workday_open_manual_fallback(state, page, preparation)
            if self._workday_auth_submitted == "create_account":
                self._confirm_account_created()
            self._record_workday_state(page, state)
            self._workday_auth_submitted = ""
            return False
        if (page is WorkdayPage.SIGN_IN and self._workday_manual_selected
                and self._workday_account_creation_authorized
                and not any(f.visible and f.control in {"textbox", "combobox"}
                            and "email" in _norm(" ".join([f.label, f.name or ""])) for f in fields)
                and str(state.fingerprint or "") != self._workday_post_manual_auth_waited_fp):
            # A fresh manual-apply page can show only the global Sign In
            # button before the tenant's explicit signup form hydrates. Wait
            # for real form evidence rather than toggling away from it.
            self._workday_post_manual_auth_waited_fp = str(state.fingerprint or "")
            try:
                if self.bridge.wait_for_change(str(state.fingerprint or ""), timeout_ms=5000).get("changed"):
                    return True
            except BrowserToolError:
                pass
        if page is WorkdayPage.OTP_WAIT:
            self._emit("workday_state", {"state": page.value, "attempt": self._workday_attempts.get(page.value, 0) + 1, "url": str(getattr(state, "url", "") or "")})
            self._record_workday_state(page, state)
            if self._workday_auth_submitted == "sign_in":
                # Authentication has advanced to a verification wall. Let the
                # existing authorized OTP integration own the code entry; the
                # Workday router must not classify or click beyond this point.
                return False
            if self._workday_auth_submitted == "create_account":
                self._workday_waiting_for_verification = True
                self._confirm_account_created()
                activation_handler = getattr(self.answers, "handle_activation", None)
                if not self._workday_activation_used and callable(activation_handler):
                    self._workday_activation_used = True
                    self._emit("activation_link_attempt", {"blocker": "VERIFICATION_REQUIRED"})
                    try:
                        if activation_handler(self.bridge):
                            self._workday_activation_resume = True
                            self._workday_activation_resume_url = self._workday_exact_manual_url
                            if self._navigate_to_workday_manual(state):
                                return True
                    except Exception:  # noqa: BLE001 - ambiguous verification remains a human stop
                        pass
                preparation.status = STATUS_BLOCKED
                preparation.blocker = "VERIFICATION_REQUIRED"
                preparation.reason = "Workday account activation is required; waiting for the verified email link before resuming the same manual application"
                return False
            return False
        if self._workday_auth_submitted and page is WorkdayPage.SIGN_IN and self._workday_retry_existing_account:
            if self._account_route("account_not_found") is Route.REGISTER and any(
                _norm(button) == "create account" for button in state.buttons
            ):
                clicked = self._workday_click(state, fields, state.buttons, "create account")
                if clicked:
                    self._workday_auth_submitted = ""
                    self._workday_account_action = "create_account"
                    self._emit("account_not_found_create_account", {"clicked": clicked})
                    return True
            reason = "Workday reported account-not-found but no unambiguous Create Account action is available"
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "LOGIN_REQUIRED"
            preparation.reason = reason
            self._workday_note_takeover(page, reason)
            return False
        if self._workday_auth_submitted and page is not WorkdayPage.OTP_WAIT:
            # The page should transition to My Information, Review, or an
            # explicit activation wait. Never guess at auth errors or consent.
            if page in {WorkdayPage.SIGN_IN, WorkdayPage.CREATE_ACCOUNT}:
                reason = self._classify_workday_auth_stop(state, fields)
                if reason.startswith("Workday sign-in outcome is ambiguous") and not self._workday_auth_outcome_waited:
                    self._workday_auth_outcome_waited = True
                    try:
                        if self.bridge.wait_for_change(str(state.fingerprint or "")).get("changed"):
                            self._workday_account_validation_stopped = False
                            return True  # re-observe, not a second credential attempt
                    except BrowserToolError:
                        pass
                if (reason.startswith('Workday sign-in outcome is ambiguous')
                        and not self._workday_auth_probe_used):
                    # A lingering dialog is not proof of failure. Verify the
                    # configured owner in a separate same-context tab once;
                    # never submit credentials again to discover the outcome.
                    self._workday_auth_probe_used = True
                    credentials = getattr(self.answers, 'portal_credentials', None) or {}
                    expected_email = str(credentials.get('email') or '')
                    probe = getattr(self.bridge, 'workday_applications_snapshot', None)
                    try:
                        evidence = probe(self._workday_apply_url or self.current_url,
                                         expected_email=expected_email) if expected_email and callable(probe) else {}
                    except Exception:
                        evidence = {}
                    if evidence.get('authenticated') is True:
                        self._workday_account_validation_stopped = False
                        self._record_account_attempt('account_verified', 'configured account independently authenticated')
                        self._emit('account_owner_verified_after_signin', {'authenticated': True})
                        if self.account_only:
                            preparation.status = STATUS_BLOCKED
                            preparation.blocker = 'ACCOUNT_READY'
                            preparation.reason = 'configured Workday account independently verified; account-only run stopped before candidate fields'
                            return False
                        if not self._workday_manual_fallback_used:
                            return self._workday_open_manual_fallback(state, page, preparation)
                if (self._workday_auth_submitted == "sign_in"
                        and self._workday_retry_existing_account
                        and self._account_route("account_not_found") is Route.REGISTER):
                    # Only explicit account-not-found evidence permits the
                    # switch from the existing-account form to Create Account.
                    self._workday_auth_submitted = ""
                    self._workday_attempts.pop(page.value, None)
                    return True
                if self._workday_waiting_for_verification:
                    preparation.status = STATUS_BLOCKED
                    preparation.blocker = "VERIFICATION_REQUIRED"
                    preparation.reason = reason
                    return False
                preparation.status = STATUS_BLOCKED
                preparation.blocker = "LOGIN_REQUIRED"
                preparation.reason = reason
                self._workday_note_takeover(page, reason)
                return False
            if not self._workday_manual_fallback_used:
                return self._workday_open_manual_fallback(state, page, preparation)
            reason = "Workday account flow did not reach My Information after the bounded manual-apply resume"
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "LOGIN_REQUIRED"
            preparation.reason = reason
            self._workday_note_takeover(page, reason)
            return False

        if page in {WorkdayPage.UNKNOWN, WorkdayPage.FORM, WorkdayPage.REVIEW}:
            return False

        if page is WorkdayPage.CREATE_ACCOUNT:
            route = self._account_route('create_account')
            credentials = getattr(self.answers, 'portal_credentials', None) or {}
            existing_attempt = (route in {Route.SELECT_SIGN_IN, Route.STOP_NEEDS_PERMISSION}
                                and credentials.get('email') and credentials.get('password')
                                and not self._workday_sign_in_submissions)
            if existing_attempt and any(_norm(button) in {'sign in', 'sign-in', 'log in'} for button in state.buttons):
                if not self._workday_signin_alternative_selected:
                    clicked = self._workday_click(state, fields, state.buttons, 'sign in', 'sign-in', 'log in')
                    if clicked:
                        self._workday_signin_alternative_selected = True
                        self._emit('existing_account_signin_selected', {'state': page.value})
                        return True  # Reclassify; never fill the signup form as Sign In.
                elif not self._workday_signin_alternative_waited:
                    self._workday_signin_alternative_waited = True
                    try:
                        if self.bridge.wait_for_change(state.fingerprint, timeout_ms=5000).get('changed'):
                            return True
                    except BrowserToolError:
                        pass
        if page is WorkdayPage.CREATE_ACCOUNT and not (
            self._account_route("create_account") is Route.REGISTER
            and (
                self._workday_retry_existing_account
                or (not self._workday_registration_requires_absence and self._workday_explicit_create_form(state, fields))
            )
        ):
            reason = "Workday Create Account is offered without explicit account-not-found evidence or a create-account-only entry, or local authorization"
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "LOGIN_REQUIRED"
            preparation.reason = reason
            self._workday_note_takeover(page, reason)
            return False

        self._record_workday_state(page, state)
        self._emit("workday_state", {"state": page.value, "attempt": self._workday_attempts.get(page.value, 0) + 1, "url": str(getattr(state, "url", "") or "")})

        # W23f (Q9): the cumulative counter that survives navigation — the
        # per-state attempt limit above resets on every page change, so inside
        # a cross-page cycle it could never trip. Third visit = cycling.
        visits = self._workday_visits.get(page.value, 0) + 1
        self._workday_visits[page.value] = visits
        if visits >= self._WORKDAY_REVISIT_LIMIT:
            return self._workday_stop_cycle(page, preparation)

        if page is WorkdayPage.APPLY_MODAL:
            # The router never uploads at the choice modal. It requires the
            # manual option and clicks exactly that choice; the approved PDF
            # is eligible only on a verified Resume/CV control in My Experience.
            choice = self._workday_pick_choice(state.buttons)
            if not choice:
                # A freshly opened modal can expose the resume option before
                # Workday hydrates Apply Manually. Wait once for that exact
                # fingerprint; a stable modal without the option still stops.
                modal_fp = str(state.fingerprint or "")
                if modal_fp != self._workday_choice_waited_fp:
                    self._workday_choice_waited_fp = modal_fp
                    try:
                        waited = self.bridge.wait_for_change(modal_fp)
                        if waited.get("changed"):
                            return True  # re-observe; never click a guessed choice
                    except BrowserToolError:
                        pass
                preparation.status = STATUS_BLOCKED
                preparation.blocker = "UNKNOWN_BLOCKER"
                preparation.reason = "Workday apply-choice modal does not offer Apply Manually; automatic resume autofill is disabled"
                self._workday_note_takeover(page, preparation.reason)
                return False
            self._workday_selected_modal_choice = choice
            self._workday_manual_selected = True
            self._workday_manual_choice_clicked = True
            self._record_workday_state("APPLY_MANUALLY", state)
            event = "apply_choice_replayed" if self._workday_choice_replayed else "apply_choice_recorded"
            self._emit(event, {"choice": choice})
            self._workday_choice_replayed = True
            clicked = self._workday_click(state, fields, state.buttons, choice)
            if clicked:
                self._workday_last_choice_click = clicked
                return True
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "UNKNOWN_BLOCKER"
            preparation.reason = "Workday Apply Manually control was ambiguous or not safely actuable"
            self._workday_note_takeover(page, preparation.reason)
            return False

        if page is WorkdayPage.JOB_DESCRIPTION:
            if self._workday_attempts.get(page.value, 0) > self._WORKDAY_ATTEMPT_LIMIT:
                self._workday_note_takeover(page, self._WORKDAY_ENTRY_EXHAUSTED)
                return False
            self._workday_attempts[page.value] = self._workday_attempts.get(page.value, 0) + 1
            if self._workday_click(state, fields, state.buttons, "continue application", "apply"):
                return True
            return False

        if page in {WorkdayPage.SIGN_IN, WorkdayPage.CREATE_ACCOUNT}:
            if self._workday_attempts.get(page.value, 0) > self._WORKDAY_ATTEMPT_LIMIT:
                self._workday_note_takeover(page, self._WORKDAY_WALL_EXHAUSTED)
                return False
            self._workday_attempts[page.value] = self._workday_attempts.get(page.value, 0) + 1
            return self._workday_handle_wall(page, state, fields, preparation)

        return False

    def _resume_owned_workday_draft(self) -> bool:
        if getattr(self,'_workday_owned_draft_resume_used',False):return False
        resume=getattr(self.bridge,'workday_draft_entry',None)
        probe=getattr(self.bridge,'workday_applications_snapshot',None)
        credentials=getattr(self.answers,'portal_credentials',None) or {}
        email=str(credentials.get('email') or '')
        if not callable(resume) or not callable(probe) or not email:return False
        self._workday_owned_draft_resume_used=True
        try:
            snapshot=probe(self._workday_apply_url or self.current_url,expected_email=email)
            result=resume(self.current_url,expected_email=email,activate=True)
            from src.agents.ats_flow.workday import account_bound_draft_clearance
            clearance=account_bound_draft_clearance(
                self.current_url,
                expected_account=email,
                snapshot=dict(snapshot or {}),
                entry=dict(result or {}),
                expected_row_id=str((snapshot or {}).get('target_row_id') or (snapshot or {}).get('draft_row_id') or ''),
            )
            if not clearance.cleared or result.get('active_draft_resumed') is not True:return False
        except (BrowserToolError,TypeError):
            return False
        self._workday_auth_submitted=''
        self._workday_manual_selected=True
        self._emit('workday_owned_draft_resumed',{'exact_posting_verified':True})
        return True

    def _workday_open_manual_fallback(self, state: PageState, page: Any, preparation: Any) -> bool:
        """Retry the same Workday posting through its applyManually route once."""
        from src.notifications.gmail_otp import workday_apply_manually_url

        self._workday_manual_fallback_used = True
        if self._resume_owned_workday_draft():return True
        fallback_url = self._workday_exact_manual_url or workday_apply_manually_url(self.current_url or state.url)
        if not fallback_url:
            fallback_url = workday_apply_manually_url(state.url or self._workday_apply_url)
        self._workday_exact_manual_url = fallback_url
        if not fallback_url:
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "LOGIN_REQUIRED"
            preparation.reason = "Workday did not advance and no safe same-posting applyManually URL could be built"
            self._workday_note_takeover(page, preparation.reason)
            return False
        try:
            result = self.bridge.navigate(fallback_url)
        except BrowserToolError as exc:
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "LOGIN_REQUIRED"
            preparation.reason = f"Workday manual-apply retry failed ({exc.code})"
            self._workday_note_takeover(page, preparation.reason)
            return False
        actual_url = str((result or {}).get("url") or "")
        if actual_url:
            from urllib.parse import urlsplit

            expected = urlsplit(fallback_url)
            actual = urlsplit(actual_url)
            from src.agents.ats_flow import workday_manual_route_matches

            if not workday_manual_route_matches(fallback_url, actual_url):
                self._emit('workday_manual_redirect_rejected', {
                    'same_origin': actual.scheme == expected.scheme and actual.netloc.lower() == expected.netloc.lower(),
                    'auth_route': actual.path.rstrip('/').lower().endswith(('/login', '/userhome')),
                })
                preparation.status = STATUS_BLOCKED
                preparation.blocker = "LOGIN_REQUIRED"
                preparation.reason = "Workday manual-apply URL redirected outside the same tenant posting route"
                self._workday_note_takeover(page, preparation.reason)
                return False
        self._emit("workday_manual_fallback", {"path": "/apply/applyManually",
            "canonical_apply": bool(actual_url and urlsplit(actual_url).path.rstrip('/').lower().endswith('/apply'))})
        self._workday_auth_submitted = ""
        return bool(actual_url)

    def _workday_handle_wall(self, page: Any, state: PageState, fields: list[BrowserField], preparation: Any = None) -> bool:
        """W3/W4: entry-only walls click through; form walls fill provider-gated."""
        from src.agents.ats_flow import WORKDAY_CREATE_BUTTON_MARKERS, WORKDAY_SIGNIN_BUTTON_MARKERS, WorkdayPage

        visible = [f for f in fields if f.visible and not f.disabled]
        dialog_fields = [f for f in visible if f.active_dialog]
        if dialog_fields and any(f.control in FILLABLE_CONTROLS for f in dialog_fields):
            visible = dialog_fields
        has_email = any(
            str(f.control) in {"textbox", "combobox"}
            and any(term in _norm(" ".join([f.label, f.group_label or "", f.name or ""])) for term in ("email", "e-mail"))
            for f in visible
        )
        if has_email:
            self._workday_signin_entry_pending = False
        if not has_email:
            if page is WorkdayPage.SIGN_IN:
                email_routes = list({_norm(b):b for b in state.buttons if _norm(b) == 'sign in with email'}.values())
                if len(email_routes) == 1 and not self._workday_email_route_selected:
                    # This is an account-method chooser, not a loading panel.
                    # Never let broad Sign In matching choose a social identity.
                    clicked = self._workday_click(state, fields, email_routes, 'sign in with email')
                    if clicked:
                        self._workday_email_route_selected = True
                        self._workday_visits[page.value] = 0
                        self._workday_signin_entry_pending = True
                        self._emit('email_signin_route_selected', {})
                        return True
                if email_routes or any(_norm(b).startswith('sign in with ') for b in state.buttons):
                    if preparation is not None:
                        preparation.status = STATUS_BLOCKED
                        preparation.blocker = 'LOGIN_REQUIRED'
                        preparation.reason = 'Workday email-account route is unavailable or not safely actuable; social sign-in was not attempted'
                    return False
            if page is WorkdayPage.SIGN_IN and self._workday_signin_entry_pending:
                # The header Sign In toggle can finish its click before the
                # login panel mounts. Never click the toggle a second time
                # (that closes the panel); poll a bounded number of times
                # (plan 8), then stop honestly.
                self._workday_signin_entry_pending = False
                fingerprint = str(state.fingerprint or "")
                for _ in range(SIGNIN_PANEL_POLL_ATTEMPTS):
                    try:
                        if self.bridge.wait_for_change(fingerprint, timeout_ms=SIGNIN_PANEL_POLL_MS).get("changed"):
                            self._workday_visits[page.value] = 0  # new panel, not a login cycle
                            return True
                    except BrowserToolError:
                        break
                reason = "sign-in wall: form did not appear after opening the existing-account entry"
                self._workday_note_takeover(page, reason)
                if preparation is not None:
                    preparation.status = STATUS_BLOCKED
                    preparation.blocker = "LOGIN_REQUIRED"
                    preparation.reason = reason
                return False
            # Entry-only create screens may be clicked only after the existing
            # account path returned explicit account-not-found evidence.
            create_available = self._workday_retry_existing_account and self._account_route("account_not_found") is Route.REGISTER
            if page is WorkdayPage.SIGN_IN:
                markers = WORKDAY_SIGNIN_BUTTON_MARKERS
            elif page is WorkdayPage.CREATE_ACCOUNT and create_available:
                markers = WORKDAY_CREATE_BUTTON_MARKERS
            elif page is WorkdayPage.CREATE_ACCOUNT:
                return False  # no signup without explicit not-found and local authorization
            else:
                markers = WORKDAY_SIGNIN_BUTTON_MARKERS
            if self._workday_click(state, fields, state.buttons, *markers):
                if page is WorkdayPage.SIGN_IN:
                    self._workday_signin_entry_pending = True
                if page is WorkdayPage.CREATE_ACCOUNT and create_available:
                    self._workday_account_action = "create_account"
                self._emit("sign_in_entry_click" if page is WorkdayPage.SIGN_IN else "create_account_entry_click", {"clicked": self._last_click_label})
                return True
            return False  # controls not actuable -> honest blocker branch
        # Form wall: credentials come only from the provider (G16 — locally
        # stored, or an honest stop for a human; the LLM/vault never supplies
        # password values).

        class _WallTakeover(Exception):
            pass

        def _collect_values(vis: list[BrowserField]) -> dict[str, str]:
            confirmation_fields = [
                fld for fld in vis
                if fld.control in FILLABLE_CONTROLS and fld.control != "file_upload"
                and any(marker in _norm(" ".join([fld.label, fld.group_label or "", fld.name or ""]))
                        for marker in ("verify new password", "confirm password", "re-enter password", "repeat password"))
            ]
            password_fields = [fld for fld in vis if fld.control in FILLABLE_CONTROLS and (
                "password" in _norm(" ".join([fld.label, fld.group_label or "", fld.name or ""]))
                or str(fld.input_type or "").lower() == "password")]
            signup = page is WorkdayPage.CREATE_ACCOUNT or bool(confirmation_fields)
            create_account_only = (not self._workday_registration_requires_absence
                                   and page is WorkdayPage.CREATE_ACCOUNT and self._workday_explicit_create_form(state, vis))
            if signup and not self._workday_account_creation_authorized:
                raise _WallTakeover("Workday account creation is not authorized in the local portal credentials")
            if signup and not (self._workday_retry_existing_account or create_account_only):
                raise _WallTakeover("Workday Create Account is available only after explicit account-not-found evidence or a create-account-only entry")
            if signup and len(password_fields) < 2:
                raise _WallTakeover("Workday create-account form lacks a distinct password confirmation field")
            built: dict[str, str] = {}
            primary_password: str | None = None
            for fld in vis:
                if fld.control not in FILLABLE_CONTROLS or fld.readonly:
                    continue
                if fld.control == "file_upload":
                    continue  # auth rerenders must not route values into a file input
                text = _norm(" ".join([fld.label, fld.group_label or "", fld.name or ""]))
                if any(term in text for term in ("verification", "one-time", "otp", "security code")):
                    continue  # verification evidence → the OTP path owns this page
                if signup and any(term in text for term in ("terms", "agree", "consent", "privacy")):
                    raise _WallTakeover("Workday account creation requires consent; operator must review it manually")
                if any(term in text for term in ("remember", "keep me", "terms", "agree", "consent")):
                    continue
                if "password" in text or str(fld.input_type or "").lower() == "password":
                    if any(marker in text for marker in ("verify new password", "confirm password", "re-enter password", "repeat password")):
                        if primary_password is None:
                            raise _WallTakeover("Workday password confirmation is present without a primary password value")
                        built[fld.field_id] = primary_password
                    else:
                        try:
                            password_value = str(self.answers(fld, state))
                        except NeedsInputForField as exc:
                            raise _WallTakeover(str(exc) or "no locally stored portal credentials") from exc
                        built[fld.field_id] = password_value
                        primary_password = password_value
                    continue
                if any(term in text for term in ("email", "e-mail")):
                    # W23g (Rehearsal B): the wall's username comes from the
                    # operator's credential file when it carries one (RUNBOOK
                    # §1.3 — the sign-in router pulls values through the
                    # credential provider at the moment it fills the wall).
                    # G16 unchanged: the provider-injected dict only — never the
                    # model/vault — and values are never emitted. The approved-
                    # answer chain stays the fallback when the file has no email.
                    creds = getattr(self.answers, "portal_credentials", None) or {}
                    portal_email = str(creds.get("email") or "")
                    if portal_email:
                        built[fld.field_id] = portal_email
                    else:
                        try:
                            built[fld.field_id] = str(self.answers(fld, state))
                        except NeedsInputForField as exc:
                            raise _WallTakeover(str(exc) or "no email value available") from exc
                else:
                    built[fld.field_id] = ""  # optional names/phones on create forms
            return built

        self._emit("sign_in_attempt" if page is WorkdayPage.SIGN_IN else "create_account_attempt", {"state": page.value})

        def _wall_takeover_terminal(exc) -> bool:
            # G4 (Material, 2026-10-10): a wall takeover is TERMINAL — finish
            # BLOCKED+LOGIN_REQUIRED now instead of falling through to the
            # generic loop (which mislabeled the stop "no continue control"
            # NEEDS_INPUT and hid the real reason from the operator UI).
            self._workday_note_takeover(page, str(exc))
            if preparation is not None:
                preparation.status = STATUS_BLOCKED
                preparation.blocker = "LOGIN_REQUIRED"
                preparation.reason = str(exc) or "local wall takeover: credentials required"
                preparation.final_fingerprint = str(getattr(state, "fingerprint", "") or "")
                preparation.filled = []
            # The outer prepare loop owns terminal capture/close and checks
            # the status before treating this handled wall as navigation.
            return True
        if page is WorkdayPage.SIGN_IN and self._account_route("sign_in") is not Route.SIGN_IN:
            # Plan 4 and 6: an uncertain creation blocks every auth action, sign-in included.
            return _wall_takeover_terminal(_WallTakeover(
                "a previous Workday account creation is uncertain; verify the account before any sign-in attempt"
            ))
        try:
            values: dict[str, str] = _collect_values(visible)
        except _WallTakeover as exc:
            return _wall_takeover_terminal(exc)
        if page is WorkdayPage.CREATE_ACCOUNT:
            # Every Create Account submit passes this gate before any signup field is filled.
            refusal = self._account_creation_refusal()
            if refusal:
                return _wall_takeover_terminal(_WallTakeover(refusal))
        if page is WorkdayPage.SIGN_IN and self._workday_sign_in_submissions:
            # A second sign-in pass in the same run (lockout, ambiguous or bounced
            # page) must not send credentials again: stop for a human.
            return _wall_takeover_terminal(
                _WallTakeover("sign-in already attempted once in this run; no second credential attempt")
            )
        fill_error: BrowserToolError | None = None
        for attempt in (0, 1):
            if attempt == 1:
                # G4 (Priceline live, 2026-10-06): the Workday sign-in panel
                # re-rendered between the route's collect and this fill —
                # every snapshot id died with `field_not_found` (live: f20)
                # and the burned visit budget then stopped for a human.
                # Re-observe once and refill from the LIVE registry instead.
                try:
                    fields = self.bridge.list_fields()
                except BrowserToolError:
                    break  # keep the original error → takeover below
                visible = [f for f in fields if f.visible and not f.disabled]
                dialog_fields = [f for f in visible if f.active_dialog]
                if dialog_fields and any(f.control in FILLABLE_CONTROLS for f in dialog_fields):
                    visible = dialog_fields
                if not any(
                    str(f.control) in {"textbox", "combobox"}
                    and any(term in _norm(" ".join([f.label, f.group_label or "", f.name or ""])) for term in ("email", "e-mail"))
                    for f in visible
                ):
                    return True  # the form is gone — re-enter the loop so the router re-classifies
                try:
                    values = _collect_values(visible)
                except _WallTakeover as exc:
                    return _wall_takeover_terminal(exc)
            fill_error = None
            for fld in visible:
                if fld.field_id not in values:
                    continue
                if values[fld.field_id] == "" and str(fld.control) not in {"checkbox", "toggle"}:
                    continue
                try:
                    self.bridge.answer_field(fld.field_id, values[fld.field_id])
                except BrowserToolError as exc:
                    fill_error = exc
                    self._emit("browser_error", {"code": exc.code, "message": f"{exc.code} while filling authentication control", "field_id": fld.field_id})
                    break
            if fill_error is None or fill_error.code not in {"field_not_found", "stale_field"}:
                break
        if fill_error is not None:
            self._workday_note_takeover(page, f"sign-in fill failed: {fill_error.code}")
            return False
        # W23g (GE): the panel re-renders once the form is filled — the
        # submit control's cached field id goes stale (live: `stale_field`
        # escaped prepare). Re-observe once so the submit clicks the FRESH
        # control by id; on failure the snapshot stays and the id path
        # falls back to the label path.
        try:
            fields = self.bridge.list_fields()
        except BrowserToolError:
            pass
        # Step 1 (plan 10): read back the filled credentials before any submit click.
        # Booleans only; the values themselves are never logged.
        readback = self._workday_credential_readback(visible, values, fields)
        if not readback["ready"]:
            self._emit("credential_readback_failed", {"state": page.value, **readback})
            self._workday_note_takeover(page, "credential read-back failed before submit; nothing submitted")
            return False
        self._emit('authentication_submit_intent', {'state': page.value})
        self._workday_auth_origin = page.value
        self._workday_auth_submitted = "create_account" if page is WorkdayPage.CREATE_ACCOUNT else "sign_in"
        self._workday_auth_outcome_waited = False
        self._workday_account_action = self._workday_auth_submitted
        self._last_click_label = ""
        # W23g (GE): page-scoped submit markers — a sign-in page must never
        # fall through to the create-account markers (and vice versa): the
        # site header also exposes both labels.
        submit_markers = (
            WORKDAY_SIGNIN_BUTTON_MARKERS
            if page is WorkdayPage.SIGN_IN
            else WORKDAY_CREATE_BUTTON_MARKERS
        )
        signup_submit = page is WorkdayPage.CREATE_ACCOUNT
        if signup_submit:
            # Recorded before the click: a crash after this point leaves the attempt uncertain.
            self._record_account_attempt("create_submitted")
        elif page is WorkdayPage.SIGN_IN:
            self._record_account_attempt('sign_in_submit_intent')
        if not self._workday_click(state, fields, state.buttons, *submit_markers):
            uncertain = bool(getattr(self, '_last_click_uncertain', False))
            if signup_submit and not uncertain:
                self._record_account_attempt("create_failed", "submit control not actuable; nothing submitted")
            elif page is WorkdayPage.SIGN_IN:
                self._record_account_attempt('sign_in_submit_uncertain' if uncertain else 'sign_in_not_actuated',
                                             'authentication action outcome is uncertain' if uncertain else 'router issued no submit click')
            self._workday_auth_submitted = ''
            self._workday_account_validation_stopped = True
            if preparation is not None:
                preparation.status = STATUS_BLOCKED
                preparation.blocker = 'LOGIN_REQUIRED'
                preparation.reason = ('Workday authentication click outcome is uncertain; no automatic retry' if uncertain else
                                      'Workday native authentication submit was not actuated; no credential submission confirmed')
            self._workday_note_takeover(page, "sign-in submit control not actuable")
            return False
        self._emit("sign_in_submitted" if page is WorkdayPage.SIGN_IN else "create_account_submitted", {"state": page.value})
        if page is WorkdayPage.SIGN_IN:
            self._workday_sign_in_submissions += 1
            self._record_account_attempt('sign_in_submitted')
        self._workday_auth_started_at = __import__("time").time()
        return True

    def _workday_credential_readback(
        self,
        filled: list[BrowserField],
        values: dict[str, str],
        fields: list[BrowserField],
    ) -> dict[str, bool]:
        """Check the filled sign-in/signup fields before a submit click.

        ``filled`` and ``values`` come from the same observation. ``fields`` is
        the fresh re-observation, which may carry rotated field ids after a
        re-render, so fields are compared by category (email or password), not
        by id. Ready only when exactly one email field and at least one password
        field sit in the same scope (the active dialog when one is open), and
        every current value equals the value that was filled. Returns booleans only.
        """
        def _text(f: BrowserField) -> str:
            return _norm(" ".join([f.label, f.group_label or "", f.name or ""]))

        def _is_password(f: BrowserField) -> bool:
            return "password" in _text(f) or str(f.input_type or "").lower() == "password"

        def _is_email(f: BrowserField) -> bool:
            return not _is_password(f) and any(term in _text(f) for term in ("email", "e-mail"))

        expected_emails = [values[f.field_id] for f in filled if f.control in FILLABLE_CONTROLS and _is_email(f) and f.field_id in values]
        expected_passwords = [values[f.field_id] for f in filled if f.control in FILLABLE_CONTROLS and _is_password(f) and f.field_id in values]

        visible = [f for f in fields if f.visible and not f.disabled and f.control in FILLABLE_CONTROLS]
        dialog = [f for f in visible if f.active_dialog]
        scope = dialog or visible
        emails = [f for f in scope if _is_email(f)]
        passwords = [f for f in scope if _is_password(f)]

        email_ok = (
            len(emails) == 1
            and len(expected_emails) == 1
            and str(expected_emails[0]).strip() != ""
            and str(emails[0].value or "").strip() == str(expected_emails[0]).strip()
        )
        password_ok = (
            bool(passwords)
            and len(passwords) == len(expected_passwords)
            and all(str(expected) != "" for expected in expected_passwords)
            and all(str(current.value or "") == str(expected) for current, expected in zip(passwords, expected_passwords))
        )
        return {
            "email_found": len(emails) == 1,
            "email_read_back": email_ok,
            "password_found": bool(passwords),
            "password_read_back": password_ok,
            "in_active_dialog": bool(dialog),
            "ready": email_ok and password_ok,
        }

    def _workday_pick_choice(self, buttons: list[str]) -> str:
        """Prefer exact Apply Manually; abstain rather than enter resume autofill."""
        matches = [str(button) for button in buttons if _norm(str(button or "")) == "apply manually"]
        return matches[0] if len(matches) == 1 else ""

    def _workday_click(self, state: PageState, fields: list[BrowserField], buttons: list[str], *markers: str) -> str:
        """Click the first visible page button matching any marker (bounded).

        W23g (GE Rehearsal B): router clicks navigate (login submit, apply
        entry, choice) — one bounded wait lands the navigation before the
        next step re-observes, so the router classifies the page the click
        actually led to instead of stale DOM still in flight (GE live: the
        whole post-login sequence ran in ~1 s against the pre-login page and
        tripped the cycle stop). Same non-fatal wait the generic loop has
        after ``continue_`` (W6 G15); on timeout the existing honest stops
        stay the floor.

        W23g (GE): when a *button field* carries the exact label, click it
        by ``field_id`` — the site header exposes the same label ("Sign
        In") earlier in DOM order, and the label path resolves to that
        chrome toggle instead of the panel's submit (live: login was never
        actually submitted). Labeled field first, label path as fallback.
        """
        from src.agents.ats_flow import is_workday_submit_label

        self._last_click_uncertain = False
        labeled: dict[str, list[BrowserField]] = {}
        dialog_fields = [f for f in fields if f.active_dialog and f.visible and not f.disabled]
        if dialog_fields:
            fields = dialog_fields
        for fld in fields:
            if str(fld.control) == "button" and str(fld.label) and fld.visible and not fld.disabled:
                labeled.setdefault(_norm(str(fld.label)), []).append(fld)
        lowered = [(str(b or ""), _norm(str(b or ""))) for b in buttons]
        for marker in markers:
            marker = _norm(marker)
            for button, text in lowered:
                if not marker or marker not in text:
                    continue
                if marker in {'sign in','sign-in','log in','login'} and text not in {'sign in','sign-in','log in','login'}:
                    continue  # Email-method choice is explicit; never fuzzy-select social login.
                modal_choice = any(choice in text for choice in self._WORKDAY_CHOICE_HINTS)
                if is_workday_submit_label(button, allow_entry_apply=True) and not modal_choice:
                    return ""  # never actuate final-submit controls (entry "Apply" is allowed)
                exact_fields = labeled.get(_norm(button), [])
                if len(exact_fields) > 1:
                    scoped = [fld for fld in exact_fields if fld.form_scoped]
                    if len(scoped) == 1:
                        exact_fields = scoped
                if len(exact_fields) > 1:
                    # The form's real submit (input type "submit") beats a same-labelled
                    # toggle inside the same dialog: the toggle closes the panel, never submits.
                    submits = [fld for fld in exact_fields if str(fld.input_type or "").lower() == "submit"]
                    if len(submits) == 1:
                        exact_fields = submits
                if len(exact_fields) > 1:
                    return ""  # duplicate exact button labels are ambiguous; never fall back to DOM order
                if len(exact_fields) == 1:
                    exact = exact_fields[0]
                    try:
                        self.bridge.click(field_id=exact.field_id, allow_entry_apply=True)
                    except BrowserToolError as exc:
                        self._last_click_uncertain = exc.code == 'click_not_actuated_or_uncertain'
                        self._emit('workday_click_refused', {'code': exc.code, 'control': exact.field_id})
                        if exc.code == "submit_not_allowed":
                            return ""
                        return ""  # stale exact control must be re-observed, not label-guessed
                else:
                    # Do not fuzzy-match a modal choice: the browser bridge's
                    # exact-label mode refuses duplicate matches at the tool boundary.
                    try:
                        self.bridge.click(label=button, allow_entry_apply=True, exact=True)
                    except TypeError:
                        try:
                            self.bridge.click(label=button, allow_entry_apply=True)
                        except BrowserToolError as exc:
                            self._last_click_uncertain = exc.code == 'click_not_actuated_or_uncertain'
                            if exc.code in {"submit_not_allowed", "control_not_found", "ambiguous_control", "stale_field", "field_not_found", "click_not_actuated_or_uncertain"}:
                                return ""
                            raise
                    except BrowserToolError as exc:
                        self._last_click_uncertain = exc.code == 'click_not_actuated_or_uncertain'
                        if exc.code in {"submit_not_allowed", "control_not_found", "ambiguous_control", "stale_field", "field_not_found", "click_not_actuated_or_uncertain"}:
                            return ""
                        raise
                self._last_click_label = button
                self._emit("workday_button_click", {"clicked": button})
                try:
                    self.bridge.wait_for_change(str(state.fingerprint or ""))
                except Exception:  # noqa: BLE001 - timeout/fake: honest stops stay the floor
                    pass
                return button
        return ""

    def _workday_note_takeover(self, page: Any, reason: str) -> None:
        self._emit("takeover_required", {"state": getattr(page, "value", str(page)), "reason": str(reason)[:200]})

    def _workday_stop_cycle(self, page: Any, preparation: BrowserPreparation) -> bool:
        """W23f (Q9): this state was revisited past the bound — stop for a human.

        The router never acts on a tripped cycle: the terminal status is set
        here and ``prepare()`` finishes the run instead of falling through to
        the generic loop (whose stall detector is likewise reset by every
        page change, letting a cross-page sign-in cycle burn the whole step
        budget). Sign-in/create-account walls stop as the designed
        no-credentials takeover (BLOCKED + LOGIN_REQUIRED → tape TAKEOVER,
        workflow NEEDS_INPUT — application_preparation's BLOCKED mapping);
        every other state stops as an honestly-labeled loop.
        """
        from src.agents.ats_flow import WorkdayPage

        if page in {WorkdayPage.SIGN_IN, WorkdayPage.CREATE_ACCOUNT}:
            reason = self._WORKDAY_WALL_EXHAUSTED
            preparation.status = STATUS_BLOCKED
            preparation.blocker = "LOGIN_REQUIRED"
        else:
            reason = self._WORKDAY_LOOP_EXHAUSTED.format(state=str(getattr(page, "value", page)))
            preparation.status = STATUS_NEEDS_INPUT
        self._workday_note_takeover(page, reason)
        preparation.reason = reason
        return False

    # --- helpers --------------------------------------------------------

    # --- W12 (T9, §2.8): one bounded format-only reformat -------------------

    _REFORMAT_EXCLUDE = ("password", "otp", "one-time", "verification", "security code", "salary", "ssn", "social security", "date of birth", "dob")
    _PHONE_LABEL_HINTS = ("phone", "mobile", "telephone", "contact number", "cell")

    def _scoped_sig(self, sig: str) -> str:
        """Scope a field signature to the current questionnaire page context."""
        ctx = str(getattr(self, "_page_context", "") or "")
        return f"{ctx}||{sig}" if ctx else sig

    def _question_service(self) -> Any | None:
        """The durable question service behind the answer-provider chain."""
        service = getattr(self.answers, "question_service", None)
        if service is not None:
            return service
        store = getattr(self.answers, "store", None)
        if store is None:
            base = getattr(self.answers, "base_provider", None)
            if base is not None:
                store = getattr(base, "store", None) or getattr(
                    getattr(base, "question_service", None), "store", None,
                )
        if store is None:
            return None
        try:
            from src.workflow.application_questions import ApplicationQuestionService

            return ApplicationQuestionService(store)
        except Exception:  # noqa: BLE001 - the journal is an enhancement
            return None

    def _reformat_once(
        self,
        visible: list[BrowserField],
        state: PageState,
        filled: dict[str, FilledField],
        preparation: BrowserPreparation,
    ) -> bool:
        """Re-express ONE filled value in the format the page demands.

        Deterministic, format-only: digits-only for phone-like labels. The
        stored answer (vault/profile) is never changed — only the on-page
        representation. Returns True when a refill was attempted.
        """
        for fld in visible:
            sig = self._scoped_sig(_signature(fld))
            entry = filled.get(sig)
            if entry is None or fld.control not in {"textbox", "textarea", "combobox"}:
                continue
            label_text = _norm(" ".join([fld.label, fld.group_label or "", fld.name or ""]))
            if any(term in label_text for term in self._REFORMAT_EXCLUDE):
                continue
            if not any(hint in label_text for hint in self._PHONE_LABEL_HINTS):
                continue
            value_str = str(entry.value or "")
            digits = "".join(ch for ch in value_str if ch.isdigit())
            if not digits or digits == value_str.strip():
                continue  # already bare digits, or nothing numeric to strip
            # A leading country code the page does not want: drop it.
            country_code = ""
            for phone_code_field in visible:
                code_label = _norm(" ".join([phone_code_field.label, phone_code_field.group_label or "", phone_code_field.name or ""]))
                if "phone code" not in code_label and "calling code" not in code_label:
                    continue
                evidence = " ".join([
                    str(phone_code_field.value or ""),
                    *(str(option.label or option.value) for option in phone_code_field.options if option.selected),
                    str(phone_code_field.label or ""),
                ])
                match = __import__("re").search(r"\+(\d{1,3})", evidence)
                if match:
                    country_code = match.group(1)
                    break
            if len(digits) > 10:
                if not country_code or not digits.startswith(country_code):
                    continue  # no evidence for stripping a calling code; never guess
                candidate = digits[len(country_code):]
            else:
                candidate = digits
            if candidate == value_str.strip():
                continue
            self._emit("validation_reformat", {"field_id": fld.field_id, "label": fld.label})
            try:
                self._answer_owned_field(fld.field_id, candidate)
            except BrowserToolError as exc:
                self._emit("browser_error", {
                    "code": exc.code,
                    "message": f"{exc.code} while reformatting a phone field",
                    "field_id": fld.field_id,
                })
                continue
            entry.value = candidate
            filled[sig] = entry
            return True
        return False

    # --- W12 (T4): deterministic file-slot gate + attach verification -------

    def _saved_resume_inventory_need(self) -> str:
        """A full widget can hide its picker; audit saved rows independently."""
        path = str(getattr(self.answers, 'resume_path', '') or '')
        observe = getattr(self.bridge, 'workday_attachments_snapshot', None)
        if not path or not callable(observe):
            return ''
        try:
            snapshot = observe()
        except BrowserToolError as exc:
            if exc.code == 'unknown_tool':
                return ''  # legacy transports retain their field-level checks
            return 'Saved resume attachments could not be verified; nothing uploaded'
        if not snapshot.get('supported'):
            return ''
        expected = os.path.basename(path)
        known = self._previously_attached_resume(expected)
        widgets = [w for w in snapshot.get('widgets', []) if w.get('kind') == 'resume'
                   or (known and any(str(item.get('filename') or '').casefold() == expected.casefold()
                                     for item in w.get('items', [])))]
        if snapshot.get('complete') is False:
            return 'Saved resume attachments inventory is incomplete; nothing uploaded'
        if not widgets:
            return ''
        reason = 'Saved resume attachments need review: require one successful approved file with verified provenance; nothing uploaded'
        if len(widgets) != 1 or not widgets[0].get('complete'):
            return reason
        items = widgets[0].get('items') or []
        if not items:
            return ''
        if (len(items) == 1 and str(items[0].get('filename') or '').casefold() == expected.casefold()
                and items[0].get('successful') is True and known):
            self._emit('resume_attachment_inventory_verified', {'count': 1})
            return ''
        return reason

    def _classify_file_field(self, fld: BrowserField) -> dict[str, Any] | None:
        """Classify a file control via the Node boundary (None = legacy path).

        ``None`` keeps the pre-W12 behavior for bridges that do not implement
        ``file_control`` (test fakes, older tool processes) — degrade, never
        break.
        """
        classifier = getattr(self.bridge, "file_control", None)
        if not callable(classifier):
            return None
        try:
            result = classifier(fld.field_id)
        except BrowserToolError:
            return None
        except Exception:  # noqa: BLE001 - classification is an enhancement
            return None
        return result if isinstance(result, dict) else None

    def _upload_with_verification(self, fld: BrowserField, value: Any) -> tuple[bool, str]:
        """Upload with attach-echo verification (one retry, then honest stop).

        Attachment/echo failures may retry once. A pending or otherwise
        unverified existing upload item stops without re-uploading it. Other
        browser errors retain the loop's structured-failure contract.
        """
        basename = os.path.basename(str(value))
        approved_digest = ""
        if str(value) == str(getattr(self.answers, "resume_path", "") or ""):
            approved_digest = str(getattr(self.answers, "resume_digest", "") or "")
        authority = getattr(self.answers, "resume_upload_authority", None)
        last_reason = ""
        for attempt in (1, 2):
            try:
                if authority is not None:
                    if not approved_digest:
                        return False, "The upload does not match the approved resume reference."
                    valid, reason = authority()
                    if not valid:
                        return False, reason
                if approved_digest:
                    result = self.bridge.upload(fld.field_id, str(value), approved_digest=approved_digest)
                    if (result or {}).get("attached_digest") != approved_digest:
                        return False, "The browser did not verify the approved resume bytes."
                else:
                    result = self.bridge.upload(fld.field_id, str(value))
            except BrowserToolError as exc:
                if exc.code == "upload_digest_mismatch":
                    if authority is not None:
                        return authority(bytes_changed=True)
                    return False, "Resume bytes changed after approval."
                if exc.code in {'upload_pending', 'upload_unverified'}:
                    self._emit('upload_unverified', {'field_id': fld.field_id, 'code': exc.code})
                    return False, f'upload acknowledgement is not verified ({exc.code}); existing item retained without re-upload'
                if exc.code == "attach_failed":
                    self._emit("upload_retry", {"field_id": fld.field_id, "code": exc.code, "attempt": attempt})
                    last_reason = f"attach failed: {exc}"
                    if attempt == 1:
                        continue
                    return False, last_reason
                raise
            echoed = str((result or {}).get("echoed_name") or "")
            if echoed and not _echo_matches(echoed, basename):
                last_reason = f"attach echo mismatch: page shows {echoed!r}, uploaded {basename!r}"
                self._emit("upload_echo_mismatch", {"field_id": fld.field_id})
                if attempt == 1:
                    continue
                return False, last_reason
            self._record_resume_attachment(basename)
            return True, ""
        return False, last_reason or "attach failed after retry"

    def _record_resume_attachment(self, basename: str) -> None:
        service = getattr(self.answers, 'question_service', None)
        digest = str(getattr(self.answers, 'resume_digest', '') or '')
        workflow_id = str(getattr(self.answers, 'workflow_id', '') or '')
        if service is not None and digest and workflow_id:
            try:
                service.store.record_workflow_events(workflow_id, [{
                    'event_type': 'RESUME_ATTACHMENT_VERIFIED', 'digest': digest, 'filename': basename,
                }])
            except Exception:  # noqa: BLE001 - audit never breaks successful attachment
                pass

    def _previously_attached_resume(self, basename: str) -> bool:
        """Echoed filename alone cannot prove a regenerated PDF has same bytes."""
        service = getattr(self.answers, 'question_service', None)
        digest = str(getattr(self.answers, 'resume_digest', '') or '')
        workflow_id = str(getattr(self.answers, 'workflow_id', '') or '')
        if service is None or not digest or not workflow_id:
            return False
        try:
            with service.store.transaction() as conn:
                receipts = conn.execute(
                    "SELECT payload_json FROM events WHERE workflow_id = ? AND event_type = 'RESUME_ATTACHMENT_VERIFIED'",
                    (workflow_id,),
                ).fetchall()
                if any((entry := json.loads(row['payload_json']))['digest'] == digest and entry['filename'] == basename for row in receipts):
                    return True
                prior = conn.execute(
                    'SELECT 1 FROM application_plans WHERE workflow_id = ? AND resume_digest = ? LIMIT 1',
                    (workflow_id, digest),
                ).fetchone()
            return prior is not None
        except Exception:  # noqa: BLE001 - unknown evidence means re-verify
            return False

    def _click_apply_entry(self, state: Any, visible: list[BrowserField]) -> bool:
        """W23d: click the adapter's apply-entry control (once per fingerprint).

        Entry labels are read-only adapter facts (W12); the Node tool keeps the
        strict final-submit refusal and only the explicit router flag lets the
        bare "Apply" control through (W13) — exactly what the Workday router
        already does. Abstain-on-drift: no adapter, no marker, or no matching
        control keeps the honest ``no_continue_control`` stop.
        """
        from src.agents.ats_flow import hints_for

        fp = str(getattr(state, "fingerprint", "") or "")
        if not fp or fp == self._apply_entry_fp:
            return False
        try:
            hints = hints_for(self.current_url or "", state, list(visible or []))
        except Exception:  # noqa: BLE001 - hints are enhancement, never a dependency
            hints = None
        if hints is None or not hints.apply_entry_labels:
            return False
        for label in hints.apply_entry_labels:
            try:
                clicked = self.bridge.click(label=str(label), allow_entry_apply=True)
            except BrowserToolError as exc:
                if exc.code in {"control_not_found", "invalid_value"}:
                    continue
                return False  # submit_not_allowed (and anything else): safety spine wins
            self._apply_entry_fp = fp
            self._emit(
                "apply_entry_click",
                {
                    "clicked": str(label),
                    "adapter": str(getattr(hints, "adapter", "") or ""),
                    "fingerprint": str((clicked or {}).get("fingerprint") or fp),
                },
            )
            return True
        self._apply_entry_fp = fp
        return False

    def _wait_initial_render(self, state: Any) -> bool:
        """W23d/W23g: one bounded hydration wait before the honest stop.

        A cold first load can reach ``continue_`` before the ATS page renders
        anything (live tape: zero controls on a page that lists ten warm).
        W23g (GE Rehearsal B): the opposite also holds — GE's autofill
        step-1 renders its footer LAST (probe: chrome-only +0.4s, headings
        and step indicators +2s, ``Continue`` only +4s), so ``state.buttons``
        can be non-empty while the page is STILL hydrating. Controls that
        are not continue/submit evidence (step indicators, "Back to Job
        Posting") no longer decline the wait: it runs regardless, exactly
        one bounded wait per page fingerprint, and an unchanged page keeps
        the honest stop.
        """
        fp = str(getattr(state, "fingerprint", "") or "")
        if not fp or fp == self._render_waited_fp:
            return False
        self._render_waited_fp = fp
        try:
            waited = self.bridge.wait_for_change(fp, timeout_ms=10_000)
        except BrowserToolError:
            return False
        new_fp = str((waited or {}).get("fingerprint") or "")
        changed = bool((waited or {}).get("changed")) or bool(new_fp and new_fp != fp)
        if not changed:
            # G4 (session 2): 'walk 5 budget exhausted' came from the render
            # wait consuming a step, looping back to 0-fields state, and the
            # continue path re-looping. An unchanged page keeps the honest
            # stop — but never a second wait for the same page.
            return False
        self._emit("initial_render_waited", {"fingerprint": new_fp})
        return True

    def _recover_vanished_field(
        self,
        field: BrowserField,
        state: PageState,
        filled: dict[str, FilledField],
        value: Any,
        preparation: BrowserPreparation,
    ) -> bool:
        """F6 (Phase 8C review): bounded recovery for a mid-round vanish.

        A branch-changing answer can hide a control after the round's
        inventory was collected (a parent hides its child). Re-observe once:
        a vanished question retires its actionable need immediately — the
        service row stays as history — while a merely rerendered one is
        retried once under its fresh id. One extra observation and at most
        one extra actuation per field per round; anything else stays a
        plain skip for the next round, never a failure.
        """
        try:
            fresh = [f for f in self.bridge.list_fields() if f.visible and not f.disabled]
        except BrowserToolError:
            return False
        pair = (_norm(field.group_label or field.label), field.control)
        live = [f for f in fresh if (_norm(f.group_label or f.label), f.control) == pair]
        if not live:
            before = len(preparation.needs)
            preparation.needs[:] = [
                n for n in preparation.needs if (_norm(n.label), n.control) != pair
            ]
            if len(preparation.needs) != before:
                self._emit("conditional_need_retired", {"count": before - len(preparation.needs), "mid_round": True})
            try:
                service = self._question_service()
                workflow_id = str(getattr(self.answers, "workflow_id", "") or "")
                if service is not None and workflow_id:
                    service.supersede_hidden_conditional_needs(
                        workflow_id, str(getattr(self, "_page_context", "") or ""), {pair},
                    )
            except Exception:  # noqa: BLE001 - retirement never breaks the walk
                pass
            return False
        target = live[0]
        if target.field_id == field.field_id:
            return False  # same id still listed: transient blip, next round retries
        try:
            self._answer_owned_field(target.field_id, value)
        except BrowserToolError:
            return False
        self._emit("field_action_completed", {"field_id": target.field_id, "label": target.label, "recovered": True})
        if self._workday_adapter_owns():
            try:
                self._reconcile_filled_value(target, state, value)
            except Exception:  # noqa: BLE001 - read-back is best effort
                pass
        filled[self._scoped_sig(_signature(target))] = FilledField(
            field_id=target.field_id, label=target.label, control=target.control, value=value,
        )
        return True

    def _personal_country_conflict(self, visible: list[BrowserField], state: PageState) -> str:
        if not self._workday_adapter_owns() or not any(_norm(h) == 'my information' for h in _active_headings(state)):
            return ''
        countries = [f for f in visible if f.name == 'country' and f.control in {'combobox', 'select'} and f.frame == 'main']
        if len(countries) != 1:
            return ''
        field = countries[0]
        explicit = getattr(self.answers, 'explicit_answer_for', None)
        expected = explicit(field) if callable(explicit) else None
        if expected is None:
            resolver = getattr(self.answers, 'resolver', None)
            if resolver is None:
                return ''
            from src.agents.answer_resolver import ResolutionStatus
            approved = resolver.resolve_field(field, state)
            if approved.status is not ResolutionStatus.RESOLVED:
                return ''
            expected = approved.answer
        from src.agents.answer_resolver import _country_group
        current, wanted = str(field.value or '').strip(), str(expected or '').strip()
        equivalent = bool(current and wanted and (current.casefold() == wanted.casefold()
            or (_country_group(current) and _country_group(current) == _country_group(wanted))))
        return '' if equivalent else 'Country selection is unverified or differs from the approved country; stopped before Save and Continue'

    def _retire_committed_dropdown_need(self, field: BrowserField, value: Any, preparation: BrowserPreparation) -> None:
        """Retire an in-memory need only after fresh owned committed proof.

        Durable question rows retain their independent scope/policy gate.
        """
        if field.control == 'radio':
            fresh = [f for f in self.bridge.list_fields() if f.visible and not f.disabled
                     and f.control == 'radio' and _signature(f) == _signature(field)]
            selected = [f for f in fresh if f.checked and not f.invalid]
            if len(selected) != 1 or _norm(value) not in {_norm(selected[0].label), _norm(selected[0].value)}:
                return
            ids = {f.field_id for f in fresh}
            labels = {f.label for f in fresh} | {field.group_label or field.label}
            preparation.needs[:] = [n for n in preparation.needs if not (
                n.control == 'radio' and n.field_id in ids and n.label in labels)]
            return
        if field.control not in {'combobox', 'select', 'listbox'}:
            return
        own_labels = {field.label, field.group_label or field.label}
        def owns(need: AnswerNeed) -> bool:
            return need.field_id == field.field_id and need.control == field.control and need.label in own_labels
        if not any(owns(need) for need in preparation.needs):
            return
        fresh = [f for f in self.bridge.list_fields() if f.visible and not f.disabled]
        candidates = [f for f in fresh if f.field_id == field.field_id and f.frame == field.frame
                      and f.control == field.control and f.name == field.name]
        if len(candidates) != 1:
            return
        current = candidates[0]
        if field.group_label:
            if current.group_label != field.group_label:
                return
        elif (not field.name or len([f for f in fresh if f.frame == field.frame and f.name == field.name]) != 1):
            if current.label != field.label:
                return
        if current.invalid or str(current.value or '').strip().casefold() != str(value or '').strip().casefold():
            return
        preparation.needs[:] = [need for need in preparation.needs if not owns(need)]
        self._emit('field_need_verified', {'field_id': field.field_id})

    def _control_inventory_changed(self, field: BrowserField, state: PageState) -> bool:
        """A probe/action on an obsolete SPA inventory is not a missing applicant fact."""
        if not self._workday_adapter_owns():
            return False
        current=self.bridge.page_state()
        fields=[f for f in self.bridge.list_fields() if f.visible and not f.disabled]
        def marker(page):
            headings=[_norm(h) for h in _active_headings(page)]
            steps=tuple(h for h in headings if re.match(
                r'^(?:my information|my experience|work experience|education|application questions|'
                r'voluntary disclosures|self identification|review(?: your application)?|sign in|create account)(?:$| \d)',h))
            return page.url,steps
        if marker(current)!=marker(state):
            self._round_page_changed=True
            self._emit('field_inventory_transition',{'field_id':field.field_id})
            return True
        matches=[f for f in fields if f.field_id==field.field_id and f.frame==field.frame
                 and f.control==field.control and f.name==field.name]
        if len(matches)!=1:
            return True
        actual=matches[0]
        return (actual.value!=field.value or actual.checked!=field.checked
                or actual.group_label!=field.group_label)

    def _workday_preferred_source(self, field: BrowserField, state: PageState) -> str:
        if (not self._workday_adapter_owns() or field.control != 'textbox'
                or field.prompt_committed is None
                or not any(_norm(heading) == 'my information' for heading in _active_headings(state))):
            return ''
        resolver = getattr(self.answers, 'resolver', None)
        profile = getattr(resolver, 'profile', None)
        preferred = getattr(profile, 'approved_application_answers', {}).get('workday_source_fallback', '')
        if not preferred:
            return ''
        from src.agents.answer_resolver import ResolutionStatus, canonical_key_for_question

        if canonical_key_for_question(field.group_label or field.label)[0] != 'how_heard':
            return ''
        explicit = getattr(self.answers, 'explicit_answer_for', None)
        if callable(explicit) and explicit(field) is not None:
            return ''
        resolved = resolver.resolve_field(field.model_copy(update={'options': [], 'options_complete': False}), state)
        return preferred if resolved.status is ResolutionStatus.RESOLVED and resolved.answer == preferred else ''

    def _workday_owner_target(self) -> str:
        resolver = getattr(self.answers, 'resolver', None)
        profile = getattr(resolver, 'profile', None)
        return getattr(profile, 'approved_application_answers', {}).get('workday_owner_target', '')

    def _answer_owned_field(self, field_id: str, value: Any, **parameters: Any) -> Any:
        target = self._workday_owner_target()
        if target:
            parameters['workday_target_url'] = target
        return self.bridge.answer_field(field_id, value, **parameters)

    def _select_workday_source(self, field: BrowserField, preferred: str, state: PageState) -> str:
        target = self._workday_owner_target()
        if target:
            result = self.bridge.workday_source_select(field.field_id, preferred, workday_target_url=target)
        else:
            result = self.bridge.workday_source_select(field.field_id, preferred)
        value = str(result.get('value') or '')
        strategy = str(result.get('strategy') or '')
        current = [seen for seen in self.bridge.list_fields() if seen.field_id == field.field_id
                   and seen.visible and not seen.disabled and _field_key(seen) == _field_key(field)]
        if (not value or strategy not in {'preferred', 'fallback', 'preserved'} or len(current) != 1
                or current[0].invalid or current[0].prompt_committed is not True or current[0].value != value):
            raise BrowserToolError('commit_failed', 'source selection did not read back in the owned control')
        self.answers.record_workday_source_selection(current[0], value, strategy, state)
        self._emit('workday_source_selected', {'strategy': strategy})
        return value

    @staticmethod
    def _workday_required_choice_reset(field: BrowserField, value: Any) -> bool:
        if not field.required:
            return False
        if field.control in {'checkbox', 'toggle'}:
            return str(value).strip().casefold() in {'true', 'yes', '1', 'checked', 'on'} and not field.checked
        if field.control not in {'textbox', 'textarea'} or field.value not in ('', None) or not value:
            return False
        from src.agents.answer_resolver import _guard_text, _is_signature_text, _question_text

        return _is_signature_text(_guard_text(field, _question_text(field)))

    def _fill_round(
        self,
        visible: list[BrowserField],
        state: PageState,
        filled: dict[str, FilledField],
        attempts: dict[str, int],
        preparation: BrowserPreparation,
    ) -> bool:
        """Fill every answerable visible field once. Returns True if any fill landed."""
        acted = False
        # Initialize the calendar year before month/day. Some widgets reset
        # their calendar when the year commits; DOM order is commonly MDY.
        groups = {}
        for field in visible:
            if field.date_group and field.date_component and not field.readonly:
                key = (field.frame, field.date_group, field.group_label)
                groups.setdefault(key, []).append(field)
        complete = {key: sorted(peers, key=lambda f: {'year': 0, 'month': 1, 'day': 2}[f.date_component])
                    for key, peers in groups.items() if len(peers) == 3
                    and {f.date_component for f in peers} == {'year', 'month', 'day'}}
        ordered, emitted = [], set()
        for field in visible:
            key = (field.frame, field.date_group, field.group_label)
            if key in complete:
                if key not in emitted:
                    ordered.extend(complete[key])
                    emitted.add(key)
            else:
                ordered.append(field)
        visible = ordered
        for fld in visible:
            source_meaning = None
            if fld.control not in FILLABLE_CONTROLS or fld.readonly:
                continue
            if (self._workday_adapter_owns() and getattr(fld,'history_section',None) in {'employment','education'}
                    and getattr(self,'_last_history_status','')=='complete' and getattr(self,'_history_done',False)):
                continue  # Dedicated approved-record reconciliation owns these controls, including empty search boxes for pills.
            # Prefix is not inferred from a name or resume. Leave optional
            # titles of address blank unless the operator selects one.
            if not fld.required and _norm(fld.label).startswith('prefix '):
                continue
            if (
                self._workday_adapter_owns()
                and fld.control == 'combobox'
                and not fld.invalid
                and _norm(fld.label).startswith(('state ', 'country / territory ', 'phone device type '))
                and 'select one' not in _norm(fld.label)
            ):
                # Workday's saved identity dropdowns put the chosen option in
                # the trigger label but leave the button's value attribute
                # empty. Re-opening those fields can expose unrelated stale
                # typeahead lists instead of the already-committed selection.
                explicit=getattr(self.answers,'explicit_answer_for',None)
                decision=explicit(fld) if callable(explicit) else None
                if decision is None or str(decision).strip().casefold()==str(fld.value or '').strip().casefold():
                    self._reconcile_prefilled_option(fld,state)
                    continue
            # Reopened Workday drafts already contain the resume-backed work
            # history. Preserve populated role fields and dates; missing
            # required fields still go through normal question resolution.
            if (
                self._workday_adapter_owns()
                and any('my experience' in _norm(h) for h in state.headings)
                and fld.control in {'textbox', 'textarea', 'checkbox'}
                and (bool(fld.checked) if fld.control == 'checkbox' else bool(str(fld.value or '').strip()))
                and not fld.invalid
            ):
                continue
            # S8-B04/P1-2: fill/attempt bookkeeping is scoped to the
            # questionnaire page — identical wording on a later page is a
            # different question and must be filled, not skipped as done.
            # Within-page deduplication is preserved (same page, same key).
            sig = self._scoped_sig(_signature(fld))
            if sig in filled:
                reset = (self._workday_adapter_owns()
                         and self._workday_required_choice_reset(fld, filled[sig].value))
                if getattr(fld, 'prompt_committed', None) is False or reset:
                    filled.pop(sig)  # A rerender lost the choice.
                    if reset and sig not in self._reset_needs:
                        need = AnswerNeed(fld.label, fld.field_id, fld.control,
                                          'required Workday approval reset and needs verified read-back', True)
                        self._reset_needs[sig] = need
                        preparation.needs.append(need)
                else:
                    self._retire_committed_dropdown_need(fld, filled[sig].value, preparation)
                    continue
            if attempts.get(sig, 0) >= self.max_field_attempts:
                continue
            preferred_source = self._workday_preferred_source(fld, state)
            if preferred_source:
                attempts[sig] = attempts.get(sig, 0) + 1
                try:
                    chosen_source = self._select_workday_source(fld, preferred_source, state)
                except BrowserToolError as exc:
                    record = getattr(self.answers, 'record_needs_for', None)
                    reason = f'Workday source selection could not be verified ({exc.code})'
                    if callable(record):
                        self._record_option_need(record, fld, reason, options=[], expected=preferred_source,
                                                 source='workday_source_policy', complete=False,
                                                 context=self._page_context)
                    if not any(need.field_id == fld.field_id for need in preparation.needs):
                        preparation.needs.append(AnswerNeed(fld.label, fld.field_id, fld.control, reason, fld.required))
                    return acted
                filled[sig] = FilledField(fld.field_id, fld.label, fld.control, chosen_source)
                preparation.needs[:] = [need for need in preparation.needs if need.field_id != fld.field_id]
                return True
            # W23g (GE): a questionnaire combo that already carries a selection
            # (server-side draft or site default — GE pre-selects Country/
            # State/Phone-Device) is ANSWERED. Re-asking it turned the walk's
            # own saved answers into needs-input stops: the label now shows
            # the chosen value ("State Arizona Required"), which no canonical
            # alias can map.
            if (
                fld.control in {"combobox", "select", "multiselect", "listbox"}
                and str(getattr(fld, "value", "") or "").strip()
            ):
                explicit = getattr(self.answers, 'explicit_answer_for', None)
                decision = explicit(fld) if callable(explicit) else None
                if decision is None or str(decision).strip().casefold() == str(fld.value).strip().casefold():
                    if self._workday_adapter_owns():
                        self._reconcile_prefilled_option(fld, state)
                    continue
                # An explicit workflow correction outranks an existing draft
                # selection. Resolve and verify it through the normal actuator.
            # W12 (plan 10 §5): upload only into a verified resume slot.
            if fld.control == "file_upload":
                on_my_experience = any("my experience" in _norm(h) for h in state.headings)
                if self._workday_adapter_owns() and not on_my_experience:
                    continue  # Never upload on an autofill or other pre-experience page.
                classification = self._classify_file_field(fld)
                if self._workday_adapter_owns() and classification is None:
                    if not any(n.field_id == fld.field_id for n in preparation.needs):
                        preparation.needs.append(AnswerNeed(
                            label=fld.label, field_id=fld.field_id, control=fld.control,
                            reason="Workday upload control could not be verified as Resume/CV; no file was attached",
                        ))
                    continue
                if classification is not None:
                    kind = str(classification.get("kind") or "other")
                    if kind != "resume":
                        if not any(n.field_id == fld.field_id for n in preparation.needs):
                            preparation.needs.append(AnswerNeed(
                                label=fld.label, field_id=fld.field_id, control=fld.control,
                                reason=(f"{kind.replace('_', ' ')} upload slot requires a manual decision"
                                        " — the approved resume is never placed here"),
                            ))
                        continue
                    if not bool(classification.get("pdf_compatible")):
                        if not any(n.field_id == fld.field_id for n in preparation.needs):
                            preparation.needs.append(AnswerNeed(
                                label=fld.label, field_id=fld.field_id, control=fld.control,
                                reason=("form accepts only non-PDF uploads "
                                        f"(accept={classification.get('accept') or 'restricted'}) — needs a manual decision"),
                            ))
                        continue
                    resume_path = str(getattr(self.answers, "resume_path", "") or "")
                    inventory = classification.get('attachments') or {}
                    if self._workday_adapter_owns() and inventory.get('supported'):
                        items = inventory.get('items') or []
                        expected = os.path.basename(resume_path)
                        if (inventory.get('complete') and len(items) == 1
                                and str(items[0].get('filename') or '').casefold() == expected.casefold()
                                and items[0].get('successful') is True
                                and self._previously_attached_resume(expected)):
                            self._emit('resume_attachment_preserved', {'field_id': fld.field_id, 'count': 1})
                            continue
                        if items or not inventory.get('complete'):
                            reason = 'Saved resume attachments need review: require one successful approved file with verified provenance; nothing uploaded'
                            if not any(n.field_id == fld.field_id for n in preparation.needs):
                                preparation.needs.append(AnswerNeed(label=fld.label, field_id=fld.field_id,
                                    control=fld.control, reason=reason, required=True))
                            continue
                    if (self._workday_adapter_owns() and resume_path
                            and self._previously_attached_resume(os.path.basename(resume_path))
                            and any(_norm(b) == _norm("Delete " + os.path.basename(resume_path))
                                    for b in state.buttons)):
                        continue
            if fld.control == 'textbox' and self._workday_adapter_owns():
                from src.agents.answer_resolver import canonical_key_for_question
                if canonical_key_for_question(fld.group_label or fld.label)[0] == 'how_heard':
                    try:
                        source_meaning=self.answers(fld.model_copy(update={'options':[],'options_complete':False}),state)
                    except NeedsInputForField:
                        pass
                if canonical_key_for_question(fld.group_label or fld.label)[0] == 'how_heard' and not fld.options:
                    from src.workflow.browser_models import OptionItem
                    if fld.value:
                        # A committed portal channel can preserve the same
                        # approved source without reopening its search box.
                        fld = fld.model_copy(update={'options': [OptionItem(label=str(fld.value), value=str(fld.value))],
                                                     'options_complete': False})
                    else:
                        try:
                            approved_source = source_meaning if source_meaning is not None else self.answers(fld, state)
                            source_options = self.bridge.field_options_snapshot(fld.field_id, query=str(approved_source))
                            if source_options.get('complete'):
                                fld = fld.model_copy(update={'options': [OptionItem(label=str(o), value=str(o))
                                                                         for o in source_options.get('options', [])],
                                                             'options_complete': True})
                        except (NeedsInputForField, BrowserToolError):
                            pass  # Normal resolver/actuator keeps the honest stop.
            if fld.control in {'combobox', 'listbox'} and not fld.options and self._workday_adapter_owns():
                # Workday renders custom choices only after the popup opens.
                # Observe the offered options before resolving or recording a
                # question; never guess from a stale answer in another tenant.
                try:
                    from src.workflow.browser_models import OptionItem

                    probe = getattr(self.bridge, 'field_options_snapshot', None)
                    snapshot = probe(fld.field_id) if callable(probe) else {
                        'options': self.bridge.field_options(fld.field_id), 'complete': False,
                    }
                    if not snapshot.get('complete') and self._control_inventory_changed(fld,state):
                        return True
                    if snapshot.get('diag', {}).get('popup_dismissal_unverified'):
                        raise BrowserToolError('popup_dismissal_unverified', 'option popup could not be safely closed; stop for review')
                    offered = [str(o) for o in snapshot.get('options', [])]
                    self._emit('field_options_probe', {'label': str(fld.label or ''), 'control': str(fld.control),
                                                       'count': len(offered), 'complete': bool(snapshot.get('complete', False)),
                                                       'diag': snapshot.get('diag', {})})
                    logger.warning('field_options_probe label=%s control=%s count=%d complete=%s diag=%s',
                                   str(fld.label or ''), str(fld.control), len(offered),
                                   bool(snapshot.get('complete', False)), snapshot.get('diag', {}))
                    fld = fld.model_copy(update={
                        'options': [OptionItem(value=o, label=o) for o in offered],
                        'options_complete': bool(snapshot.get('complete', False)),
                    })
                except (BrowserToolError, AttributeError) as exc:
                    if isinstance(exc, BrowserToolError) and exc.code in {'observation_changed_value', 'popup_dismissal_unverified', 'submit_not_allowed', 'control_obscured'}:
                        raise
                    if isinstance(exc,BrowserToolError) and exc.code in {'field_not_found','stale_field'} and self._control_inventory_changed(fld,state):
                        return True
                    fld = fld.model_copy(update={'options_complete': False})
            try:
                value = self.answers(fld, state)
                validate=getattr(self.answers,'validate_before_fill',None)
                if callable(validate):validate(fld,state,value)
            except NeedsInputForField as exc:
                if not any(n.label == fld.label and n.control == fld.control for n in preparation.needs):
                    preparation.needs.append(AnswerNeed(
                        label=fld.label, field_id=fld.field_id,
                        control=fld.control, reason=str(exc) or "no approved answer",
                        required=bool(getattr(fld, "required", True)),
                    ))
                continue
            # W23g (GE): a control that already carries the exact approved
            # value is DONE — re-committing a typeahead whose answer is not
            # literal option text can only fail (live: postal "85286" and
            # the phone number re-commit failed option_not_found every run,
            # raising blocking needs for questions nobody could answer).
            current = str(getattr(fld, "value", "") or "").strip()
            if current and fld.control in {"textbox", "textarea", "combobox", "select", "multiselect", "listbox"}:
                if current == str(value or "").strip() and getattr(fld,'prompt_committed',None) is not False:
                    if self._workday_adapter_owns():
                        self._reconcile_filled_value(fld, state, value)
                    if sig in self._reset_needs and not fld.invalid:
                        need = self._reset_needs.pop(sig)
                        preparation.needs[:] = [item for item in preparation.needs if item is not need]
                    filled[sig] = FilledField(fld.field_id, fld.label, fld.control, value)
                    continue
            offered_labels = [str(o.label or o.value) for o in fld.options]
            if fld.control in {'combobox', 'listbox'} and not fld.options_complete:
                record = getattr(self.answers, 'record_needs_for', None)
                if callable(record):
                    source_for = getattr(self.answers, 'source_for', None)
                    source = source_for(fld) if callable(source_for) else 'approved_answer'
                    demoted = self._record_option_need(record, fld,
                                                       'the current dropdown option set is incomplete; human review required',
                                                       options=offered_labels, expected=value,
                                                       source=source, complete=False,
                                                       context=getattr(self, '_page_context', ''))
                    if demoted is not False and not any(n.field_id == fld.field_id for n in preparation.needs):
                        preparation.needs.append(AnswerNeed(label=fld.group_label or fld.label,
                                                            field_id=fld.field_id, control=fld.control,
                                                            reason='incomplete dropdown options need human review',
                                                            required=fld.required))
                    continue
            if (fld.control in {'combobox', 'listbox', 'select', 'radio'} and offered_labels
                    and str(value or '').strip().casefold() not in {o.strip().casefold() for o in offered_labels}):
                record = getattr(self.answers, 'record_needs_for', None)
                if callable(record):
                    source_for = getattr(self.answers, 'source_for', None)
                    source = source_for(fld) if callable(source_for) else 'approved_answer'
                    demoted = self._record_option_need(record, fld,
                                                       'approved answer is not an offered option',
                                                       options=offered_labels, expected=value,
                                                       source=source, complete=fld.options_complete,
                                                       context=getattr(self, '_page_context', ''))
                    if demoted is not False and not any(n.field_id == fld.field_id for n in preparation.needs):
                        preparation.needs.append(AnswerNeed(label=fld.group_label or fld.label,
                                                            field_id=fld.field_id, control=fld.control,
                                                            reason='approved answer is not an offered option',
                                                            required=fld.required))
                    continue
            attempts[sig] = attempts.get(sig, 0) + 1
            # G16: password values are never emitted to the observability trail.
            emit_value = (str(fld.input_type or "").lower() == "password")
            self._emit("field_action_started", {"field_id": fld.field_id, "label": fld.label, "control": fld.control, "password": emit_value})
            action = None
            source_root_field = fld
            tried_source_roots = {str(value)}
            try:
                if fld.control == "file_upload":
                    ok, reason = self._upload_with_verification(fld, value)
                    if not ok:
                        self._emit("upload_failed", {"field_id": fld.field_id, "reason": reason[:200]})
                        if not any(n.field_id == fld.field_id for n in preparation.needs):
                            preparation.needs.append(AnswerNeed(
                                label=fld.label, field_id=fld.field_id, control=fld.control,
                                reason=reason or "upload could not be verified",
                            ))
                        continue
                else:
                    action = self._answer_owned_field(fld.field_id, value)
                    for depth in range(3):
                        if not isinstance(action, dict) or not action.get('source_navigation'):
                            break
                        from src.agents.answer_resolver import canonical_key_for_question
                        from src.workflow.browser_models import OptionItem
                        if (not self._workday_adapter_owns() or fld.control!='textbox'
                                or canonical_key_for_question(fld.group_label or fld.label)[0]!='how_heard'
                                or action.get('complete') is not True or not action.get('options')):
                            raise BrowserToolError('commit_failed','source category did not expose a complete owned submenu')
                        fld=fld.model_copy(update={'options':[OptionItem(label=str(o),value=str(o)) for o in action['options']], 'options_complete':True,'value':None})
                        from src.agents.answer_resolver import _coerce_to_option
                        candidate=_coerce_to_option(source_meaning,action['options'],'how_heard') if source_meaning is not None else None
                        if candidate not in action['options'] and source_root_field.options_complete:
                            remaining=[o for o in source_root_field.options if str(o.label or o.value) not in tried_source_roots]
                            next_choice=_coerce_to_option(source_meaning,[o.label or o.value for o in remaining],'how_heard') if source_meaning is not None else None
                            if next_choice in [o.label or o.value for o in remaining] and len(tried_source_roots)<3:
                                next_field=source_root_field.model_copy(update={'options':remaining,'value':None})
                                value=self.answers(next_field,state)
                                if str(value) in [o.label or o.value for o in remaining]:
                                    tried_source_roots.add(str(value));fld=next_field
                                    action=self._answer_owned_field(fld.field_id,value,source_reset=True)
                                    continue
                        value=self.answers(fld,state)
                        if str(value) not in [o.label or o.value for o in fld.options]:
                            raise BrowserToolError('option_not_found','source category needs an approved final leaf',details={'options':action['options']})
                        action=self._answer_owned_field(fld.field_id,value)
                    if isinstance(action,dict) and action.get('source_navigation'):
                        raise BrowserToolError('commit_failed','source navigation exceeded its depth bound')
            except NeedsInputForField as exc:
                if not any(n.field_id==fld.field_id for n in preparation.needs):
                    preparation.needs.append(AnswerNeed(fld.label,fld.field_id,fld.control,str(exc),fld.required))
                if isinstance(action,dict) and action.get('source_navigation'):
                    return acted
                continue
            except BrowserToolError as exc:
                # Browser exception text can contain the attempted answer
                # (including demographic/eligibility values). Tape records
                # the code/control only; the approved value stays in the DB/UI.
                self._emit("browser_error", {"code": exc.code,
                                             "message": f"{exc.code} while filling {fld.control}",
                                             "field_id": fld.field_id})
                if fld.control == "file_upload" and exc.code in {"field_not_found", "stale_field"}:
                    # G4 (Material live, 2026-10-10): the slot re-rendered
                    # between collect and upload — record an honest need for
                    # this slot instead of letting the churn burn the step
                    # budget; the generic re-observe still retries it next
                    # round and the need keeps a no-progress spin bounded.
                    if not any(n.field_id == fld.field_id for n in preparation.needs):
                        preparation.needs.append(AnswerNeed(
                            label=fld.label, field_id=fld.field_id, control=fld.control,
                            reason=f"resume slot re-rendered during upload ({exc.code})",
                        ))
                    continue
                if exc.code in {"option_not_found", "commit_failed"}:
                    if self._control_inventory_changed(fld,state):
                        return True
                    mismatch_reason = (
                        "approved answer does not match any option offered by this control"
                        if exc.code == 'option_not_found'
                        else "approved answer could not be committed to this control"
                    )
                    # W23g (GE): the approved answer does not fit THIS control's
                    # options (e.g. a prose work-authorization value on a Yes/No
                    # questionnaire combo). Demote the field's question row back
                    # to answerable — the human answers with the real question
                    # text — instead of silently stalling the page.
                    detail = getattr(exc, "details", None) or {}
                    observed = [str(o.label or o.value) for o in fld.options]
                    offered = observed or [str(o) for o in (detail.get("options") or [])]
                    record = getattr(self.answers, "record_needs_for", None)
                    demoted = None
                    if callable(record):
                        try:
                            demoted = self._record_option_need(
                                record, fld,
                                mismatch_reason,
                                options=offered, expected=value,
                                source=(getattr(self.answers, 'source_for', lambda _field: 'approved_answer')(fld)),
                                complete=bool(observed and fld.options_complete),
                                context=getattr(self, '_page_context', ''),
                            )
                        except Exception:  # noqa: BLE001 - needs stay best-effort
                            demoted = None
                    # Only a row that is ACTUALLY answerable again may block
                    # the run: a protected human_answer row stays resolved
                    # (the service refuses the demote), and appending a
                    # blocking need for it would deadlock the walk against a
                    # question that does not exist in the UI.
                    if demoted is not False:
                        if not any(n.field_id == fld.field_id for n in preparation.needs):
                            preparation.needs.append(AnswerNeed(
                                label=fld.label, field_id=fld.field_id, control=fld.control,
                                reason=mismatch_reason,
                                required=bool(getattr(fld, "required", True)),
                            ))
                    if isinstance(action,dict) and action.get('source_navigation'):
                        return acted  # Do not drive neighbors through an unresolved source overlay.
                    continue
                if exc.code in {"stale_field", "field_not_found", "click_not_actuated_or_uncertain"}:
                    # F6: the control may have been hidden by a branch answer
                    # or merely rerendered — recover in a bounded way, then
                    # let the next round work from a fresh observation.
                    if self._recover_vanished_field(fld, state, filled, value, preparation):
                        acted = True
                    continue
                if exc.code in {"invalid_value", "unsupported_control", "timeout"}:
                    # W23g (GE live :47): a page still painting answers with a
                    # tool timeout instead of raising — the field was merely
                    # busy this round; the agent loop re-observes and retries.
                    continue
                raise
            if (self._workday_adapter_owns() and fld.control in {'combobox', 'listbox'}
                    and fld.options_complete):
                service = getattr(self.answers, 'question_service', None)
                workflow_id = str(getattr(self.answers, 'workflow_id', '') or '')
                if (service is not None and workflow_id
                        and callable(getattr(service, 'has_open_option_mismatch', None))
                        and service.has_open_option_mismatch(workflow_id, fld, context=self._page_context)):
                    try:
                        current = next((f for f in self.bridge.list_fields()
                                        if f.field_id == fld.field_id and f.visible and not f.disabled), None)
                    except BrowserToolError:
                        current = None
                    if (current is None or current.control != fld.control
                            or (current.group_label or current.label) != (fld.group_label or fld.label)
                            or str(current.value or '').strip().casefold() != str(value or '').strip().casefold()):
                        self._emit('option_mismatch_readback_failed', {'field_id': fld.field_id})
                        continue  # keep the old card actionable; do not claim a fill
                    observed = current.model_copy(update={'options': fld.options, 'options_complete': True})
                    if service.reconcile_verified_option(workflow_id, observed, str(value), context=self._page_context):
                        self._emit('option_mismatch_verified', {'field_id': fld.field_id})
            fresh = None
            if sig in self._reset_needs:
                fresh = [field for field in self.bridge.list_fields() if field.visible and not field.disabled]
                current = [field for field in fresh if field.field_id == fld.field_id and _field_key(field) == _field_key(fld)]
                if len(current) != 1 or current[0].invalid:
                    continue
                seen = current[0]
                if fld.control in {'checkbox', 'toggle'}:
                    checked = str(value).strip().casefold() in {'true', 'yes', '1', 'checked', 'on'}
                    if seen.checked != checked:
                        continue
                elif str(seen.value or '').strip() != str(value).strip():
                    continue
                need = self._reset_needs.pop(sig)
                preparation.needs[:] = [item for item in preparation.needs if item is not need]
            self._emit("field_action_completed", {"field_id": fld.field_id, "label": fld.label})
            if self._workday_adapter_owns():
                self._reconcile_filled_value(fld, state, value)
            filled[sig] = FilledField(field_id=fld.field_id, label=fld.label, control=fld.control, value=value)
            self._retire_committed_dropdown_need(fld, value, preparation)
            acted = True
            # A parent may hide/reveal children or rerender their IDs. Do not
            # actuate the remainder of a now-obsolete inventory.
            if fresh is None:
                fresh = [f for f in self.bridge.list_fields() if f.visible and not f.disabled]
            inventory = lambda fields: {(f.field_id, _field_key(f), f.readonly) for f in fields}
            if not inventory(visible).issubset(inventory(fresh)):
                return True
        return acted

    def _reconcile_filled_value(self, field: BrowserField, state: PageState, value: Any) -> None:
        """Fresh read-back closes only this field's old non-sensitive miss."""
        service = getattr(self.answers, 'question_service', None)
        workflow_id = str(getattr(self.answers, 'workflow_id', '') or '')
        resolver = getattr(self.answers, 'resolver', None)
        if (field.control not in {'textbox', 'textarea', 'radio'} or service is None or resolver is None
                or not workflow_id or not callable(getattr(service, 'reconcile_verified_value', None))
                or not (service.has_open_option_mismatch(workflow_id, field, context=getattr(self, '_page_context', ''))
                    or getattr(service,'has_open_observation',lambda *a,**k:False)(workflow_id,field,context=getattr(self,'_page_context',''),state=state))):
            return
        try:
            from src.agents.answer_resolver import ResolutionStatus

            current_fields = self.bridge.list_fields()
            if field.control == 'radio':
                candidates = [f for f in current_fields if f.control == 'radio' and f.checked
                              and f.frame == field.frame and f.name == field.name
                              and f.group_label == field.group_label and f.visible and not f.disabled]
            else:
                candidates = [f for f in current_fields if f.field_id == field.field_id and f.visible and not f.disabled]
            if len(candidates) != 1:
                return
            current = candidates[0]
            if (current.control != field.control or current.frame != field.frame or current.name != field.name
                    or (current.group_label or current.label) != (field.group_label or field.label)):
                return
            if current.prompt_committed is False:
                return
            if current.prompt_committed is True and current.control=='textbox':
                from src.workflow.browser_models import OptionItem
                current=current.model_copy(update={'options':[OptionItem(label=str(current.value),value=str(current.value))],
                                                   'options_complete':False})
            approved = resolver.resolve_field(current, state)
            if approved.status is not ResolutionStatus.RESOLVED or str(approved.answer) != str(value):
                return
            if service.reconcile_verified_value(workflow_id, current, approved, context=getattr(self, '_page_context', '')):
                self._emit('field_mismatch_verified', {'field_id': field.field_id})
            reconcile=getattr(service,'reconcile_verified_field',None)
            if callable(reconcile) and reconcile(workflow_id,current,approved,context=getattr(self,'_page_context',''),state=state):
                self._emit('field_observations_verified',{'field_id':field.field_id})
        except (BrowserToolError, AttributeError, ValueError):
            return

    def _reconcile_prefilled_option(self, field: BrowserField, state: PageState) -> None:
        """A prefilled choice may close an old miss only after fresh field proof."""
        service = getattr(self.answers, 'question_service', None)
        workflow_id = str(getattr(self.answers, 'workflow_id', '') or '')
        resolver = getattr(self.answers, 'resolver', None)
        if (service is None or not workflow_id or resolver is None
                or not callable(getattr(service, 'has_open_option_mismatch', None))
                or not (service.has_open_option_mismatch(workflow_id, field, context=getattr(self, '_page_context', ''))
                    or getattr(service,'has_open_observation',lambda *a,**k:False)(workflow_id,field,context=getattr(self,'_page_context',''),state=state))):
            return
        try:
            from src.workflow.browser_models import OptionItem
            from src.agents.answer_resolver import ResolutionStatus

            snapshot = self.bridge.field_options_snapshot(field.field_id)
            if snapshot.get('diag', {}).get('popup_dismissal_unverified'):
                raise BrowserToolError('popup_dismissal_unverified', 'option popup could not be safely closed; stop for review')
            if not snapshot.get('complete'):
                return  # partial options cannot settle an old human question
            offered = [str(label) for label in snapshot.get('options', [])]
            current = next((f for f in self.bridge.list_fields()
                            if f.field_id == field.field_id and f.visible and not f.disabled), None)
            selected = str(getattr(current, 'value', '') or '').strip()
            if (current is None or current.control != field.control
                    or (current.group_label or current.label) != (field.group_label or field.label)
                    or selected.casefold() != str(field.value or '').strip().casefold()
                    or selected.casefold() not in {label.strip().casefold() for label in offered}):
                return  # popup rerendered or a different control now owns this ID
            observed = current.model_copy(update={
                'options': [OptionItem(label=label, value=label) for label in offered],
                'options_complete': True,
            })
            approved = resolver.resolve_field(observed, state)
            explicit=getattr(self.answers,'explicit_answer_for',None)
            decision=explicit(observed) if callable(explicit) else None
            if decision is not None:
                if str(decision).strip().casefold()!=selected.casefold():
                    return
                from src.agents.answer_resolver import canonical_key_for_question,QuestionResolution
                key=canonical_key_for_question(observed.group_label or observed.label)[0]
                if key in {'how_heard','state','country','phone_device_type'}:
                    approved=QuestionResolution(status=ResolutionStatus.RESOLVED,
                        question_text=observed.group_label or observed.label,canonical_key=key,
                        answer=decision,source='user_response',source_reference='current-workflow decision')
            if approved.status is not ResolutionStatus.RESOLVED or str(approved.answer or '').strip().casefold() != selected.casefold():
                return
            if service.reconcile_verified_option(workflow_id, observed, selected, context=getattr(self, '_page_context', '')):
                self._emit('option_mismatch_verified', {'field_id': field.field_id})
            reconcile=getattr(service,'reconcile_verified_field',None)
            if callable(reconcile) and reconcile(workflow_id,observed,approved,context=getattr(self,'_page_context',''),state=state):
                self._emit('field_observations_verified',{'field_id':field.field_id})
        except (BrowserToolError, AttributeError, ValueError) as exc:
            if isinstance(exc, BrowserToolError) and exc.code in {'observation_changed_value', 'popup_dismissal_unverified', 'submit_not_allowed', 'control_obscured'}:
                raise
            return  # leave the existing actionable card, never guess

    def _verify_final_review(self, filled: dict[str, FilledField]) -> tuple[bool, str, bool]:
        """Independently verify readiness before a ready-for-review result.

        Re-observes the page instead of trusting the submit-like control: no
        validation blockers may persist, every required visible field must
        have been filled, and no required question may remain unresolved.
        Returns (ok, evidence-or-reason, review_proven). ``review_proven`` is
        True only when the ACTIVE section is Review; READY without it means
        the questionnaire is complete with a submit control observed but no
        separate Review title (single-page flows) — never a claimed Review.
        Never actuates submit.
        """
        self._review_date_mismatch = None
        if self._reset_needs:
            return False, 'a required Workday approval reset still lacks verified read-back', False
        try:
            state = self.bridge.page_state()
            fields = self.bridge.list_fields()
        except Exception as exc:  # noqa: BLE001 - no re-observation, no readiness claim
            return False, f"could not re-observe the review state: {exc}", False
        visible = [f for f in fields if f.visible and not f.disabled]
        try:
            issues = self.bridge.validation_errors()
        except Exception:
            return False, "could not verify current validation state", False
        if issues:
            first = "; ".join(str(getattr(i, "message", "") or "")[:80] for i in issues[:2])
            return False, f"validation blockers persist at review: {first}", False
        from src.agents.ats_flow import classify_application_section

        section = classify_application_section(
            _active_headings(state),
            buttons=list(getattr(state, "buttons", []) or []),
            fields=visible,
        )
        if section != "unknown" and (not self._sections_seen or self._sections_seen[-1] != section):
            self._sections_seen.append(section)
        filled_by_id = {f.field_id: f for f in filled.values()}
        for fld in visible:
            if not fld.required or fld.readonly or fld.control == "file_upload":
                continue
            if fld.control not in FILLABLE_CONTROLS:
                continue
            record = filled.get(self._scoped_sig(_signature(fld))) or filled_by_id.get(fld.field_id)
            if record is None and fld.control == 'radio':
                group_ids = {f.field_id for f in visible if f.control == 'radio' and _signature(f) == _signature(fld)}
                record = next((r for r in filled.values() if r.field_id in group_ids), None)
            if record is None:
                return False, (
                    f"required question still unfilled at review: {(fld.group_label or fld.label or fld.field_id)[:80]}"
                ), False
            if fld.invalid:
                return False, f"required question is invalid at review: {fld.label}", False
            if fld.prompt_committed is False:
                return False, f"required prompt has no committed choice at review: {fld.label}", False
            if fld.control in {'checkbox', 'toggle'}:
                raw = str(record.value).strip().casefold()
                want_checked = True if raw in {'yes', 'true', '1', 'checked', 'on'} else (
                    False if raw in {'no', 'false', '0', 'unchecked', 'off'} else None)
                if want_checked is None or fld.checked != want_checked:
                    return False, f"required choice changed at review: {fld.label}", False
            elif fld.control == 'radio':
                group = [f for f in visible if f.control == 'radio' and _signature(f) == _signature(fld)]
                selected = [f for f in group if f.checked]
                if len(selected) != 1:
                    return False, f"required radio selection is unverified at review: {fld.group_label or fld.label}", False
                chosen = selected[0]
                if str(record.value).strip().casefold() not in {
                    str(chosen.value or '').strip().casefold(), chosen.label.strip().casefold()
                }:
                    return False, f"required radio selection changed at review: {fld.group_label or fld.label}", False
            # F4 (Phase 8C review): a filled record is history, not proof. A
            # required text-like control must CURRENTLY show its committed
            # value — cleared inputs, rerenders, and ID reuse must not ride
            # an earlier fill into a verified Review. ``None`` means the
            # observation carries no value (older collectors); only a
            # positively observed value is checked, never guessed.
            if fld.control in {"textbox", "textarea", "select", "combobox", "listbox", "multiselect"}:
                current = fld.value
                if current is None:
                    return False, f"required question has no committed-value evidence: {fld.label}", False
                if current is not None:
                    seen = str(current).strip()
                    label = (fld.group_label or fld.label or fld.field_id)[:80]
                    if not seen:
                        return False, (
                            f"required question is currently empty at review: {label}"
                        ), False
                    want = str(getattr(record, "value", "") or "").strip()
                    if want and seen.casefold() != want.casefold():
                        return False, (
                            f"required question shows a different value at review: {label}"
                        ), False
        workflow_id = str(getattr(self.answers, "workflow_id", "") or "")
        if workflow_id:
            try:
                service = self._question_service()
                rows = service.list_questions(workflow_id) if service is not None else []
            except Exception:  # noqa: BLE001 - rows are enhancement, never a dependency
                rows = []
            open_required = [
                str(row.get("question") or row.get("question_id") or "")[:80]
                for row in rows
                if str(row.get("status") or "") in {"needs_input", "ambiguous", "blocked"}
                and int(row.get("required") or 0) == 1
            ]
            if open_required:
                named = "; ".join(open_required[:3])
                return False, f"{len(open_required)} required questions still unresolved at review: {named}", False
        review_proven = section == "review"
        from src.agents.ats_flow.workday import workday_replaces_saved_employment
        if workday_replaces_saved_employment(self.current_url) and getattr(self.answers, 'employment', None):
            from src.workflow.workday_duplicate import workday_application_matches
            from src.workflow.workday_history import saved_workday_employment_matches

            if not review_proven or not workday_application_matches(self.current_url, state.url):
                return False, 'saved Workday employment requires Review on the same application', False
            try:
                observed_roles = self.bridge.workday_review_employment()
            except (BrowserToolError, AttributeError):
                return False, 'saved Workday employment could not be observed', True
            if not saved_workday_employment_matches(self._saved_employment_expected, observed_roles):
                return False, 'saved Workday employment differs from the verified editable inventory or is unproven', True
        expectations = getattr(self.answers, 'review_date_expectations', None)
        if review_proven and self._workday_adapter_owns() and callable(expectations):
            try:
                dates = expectations()
                if dates:
                    by_wording = {}
                    for expected in dates:
                        key = _norm(str(expected['question']).replace('*', ' '))
                        by_wording.setdefault(key, set()).add(expected['value'])
                    if any(len(values) != 1 for values in by_wording.values()):
                        return False, 'saved calendar question has conflicting page-bound approvals; Review ownership is ambiguous', True
                    observed = self.bridge.review_values(dates)
                    if not observed.get('supported'):
                        return False, 'saved calendar answers could not be observed at Review', True
                    from src.workflow.calendar_answers import calendar_value
                    rows = observed.get('values', [])
                    for expected in dates:
                        matches = [r for r in rows if r.get('question_id') == expected['question_id']]
                        if (len(matches) != 1 or not matches[0].get('found')
                                or calendar_value(matches[0].get('value'), expected.get('date_order', '')) != expected['value']):
                            self._review_date_mismatch = expected
                            return False, 'saved calendar answer differs from approval or lacks exact readback: ' + expected['question'], True
            except Exception:
                return False, 'saved calendar answer verification failed at Review', True
        if self.include_disclosures and not review_proven:
            return False, f"active Review not proven (observed section: {section})", False
        evidence = f"active section: {section}" if review_proven else (
            f"questionnaire complete on section '{section}' (active Review title not separately observed)"
        )
        return True, evidence, review_proven

    def _settle_questionnaire_entry(self, state: PageState, fields: list[BrowserField]):
        def identity(page, controls):
            return page.url, tuple(_active_headings(page)), frozenset(
                _identity_key(f) for f in controls if f.visible and not f.disabled and f.control in FILLABLE_CONTROLS)
        previous, stable = identity(state, fields), 0
        for _ in range(4):
            self.bridge.wait_for_change(str(state.fingerprint or ''), timeout_ms=600)
            state = self.bridge.page_state()
            fields = [f for f in self.bridge.list_fields() if f.visible and not f.disabled]
            current = identity(state, fields)
            stable = stable + 1 if current == previous else 0
            if stable >= 2:
                return state, fields
            previous = current
        raise BrowserToolError('unstable_page_identity', 'questionnaire ownership did not settle')

    def _refresh_page_context(self, state: Any, visible: list[BrowserField] | None) -> None:
        """S8-B01/B02: identity for the CURRENT questionnaire page.

        Built only from observed evidence: the URL, a 'N of M' progress marker
        when one exists (never assumed), the leading heading, and the stable
        question-field set (text|control|name) at page entry. A conditional
        reveal inside the page never recomputes this; only page-begin evidence
        does (first entry, route advance, or a confirmed continue). Answers
        changing the DOM are page-internal, not page changes.

        S8-B05/P2: fields previously journaled as conditional reveals for
        this page anchor are excluded from the entry set, so a reopened draft
        that already shows a revealed child keeps the parent's page context.
        Genuinely different pages keep their full field sets and stay apart.
        """
        from src.workflow.application_questions import page_anchor_key

        headings = [str(h or "") for h in _active_headings(state)]
        marker = ""
        for heading in headings:
            match = re.search(r"\b(\d{1,2})\s+of\s+(\d{1,2})\b", heading)
            if match:
                marker = f"{match.group(1)}of{match.group(2)}"
                break
        questions = sorted(
            _identity_key(f)
            for f in (visible or [])
            if f.control in FILLABLE_CONTROLS and not f.readonly
        )
        primary = _norm(headings[0])[:80] if headings else ""
        url = str(getattr(state, "url", "") or "")
        anchor = page_anchor_key(url, marker, primary)
        entry_questions = list(questions)
        workflow_id = str(getattr(self.answers, "workflow_id", "") or "")
        if workflow_id:
            try:
                service = self._question_service()
                known = service.revealed_field_keys(workflow_id, anchor) if service is not None else set()
            except Exception:  # noqa: BLE001 - the journal never breaks identity
                known = set()
                service = None
            if known:
                entry_questions = [key for key in questions if key not in known]
            # S8-B05/R5 fallback: recorded-row evidence for save/reopen
            # and fresh-process replay when no journal entry exists (e.g.
            # answers confirmed outside the walk, or a store that predates
            # the journal). A reopened page whose every visible field
            # already has a recorded row under one prior context reuses
            # that context; a genuinely new field (no history under the
            # candidate) keeps its distinct identity. Legacy contextless
            # rows are global answers, never page evidence.
            try:
                rows = service.list_questions(workflow_id) if service is not None else []
            except Exception:  # noqa: BLE001 - rows are enhancement, never a dependency
                rows = []
            recorded: dict[str, set[tuple[str, str]]] = {}
            recency: dict[str, str] = {}
            for row in rows:
                ctx = " ".join(str(row.get("page_context") or "").lower().split())
                if not ctx or str(row.get("status") or "") == "superseded":
                    continue
                key = (_norm(str(row.get("question") or "")), str(row.get("control") or ""))
                recorded.setdefault(ctx, set()).add(key)
                stamp = str(row.get("updated_at") or row.get("created_at") or "")
                if stamp >= recency.get(ctx, ""):
                    recency[ctx] = stamp
            if recorded:
                anchors = service.page_anchors(workflow_id) if service is not None else {}
                # For pre-journal contexts, prove the URL/heading/counter
                # by reproducing their hash from a bounded entry subset.
                # Matching wording alone is never page ownership evidence.
                legacy_hashes = set()
                if len(questions) <= 8:
                    for count in range(1, len(questions) + 1):
                        for subset in itertools.combinations(questions, count):
                            payload = '|'.join([url, marker, primary, '|'.join(subset)])[:4000]
                            candidate = hashlib.sha1(payload.encode('utf-8')).hexdigest()[:16]
                            legacy_hashes.add(f'{candidate}:{marker}' if marker else candidate)
                current = {
                    (_norm(f.group_label or f.label), f.control)
                    for f in (visible or [])
                    if f.control in FILLABLE_CONTROLS and not f.readonly
                }
                # F2 (Phase 8C review): matching fields alone never
                # override an explicit different counter. Candidate
                # contexts carry their observed marker as a `:NofM`
                # suffix (markerless pages hash bare); only a candidate
                # recorded under THIS page's marker may be reused.
                def _ctx_marker(ctx: str) -> str:
                    head, sep, tail = str(ctx).rpartition(":")
                    if sep and re.fullmatch(r"[0-9a-f]{16}", head or ""):
                        return tail
                    return ""
                candidates = [
                    ctx for ctx, keys in recorded.items()
                    if current and current <= keys and _ctx_marker(ctx) == marker
                    and (anchors.get(ctx) == anchor or (ctx not in anchors and ctx in legacy_hashes))
                ]
                if not candidates and service is not None:
                    owned_context=service.observed_workday_page_context(workflow_id,state,visible or [])
                    if owned_context:candidates=[owned_context]
                if candidates:
                    candidates.sort(key=lambda c: (len(recorded[c]), recency.get(c, "")))
                    reused = candidates[0]
                    self._page_context = reused
                    self._page_anchor = anchor
                    self._page_entry_keys = set(questions)
                    self._page_ctx_pending = False
                    if service is not None:
                        service.record_page_anchor(workflow_id, reused, anchor)
                        service.reconcile_reused_page(workflow_id, reused, visible or [],state=state)
                    self._emit("questionnaire_page_context", {"marker": marker, "questions": len(questions), "url": url, "reused": True})
                    setter = getattr(self.answers, "set_page_context", None)
                    if callable(setter):
                        try:
                            setter(reused)
                        except Exception:  # noqa: BLE001 - context is identity refinement, never a fill dependency
                            pass
                    return
        payload = "|".join([url, marker, primary, "|".join(entry_questions)])[:4000]
        context = hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]
        if marker:
            context = f"{context}:{marker}"
        self._page_context = context
        self._page_anchor = anchor
        self._page_entry_keys = set(entry_questions)
        self._page_ctx_pending = False
        if workflow_id:
            service = self._question_service()
            record_anchor = getattr(service, 'record_page_anchor', None)
            if callable(record_anchor):
                record_anchor(workflow_id, context, anchor)
        self._emit("questionnaire_page_context", {"marker": marker, "questions": len(questions), "url": str(getattr(state, "url", "") or "")})
        setter = getattr(self.answers, "set_page_context", None)
        if callable(setter):
            try:
                setter(context)
            except Exception:  # noqa: BLE001 - context is identity refinement, never a fill dependency
                pass

    @staticmethod
    def _record_option_need(record: Any, field: BrowserField, reason: str, **details: Any) -> Any:
        """New mismatch evidence with the pre-G2 provider duck-type floor."""
        try:
            return record(field, reason, **details)
        except TypeError as exc:
            if 'unexpected keyword argument' not in str(exc):
                raise
            return record(field, reason, options=details.get('options'))

    def _fail(self, preparation: BrowserPreparation, reason: str, *, code: str = "browser_error") -> BrowserPreparation:
        preparation.status = STATUS_FAILED
        preparation.reason = reason
        self._emit("browser_error", {"code": code, "message": reason[:300]})
        return self._finish(preparation)

    def _finish(self, preparation: BrowserPreparation, *, capture_storage: bool = True) -> BrowserPreparation:
        preparation.submitted = False
        # W19: carry the resume flag set by the preparation service through
        # _finish's re-assignments (session_info reads it afterwards).
        preparation.resumed_session = capture_storage and bool(getattr(self, "resumed_session", False))
        # W11: capture the storage state BEFORE closing so session persistence
        # works; never emitted to the event trail (cookies stay out of logs).
        if capture_storage:
            try:
                info = self.bridge.session_info()
                state = info.get("storage_state") if isinstance(info, dict) else None
                if isinstance(state, dict) and state:
                    preparation.storage_state = state
            except Exception:  # noqa: BLE001 - capture is best effort
                pass
        try:
            self.bridge.close()
        except Exception:  # noqa: BLE001
            pass
        self._emit("browser_session_retained" if getattr(self.bridge,"retain_on_finish",False) else "browser_session_closed", {"status": preparation.status})
        return preparation


__all__ = [
    "STATUS_BLOCKED",
    "STATUS_FAILED",
    "STATUS_NEEDS_INPUT",
    "STATUS_READY",
    "AnswerNeed",
    "AnswerProvider",
    "ApplicationBrowserAgent",
    "ResolverAnswerProvider",
    "BrowserPreparation",
    "FilledField",
    "FixtureAnswerProvider",
    "NeedsInputForField",
    "ResolverAnswerProvider",
]
