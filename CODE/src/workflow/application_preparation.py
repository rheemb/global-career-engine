"""Shared application-preparation runner (Phase 5).

Drives the Phase 2/3 browser boundary to prepare an employer application for a
durable workflow: it opens the application page, resolves known answers, records
unknown required questions through the shared :class:`ApplicationQuestionService`
(NEEDS_INPUT), and -- once every required question is resolved -- builds and
persists the immutable :class:`ApplicationPlan`.

The browser is injected (``bridge_factory``) so this service is testable without
Chromium and so the same service is reused by the worker in production. It never
submits; final submission remains behind an ``APPLICATION_SUBMIT`` approval and
the authorized :class:`ApplicationExecutor`.
"""

from __future__ import annotations

import json
import time

from dataclasses import dataclass, field
from typing import Any, Callable

from src.db.workflow_store import utc_now
from src.workflow.application_control import enqueue_telegram_outbox
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.domain import ExecutionMode, WorkflowStatus, application_country_code

STATUS_NEEDS_INPUT = "NEEDS_INPUT"
STATUS_READY = "READY_FOR_FINAL_REVIEW"
STATUS_BLOCKED = "BLOCKED"
STATUS_FAILED = "FAILED"


def _read_my_applications_text(bridge: Any, job_url: str, attempts: int = 10, interval: float = 1.5) -> str:
    """Read My Applications text, waiting for the page to finish rendering.

    The page can answer 'open' before its list is drawn (an empty read, or only
    the header). Reads repeat until the job is listed or the bounded wait ends, so
    a partial render is never taken as 'no applications'.
    """
    from src.workflow.workday_duplicate import find_existing_application

    text = ""
    for attempt in range(max(1, attempts)):
        text = str(bridge.page_text() or "")
        if find_existing_application(job_url, text) or attempt == max(1, attempts) - 1:
            return text
        time.sleep(interval)
    return text


class _EmptyAnswerProvider:
    """Answer provider that always defers to human input (no profile available)."""

    def __call__(self, field: Any, state: Any) -> Any:
        from src.agents.application_browser import NeedsInputForField

        raise NeedsInputForField(field, "no candidate profile configured for application answers")


class _HumanAnswerProvider:
    """W23g: the workflow's own human answers answer their own questions first.

    Two live breaks this seam closes (GE Rehearsal B form-walk):

    - questions with no canonical mapping (address lines, middle name,
      how-did-you-hear) can never travel through the canonical-keyed merge
      in ``_with_human_answers`` — their durable human answers are matched
      here by question text instead;
    - the match reads the append-only ``human_application_answers`` rows, so
      a run-time relabel of the question row's ``answer_source`` (fills are
      re-recorded with ``resolution.source = 'candidate_profile'``) can never
      evict an answered question from the next run.

    The base provider stays the floor: unanswered fields raise honest needs
    exactly as before. The OTP wrapper stays OUTSIDE this seam, so the G16
    password path is untouched.
    """

    handles_verification_blocker = True

    def __init__(self, base_provider: Any, store: Any, workflow_id: str) -> None:
        self.base_provider = base_provider
        self.store = store
        self.workflow_id = str(workflow_id or "")
        self._by_text: dict[str, Any] | None = None
        self._shared_by_text: dict[str, tuple[Any, str, str]] = {}
        self._loaded = False
        # S8-B02/B04: the walk sets the current questionnaire page context
        # before each page's fills. A saved answer bound to one page's context
        # must never auto-answer identical wording from a different page.
        self.page_context = ""
        self._owned_page_context = ""
        self._scoped_by_text: dict[tuple[str, str], tuple[Any, str]] = {}
        self._experience_human: dict[str, Any] = {}

    def set_page_context(self, context: str) -> None:
        normalized = " ".join(str(context or "").lower().split())
        if normalized != " ".join(str(self.page_context or "").lower().split()):
            self.page_context = normalized
            self._owned_page_context = ""
            # A new page must not inherit the previous page's cached index.
            self._loaded = False
        # S8-B02/P1-1: the wrapped resolver records through the same page;
        # without forwarding, normal captures lose the observed context.
        setter = getattr(self.base_provider, "set_page_context", None)
        if callable(setter):
            try:
                setter(normalized)
            except Exception:  # noqa: BLE001 - context refines identity, never a fill
                pass

    def __getattr__(self, name: str) -> Any:
        # Duck-typed base attributes (portal_credentials, prepare_page, ...)
        # resolve through the base provider; instance attrs exist normally.
        return getattr(self.base_provider, name)

    def prepare_page(self, fields: Any, state: Any, fingerprint: str = '') -> None:
        """Current workflow human answers take precedence before model preparation."""
        self._remember_date_layouts(fields)
        # A page may mount its approval checkbox before its other controls.
        # Preserve the walk's entry identity, but refine human-answer lookup
        # only after a later complete, independently owned page proof.
        self._owned_page_context = ''
        try:
            if state is not None:
                self._owned_page_context = ApplicationQuestionService(self.store).observed_workday_page_context(
                    self.workflow_id,state,list(fields))
        except Exception:  # Incomplete legacy provenance grants no extra replay.
            pass
        prepare = getattr(self.base_provider, 'prepare_page', None)
        if not callable(prepare):
            return
        from src.agents.answer_resolver import _question_text
        remaining = [field for field in fields if str(getattr(field, 'control', '')) == 'file_upload'
                     or self._contextual_answer(self._norm(_question_text(field)),
                                                   exact_only=self._exact_application_decision(field)) is None]
        prepare(remaining, state, fingerprint)

    def _date_layouts(self) -> dict[tuple[str, str], str]:
        with self.store.transaction() as conn:
            conn.execute('CREATE TABLE IF NOT EXISTS questionnaire_date_layouts ('
                         'workflow_id TEXT NOT NULL, question TEXT NOT NULL, page_context TEXT NOT NULL, '
                         'date_order TEXT NOT NULL, PRIMARY KEY(workflow_id,question,page_context))')
            rows = conn.execute('SELECT question,page_context,date_order FROM questionnaire_date_layouts '
                                'WHERE workflow_id=?', (self.workflow_id,)).fetchall()
        return {(r['question'], r['page_context']): r['date_order'] for r in rows}

    def _remember_date_layouts(self, fields: Any) -> None:
        groups = {}
        for field in fields:
            if (field.visible and not field.disabled and field.group_label and field.date_group
                    and field.date_order in {'MDY', 'DMY', 'YMD'}):
                groups.setdefault((self._norm(field.group_label), field.date_group, field.date_order), set()).add(field.date_component)
        for (question, _group, order), components in groups.items():
            if len([key for key in groups if key[0] == question]) != 1:
                continue
            if components != {'month', 'day', 'year'}:
                continue
            self._date_layouts()
            with self.store.transaction() as conn:
                conn.execute('INSERT OR REPLACE INTO questionnaire_date_layouts VALUES (?,?,?,?)',
                             (self.workflow_id, question, self.page_context, order))

    def approved_date_for(self, field: Any, state: Any = None) -> str | None:
        from src.workflow.calendar_answers import calendar_value
        value = self._contextual_answer(self._norm(field.group_label or field.label),
                                        exact_only=self._exact_application_decision(field))
        # This method only accepts the owner's ISO calendar fact.
        return calendar_value(value) if isinstance(value, str) else None

    def review_date_expectations(self) -> list[dict[str, Any]]:
        from src.workflow.calendar_answers import calendar_value
        service = ApplicationQuestionService(self.store)
        layouts = self._date_layouts()
        expected = []
        for row in service.list_questions(self.workflow_id):
            if row.get('status') != 'resolved':
                continue
            human = service._human_answer(row['question_id'])
            if not human:
                continue
            try:
                value = json.loads(human['value_json'])
            except (ValueError, TypeError):
                continue
            if not isinstance(value, str) or not calendar_value(value):
                continue
            text = self._norm(row['question'])
            if not any(word in text for word in ('date', 'availability', 'available', 'start')):
                continue
            context = row.get('page_context') or ''
            order = layouts.get((text, context), '')
            if not order:
                # Reuse observed display layout only, never a fact from another page.
                # Conflicting page-bound approvals are separately rejected at Review.
                candidates = {v for (q, _ctx), v in layouts.items() if q == text}
                if len(candidates) == 1:
                    order = next(iter(candidates))
            expected.append({'question_id': row['question_id'], 'question': row['question'],
                             'value': calendar_value(value), 'section': '', 'page_context': context,
                             'date_order': order})
        return expected

    @staticmethod
    def _norm(text: Any) -> str:
        return " ".join(str(text or "").replace("*", " ").lower().split())

    def _human_index(self) -> dict[str, Any]:
        if self._loaded:
            return self._by_text or {}
        index: dict[str, Any] = {}
        answer_times: dict[str, str] = {}
        try:
            service = ApplicationQuestionService(self.store)
            for row in service.list_questions(self.workflow_id):
                if str(row.get("status") or "") != "resolved":
                    continue
                human = service._human_answer(str(row.get("question_id") or ""))
                if human is None:
                    continue
                try:
                    value = json.loads(str(human.get("value_json") or '""'))
                except Exception:  # noqa: BLE001 - a corrupt row is not an answer
                    continue
                key = self._norm(row.get("question") or "")
                row_context = " ".join(str(row.get("page_context") or "").lower().split())
                stamp = str(human.get('created_at') or '')
                if key and row_context:
                    if (key, row_context) not in self._scoped_by_text or stamp >= self._scoped_by_text[(key, row_context)][1]:
                        self._scoped_by_text[(key, row_context)] = (value, stamp)
                    continue
                if key and (key not in index or stamp >= answer_times[key]):
                    index[key] = value
                    answer_times[key] = stamp
        except Exception:  # noqa: BLE001 - human answers are enhancement, never a dependency
            index = {}
        self._by_text = index
        # Exact-question memory for answers the owner explicitly opted into
        # reusing but which have no canonical category. A different wording is
        # never equated by guesswork; the category picker handles that case.
        try:
            with self.store.transaction() as conn:
                rows = conn.execute(
                    "SELECT q.question, q.control, q.canonical_key, q.workflow_id AS answer_workflow_id, a.value_json "
                    "FROM human_application_answers a JOIN application_questions q ON q.question_id = a.question_id "
                    "WHERE a.save_for_future = 1 AND q.status = 'resolved' AND q.workflow_id <> ? "
                    "ORDER BY a.created_at DESC", (self.workflow_id,)
                ).fetchall()
            scope_cache: dict[str, str] = {}
            def country_scope(workflow_id: str) -> str:
                if workflow_id not in scope_cache:
                    try:
                        state = self.store.load_graph_state(workflow_id) or {}
                    except Exception:  # an unreadable legacy case proves no geographic scope
                        state = {}
                    workflow = state.get('workflow')
                    scope_cache[workflow_id] = application_country_code(workflow) if workflow is not None else ''
                return scope_cache[workflow_id]
            for row in rows:
                text = self._norm(row['question'])
                if str(row['canonical_key'] or ''):
                    continue  # canonical/vault resolver owns mapped questions
                from src.agents.answer_resolver import canonical_key_for_question
                meaning = canonical_key_for_question(str(row['question']))[0]
                from src.agents.experience_questions import duration_intent
                if duration_intent(str(row['question'])):
                    continue  # Unmapped exact text is not qualified experience authority.
                from src.agents.answer_policy_pack import government_scope_requires_exact
                if meaning == 'government_connections' or government_scope_requires_exact(text):
                    continue  # legacy scalar/exact-text rows lack jurisdiction/subject/time scope
                if meaning in {'address', 'city', 'state', 'country', 'postal_code', 'phone', 'country_phone_code', 'phone_extension', 'phone_device_type'}:
                    current_scope = country_scope(self.workflow_id)
                    if not current_scope or country_scope(str(row['answer_workflow_id'])) != current_scope:
                        continue
                # S8-C03: consent/certification/attestation answers never
                # cross workflows — each application needs its own explicit
                # decision, never a reused generic Yes.
                if not text or any(token in text for token in (
                    'consent', 'terms and conditions', 'privacy policy',
                    'certif', 'attest', 'signature', 'acknowledg',
                    'declaration', 'i agree', 'i consent',
                    'sms', 'text message', 'opt in', 'opt-in',
                )):
                    continue
                if text not in self._shared_by_text:
                    self._shared_by_text[text] = (json.loads(row['value_json']), str(row['control']), str(row['canonical_key'] or ''))
        except Exception:  # noqa: BLE001 - exact memory is optional
            self._shared_by_text = {}
        self._loaded = True
        return index

    @staticmethod
    def _exact_application_decision(field: Any) -> bool:
        from src.agents.answer_resolver import _guard_text, _is_signature_text, _question_text, canonical_key_for_question

        question = _question_text(field)
        return (canonical_key_for_question(question)[2] == 'purpose_consent'
                or _is_signature_text(_guard_text(field, question)))

    def _contextual_answer(self, text: str, *, exact_only: bool = False) -> Any:
        """S8-B02/B04: replay only within the current questionnaire context.

        Precedence: an answer recorded for THIS page context, then a legacy
        contextless row (pre-8B, unchanged behaviour). A row recorded for a
        DIFFERENT page context is never reused for identical wording.
        """
        context = " ".join(str(self.page_context or "").lower().split())
        # Populate the caches first: the scoped index is filled lazily inside
        # ``_human_index``, and the exact-same-wording lookup below must see
        # it even on the provider's first call for this page (the walk's very
        # first question). The call is cached, so this is never a re-read.
        self._human_index()
        if context and (text, context) in self._scoped_by_text:
            return self._scoped_by_text[(text, context)][0]
        if context and (text, "") not in self._scoped_by_text and text in self._human_index():
            return self._human_index()[text]
        if not context and text in self._human_index():
            return self._human_index()[text]
        from src.agents.answer_policy_pack import government_scope_requires_exact
        if context and not exact_only and not government_scope_requires_exact(text):
            for (key, key_context), (value, stamp) in self._scoped_by_text.items():
                if key_context != context:
                    continue
                if min(len(key), len(text)) >= 20 and (text.startswith(key + ' ') or key.startswith(text + ' ')):
                    return value
        owned=getattr(self,'_owned_page_context','')
        if owned and owned!=context and (text,owned) in self._scoped_by_text:
            return self._scoped_by_text[(text,owned)][0]
        return None

    def __call__(self, field: Any, state: Any) -> Any:
        if str(getattr(field,'control',''))=='file_upload':
            return self.base_provider(field,state)
        from src.agents.experience_questions import duration_intent
        from src.agents.answer_resolver import _question_text
        self._experience_human.pop(field.field_id,None)
        if self.page_context.startswith(("lever:", "icims:")):

            decision = ApplicationQuestionService(self.store).lever_human_decision(
                self.workflow_id, field, self.page_context,
            )
            if decision is not None:
                if not decision["matches"]:
                    raise ValueError("the approved field or exact option catalog changed; approve it again")
                self._experience_human[field.field_id] = decision
                return self._human_control_value(field, decision["value"])
            return self.base_provider(field, state)
        if duration_intent(_question_text(field)):
            decision=self._current_experience_decision(field)
            if decision is not None:
                self._experience_human[field.field_id]=decision
                return self._human_control_value(field,decision['value'])
            return self.base_provider(field,state)
        # Uploads are artifact slots, never answers to text questions. In
        # particular, an empty label must not prefix-match a saved source
        # answer and replace the approved resume path with "Job Board".
        if str(getattr(field, 'control', '')) == 'file_upload':
            return self.base_provider(field, state)
        phone=(ApplicationQuestionService(self.store).explicit_information_phone_decision(self.workflow_id,field,self.page_context)
               if getattr(field,'name',None) in {'phoneExtension','extension','phoneType'} else None)
        if phone is not None:
            return self._human_control_value(field,phone['value'])
        from src.agents.answer_resolver import _question_text
        target = self._norm(_question_text(field))
        if not target:
            return self.base_provider(field, state)
        # S8-B02/B04: exact replay goes through the page-context gate — an
        # answer bound to a DIFFERENT page's context is never reused, even for
        # identical wording. Legacy contextless rows keep their behaviour.
        exact_only = self._exact_application_decision(field)
        contextual = self._contextual_answer(target, exact_only=exact_only)
        if contextual is not None:
            return self._human_control_value(field, contextual)
        if exact_only:
            return self.base_provider(field, state)
        index = self._human_index()
        # G4 session 3 (TRI/Lever live): the export-control radio's on-page
        # group label carries the full 320-char legal paragraph while the
        # captured question row carried just its first sentence — exact-match
        # missed, the resolved "Yes" never reached the page, and the
        # mandatory radio stayed unselected. The prefix rule: the captured
        # question is the group label's opening sentence, so one matches the
        # other only as a prefix, never a guess by substring.
        context = " ".join(str(self.page_context or "").lower().split())
        candidates: dict[str, Any] = dict(index)
        if context:
            for (key, key_context), (value, _stamp) in self._scoped_by_text.items():
                if key_context == context:
                    candidates.setdefault(key, value)
        for text, value in candidates.items():
            from src.agents.answer_policy_pack import government_scope_requires_exact
            if government_scope_requires_exact(target) or government_scope_requires_exact(text):
                continue
            if min(len(text), len(target)) >= 20 and (target.startswith(text + ' ') or text.startswith(target + ' ')):
                options = [str(o.label or o.value) for o in getattr(field, "options", [])]
                option_control = str(getattr(field, "control", "")) in {"combobox", "select", "listbox", "radio", "multiselect"}
                if not option_control or str(value) in options:
                    return self._human_control_value(field, value)
        shared = self._shared_by_text.get(target)
        if shared is not None:
            value, control, key = shared
            options = [str(o.label or o.value) for o in getattr(field, 'options', [])]
            option_control = str(getattr(field, 'control', '')) in {'combobox', 'select', 'listbox', 'radio', 'multiselect'}
            if control == str(getattr(field, 'control', '')) and (not option_control or str(value) in options):
                from src.agents.answer_resolver import QuestionResolution, ResolutionStatus

                service = getattr(self.base_provider, 'question_service', None)
                if service is not None:
                    service.record_resolution(
                        workflow_id=self.workflow_id, plan_id=str(getattr(self.base_provider, 'plan_id', 'prep')),
                        field=field, resolution=QuestionResolution(
                            status=ResolutionStatus.RESOLVED, question_text=getattr(field, 'group_label', '') or field.label,
                            canonical_key=key, answer=value, source='saved_exact',
                            sensitive=False, options=options, required=field.required,
                        ),
                        context=self.page_context,
                    )
                return self._human_control_value(field, value)
        # Page-bound human rows were gated above. Independently approved
        # reusable profile/vault facts retain their own policy on every page.
        return self.base_provider(field, state)

    def _current_experience_decision(self, field):
        from src.agents.answer_resolver import _question_text
        from src.agents.experience_questions import interpret
        from src.agents.application_browser import NeedsInputForField
        from src.workflow.answer_learning import evidence_for,observed_experience_field
        service=ApplicationQuestionService(self.store)
        target=self._norm(_question_text(field))
        contexts={self.page_context}
        if self._owned_page_context:contexts.add(self._owned_page_context)
        candidates=[]
        for row in service.list_questions(self.workflow_id):
            row_context=' '.join(str(row.get('page_context','')).lower().split())
            if row['status']!='resolved' or self._norm(row['question'])!=target or row_context not in contexts:continue
            if row_context and row.get('browser_field_id')!=field.field_id:
                source_field=evidence_for(self.store,row['question_id']).get('field',{})
                if source_field.get('name') and field.name and source_field['name']!=field.name:continue
            human=service._human_answer(row['question_id'])
            if human:candidates.append((human,row))
        if not candidates:return None
        human,row=max(candidates,key=lambda pair:pair[0]['created_at'])
        captured=evidence_for(self.store,row['question_id']).get('field',{})
        original=observed_experience_field(captured,row)
        from datetime import datetime
        metadata=('canonical_key','subject','experience_type','unit','measurement','display','temporal_basis','as_of','jurisdiction','employer_bound','qualifiers','predicate')
        approved_date=datetime.fromisoformat(human['created_at'].replace('Z','+00:00')).date()
        before,after=interpret(row['question'],original,reference_date=approved_date).model_dump(),interpret(_question_text(field),field).model_dump()
        options=lambda observed:sorted(str(option.label or option.value) for option in observed.options if not option.disabled)
        changed=(row['control']!=field.control or original.frame!=field.frame or (original.name and original.name!=field.name)
                  or (row.get('page_context') and original.field_id!=field.field_id and not (original.name and original.name==field.name))
                 or ' '.join(str(original.section or '').lower().split())!=' '.join(str(field.section or '').lower().split())
                 or any(before[key]!=after[key] for key in metadata)
                 or options(original)!=options(field)
                 or any(str(getattr(original,key,None) or '')!=str(getattr(field,key,None) or '') for key in ('min','max','step','input_type') if key in captured))
        if changed or (field.control in {'select','radio','combobox','listbox','multiselect'} and not field.options_complete):
            from src.agents.answer_resolver import QuestionResolution,ResolutionStatus
            reason='experience page/control/options/units changed after the local decision; expected unit '+(after['unit'] or 'unknown')+'; review again'
            service.record_resolution(workflow_id=self.workflow_id,plan_id=row['plan_id'],field=field,context=self.page_context,
                resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT,question_text=_question_text(field),
                    canonical_key=row['canonical_key'],required=field.required,mismatch=True,issue_kind='validation_error',
                    validation_message=reason,reason=reason,options=[str(option.label or option.value) for option in field.options],options_complete=field.options_complete))
            raise NeedsInputForField(field,reason)
        return {'answer_id':human['answer_id'],'value':json.loads(human['value_json'])}

    def validate_before_fill(self, field, state, value):
        previous=self._experience_human.get(field.field_id)
        if previous is not None:
            from src.agents.application_browser import NeedsInputForField
            if self.page_context.startswith(("lever:", "icims:")):
                from src.workflow.application_questions import ApplicationQuestionService

                current = ApplicationQuestionService(self.store).lever_human_decision(
                    self.workflow_id, field, self.page_context,
                )
                unchanged = current == previous and self._human_control_value(field, previous["value"]) == value
            else:
                unchanged = self._current_experience_decision(field) == previous and previous["value"] == value
            if not unchanged:
                if self.page_context.startswith(("lever:", "icims:")):
                    raise ValueError("current human answer changed before actuation")
                raise NeedsInputForField(field, "current human experience decision changed before actuation")
            return True
        validate=getattr(self.base_provider,'validate_before_fill',None)
        return validate(field,state,value) if callable(validate) else True

    def explicit_answer_for(self, field: Any) -> Any:
        """This workflow's decision (or opted-in exact memory), not a profile default."""
        from src.agents.answer_resolver import _question_text
        phone=(ApplicationQuestionService(self.store).explicit_information_phone_decision(self.workflow_id,field,self.page_context)
               if getattr(field,'name',None) in {'phoneExtension','extension','phoneType'} else None)
        if phone is not None:
            return self._human_control_value(field,phone['value'])
        target = self._norm(_question_text(field))
        exact_only = self._exact_application_decision(field)
        value = self._contextual_answer(target, exact_only=exact_only)
        if value is None and not exact_only:
            shared = self._shared_by_text.get(target)
            if shared is not None and shared[1] == str(getattr(field, 'control', '')):
                value = shared[0]
        return self._human_control_value(field, value) if value is not None else None

    def _human_control_value(self, field: Any, value: Any) -> Any:
        from src.agents.answer_resolver import canonical_key_for_question, _coerce_to_option
        if (canonical_key_for_question(field.group_label or field.label)[0] == 'how_heard'
                and field.options and (field.options_complete or field.value)):
            value = _coerce_to_option(value, [o.label or o.value for o in field.options], 'how_heard')
        if str(getattr(field, 'control', '')) == 'checkbox' and getattr(field, 'multiple', False):
            offered = {self._norm(option.label or option.value) for option in field.options if not option.disabled}
            selected = value if isinstance(value, list) else [value]
            selected = {self._norm(item) for item in selected if isinstance(item, str)}
            if (not field.options_complete or not offered or not selected or not selected <= offered
                    or self._norm(field.label) not in offered):
                from src.agents.application_browser import NeedsInputForField
                raise NeedsInputForField(field, 'checkbox group selection needs complete exact offered choices')
            return self._norm(field.label) in selected
        # One approved calendar date owns all three observed component inputs.
        # This is formatting, not a new fact or a global month/year answer.
        component = getattr(field, 'date_component', None) or self._norm(getattr(field, 'label', ''))
        if (getattr(field, 'group_label', None) and component in {'month', 'day', 'year'}
                and isinstance(value, str)):
            from datetime import date
            try:
                approved = date.fromisoformat(value)
            except ValueError:
                return value
            return approved.strftime({'month': '%m', 'day': '%d', 'year': '%Y'}[component])
        return value

    def history_answer(self, question: str) -> Any:
        """Phase 8A: exact-text replay of this workflow's own saved answer for a history card.

        Never resolves through the vault or a model: a record-specific question text
        is the only key, so one job's or school's answer cannot answer another.
        """
        target = self._norm(question)
        return self._human_index().get(target) if target else None

    def reconcile_optional_history_omission(self, question: str) -> bool:
        return ApplicationQuestionService(self.store).reconcile_optional_history_omission(self.workflow_id, question)

    def source_for(self, field: Any) -> str:
        target = self._norm(getattr(field, 'group_label', '') or getattr(field, 'label', ''))
        if target and target in self._human_index():
            return 'user_response'
        if target and target in self._shared_by_text:
            return 'saved_exact'
        source = getattr(self.base_provider, 'source_for', None)
        return str(source(field)) if callable(source) else 'approved_answer'


class _OtpAwareAnswerProvider:
    handles_verification_blocker = True

    def __init__(
        self,
        base_provider: Any,
        otp_reader: Any,
        *,
        application_url: str,
        company: str = "",
        portal_credentials: dict[str, str] | None = None,
    ) -> None:
        self.base_provider = base_provider
        self.otp_reader = otp_reader
        self.application_url = application_url
        self.company = company
        # W6 (G16): portal credentials are ONLY ever the operator's locally
        # stored values (injected dict) — never LLM/vault-resolved, never
        # logged. Absent → password fields become honest Needs Input.
        self.portal_credentials = dict(portal_credentials or {})

    def __getattr__(self, name: str) -> Any:
        # W23g (GE): same duck-typed forwarder as _HumanAnswerProvider — the
        # walk calls ``self.answers.record_needs_for`` on a fill-time option
        # miss; with the OTP wrapper outermost the attribute resolved to None
        # and the demote silently no-op'd (live: an f13 option miss left the
        # question row RESOLVED on a stale seed, so the human was never
        # re-asked the real question).
        return getattr(self.base_provider, name)

    def __call__(self, field: Any, state: Any) -> Any:
        from src.agents.application_browser import NeedsInputForField, is_verification_field

        # G16: password fields are vault/profile-driven ONLY — the LLM never
        # touches credentials. The value itself is never logged (the agent
        # masks password fills in its observability trail).
        if str(getattr(field, "input_type", "") or "").lower() == "password":
            password = self.portal_credentials.get("password") or ""
            if not password:
                raise NeedsInputForField(field, "no locally stored portal credentials; enter the password manually")
            return password
        if not is_verification_field(field):
            return self.base_provider(field, state)
        if self.otp_reader is None:
            raise NeedsInputForField(field, "Gmail OTP lookup is not enabled; automatic preparation stopped at verification")
        try:
            return self.otp_reader.find_code(application_url=self.application_url, company=self.company)
        except Exception as exc:  # noqa: BLE001 - never expose Gmail contents or credentials
            from src.notifications.gmail_otp import GmailOtpNotFound

            if isinstance(exc, GmailOtpNotFound):
                raise NeedsInputForField(field, str(exc)) from exc
            raise NeedsInputForField(field, "Gmail OTP lookup failed; automatic preparation stopped at verification") from exc

    def handle_activation(self, bridge: Any) -> bool:
        """W6 (G16): open THE single allowlisted activation link, once.

        Returns True when navigation happened (the agent re-observes the new
        page); False/exception → the caller keeps its honest blocker path.
        """
        if self.otp_reader is None:
            return False
        try:
            from src.notifications.gmail_otp import find_activation_link
            from src.workflow.account_attempts import default_attempt_log
            from src.workflow.apply_session import tenant_key

            portal_credentials = getattr(self, "portal_credentials", None) or {}
            not_before = default_attempt_log().last_event_time(tenant_key(self.application_url), "create_submitted")
            if not_before is None:
                # Fail closed: no recorded creation submit means no freshness anchor, so no link is opened.
                return False
            link = find_activation_link(
                self.otp_reader,
                application_url=self.application_url,
                company=self.company,
                recipient_hint=str(portal_credentials.get("email") or ""),
                not_before=not_before,
            )
        except Exception:  # noqa: BLE001 - ambiguous/absent link is never opened
            return False
        try:
            result = bridge.navigate(link)
            return bool(str(result.get("url") or ""))
        except Exception:  # noqa: BLE001
            return False


@dataclass
class PreparationResult:
    workflow_id: str
    status: str
    plan_id: str = ""
    plan_version: int = 0
    plan_digest: str = ""
    pending_question_ids: list[str] = field(default_factory=list)
    reason: str = ""
    submitted: bool = False
    # S8-C/D: True when the walk stopped at the 8B phase boundary
    # (disclosures/self-identification deferred), as opposed to actionable
    # questions, a failure, or verified Review readiness.
    at_boundary: bool = False
    # S8-C04/E: True only when the walk independently verified the ACTIVE
    # Review state. READY without it is questionnaire-complete with a submit
    # control observed but no separate Review title.
    review_verified: bool = False
    # W19: per-tenant session resume visibility (booleans + path only — the
    # storage-state values never leave the session directory).
    session_info: dict[str, Any] = field(default_factory=dict)


class ApplicationPreparationService:
    """Prepare (browser) an application and persist questions/plan durably."""

    def __init__(
        self,
        store: Any,
        approval_service: Any = None,
        *,
        bridge_factory: Callable[[Any], Any],
        profile_provider: Callable[[Any], Any] | None = None,
        job_lookup: Callable[[str], Any] | None = None,
        otp_reader: Any = None,
        notify: bool = True,
        portal_credentials: dict[str, str] | None = None,
        check_duplicates: bool = False,
        require_resume_binding: bool = False,
        #: S8-C/D: authorized Phase 8C disclosure flow. False (default) keeps
        # the 8B-only boundary stop; True processes disclosures/self-ID under
        # the explicit-answer policy through to verified Review.
        include_disclosures: bool = False,
    ) -> None:
        self.store = store
        # Workday duplicate check (read-only My Applications probe before Apply).
        self.check_duplicates = bool(check_duplicates)
        self.include_disclosures = bool(include_disclosures)
        self.require_resume_binding = bool(require_resume_binding)
        self.approval_service = approval_service
        self.bridge_factory = bridge_factory
        self.profile_provider = profile_provider
        self.job_lookup = job_lookup
        self.otp_reader = otp_reader
        self.notify = bool(notify)
        # W6 (G16): locally stored portal credentials (never persisted by the
        # engine; the operator injects them from their own machine).
        self.portal_credentials = dict(portal_credentials or {})

    # --- helpers ------------------------------------------------------------

    def _apply_url(self, workflow: Any, override: str = "") -> str:
        if override:
            return str(override)
        jd = getattr(workflow, "jd", None)
        if jd is not None and getattr(jd, "source", None) is not None:
            url = str(getattr(jd.source, "original_url", "") or "")
            if url:
                return url
        if self.job_lookup is not None:
            meta = self.job_lookup(getattr(workflow, "job_id", "") or "") or {}
            return str(meta.get("url") or "")
        return ""

    def _resolve_destination(self, workflow: Any, override: str = '') -> str:
        from src.workflow.application_destination import destination_proof

        proof, _ = destination_proof(self.store, workflow, job_lookup=self.job_lookup, override=override)
        return proof.apply_url

    def _resume_artifact(self, workflow_id: str) -> dict[str, Any] | None:
        artifacts = list(self.store.list_artifacts(workflow_id=workflow_id))
        for row in reversed(artifacts):
            if str(row.get("kind") or "") == "resume_pdf":
                return dict(row)
        return None

    def _set_status(self, workflow_id: str, status: WorkflowStatus, *, note: str = "") -> None:
        state = self.store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
        if workflow is None:
            return
        workflow = workflow.model_copy(deep=True)
        workflow.status = status
        workflow.updated_at = utc_now()
        if note:
            from src.workflow.domain import ErrorCategory, WorkflowError

            workflow.errors = [
                *workflow.errors,
                WorkflowError(
                    stage="PREPARE_APPLICATION",
                    category=ErrorCategory.EXECUTION,
                    retryable=False,
                    safe_message=note,
                ),
            ]
        self.store.save_checkpoint(workflow.workflow_id, workflow.thread_id or workflow.workflow_id, {**state, "workflow": workflow}, command_id="application-prepare")

    def _with_human_answers(self, profile: Any, workflow_id: str, *, workflow_hint: Any = None) -> Any:
        """Merge durable human + vault answers back into the profile for re-runs.

        After a Needs-Input answer is persisted, the next preparation run must
        treat it as an approved value; otherwise the same question would reopen.
        W5 (G11): vault answers sit between the profile and this workflow's own
        human answers — precedence human answer > vault > profile (04 §4.1).
        """
        if profile is None:
            return None
        from src.workflow.application_questions import ApplicationQuestionService, answer_from_row

        answers = dict(getattr(profile, "approved_application_answers", {}) or {})
        try:
            service = ApplicationQuestionService(self.store)
            rows = service.list_questions(workflow_id)
        except Exception:  # noqa: BLE001
            service = None
            rows = []
        human_keys: set[str] = set()
        human_times: dict[str, str] = {}
        for row in rows:
            if str(row.get("status") or "") != "resolved":
                continue
            # S8-B04/P1-3: a human answer bound to one questionnaire page
            # must never merge into the global canonical answers — the next
            # page replays it only through the page-context gate. Legacy
            # contextless rows keep their established merge behaviour, and
            # deliberately reusable profile/vault facts are untouched.
            if str(row.get("page_context") or "").strip():
                continue
            key = str(row.get("canonical_key") or "")
            if not key:
                continue
            # W23g: the append-only human row is the durable truth — a run
            # that CONSUMES an answer re-records the fill with
            # ``resolution.source = 'candidate_profile'``, which used to
            # evict the answer from the next merge (live: city/postal
            # flip-flop -> re-raise -> needs stop with zero open questions).
            human = None
            if service is not None:
                try:
                    human = service._human_answer(str(row.get("question_id") or ""))
                except Exception:  # noqa: BLE001
                    human = None
            if human is not None and human.get("value_json") not in (None, ""):
                try:
                    value = json.loads(str(human["value_json"]))
                    stamp = str(human.get('created_at') or '')
                    if key in human_times and stamp < human_times[key]:
                        continue
                    answers[key] = value
                    human_times[key] = stamp
                    human_keys.add(key)
                    continue
                except Exception:  # noqa: BLE001 - fall through to the row value
                    pass
            if str(row.get("answer_source") or "") == "user_response" and key not in human_times:
                answers[key] = answer_from_row(row)
                human_keys.add(key)
        # W5 (G11): vault answers override profile seeds but never this
        # workflow's own human answers — precedence human answer > vault >
        # profile seeds (04 §4.1).
        try:
            from src.agents.answer_vault import vault_answers_for

            destination = application_country_code(workflow_hint)
            vault = vault_answers_for(self.store, profile_id=str(getattr(profile, "profile_id", "") or ""), country_code=destination)
            from src.agents.answer_resolver import CANONICAL_CATEGORIES, DEMOGRAPHIC_KEYS
            for key, value in vault.items():
                # S8-C03: demographics stay per-application explicit, and
                # consent-category answers (SMS/contact permissions) are never
                # merged across applications — each needs its own decision.
                if str(key) not in human_keys and str(key) not in DEMOGRAPHIC_KEYS \
                        and CANONICAL_CATEGORIES.get(str(key), ("", ""))[0] != "consent":
                    answers[str(key)] = str(value)
        except Exception:  # noqa: BLE001 - vault must never break preparation
            pass
        try:
            return profile.model_copy(update={"approved_application_answers": answers})
        except Exception:  # noqa: BLE001
            return profile

    def _notify(self, workflow: Any, kind: str, payload: dict[str, Any], dedupe_key: str) -> None:
        from src.workflow.human_interaction import telegram_notifications_enabled
        if not self.notify or not telegram_notifications_enabled():
            return
        try:
            enqueue_telegram_outbox(
                self.store,
                workflow_id=workflow.workflow_id,
                kind=kind,
                payload=payload,
                dedupe_key=dedupe_key,
            )
        except Exception:  # noqa: BLE001 - notifications must never break preparation
            pass

    # --- main ---------------------------------------------------------------

    def prepare(self, workflow_id: str, *, apply_url: str = "") -> PreparationResult:
        from src.agents.application_browser import ApplicationBrowserAgent, ResolverAnswerProvider
        from src.agents.answer_resolver import AnswerResolver
        from src.workflow.application_plan_builder import ApplicationPlanBuilder

        state = self.store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
        if workflow is None:
            return PreparationResult(workflow_id=workflow_id, status=STATUS_FAILED, reason=f"workflow not found: {workflow_id}")

        # W11 (T2/T5): record the run start on the durable tape; load a
        # previously persisted per-tenant storage state so a resumed run can
        # re-enter signed-in (cookies/localStorage only — honest limits in
        # ``apply_session.storage_state_note``).
        from src.workflow.apply_session import SESSION_RUNNING, load_storage_state, record_state, record_session_event, storage_state_note, tenant_key

        record_state(self.store, workflow_id, SESSION_RUNNING, note="application preparation run started")

        try:
            target_url = self._resolve_destination(workflow, apply_url)
        except (ValueError, TypeError, KeyError) as exc:
            reason = 'unverified application destination: ' + str(exc)
            self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT, note=reason)
            record_state(self.store, workflow_id, STATUS_BLOCKED, note=reason)
            return PreparationResult(workflow_id=workflow_id, status=STATUS_BLOCKED, reason=reason)

        # G4/G5 stage 1: tenant-profile lookup + adaptive routing decision,
        # recorded on the durable tape before any browser walk. Purely
        # registry-backed here (no extra browser opens — the walk itself is
        # the observation); a missing/stale profile is noted, never a stop.
        try:
            from src.workflow.workday_discovery import WorkdayTenantRegistry, WorkdayWorkflowRouter, canonical_tenant_key

            _registry = WorkdayTenantRegistry(self.store)
            _router = WorkdayWorkflowRouter(_registry)
            _decision = _router.decide(target_url, allow_registration=True, allow_guest=True)
            record_session_event(
                self.store,
                workflow_id,
                f"tenant router: {_decision.action} ({_decision.reason}; profile={_decision.profile_status})"
                f" [{canonical_tenant_key(target_url)}]",
            )
            if _decision.action == "needs_human":
                self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT,
                                 note=f"tenant flow needs human review: {_decision.reason}")
                return PreparationResult(workflow_id=workflow_id, status=STATUS_BLOCKED, reason=_decision.reason)
        except Exception as _router_exc:  # noqa: BLE001 - routing is an enhancement, never a gate on the proven walk
            try:
                record_session_event(self.store, workflow_id, f"tenant router skipped: {str(_router_exc)[:120]}")
            except Exception:  # noqa: BLE001
                pass

        # Workday duplicate check: a requisition already listed under My
        # Applications stops the run before any Apply/Continue click.
        if self.check_duplicates:
            check = self._application_check(workflow, workflow_id, target_url, resolve_draft_entry=True)
            if check.resume_url:
                target_url = check.resume_url
            if check.action == 'submitted' or (check.action == 'unknown' and check.authenticated):
                reason = f"requisition {check.requisition}: {check.reason}"
                record_session_event(self.store, workflow_id, reason)
                self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT, note=reason)
                return PreparationResult(workflow_id=workflow_id, status=STATUS_BLOCKED, reason=reason)

        from src.etl.url_trust import is_trusted_ats_url

        lever = is_trusted_ats_url(target_url, "lever")
        icims = is_trusted_ats_url(target_url, "icims")
        resume_storage_state = None if lever or icims else load_storage_state(target_url)
        resumed_session = bool(resume_storage_state)
        if resumed_session:
            # W19 ('continue tomorrow'): the run re-enters signed-in via the
            # persisted tenant session. Recorded on the durable tape — without
            # any storage-state values (cookies stay out of logs).
            record_session_event(
                self.store,
                workflow_id,
                f"session_resumed: continuing from your saved session for {tenant_key(target_url)} ({storage_state_note()})",
            )

        artifact = self._resume_artifact(workflow_id)
        resume_upload_authority = None
        if self.require_resume_binding:
            from src.workflow.resume_provenance import retire_changed_material, verify_resume_binding

            valid, reason = verify_resume_binding(self.store, workflow, artifact, retire_changed=True)
            if not valid:
                self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT, note=reason)
                record_state(self.store, workflow_id, 'NEEDS_INPUT', note=reason)
                return PreparationResult(workflow_id=workflow_id, status=STATUS_BLOCKED, reason=reason)

            def resume_upload_authority(*, bytes_changed: bool = False) -> tuple[bool, str]:
                if bytes_changed:
                    binding = json.loads(artifact.get("metadata_json") or "{}").get("resume_binding") or {}
                    retire_changed_material(self.store, workflow_id, binding)
                    return False, "Resume bytes changed after approval. Request a fresh material review."
                current = (self.store.load_graph_state(workflow_id) or {}).get("workflow")
                if current is None:
                    return False, "The workflow is unavailable. Request a fresh material review."
                return verify_resume_binding(self.store, current, artifact, retire_changed=True)
        resume_path = str(artifact.get("ref") or "") if artifact is not None else ""

        profile = self.profile_provider(workflow) if self.profile_provider is not None else None
        if profile is not None and getattr(profile, 'allow_operator_defaults', True) is False:
            from src.workflow.passport_sections import profile_for_workflow

            scoped_profile = profile_for_workflow(self.store, workflow, workday_target_url=target_url)
            if scoped_profile is not None:
                profile = scoped_profile
        profile = self._with_human_answers(profile, workflow_id, workflow_hint=workflow)
        resolver_country = application_country_code(workflow)
        questions = ApplicationQuestionService(self.store)
        if profile is not None:
            questions.record_profile_scope(workflow_id,str(getattr(profile,'profile_id','') or ''))
        questions.refresh_pending_categories(workflow_id)
        plan_id = "prep"
        # W6 (C4): the batched choice resolver — enabled with
        # GCE_CHOICE_RESOLVER=1 (default off). One model call per page when a
        # provider is configured; sensitive labels never reach the model.
        import os

        from src.agents.answer_policy_pack import choice_resolver_enabled,load_runtime_policy
        load_runtime_policy(resolver_country)  # Validate configured metadata before candidate-field actuation.
        choice_enabled = choice_resolver_enabled(resolver_country)
        page_resolver = None
        if choice_enabled:
            try:
                from src.agents.answer_vault import OptionsVaultCache
                from src.agents.llm_resolve import ChoiceResolver

                page_resolver = ChoiceResolver(
                    vault_lookup=OptionsVaultCache(self.store, country_code=resolver_country),
                )
            except Exception:  # noqa: BLE001 - resolver is an enhancement, never a dependency
                page_resolver = None
        # Meaning-only fallback can be enabled independently of model option
        # selection: the classifier sees labels, then the resolver still has
        # to retrieve an approved local value. Never switch on ChoiceResolver
        # just to recognize a tenant's differently worded question.
        question_classifier = None
        if choice_enabled or str(os.environ.get('GCE_QUESTION_CLASSIFIER', '')).strip().lower() in {'1', 'true', 'yes', 'on'}:
            from src.agents.llm_resolve import LLMQuestionClassifier

            question_classifier = LLMQuestionClassifier(store=self.store, country_code=resolver_country)
        # W14 (plan 10 §7): the free-text answer drafter — opt-in
        # (GCE_APPLY_DRAFTER=1, mirroring GCE_CHOICE_RESOLVER). It attaches
        # evidence-grounded, reviewable drafts to Needs-Input questions; the
        # values themselves stay human-only (the operator edits and saves).
        drafter = None
        if str(os.environ.get("GCE_APPLY_DRAFTER", "")).strip().lower() in {"1", "true", "yes", "on"}:
            try:
                from src.agents.answer_drafter import FreeTextDrafter

                jd = getattr(workflow, "jd", None)
                jd_content = getattr(jd, "content", None) if jd is not None else None
                jd_text = str(getattr(jd_content, "plain_text", "") or "") if jd_content is not None else ""
                drafter = FreeTextDrafter(profile=profile, jd_text=jd_text)
            except Exception:  # noqa: BLE001 - the drafter is an enhancement, never a dependency
                drafter = None
        # Astra-G3: opt-in suggestion-only DeepSeek suggestions for non-
        # sensitive option mismatches (GCE_APPLY_SUGGESTER=1, mirroring
        # GCE_APPLY_DRAFTER). The suggester abstains on its own when no
        # provider is configured; any failure leaves the manual card.
        suggester = None
        if str(os.environ.get("GCE_APPLY_SUGGESTER", "")).strip().lower() in {"1", "true", "yes", "on"}:
            try:
                from src.agents.option_suggester import OptionSuggester

                suggester = OptionSuggester(store=self.store)
            except Exception:  # noqa: BLE001 - the suggester is an enhancement, never a dependency
                suggester = None
        if profile is not None:
            resolver = AnswerResolver(profile, store=self.store, country_code=resolver_country,
                                      classifier=question_classifier)
            from src.workflow.answer_learning import workflow_context
            resolver.workflow_id = workflow_id
            resolver.employer_scope = workflow_context(self.store,workflow_id)['employer']
            provider: Any = ResolverAnswerProvider(
                resolver,
                question_service=questions,
                workflow_id=workflow_id,
                plan_id=plan_id,
                resume_path=resume_path,
                resume_digest=str(artifact.get('digest') or '') if artifact is not None else '',
                resume_upload_authority=resume_upload_authority,
                page_resolver=page_resolver,
                job_country=resolver_country,
                city=(profile.locations[0] if getattr(profile, "locations", None) else ""),
                drafter=drafter,
                suggester=suggester,
            )
        else:
            provider = _EmptyAnswerProvider()
        # W23g: human answers to their own questions (incl. unmappable ones)
        # resolve BEFORE any resolver raise; OTP/password stays outermost.
        provider = _HumanAnswerProvider(provider, self.store, workflow_id)
        job = self.job_lookup(str(getattr(workflow, "job_id", "") or "")) if self.job_lookup else {}
        provider = _OtpAwareAnswerProvider(
            provider,
            self.otp_reader,
            application_url=target_url,
            company=str((job or {}).get("company") or ""),
            portal_credentials=self.portal_credentials,
        )

        import os

        collect_mode = str(os.environ.get("GCE_COLLECT_PREP", "")).strip().lower() in {"1", "true", "yes", "on"}
        # W16 (plan 11 §4.2): durable liveness heartbeat while the machine
        # drives the session. A dead worker leaves a silent RUNNING/WAITING_OTP
        # session; the staleness sweep (apply_session.sweep_stale_apply_sessions,
        # run from the worker poll loop) fails it honestly instead of leaving
        # it stuck forever. The heartbeat never replaces terminal state events.
        from src.workflow.account_attempts import default_attempt_log
        from src.workflow.apply_session import SessionHeartbeat, tenant_key

        heartbeat = SessionHeartbeat(self.store, workflow_id)
        try:
            try:
                record_session_event(
                    self.store,
                    workflow_id,
                    "phase scope: 8C disclosures authorized (explicit-answer policy to verified Review)"
                    if self.include_disclosures else
                    "phase scope: 8B-only (disclosures/self-identification deferred at boundary)",
                )
            except Exception:  # noqa: BLE001
                pass
            agent = ApplicationBrowserAgent(
                self.bridge_factory(workflow),
                provider,
                collect_mode=collect_mode,
                storage_state=resume_storage_state,
                attempt_log=default_attempt_log(),
                attempt_tenant=tenant_key(target_url),
                application_guard=self._application_guard(workflow_id, target_url) if self.check_duplicates else None,
                include_disclosures=self.include_disclosures,
            )
            agent.resumed_session = resumed_session  # W19: tape/result visibility
            heartbeat.start()
            try:
                preparation = agent.prepare(target_url)
            finally:
                heartbeat.stop()
        except Exception as exc:  # noqa: BLE001 - browser startup/page failures are structured, never a submit
            self._set_status(workflow_id, WorkflowStatus.FAILED, note=f"application preparation failed: {exc}")
            from src.workflow.apply_session import SESSION_FAILED, record_state

            record_state(self.store, workflow_id, SESSION_FAILED, note=f"preparation failed: {exc}")
            return PreparationResult(workflow_id=workflow_id, status=STATUS_FAILED, reason=str(exc))

        # W11: persist the durable session tape (agent events + terminal state).
        from src.workflow.apply_session import persist_storage_state, record_preparation_result, session_info

        record_preparation_result(self.store, workflow_id, preparation)
        # Earlier Workday walks could record popup listbox/radio internals as
        # optional employer questions. Preserve their rows/answers but keep
        # those nameless controls off the operator's actionable card stack.
        questions.archive_spurious_popup_cards(workflow_id)
        # W11 (T5) / W19: per-tenant storage-state round-trip — the agent
        # captured the state before closing its own bridge; save it for the
        # next run on this ATS tenant (host + first path segment). Persistence
        # is best effort: a failed save means the next run starts cold.
        saved_path = ""
        try:
            storage_state = getattr(preparation, "storage_state", None)
            if storage_state:
                saved_path = persist_storage_state(target_url, storage_state)
                if saved_path:
                    record_session_event(
                        self.store,
                        workflow_id,
                        f"session_saved: {tenant_key(target_url)} — the next Go Apply run on this employer re-enters signed-in",
                    )
        except Exception:  # noqa: BLE001 - persistence is best effort
            saved_path = ""
        # W19: attach the resume projection to the service result (booleans +
        # path only). The agent's own BrowserPreparation carries the same
        # fields for direct agent callers.
        session_info_result: dict[str, Any] = {}
        try:
            info = session_info(preparation, url=target_url)
            info["saved_path"] = saved_path or info.get("saved_path", "")
            preparation.session_info = info
            session_info_result = info
        except Exception:  # noqa: BLE001 - visibility is best effort
            session_info_result = {}

        if preparation.status == STATUS_NEEDS_INPUT:
            self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT, note=preparation.reason or "application requires human input")
            pending = self._pending_question_ids(workflow_id)
            for question_id in pending:
                self._notify(workflow, "question", {"question_id": question_id}, f"question:{question_id}")
            if not pending:
                self._notify(
                    workflow,
                    "progress",
                    {"event_type": "application_prepare_failed", "summary": preparation.reason or "Application verification needs attention."},
                    f"prepare_attention:{workflow_id}:{preparation.final_fingerprint}",
                )
            at_boundary = bool(getattr(preparation, "at_boundary", False))
            if at_boundary:
                try:
                    record_session_event(
                        self.store,
                        workflow_id,
                        f"phase boundary stop: {preparation.reason or 'disclosures deferred to Phase 8C'}",
                    )
                except Exception:  # noqa: BLE001
                    pass
            return PreparationResult(
                workflow_id=workflow_id,
                status=STATUS_NEEDS_INPUT,
                pending_question_ids=pending,
                reason=preparation.reason,
                session_info=session_info_result,
                at_boundary=at_boundary,
            )

        if preparation.status == STATUS_READY:
            if artifact is None:
                self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT, note="no approved resume artifact for the application plan")
                return PreparationResult(workflow_id=workflow_id, status=STATUS_FAILED, reason="no resume artifact")
            # Restore reopened human optional answers *before* freezing the
            # review plan, and retire only the truly unanswered optional cards.
            # The plan retains skipped-optional evidence and the human answer.
            questions.archive_unanswered_optional(workflow_id)
            resume_field_ids = [
                row.get("browser_field_id")
                for row in questions.list_questions(workflow_id)
                if str(row.get("control") or "") == "file_upload"
            ]
            lever_review = getattr(preparation, "lever_review", None)
            icims_review = getattr(preparation, "icims_review", None)
            plan = ApplicationPlanBuilder(self.store).build(
                workflow,
                apply_url=target_url,
                resume_artifact_id=str(artifact.get("artifact_id") or ""),
                profile=profile,
                ats="icims" if icims_review else "lever" if lever_review else "",
                browser_context={"resume_field_id": next((fid for fid in resume_field_ids if fid), ""),
                    **({"lever_review": lever_review} if lever_review else {}),
                    **({"icims_review": icims_review} if icims_review else {}),
                    "final_observation": __import__("src.workflow.approval_readiness",fromlist=["final_observation"]).final_observation(self.store,workflow_id,preparation)},
                require_resume_binding=self.require_resume_binding,
            )
            if plan.unresolved_questions:
                from src.workflow.apply_session import SESSION_NEEDS_INPUT, record_state

                reason = f"review plan v{plan.plan_version} still contains required unanswered questions"
                record_state(self.store, workflow_id, SESSION_NEEDS_INPUT, note=reason)
                self._set_status(workflow_id, WorkflowStatus.NEEDS_INPUT, note=reason)
                pending = self._pending_question_ids(workflow_id)
                return PreparationResult(workflow_id=workflow_id, status=STATUS_NEEDS_INPUT,
                                         pending_question_ids=pending, reason=reason,
                                         session_info=session_info_result)
            # The canonical graph tracks a finalized PDF; browser readiness
            # lives in the separate session state + immutable plan. A previous
            # prepare failure must not leave a stale NEEDS_INPUT chip, but a
            # manually tracked APPLIED/INTERVIEW/OFFER status is never reset.
            current = (self.store.load_graph_state(workflow_id) or {}).get('workflow')
            if current is not None and current.status in {WorkflowStatus.NEEDS_INPUT, WorkflowStatus.FAILED}:
                self._set_status(workflow_id, WorkflowStatus.PDF_GENERATED)
            from src.workflow.apply_session import SESSION_READY, record_state

            record_state(self.store, workflow_id, SESSION_READY,
                         note=f'plan v{plan.plan_version} ready for final review; submit not actuated')
            review = None
            try:
                from src.workflow.application_control import final_review

                review = final_review(self.store, self.approval_service, workflow_id, job_lookup=self.job_lookup)
            except Exception:  # noqa: BLE001
                review = None
            self._notify(
                workflow,
                "final_review",
                {"plan_id": plan.plan_id, "plan_version": plan.plan_version, "plan_digest": plan.plan_digest},
                f"final_review:{plan.plan_id}:{plan.plan_digest}",
            )
            review_verified = bool(getattr(preparation, "review_verified", False))
            try:
                record_session_event(
                    self.store,
                    workflow_id,
                    f"review readiness: {'Review independently verified' if review_verified else 'questionnaire complete, Review title not observed'}; "
                    f"plan v{plan.plan_version} ready for final review; submit not actuated",
                )
            except Exception:  # noqa: BLE001
                pass
            return PreparationResult(
                workflow_id=workflow_id,
                status=STATUS_READY,
                plan_id=plan.plan_id,
                plan_version=plan.plan_version,
                plan_digest=plan.plan_digest,
                reason=preparation.reason,
                session_info=session_info_result,
                review_verified=review_verified,
            )

        # BLOCKED / FAILED
        status = WorkflowStatus.NEEDS_INPUT if preparation.status == STATUS_BLOCKED else WorkflowStatus.FAILED
        self._set_status(workflow_id, status, note=preparation.reason or preparation.status)
        self._notify(workflow, "progress", {"event_type": "application_prepare_failed", "summary": preparation.reason}, f"prepare_failed:{workflow_id}")
        return PreparationResult(workflow_id=workflow_id, status=preparation.status, reason=preparation.reason, session_info=session_info_result)

    def _duplicate_requisition(self, workflow: Any, workflow_id: str, target_url: str) -> str:
        """Compatibility wrapper; a verified draft is not a submitted duplicate."""
        check = self._application_check(workflow, workflow_id, target_url)
        return check.requisition if check.action == 'submitted' or (check.action == 'unknown' and check.authenticated) else ''

    def _application_check(self, workflow: Any, workflow_id: str, target_url: str, *, resolve_draft_entry: bool = False) -> Any:
        """Read My Applications (read-only) and return the requisition if it is listed.

        Never signs in and never clicks: it opens the tenant's ``userHome`` with the
        saved session and reads the page text. A missing session or any read failure
        is recorded on the tape and makes no decision (the run proceeds as before).
        """
        from src.workflow.apply_session import load_storage_state, record_session_event
        from src.workflow.workday_duplicate import ApplicationCheck, assess_applications, find_existing_application, my_applications_url

        page_url = my_applications_url(target_url)
        if not page_url:
            return ApplicationCheck('not_applicable')
        bridge = None
        try:
            owner = getattr(self, 'session_handle', None)
            bridge = owner.preflight_bridge() if owner is not None else self.bridge_factory(workflow)
            bridge.open(page_url, storage_state=load_storage_state(page_url) or None)
            snapshot = getattr(bridge, 'workday_applications_snapshot', None)
            if callable(snapshot):
                try:
                    observed = snapshot(target_url, expected_email=self.portal_credentials.get('email', ''))
                    check = assess_applications(target_url, observed)
                    if check.authenticated:
                        self._remember_verified_account(target_url)
                    entry_tool = getattr(bridge, 'workday_draft_entry', None)
                    if resolve_draft_entry and check.action == 'resume_draft' and callable(entry_tool):
                        # GCE-009 production adoption: draft clearance is bound to the
                        # freshly observed account and exact target row, not just the
                        # Continue URL. The seam is fail-closed; a bridge that omits
                        # identity evidence blocks instead of silently resuming.
                        from src.agents.ats_flow.workday import account_bound_draft_clearance
                        try:
                            entry = entry_tool(target_url, expected_email=self.portal_credentials.get('email', ''))
                        except Exception:
                            entry = {}  # Missing entry evidence cannot clear a draft.
                        clearance = account_bound_draft_clearance(
                            target_url,
                            expected_account=self.portal_credentials.get('email', ''),
                            snapshot=dict(observed or {}),
                            entry=dict(entry or {}),
                            expected_row_id=str((observed or {}).get('target_row_id') or (observed or {}).get('draft_row_id') or ''),
                        )
                        if not clearance.cleared:
                            return ApplicationCheck('unknown', check.requisition, clearance.reason, True)
                        return ApplicationCheck(check.action, check.requisition, check.reason, True, clearance.resume_url)
                    return check
                except Exception:
                    pass  # Legacy bridge: text may block, but never proves a draft/clearance.
            current_url = str(bridge.current_url() or "")
            text = _read_my_applications_text(bridge, target_url)
        except Exception as exc:  # noqa: BLE001 - the check is a guard, a failure is a skip
            record_session_event(self.store, workflow_id, f"duplicate check skipped: {str(exc)[:120]}")
            return ApplicationCheck('auth_required', reason='applications preflight is unavailable')
        finally:
            if bridge is not None:
                try:
                    if 'check' in locals() and check.authenticated:
                        from src.workflow.apply_session import persist_storage_state
                        session = bridge.session_info().get('storage_state')
                        if isinstance(session, dict):
                            persist_storage_state(target_url, session)
                except Exception:
                    pass
                try:
                    bridge.close()
                except Exception:  # noqa: BLE001
                    pass
        if "/login" in current_url.lower() or not text.strip():
            record_session_event(
                self.store,
                workflow_id,
                "duplicate check skipped: My Applications needs a signed-in session",
            )
            return ApplicationCheck('auth_required', reason='My Applications needs an authenticated session')
        found = find_existing_application(target_url, text)
        return ApplicationCheck('unknown', found, 'existing application row status requires review', bool(found))

    def _remember_verified_account(self, url: str) -> None:
        if not self.portal_credentials.get('email'):
            return
        from src.workflow.account_attempts import default_attempt_log
        from src.workflow.apply_session import tenant_key
        log, tenant = default_attempt_log(), tenant_key(url)
        if tenant and log.status(tenant) != 'confirmed':
            log.record(tenant, 'account_verified', 'configured account independently authenticated')

    def _application_guard(self, workflow_id: str, target_url: str) -> Any:
        """Recheck after normal auth, before any candidate/history/upload action."""
        from src.workflow.workday_duplicate import assess_applications, same_workday_posting
        from src.workflow.apply_session import record_session_event

        verified = False
        def guard(bridge: Any, state: Any) -> str:
            nonlocal verified
            if not same_workday_posting(target_url,str(state.url or '')):
                return 'application page left the exact target Workday posting route'
            if verified:
                return ''
            snapshot = bridge.workday_applications_snapshot(target_url, expected_email=self.portal_credentials.get('email', ''))
            check = assess_applications(target_url, snapshot)
            if check.action not in {'resume_draft', 'new_application'}:
                return check.reason or 'application status could not be verified'
            self._remember_verified_account(target_url)
            verified = True
            record_session_event(self.store, workflow_id, f'application preflight: {check.action} ({check.requisition})')
            return ''
        return guard

    def _pending_question_ids(self, workflow_id: str) -> list[str]:
        questions = ApplicationQuestionService(self.store)
        pending = questions.list_questions(workflow_id, status="needs_input") + questions.list_questions(workflow_id, status="ambiguous")
        return [str(row.get("question_id") or "") for row in pending if row.get("question_id")]


__all__ = ["STATUS_NEEDS_INPUT", "STATUS_READY", "STATUS_BLOCKED", "STATUS_FAILED", "PreparationResult", "ApplicationPreparationService"]
