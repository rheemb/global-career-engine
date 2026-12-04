"""Durable application-question records and human answer service (Phase 3)."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any

from src.agents.answer_resolver import (
    CANONICAL_CATEGORIES,
    QuestionResolution,
    ResolutionStatus,
    normalize_question,
    reusable_answer_policy,
    save_answer_metadata,
    save_question_mapping,
    AnswerMetadata,
)
from src.workflow.browser_models import BrowserField
from src.workflow.domain import CandidateProfile, WorkflowStatus, utc_now


class ApplicationQuestionError(RuntimeError):
    pass


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _context_key(context: str) -> str:
    return " ".join(str(context or "").lower().split())


def page_anchor_key(url: str, marker: str, primary_heading: str) -> str:
    """Stable questionnaire-page anchor: URL + progress marker + heading.

    Unlike the full page context, the anchor never includes the visible
    field set, so a reopened draft that already shows a conditional child
    maps to the same anchor as the parent-only first walk (S8-B05/P2).
    """
    payload = "|".join([str(url or ""), str(marker or ""), _context_key(primary_heading)[:80]])
    return hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _question_id(workflow_id: str, field: BrowserField, question_text: str, context: str = "") -> str:
    # S8-B02: identical wording in a different questionnaire context is a
    # different question (page/step markers, field set, section context). The
    # context part is added ONLY when one was observed, so legacy rows keep
    # exactly their pre-8B ids and no question is asked twice on a rerun.
    parts = [workflow_id, normalize_question(question_text), field.control, field.name or ""]
    key = _context_key(context)
    if key:
        parts.append("page:" + key)
    return _det_id("aq", *parts)


def option_set_hash(options: list[str]) -> str:
    """Membership fingerprint: option order never changes the accepted set."""
    labels = sorted({str(value).strip().casefold() for value in options if str(value).strip()})
    return 'opt_' + hashlib.sha256(json.dumps(labels, ensure_ascii=False).encode('utf-8')).hexdigest()[:16]


def _field_signature(field: BrowserField, question_text: str, context: str = "") -> str:
    key = _context_key(context)
    if key.startswith(("lever:", "icims:")) and field.name:
        return f"{key}|native:{field.name}"
    parts = [normalize_question(question_text), field.control, field.name or ""]
    if key:
        parts.append("page:" + key)
    return '|'.join(parts)


def _safe_answer_json(resolution: QuestionResolution) -> str:
    if resolution.answer in (None, ""):
        return ""
    if resolution.sensitive:
        return json.dumps({"protected": True}, sort_keys=True)
    return json.dumps(resolution.answer, ensure_ascii=False, sort_keys=True)


@dataclass
class ApplicationQuestionService:
    store: Any

    def __post_init__(self) -> None:
        self._ensure_page_context_column()
        self._ensure_revealed_fields_table()
        from src.workflow.answer_learning import ensure_learning_tables
        ensure_learning_tables(self.store)

    def _ensure_revealed_fields_table(self) -> None:
        """S8-B05/P2: journal of conditionally revealed fields per page anchor.

        Created lazily like the ``page_context`` column (no migration): a
        field that appears only after a parent answer is page-internal, and
        excluding it at the next entry keeps the page identity durable
        across save/reopen without merging genuinely different pages.
        """
        with self.store._read() as conn:
            tables = {row['name'] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('questionnaire_revealed_fields','questionnaire_context_anchors')"
            )}
        if len(tables) == 2:
            return
        with self.store.transaction() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS questionnaire_revealed_fields ("
                "workflow_id TEXT NOT NULL, page_anchor TEXT NOT NULL, "
                "field_key TEXT NOT NULL, created_at TEXT NOT NULL, "
                "PRIMARY KEY (workflow_id, page_anchor, field_key))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS questionnaire_context_anchors ("
                "workflow_id TEXT NOT NULL, page_context TEXT NOT NULL, page_anchor TEXT NOT NULL, "
                "PRIMARY KEY (workflow_id, page_context))"
            )

    def record_page_anchor(self, workflow_id: str, context: str, anchor: str) -> None:
        with self.store.transaction() as conn:
            conn.execute("INSERT OR IGNORE INTO questionnaire_context_anchors VALUES (?, ?, ?)",
                         (workflow_id, context, anchor))

    def page_anchors(self, workflow_id: str) -> dict[str, str]:
        with self.store.transaction() as conn:
            rows = conn.execute("SELECT page_context, page_anchor FROM questionnaire_context_anchors WHERE workflow_id=?",
                                (workflow_id,)).fetchall()
        return {str(row['page_context']): str(row['page_anchor']) for row in rows}

    @staticmethod
    def _named_page_key(question: str, control: str, name: str) -> tuple[str,str,str]:
        # A named select's value may be appended after its literal question.
        # Keep the complete question, not a fuzzy semantic/category match.
        if control in {'combobox','select','listbox','multiselect'} and '?' in question:
            question=question.split('?',1)[0]+'?'
        return normalize_question(question),control,name

    def observed_workday_page_context(self, workflow_id: str, state: Any, fields: list[BrowserField]) -> str:
        """Prove an existing whole page across native canonical-route/value drift.

        No answer is copied or approved. Require the full named main-frame
        inventory and reproduce the old URL/heading/counter anchor from its
        recorded route, on the exact same posting and application subroute.
        """
        from urllib.parse import urlsplit
        from src.workflow.workday_duplicate import same_workday_posting,workday_posting_identity
        from src.agents.application_browser import FILLABLE_CONTROLS,_active_headings
        url=str(getattr(state,'url','') or '')
        identity=workday_posting_identity(url)
        heads=_active_headings(state)
        if not identity or not heads:return ''
        marker=next((f'{m[1]}of{m[2]}' for h in heads if (m:=re.search(r'\b(\d{1,2})\s+of\s+(\d{1,2})\b',h))),'')
        controls=[f for f in fields if f.visible and not f.disabled and not f.readonly and f.control in FILLABLE_CONTROLS]
        if not controls or any(not f.name or f.active_dialog or f.frame!='main' or f.multiple or f.control=='file_upload' for f in controls):return ''
        current={self._named_page_key(f.group_label or f.label,f.control,f.name) for f in controls}
        if len(current)!=len(controls) or len({(f.control,f.name) for f in controls})!=len(controls):return ''
        rows=self.list_questions(workflow_id);anchors=self.page_anchors(workflow_id)
        grouped={}
        for row in rows:
            ctx=str(row.get('page_context') or '')
            if ctx and row['status']!='superseded':grouped.setdefault(ctx,[]).append(row)
        candidates=[]
        for ctx,owned in grouped.items():
            counter=re.search(r':(\d+of\d+)$',ctx)
            if (counter[1] if counter else '')!=marker:continue
            keys=set()
            for row in owned:
                parts=str(row.get('field_signature') or '').split('|')
                keys.add(self._named_page_key(row['question'],row['control'],parts[2] if len(parts)>2 else ''))
            if keys!=current:continue
            paths={str(r.get('page_path') or '') for r in owned if r.get('page_path') and r.get('ats')=='workday'}
            if not paths or len(paths)>8 or any(not p.startswith('/') or p.startswith('//') for p in paths):continue
            parsed=urlsplit(url)
            old_urls=[f'{parsed.scheme}://{parsed.netloc}{path}' for path in paths]
            old_ids=[workday_posting_identity(old_url) for old_url in old_urls]
            # Normal replay updates a row's observed route. All captured routes
            # must remain this exact posting/subroute; at least one must still
            # reproduce the original durable anchor, never a guessed alias.
            if (any(not old_id or old_id[-1]!=identity[-1] or not same_workday_posting(old_url,url)
                    for old_url,old_id in zip(old_urls,old_ids))
                    or not any(anchors.get(ctx)==page_anchor_key(old_url,marker,heads[0]) for old_url in old_urls)):continue
            humans=[self._human_answer(r['question_id']) for r in owned if r['status']=='resolved']
            stamps=[str(h.get('created_at') or '') for h in humans if h]
            if stamps:candidates.append((max(stamps),ctx))
        current_anchor=page_anchor_key(url,marker,heads[0])
        contexts={ctx for _,ctx in candidates}
        if any(ctx not in contexts and anchors.get(ctx)==current_anchor
               and any(self._human_answer(r['question_id']) for r in owned) for ctx,owned in grouped.items()):return ''
        return max(candidates)[1] if candidates else ''

    def reconcile_reused_page(self, workflow_id: str, context: str, fields: list[BrowserField], *, state: Any = None) -> int:
        """Retire unanswered observations after exact owned-page replay proof.

        This does not copy answers. Human-owned rows and other page anchors or
        counters remain intact. Full observed inventory must equal the target.
        """
        anchors = self.page_anchors(workflow_id)
        if not anchors.get(context):
            return 0
        rows = self.list_questions(workflow_id)
        alias=state is not None and self.observed_workday_page_context(workflow_id,state,fields)==context
        def key(row):
            parts = str(row.get('field_signature') or '').split('|')
            name=parts[2] if len(parts)>2 else ''
            return self._named_page_key(row['question'],row['control'],name) if alias else (normalize_question(row['question']),row['control'],name)
        from src.agents.application_browser import FILLABLE_CONTROLS
        observed = {(self._named_page_key(f.group_label or f.label,f.control,f.name or '') if alias
                     else (normalize_question(f.group_label or f.label), f.control, f.name or '')) for f in fields
                    if f.visible and not f.disabled and not f.readonly and f.control in FILLABLE_CONTROLS and f.control != 'file_upload'}
        target = [r for r in rows if r.get('page_context') == context and r['status'] != 'superseded']
        if not observed or observed != {key(r) for r in target}:
            return 0
        approved = {key(r) for r in target if r['status'] == 'resolved' and self._human_answer(r['question_id'])}
        marker = lambda ctx: re.search(r':(\d+of\d+)$', str(ctx or ''))
        counter = lambda ctx: marker(ctx).group(1) if marker(ctx) else ''
        accepted_anchors={anchors[context]}
        if alias:
            from src.agents.application_browser import _active_headings
            accepted_anchors.add(page_anchor_key(state.url,counter(context),_active_headings(state)[0]))
        ids = [r['question_id'] for r in rows if r.get('page_context') != context
               and anchors.get(r.get('page_context')) in accepted_anchors
               and counter(r.get('page_context')) == counter(context)
               and r['status'] in {'needs_input', 'ambiguous', 'blocked'} and key(r) in approved
               and not self._human_answer(r['question_id'])]
        with self.store.transaction() as conn:
            for qid in ids:
                conn.execute("UPDATE application_questions SET status='superseded', updated_at=? WHERE question_id=?",
                             (utc_now(), qid))
        if ids:
            self._event(workflow_id, 'application_page_observations_reconciled', {'count': len(ids), 'context': context})
        return len(ids)

    def record_revealed_fields(self, workflow_id: str, anchor: str, keys: set[str]) -> int:
        """Journal newly revealed conditional-child field keys for an anchor."""
        if not workflow_id or not anchor or not keys:
            return 0
        now = utc_now()
        with self.store.transaction() as conn:
            cursor = conn.executemany(
                "INSERT OR IGNORE INTO questionnaire_revealed_fields "
                "(workflow_id, page_anchor, field_key, created_at) VALUES (?, ?, ?, ?)",
                [(workflow_id, anchor, key, now) for key in sorted(keys)],
            )
        return cursor.rowcount

    def revealed_field_keys(self, workflow_id: str, anchor: str) -> set[str]:
        """Field keys previously observed as conditional reveals for an anchor."""
        if not workflow_id or not anchor:
            return set()
        with self.store.transaction() as conn:
            rows = conn.execute(
                "SELECT field_key FROM questionnaire_revealed_fields "
                "WHERE workflow_id = ? AND page_anchor = ?",
                (workflow_id, anchor),
            ).fetchall()
        return {str(row["field_key"]) for row in rows}

    def _ensure_page_context_column(self) -> None:
        """S8-B02/B04: additive, backward-compatible questionnaire page context.

        Rows recorded before 8B have no page context (empty string) and keep
        their exact ids and replay behaviour; new rows persist the observed
        page/step marker so identical wording on a different page cannot
        silently reuse that other page's answer.
        """
        with self.store._read() as conn:
            columns = {str(row['name']) for row in conn.execute('PRAGMA table_info(application_questions)')}
        if 'page_context' in columns:
            return
        with self.store.transaction() as conn:
            columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(application_questions)").fetchall()}
            if "page_context" not in columns:
                conn.execute("ALTER TABLE application_questions ADD COLUMN page_context TEXT NOT NULL DEFAULT ''")

    def refresh_pending_categories(self, workflow_id: str) -> int:
        """Repair known narrow categories without changing any human answer."""
        from src.agents.answer_resolver import canonical_key_for_question

        changed = 0
        for row in self.list_questions(workflow_id):
            if row.get('status') not in {'needs_input', 'ambiguous'} or self._human_answer(row['question_id']) is not None:
                continue
            key, confidence, source = canonical_key_for_question(row.get('question', ''))
            if (key not in {'phone_device_type', 'sms_opt_in'} or source != 'deterministic'
                    or confidence < 0.95 or key == row.get('canonical_key')):
                continue
            with self.store.transaction() as conn:
                conn.execute(
                    "UPDATE application_questions SET canonical_key=?, expected_answer_json='', expected_source='', "
                    "answer_value_json='', updated_at=? WHERE question_id=? AND status IN ('needs_input','ambiguous')",
                    (key, utc_now(), row['question_id']),
                )
            changed += 1
        if changed:
            self._event(workflow_id, 'application_question_categories_refreshed', {'count': changed})
        return changed

    def _lookup_signatures(self, field: BrowserField, question_text: str, context: str = "") -> list[str]:
        """Signatures to probe: the contextful one first, then the legacy one.

        New rows carry the observed page context; pre-8B rows were recorded
        without one. Probing both keeps legacy mismatch cards actionable
        without letting one page's card answer another page's question.
        """
        signature = _field_signature(field, question_text, context)
        legacy = _field_signature(field, question_text)
        return [signature] if signature == legacy else [signature, legacy]

    def has_open_option_mismatch(self, workflow_id: str, field: BrowserField, context: str = "") -> bool:
        """Reprobe a prefilled Workday choice only when its own card is open."""
        signatures = self._lookup_signatures(
            field, field.group_label or field.label or field.name or field.field_id, context,
        )
        placeholders = ",".join("?" for _ in signatures)
        with self.store.transaction() as conn:
            return conn.execute(
                f"SELECT 1 FROM application_questions WHERE workflow_id=? AND field_signature IN ({placeholders}) "
                "AND kind='option_mismatch' AND status='needs_input' LIMIT 1",
                (workflow_id, *signatures),
            ).fetchone() is not None

    def reconcile_verified_option(self, workflow_id: str, field: BrowserField, selected: str, context: str = "") -> bool:
        """Retire only this field's old miss after an exact, complete UI read-back.

        Historical human answers remain append-only. Sensitive choices still
        require their own explicit per-field decision path.
        """
        from src.agents.answer_resolver import SENSITIVE_KEYS

        offered = [str(o.label or o.value) for o in field.options if not o.disabled]
        selected = str(selected or '').strip()
        if (field.control not in {'combobox', 'listbox', 'select'} or not field.options_complete
                or not selected or selected.casefold() not in {label.strip().casefold() for label in offered}):
            return False
        signatures = self._lookup_signatures(
            field, field.group_label or field.label or field.name or field.field_id, context,
        )
        placeholders = ",".join("?" for _ in signatures)
        now = utc_now()
        with self.store.transaction() as conn:
            rows = conn.execute(
                f"SELECT question_id, canonical_key, expected_answer_json FROM application_questions "
                f"WHERE workflow_id=? AND field_signature IN ({placeholders}) AND kind='option_mismatch' AND status='needs_input'",
                (workflow_id, *signatures),
            ).fetchall()
            matched = []
            for row in rows:
                if str(row['canonical_key'] or '') in SENSITIVE_KEYS:
                    continue
                try:
                    expected = json.loads(row['expected_answer_json'] or 'null')
                except (ValueError, TypeError):
                    continue
                human = conn.execute(
                    "SELECT value_json FROM human_application_answers WHERE question_id=? LIMIT 1",
                    (row['question_id'],),
                ).fetchone()
                if human is not None:
                    try:
                        expected = json.loads(human['value_json'] or 'null')
                    except (ValueError, TypeError):
                        continue
                if isinstance(expected, str) and expected.strip().casefold() == selected.casefold():
                    matched.append(str(row['question_id']))
            for question_id in matched:
                conn.execute(
                    "UPDATE application_questions SET status='resolved', resolution_status='RESOLVED', "
                    "answer_source='observed_approved', answer_value_json=?, options_json=?, "
                    "options_hash=?, options_complete=1, resolved_at=?, updated_at=? "
                    "WHERE question_id=? AND status='needs_input'",
                    (json.dumps(selected, ensure_ascii=False), json.dumps(offered, ensure_ascii=False),
                     option_set_hash(offered), now, now, question_id),
                )
        return bool(matched)

    def reconcile_verified_value(self, workflow_id: str, field: BrowserField, approved: QuestionResolution, context: str = "") -> bool:
        """Reconcile a plain input/radio after a fresh approved-value read-back.

        Old wrong-category cards may be repaired, but another field, a rejected
        value, sensitive answer, or conflicting explicit human answer cannot.
        Append-only human-answer history is never rewritten.
        """
        from src.agents.answer_resolver import SENSITIVE_KEYS

        if (approved.status is not ResolutionStatus.RESOLVED or approved.sensitive
                or approved.canonical_key in SENSITIVE_KEYS or not approved.canonical_key
                or field.invalid or not field.visible or field.disabled):
            return False
        answer = str(approved.answer or '').strip()
        if not answer:
            return False
        if field.control in {'textbox', 'textarea'}:
            if str(field.value or '').strip() != answer:
                return False
        elif field.control == 'radio':
            offered = [str(o.label or o.value) for o in field.options if not o.disabled]
            if (not field.checked or not field.options_complete or answer not in offered
                    or str(field.label).strip().casefold() != answer.casefold()):
                return False
        else:
            return False
        signatures = self._lookup_signatures(
            field, field.group_label or field.label or field.name or field.field_id, context,
        )
        placeholders = ",".join("?" for _ in signatures)
        matched = []
        with self.store.transaction() as conn:
            rows = conn.execute(
                f"SELECT question_id, canonical_key FROM application_questions WHERE workflow_id=? "
                f"AND field_signature IN ({placeholders}) AND kind='option_mismatch' AND status='needs_input'",
                (workflow_id, *signatures),
            ).fetchall()
            for row in rows:
                if row['canonical_key'] in SENSITIVE_KEYS:
                    continue
                human = conn.execute(
                    "SELECT value_json FROM human_application_answers WHERE question_id=? ORDER BY created_at DESC LIMIT 1",
                    (row['question_id'],),
                ).fetchone()
                if human is not None:
                    try:
                        if json.loads(human['value_json']) != approved.answer:
                            continue
                    except (ValueError, TypeError):
                        continue
                matched.append(row['question_id'])
            for question_id in matched:
                conn.execute(
                    "UPDATE application_questions SET status='resolved', resolution_status='RESOLVED', "
                    "canonical_key=?, answer_source='observed_approved', answer_value_json=?, resolved_at=?, updated_at=? "
                    "WHERE question_id=? AND status='needs_input'",
                    (approved.canonical_key, json.dumps(approved.answer, ensure_ascii=False),
                     utc_now(), utc_now(), question_id),
                )
        return bool(matched)

    def record_profile_scope(self, workflow_id: str, profile_id: str) -> None:
        """Bind answer/reuse controls to the profile used by normal preparation."""
        if not workflow_id or not str(profile_id or '').strip():
            return
        from src.workflow.answer_learning import ensure_learning_tables
        ensure_learning_tables(self.store)
        with self.store.transaction() as conn:
            conn.execute('INSERT INTO workflow_answer_profiles VALUES (?,?) '
                         'ON CONFLICT(workflow_id) DO UPDATE SET profile_id=excluded.profile_id',
                         (workflow_id,str(profile_id)))

    def explicit_information_phone_decision(self, workflow_id: str, field: BrowserField, context: str) -> dict[str,Any] | None:
        """Replay a named personal phone correction across same-page fieldset drift.

        This does not apply to questionnaire fields, auth dialogs, signatures,
        references, history cards, other workflows, or another page/counter.
        """
        from src.agents.answer_resolver import canonical_key_for_question
        from src.workflow.answer_learning import evidence_for
        keys={'phoneExtension':'phone_extension','extension':'phone_extension','phoneType':'phone_device_type'}
        key=keys.get(field.name or '')
        if (not key or canonical_key_for_question(field.group_label or field.label)[0]!=key
                or normalize_question(field.section or '')!='my information'
                or field.active_dialog or field.history_section):
            return None
        anchors=self.page_anchors(workflow_id)
        anchor=anchors.get(_context_key(context))
        if not anchor:return None
        counter=lambda value:(re.search(r':(\d+of\d+)$',str(value or '')) or [None,''])[1]
        candidates=[]
        for row in self.list_questions(workflow_id):
            if (row['status']!='resolved' or row['control']!=field.control
                    or anchors.get(row.get('page_context'))!=anchor
                    or counter(row.get('page_context'))!=counter(context)):
                continue
            captured=evidence_for(self.store,row['question_id']).get('field',{})
            if (captured.get('name')!=field.name or captured.get('frame','main')!=field.frame
                    or normalize_question(captured.get('section',''))!='my information'
                    or canonical_key_for_question(row['question'])[0]!=key):
                continue
            human=self._human_answer(row['question_id'])
            if human is not None:
                candidates.append({'question_id':row['question_id'],'value':json.loads(human['value_json']),
                                   'created_at':human['created_at']})
        if not candidates:return None
        candidates.sort(key=lambda item:item['created_at'],reverse=True)
        latest=[item for item in candidates if item['created_at']==candidates[0]['created_at']]
        if len({json.dumps(item['value'],sort_keys=True) for item in latest})!=1:return None
        return candidates[0]

    def _legacy_error_anchor_matches(self, workflow_id: str, row: dict[str,Any], field: BrowserField,
                                     old_anchor: str, context: str, state: Any) -> bool:
        """Reproduce a legacy error-banner hash from recorded same-posting routes.

        The banner was never an application step. Captured My Information controls
        may also carry the old observed job-heading anchor. This exception is limited to
        stable personal-information controls with fresh approved read-back.
        """
        if state is None or not old_anchor or field.active_dialog or field.history_section:
            return False
        headings={normalize_question(h) for h in (getattr(state,'active_headings',None) or [])}
        if 'my information' not in headings or headings & {'review','my experience','application questions','voluntary disclosures'}:
            return False
        from src.workflow.answer_learning import evidence_for
        from src.workflow.workday_duplicate import same_workday_posting,workday_posting_identity
        from urllib.parse import urlparse
        evidence=evidence_for(self.store,row['question_id'])
        captured=evidence.get('field',{})
        if normalize_question(captured.get('section','')) not in {'errors found','my information'} or captured.get('frame','main')!=field.frame:
            return False
        current=str(getattr(state,'url','') or '')
        identity=workday_posting_identity(current)
        if not identity or identity[4] not in {'apply','apply/applymanually','apply/myinformation'}:
            return False
        parsed=urlparse(current)
        paths={str(r.get('page_path') or '') for r in self.list_questions(workflow_id) if r.get('ats')=='workday'}
        if row.get('page_path'): paths.add(str(row['page_path']))
        paths.discard('')
        if len(paths)>64:
            return False
        urls={current}
        urls.update(f'{parsed.scheme}://{parsed.netloc}{p}' for p in paths if p.startswith('/') and not p.startswith('//'))
        marker=re.search(r':(\d+of\d+)$',context)
        counter=marker.group(1) if marker else ''
        observed_headings=['Errors Found',*(getattr(state,'active_headings',None) or [])]
        if len(observed_headings)>8:
            return False
        return any(same_workday_posting(current,url)
                   and page_anchor_key(url,counter,heading)==old_anchor
                   for url in urls for heading in observed_headings)

    def _verified_field_targets(self, workflow_id: str, field: BrowserField, key: str, context: str, state: Any = None) -> list[str]:
        """Same owned page/control only; never a blanket required-question cleanup."""
        if key not in {'how_heard','state','country','phone_device_type'}:
            return []
        anchors=self.page_anchors(workflow_id)
        anchor=anchors.get(_context_key(context))
        if not anchor:
            return []
        def counter(value: str) -> str:
            match=re.search(r':(\d+of\d+)$',str(value or ''))
            return match.group(1) if match else ''
        targets=[]
        for row in self.list_questions(workflow_id):
            if (row['status'] not in {'needs_input','ambiguous','blocked'}
                    or row['kind'] not in {'application_question','option_mismatch','unknown',key}
                    or row['control']!=field.control
                    or counter(row.get('page_context'))!=counter(context)
                    or self._human_answer(row['question_id']) is not None):
                continue
            parts=str(row.get('field_signature') or '').split('|')
            name=parts[2] if len(parts)>2 else ''
            if name!=str(field.name or ''):
                continue
            if not name and normalize_question(row['question'])!=normalize_question(field.group_label or field.label):
                continue
            same_anchor=anchors.get(row.get('page_context'))==anchor
            legacy_error=not same_anchor and self._legacy_error_anchor_matches(
                workflow_id,row,field,anchors.get(row.get('page_context')),context,state)
            if not same_anchor and not legacy_error:
                continue
            if row['canonical_key']!=key:
                from src.agents.answer_resolver import canonical_key_for_question,SENSITIVE_KEYS
                if not legacy_error or row['canonical_key'] in SENSITIVE_KEYS or canonical_key_for_question(row['question'])[0]!=key:
                    continue
            targets.append(row['question_id'])
        return targets

    def has_open_observation(self, workflow_id: str, field: BrowserField, context: str = '', state: Any = None) -> bool:
        from src.agents.answer_resolver import canonical_key_for_question
        key=canonical_key_for_question(field.group_label or field.label)[0]
        return bool(self._verified_field_targets(workflow_id,field,key,context,state))

    def reconcile_verified_field(self, workflow_id: str, field: BrowserField,
                                 approved: QuestionResolution, context: str = '', state: Any = None) -> int:
        """Supersede obsolete observations after fresh approved-value proof; invent no answer."""
        if (approved.status is not ResolutionStatus.RESOLVED or approved.sensitive
                or field.invalid or not field.visible or field.disabled
                or field.control not in {'textbox','combobox','select','listbox'}):
            return 0
        value=str(approved.answer or '').strip()
        if approved.canonical_key=='how_heard' and field.control=='textbox' and field.prompt_committed is not True:
            return 0
        if not value or str(field.value or '').strip().casefold()!=value.casefold():
            return 0
        if field.control!='textbox':
            options={str(o.label or o.value).strip().casefold() for o in field.options if not o.disabled}
            if not field.options_complete or value.casefold() not in options:
                return 0
        targets=self._verified_field_targets(workflow_id,field,approved.canonical_key,context,state)
        with self.store.transaction() as conn:
            for qid in targets:
                conn.execute("UPDATE application_questions SET status='superseded', updated_at=? WHERE question_id=?",
                             (utc_now(),qid))
        if targets:
            self._event(workflow_id,'application_verified_observations_reconciled',
                        {'question_ids':targets,'context':context,'canonical_key':approved.canonical_key})
        return len(targets)

    def reconcile_verified_history(self, workflow_id: str, context: str, fields: list[BrowserField],
                                   proof: dict[str, dict[str, dict[str, Any]]]) -> int:
        """Retire collapsed generic history needs only when every owned value is proved.

        No flat answer is written for several different records. Exact record
        questions and all human-owned history remain untouched.
        """
        anchors=self.page_anchors(workflow_id)
        anchor=anchors.get(_context_key(context))
        if not anchor or not proof:
            return 0
        labels={'job title':'title','company':'employer','employer':'employer','location':'location',
                'role description':'summary','from':'start_date','to':'end_date',
                'school or university':'institution','degree select one required':'degree',
                'degree':'degree','field of study':'field','i currently work here':'current'}
        counter=lambda value:(re.search(r':(\d+of\d+)$',str(value or '')) or [None,''])[1]
        targets=[]
        for row in self.list_questions(workflow_id):
            semantic=labels.get(normalize_question(row['question']))
            if (not semantic or row['status'] not in {'needs_input','ambiguous','blocked'}
                    or row['canonical_key'] or row['kind'] not in {'unknown','application_question','option_mismatch'}
                    or anchors.get(row.get('page_context'))!=anchor
                    or counter(row.get('page_context'))!=counter(context)
                    or self._human_answer(row['question_id']) is not None):
                continue
            parts=str(row.get('field_signature') or '').split('|')
            name=parts[2] if len(parts)>2 else ''
            owned=[f for f in fields if f.visible and not f.disabled and not f.readonly
                   and f.history_section in {'employment','education'} and f.history_key
                   and f.history_field==semantic]
            if not any(f.control==row['control'] and (f.name or '')==name for f in owned):
                continue
            def matches(field):
                expected=proof.get(field.history_section,{}).get(field.history_key,{}).get(semantic)
                if field.invalid or expected is None:
                    return False
                if semantic=='current':
                    return field.checked is expected
                if semantic in {'start_date','end_date'}:
                    if field.date_component not in {'month','year'} or not isinstance(expected,dict):
                        return False
                    try:
                        return int(field.value)==int(expected[field.date_component])
                    except (ValueError,TypeError,KeyError):
                        return False
                return bool(str(field.value or '').strip()) and normalize_question(str(field.value))==normalize_question(str(expected))
            if all(matches(f) for f in owned):
                targets.append(row['question_id'])
        with self.store.transaction() as conn:
            for qid in targets:
                conn.execute("UPDATE application_questions SET status='superseded', updated_at=? WHERE question_id=?",(utc_now(),qid))
        if targets:
            self._event(workflow_id,'application_history_observations_reconciled',{'question_ids':targets,'context':context})
        return len(targets)

    def reconcile_optional_history_omission(self, workflow_id: str, question: str) -> bool:
        """Retire an obsolete record question after an owned optional blank read.

        The history reconciler calls this only for an observed blank, optional
        Field of Study. A newer explicit empty textbox answer is required;
        another record/workflow, page-bound answer, or human-owned old card
        cannot be retired. No answer or human history is rewritten.
        """
        if not re.fullmatch(r'Workday Education: .+ \[[^\[\]]+\] — Field of Study', question):
            return False
        with self.store.transaction() as conn:
            latest = conn.execute(
                "SELECT a.value_json FROM human_application_answers a "
                "JOIN application_questions q ON q.question_id=a.question_id "
                "WHERE q.workflow_id=? AND q.question=? AND q.status='resolved' "
                "AND q.control='textbox' AND q.required=0 AND COALESCE(q.page_context,'')='' "
                "ORDER BY a.created_at DESC, a.answer_id DESC LIMIT 1", (workflow_id, question),
            ).fetchone()
            if latest is None:
                return False
            try:
                if json.loads(latest['value_json']) != '':
                    return False
            except (ValueError, TypeError):
                return False
            result = conn.execute(
                "UPDATE application_questions SET status='superseded', updated_at=? "
                "WHERE workflow_id=? AND question=? AND control='combobox' "
                "AND kind='option_mismatch' AND status IN ('needs_input','ambiguous') "
                "AND COALESCE(page_context,'')='' AND canonical_key='' "
                "AND NOT EXISTS (SELECT 1 FROM human_application_answers a "
                "WHERE a.question_id=application_questions.question_id)",
                (utc_now(), workflow_id, question),
            )
            return bool(result.rowcount)

    def lever_human_decision(self, workflow_id: str, field: BrowserField, context: str) -> dict[str, Any] | None:
        """Read the newest exact-field human decision and compare its captured form binding."""
        from src.agents.ats_flow.lever import lever_field_binding

        signature = _field_signature(field, "", context)
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT a.answer_id, a.value_json, e.evidence_json FROM application_questions q "
                "JOIN human_application_answers a USING(question_id) "
                "LEFT JOIN question_learning_evidence e USING(question_id) "
                "WHERE q.workflow_id=? AND q.field_signature=? AND q.status='resolved' "
                "ORDER BY a.created_at DESC, a.answer_id DESC LIMIT 1",
                (workflow_id, signature),
            ).fetchone()
        if row is None:
            return None
        evidence = json.loads(row["evidence_json"] or "{}")
        matches = (evidence.get("page_context") == context
                   and lever_field_binding(evidence.get("field") or {}) == lever_field_binding(field.model_dump())
                   and (not field.options or evidence.get("options_complete") and field.options_complete))
        return {"answer_id": row["answer_id"], "value": json.loads(row["value_json"]), "matches": bool(matches)}

    def record_resolution(
        self,
        *,
        workflow_id: str,
        plan_id: str,
        field: BrowserField,
        resolution: QuestionResolution,
        context: str = "",
    ) -> str:
        # S8-B02/B04: a recorded row carries the observed questionnaire context;
        # ids/signatures only include it when it exists (legacy compatible).
        context = _context_key(context)
        question_id = _question_id(workflow_id, field, resolution.question_text, context)
        signature = _field_signature(field, resolution.question_text, context)
        # Pre-8B rows were recorded without a page context. Lookups below
        # probe both shapes so a legacy open card stays actionable, while
        # new contextful rows never collapse across pages.
        legacy_signature = _field_signature(field, resolution.question_text)
        owned_native = context.startswith(("lever:", "icims:"))
        if legacy_signature == signature or owned_native:
            signature_filter = "field_signature = ?"
            signature_params: tuple[str, ...] = (signature,)
        else:
            signature_filter = "field_signature IN (?, ?)"
            signature_params = (signature, legacy_signature)
        if owned_native:
            from src.agents.ats_flow.lever import lever_field_binding

            options_hash = "opt_" + lever_field_binding(field.model_dump())[:16]
        else:
            options_hash = option_set_hash(resolution.options)
        issue = resolution.mismatch or resolution.issue_kind == 'validation_error'
        status = "resolved" if resolution.status is ResolutionStatus.RESOLVED else "needs_input"
        if resolution.status is ResolutionStatus.AMBIGUOUS:
            status = "ambiguous"
        if resolution.status is ResolutionStatus.BLOCKED:
            status = "blocked"
        now = utc_now()
        # A changed option set makes an old human selection obsolete for this
        # *field*, not an excuse to overwrite/delete the original answer.
        with self.store.transaction() as conn:
            # Resolving an answer is not proof of a successful fill. Preserve
            # an existing Workday mismatch until the agent's fresh committed
            # read-back reconciles it (including when IDs/options are stable).
            if status == 'resolved' and resolution.ats == 'workday' and not resolution.sensitive:
                from src.agents.answer_resolver import SENSITIVE_KEYS

                if resolution.canonical_key not in SENSITIVE_KEYS:
                    pending = conn.execute(
                        "SELECT question_id FROM application_questions WHERE workflow_id=? "
                        f"AND {signature_filter} AND kind='option_mismatch' AND status='needs_input' LIMIT 1",
                        (workflow_id, *signature_params),
                    ).fetchone()
                    if pending is not None:
                        return str(pending['question_id'])
            prior_human = conn.execute(
                "SELECT q.question_id, q.canonical_key FROM application_questions q WHERE q.workflow_id = ? "
                f"AND (q.{signature_filter} OR q.question_id = ?) AND q.status = 'resolved' "
                "AND EXISTS (SELECT 1 FROM human_application_answers a WHERE a.question_id = q.question_id) "
                "LIMIT 1",
                (workflow_id, *signature_params, question_id),
            ).fetchone()
            active_issue = conn.execute(
                "SELECT question_id, options_hash, validation_message FROM application_questions "
                f"WHERE workflow_id = ? AND ({signature_filter} OR question_id = ?) "
                "AND status IN ('needs_input', 'ambiguous') AND kind IN ('option_mismatch', 'validation_error') "
                "ORDER BY updated_at DESC LIMIT 1",
                (workflow_id, *signature_params, question_id),
            ).fetchone() if issue else None
            if active_issue is not None:
                if (str(active_issue['options_hash'] or '') == options_hash and
                        str(active_issue['validation_message'] or '') == str(resolution.validation_message or '')):
                    question_id = str(active_issue['question_id'])
                else:
                    question_id = _det_id("aq", workflow_id, signature, options_hash,
                                          normalize_question(resolution.validation_message) if resolution.issue_kind else '')
            if (
                prior_human is not None
                and status != "resolved"
            ):
                if not issue:
                    return str(prior_human['question_id'])
                if active_issue is None:
                    revision = normalize_question(resolution.validation_message) if resolution.issue_kind else ""
                    prior_revision = (str(prior_human["question_id"]),) if owned_native else ()
                    question_id = _det_id("aq", workflow_id, signature, options_hash, revision, *prior_revision)
                if not resolution.canonical_key and str(prior_human['canonical_key'] or '') and not owned_native:
                    resolution = resolution.model_copy(update={'canonical_key': str(prior_human['canonical_key'])})
        with self.store.transaction() as conn:
            if issue and active_issue is not None and str(active_issue['question_id']) != question_id:
                conn.execute(
                    "UPDATE application_questions SET status = 'superseded', updated_at = ? "
                    "WHERE question_id = ? AND status IN ('needs_input', 'ambiguous')",
                    (now, str(active_issue['question_id'])),
                )
            if issue and (resolution.options_complete or resolution.issue_kind == 'validation_error'):
                conn.execute(
                    "UPDATE application_questions SET status = 'superseded', updated_at = ? "
                    "WHERE workflow_id = ? AND question_id <> ? AND status = 'resolved' "
                    "AND EXISTS (SELECT 1 FROM human_application_answers a "
                    "WHERE a.question_id = application_questions.question_id) "
                    f"AND ({signature_filter} OR question_id = ?)",
                    (now, workflow_id, question_id, *signature_params,
                     _question_id(workflow_id, field, resolution.question_text, context)),
                )
            conn.execute(
                """
                INSERT INTO application_questions
                (question_id, plan_id, workflow_id, question, kind, status, created_at,
                  browser_field_id, canonical_key, resolution_status, answer_source,
                 answer_value_json, required, control, options_json, resolved_at, updated_at,
                 expected_answer_json, expected_source, mismatch_reason, validation_message,
                 options_hash, options_complete, field_signature, ats, page_path, page_context)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(question_id) DO UPDATE SET
                    plan_id = excluded.plan_id,
                    status = excluded.status,
                    kind = excluded.kind,
                    browser_field_id = excluded.browser_field_id,
                    canonical_key = excluded.canonical_key,
                    resolution_status = excluded.resolution_status,
                    answer_source = excluded.answer_source,
                    answer_value_json = excluded.answer_value_json,
                    required = excluded.required,
                    control = excluded.control,
                    options_json = excluded.options_json,
                    resolved_at = excluded.resolved_at,
                    updated_at = excluded.updated_at,
                    expected_answer_json = excluded.expected_answer_json,
                    expected_source = excluded.expected_source,
                    mismatch_reason = excluded.mismatch_reason,
                    validation_message = excluded.validation_message,
                    options_hash = excluded.options_hash,
                    options_complete = excluded.options_complete,
                    field_signature = excluded.field_signature,
                    ats = excluded.ats,
                    page_path = excluded.page_path,
                    page_context = excluded.page_context
                """,
                (
                    question_id,
                    plan_id,
                    workflow_id,
                    resolution.question_text,
                    resolution.issue_kind or ('option_mismatch' if resolution.mismatch else (resolution.canonical_key or 'unknown')),
                    status,
                    now,
                    field.field_id,
                    resolution.canonical_key,
                    resolution.status.value,
                    resolution.source,
                    _safe_answer_json(resolution),
                    int(field.required),
                    field.control,
                    json.dumps(resolution.options, ensure_ascii=False, sort_keys=True),
                    now if resolution.status is ResolutionStatus.RESOLVED else "",
                    now,
                    json.dumps(resolution.expected_answer, ensure_ascii=False) if issue and resolution.expected_answer is not None else '',
                    resolution.expected_source if issue else '',
                    resolution.issue_kind or ('option_mismatch' if resolution.mismatch else ''),
                    resolution.validation_message,
                    options_hash,
                    int(bool(resolution.options_complete)),
                    signature,
                    resolution.ats,
                    resolution.page_path,
                    context,
                ),
            )
            if status in {"needs_input", "ambiguous"}:
                conn.execute(
                    "UPDATE application_cases SET status = ?, updated_at = ? WHERE workflow_id = ?",
                    (WorkflowStatus.NEEDS_INPUT.value, now, workflow_id),
                )
            from src.workflow.answer_learning import capture_evidence
            from src.workflow.question_authority import AtomicStore
            captured = conn.execute('SELECT * FROM application_questions WHERE question_id=?',(question_id,)).fetchone()
            if captured is not None:
                capture_evidence(AtomicStore(self.store,conn),dict(captured),field,resolution)
        # G3: options drift invalidates the advisory suggestion — a stale
        # proposal must never render against a different option set. A cached
        # abstention is re-armable, so its outcome is "stale" too.
        try:
            if issue:
                final_row = self.get_question(question_id)
                if final_row is not None and str(final_row.get("suggestion_options_hash") or "") != options_hash:
                    self.clear_suggestion(question_id)
        except Exception:  # noqa: BLE001 - invalidation must never break recording
            pass
        self._event(workflow_id, "application_question_resolved" if status == "resolved" else "application_question_needs_input", {
            "question_id": question_id,
            "canonical_key": resolution.canonical_key,
            "status": status,
            "required": bool(field.required),
        })
        return question_id

    def list_questions(self, workflow_id: str, *, status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM application_questions WHERE workflow_id = ?"
        params: list[Any] = [workflow_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY created_at, question_id"
        with self.store._read() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def archive_unanswered_optional(self, workflow_id: str) -> int:
        """Retire optional cards after a valid review; preserve every answer.

        A reopened optional row with a durable human answer is restored to
        RESOLVED; only genuinely unanswered optional rows are skipped.
        """
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE application_questions SET status = 'resolved', resolution_status = 'RESOLVED', "
                "answer_source = 'user_response', answer_value_json = ("
                "SELECT a.value_json FROM human_application_answers a "
                "WHERE a.question_id = application_questions.question_id), "
                "resolved_at = ?, updated_at = ? "
                "WHERE workflow_id = ? AND required = 0 AND status IN ('needs_input', 'ambiguous') "
                "AND EXISTS (SELECT 1 FROM human_application_answers a "
                "WHERE a.question_id = application_questions.question_id)",
                (now, now, workflow_id),
            )
            cursor = conn.execute(
                "UPDATE application_questions SET status = 'skipped_optional', "
                "resolution_status = 'SKIPPED_OPTIONAL', updated_at = ? "
                "WHERE workflow_id = ? AND required = 0 AND status IN ('needs_input', 'ambiguous')",
                (now, workflow_id),
            )
        if cursor.rowcount:
            self._event(workflow_id, "application_optional_questions_skipped", {"count": cursor.rowcount})
        return cursor.rowcount

    def archive_spurious_popup_cards(self, workflow_id: str) -> int:
        """Retire legacy popup chrome misread as optional radio/listbox fields."""
        now = utc_now()
        with self.store.transaction() as conn:
            cursor = conn.execute(
                "UPDATE application_questions SET status = 'skipped_optional', "
                "resolution_status = 'SKIPPED_OPTIONAL', updated_at = ? "
                "WHERE workflow_id = ? AND required = 0 AND control IN ('radio', 'listbox') "
                "AND status IN ('needs_input', 'ambiguous') "
                "AND (question GLOB 'f[0-9]*' OR lower(question) IN ('items selected', 'options expanded')) "
                "AND NOT EXISTS (SELECT 1 FROM human_application_answers a "
                "WHERE a.question_id = application_questions.question_id)",
                (now, workflow_id),
            )
        if cursor.rowcount:
            self._event(workflow_id, 'application_popup_cards_skipped', {'count': cursor.rowcount})
        return cursor.rowcount

    def supersede_hidden_conditional_needs(
        self,
        workflow_id: str,
        page_context: str,
        hidden: set[tuple[str, str]],
    ) -> int:
        """Retire open needs for conditional children hidden by a parent answer.

        S8-C05: a required conditional field that the current parent answers
        hide is no longer actionable, so it must not block Review — but its
        row stays in history (``superseded``, never deleted). Only open
        needs/ambiguous rows in the given page context whose normalized
        (question, control) matches a hidden conditional child are touched;
        genuinely unanswered visible questions are unaffected.
        """
        context = _context_key(page_context)
        if not workflow_id or not context or not hidden:
            return 0
        pairs = {( " ".join(str(text or "").lower().split()), str(control or "")) for text, control in hidden}
        now = utc_now()
        with self.store.transaction() as conn:
            rows = conn.execute(
                "SELECT question_id, question, control FROM application_questions "
                "WHERE workflow_id = ? AND page_context = ? AND status IN ('needs_input', 'ambiguous')",
                (workflow_id, context),
            ).fetchall()
            targets = [
                str(row["question_id"])
                for row in rows
                if (" ".join(str(row["question"] or "").lower().split()), str(row["control"] or "")) in pairs
            ]
            for qid in targets:
                conn.execute(
                    "UPDATE application_questions SET status = 'superseded', updated_at = ? "
                    "WHERE question_id = ? AND status IN ('needs_input', 'ambiguous')",
                    (now, qid),
                )
        if targets:
            self._event(workflow_id, "application_hidden_needs_superseded", {"count": len(targets)})
        return len(targets)

    def get_question(self, question_id: str) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM application_questions WHERE question_id = ?", (question_id,)).fetchone()
        return dict(row) if row else None

    def attach_suggestion(self, question_id: str, payload: dict[str, Any]) -> None:
        """G3: attach the advisory model suggestion to a needs-input row.

        The suggestion is card metadata ONLY: it never changes status, never
        becomes an answer value, and sensitive questions refuse it outright.
        """
        row = self.get_question(question_id)
        if row is None:
            raise ApplicationQuestionError(f"unknown question: {question_id}")
        if not isinstance(payload, dict):
            raise ApplicationQuestionError("suggestion payload must be an object")
        from src.agents.llm_resolve import is_sensitive_label

        # The card never projects a suggestion for a sensitive question,
        # whatever a buggy caller attaches — the model never saw this field.
        if is_sensitive_label(str(row.get("question") or "")):
            raise ApplicationQuestionError("sensitive questions never carry a model suggestion")
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE application_questions SET suggestion_json = ?, suggestion_options_hash = ?, "
                "suggestion_outcome = '', updated_at = ? WHERE question_id = ?",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), str(payload.get("options_hash") or ""), now, question_id),
            )
        self._event(str(row.get("workflow_id") or ""), "application_suggestion_proposed", {
            "question_id": question_id, "provider": str(payload.get("provider") or ""),
        })

    def clear_suggestion(self, question_id: str) -> None:
        """Drop the advisory suggestion (options drift, reject, invalidation)."""
        row = self.get_question(question_id)
        if row is None:
            return
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE application_questions SET suggestion_json = '', suggestion_options_hash = '', "
                "updated_at = ? WHERE question_id = ?",
                (now, question_id),
            )

    def mark_suggestion_outcome(self, question_id: str, outcome: str) -> None:
        """Analytics only: confirmed | rejected — never resolves the question."""
        if outcome not in {"confirmed", "rejected"}:
            raise ApplicationQuestionError("suggestion outcome must be confirmed or rejected")
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE application_questions SET suggestion_outcome = ?, updated_at = ? WHERE question_id = ?",
                (str(outcome), now, question_id),
            )

    def resolve_question(
        self,
        question_id: str,
        answer: Any,
        *,
        workflow_id: str = "",
        actor_id: str = "user",
        save_for_future_use: bool | None = None,
        canonical_key: str = "",
        expected_options_hash: str = "",
        profile: CandidateProfile | None = None,
        reuse_scope: dict[str, Any] | None = None,
        approved_aliases: list[str] | None = None,
    ) -> dict[str, Any]:
        row = self.get_question(question_id)
        if row is None:
            raise ApplicationQuestionError(f"unknown question: {question_id}")
        if workflow_id and row["workflow_id"] != workflow_id:
            raise ApplicationQuestionError("question belongs to a different workflow")
        if row['status'] == 'superseded':
            raise ApplicationQuestionError('the available options changed or question was superseded; reload before saving')
        if row["status"] == "resolved":
            existing = self._human_answer(question_id)
            if existing is not None:
                existing_value = json.loads(existing["value_json"] or '""')
                if existing_value == answer:
                    return {"status": "duplicate", "question_id": question_id}
            raise ApplicationQuestionError("question is already resolved")
        if int(row.get("required") or 0) and (answer is None or isinstance(answer, str) and not answer.strip() or isinstance(answer, list) and not answer):
            raise ApplicationQuestionError("an answer is required")
        if isinstance(answer, dict):
            raise ApplicationQuestionError("select a concrete answer, not an object")
        options = json.loads(row["options_json"] or "[]")
        if expected_options_hash and expected_options_hash != str(row.get('options_hash') or ''):
            raise ApplicationQuestionError('the available options changed; reload this question before saving')
        if row.get('kind') == 'option_mismatch' and row.get('control') in {
            'combobox', 'select', 'listbox', 'radio', 'multiselect',
        } and not options:
            raise ApplicationQuestionError('no verified options captured; refresh this question or use the headed browser')
        if row.get('kind') == 'option_mismatch' and row.get('control') in {
            'combobox', 'select', 'listbox', 'radio', 'multiselect',
        } and not int(row.get('options_complete') or 0):
            raise ApplicationQuestionError('available options are incomplete; refresh this question before saving')
        if isinstance(answer, list) and row.get("control") not in {"multiselect", "listbox", "checkbox"}:
            raise ApplicationQuestionError("this question requires a single answer")
        values = answer if isinstance(answer, list) else [answer]
        if any(isinstance(value, (dict, list)) for value in values):
            raise ApplicationQuestionError("select concrete answers, not objects")
        if isinstance(answer,list) and len({json.dumps(v,sort_keys=True) for v in answer})!=len(answer):
            raise ApplicationQuestionError('select each offered choice only once')
        if options and any(str(value).strip().lower() not in {str(opt).strip().lower() for opt in options} for value in values):
            raise ApplicationQuestionError("answer is not an allowed option")
        from src.workflow.question_authority import normalise
        try:
            answer = normalise(str(row.get('control') or 'textbox'), answer, options, legacy=True)
        except ValueError as exc:
            raise ApplicationQuestionError(str(exc)) from exc
        key = canonical_key or row["canonical_key"] or ""
        if canonical_key and canonical_key not in CANONICAL_CATEGORIES:
            raise ApplicationQuestionError(f"unknown canonical key: {canonical_key}")
        if save_for_future_use is not None and not isinstance(save_for_future_use, bool):
            raise ApplicationQuestionError('save_for_future_use must be a boolean or omitted')
        if reuse_scope is not None and not isinstance(reuse_scope, dict):
            raise ApplicationQuestionError('reuse_scope must be an object')
        if approved_aliases is not None and (not isinstance(approved_aliases, list)
                or any(not isinstance(alias, str) or not alias.strip() for alias in approved_aliases)):
            raise ApplicationQuestionError('approved aliases must be concrete strings')
        from src.workflow.answer_learning import reuse_decision
        requested_reuse = save_for_future_use
        save_for_future_use = reuse_decision(self.store, row, key, save_for_future_use,
                                             str(getattr(profile, 'profile_id', '') or ''))
        # Reuse remains server-enforced. Demographic answers require the
        # operator's explicit unchecked-by-default opt-in; seeds are refused.
        if save_for_future_use and not reusable_answer_policy(key)["allow_save"]:
            save_for_future_use = False
        now = utc_now()
        answer_id = _det_id("hans", question_id, json.dumps(answer, sort_keys=True, default=str))
        with self.store.transaction() as conn:
            from src.workflow.question_authority import revision
            locked = conn.execute('SELECT * FROM application_questions WHERE question_id=?', (question_id,)).fetchone()
            if locked is None or revision(dict(locked)) != revision(row):
                raise ApplicationQuestionError('question changed concurrently; reload before saving')
            conn.execute(
                """
                INSERT OR IGNORE INTO human_application_answers
                (answer_id, question_id, workflow_id, value_json, actor_id, save_for_future, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (answer_id, question_id, row["workflow_id"], json.dumps(answer, ensure_ascii=False, sort_keys=True), actor_id, int(save_for_future_use), now),
            )
            conn.execute(
                """
                UPDATE application_questions
                SET status = 'resolved', resolution_status = 'RESOLVED', answer_source = 'user_response',
                    answer_value_json = ?, canonical_key = ?, resolved_at = ?, updated_at = ?
                WHERE question_id = ? AND status <> 'resolved'
                """,
                (json.dumps(answer, ensure_ascii=False, sort_keys=True), key, now, now, question_id),
            )
            # A saved/corrected answer changes final-plan dependencies only.
            conn.execute("UPDATE approvals SET status='SUPERSEDED',updated_at=? WHERE workflow_id=? AND approval_type='APPLICATION_SUBMIT' AND status IN ('PENDING','HELD','APPROVED')",(now,row['workflow_id']))
            conn.execute("UPDATE execution_grants SET revoked_at=?,revoked_reason='application answer changed' WHERE workflow_id=? AND used_at='' AND revoked_at='' AND approval_id IN (SELECT approval_id FROM approvals WHERE workflow_id=? AND approval_type='APPLICATION_SUBMIT' AND status='SUPERSEDED')",(now,row['workflow_id'],row['workflow_id']))
            if row.get('field_signature'):
                # A new explicit human correction replaces the active cards
                # for THIS workflow/field, not the append-only answer history.
                # Otherwise both the stale Job Board and corrected LinkedIn
                # can be replayed or frozen into the same review plan.
                conn.execute(
                    "UPDATE application_questions SET status='superseded', updated_at=? "
                    "WHERE workflow_id=? AND field_signature=? AND question_id<>? "
                    "AND status IN ('resolved', 'needs_input', 'ambiguous')",
                    (now, row['workflow_id'], row['field_signature'], question_id),
                )
        if key:
            save_question_mapping(self.store, row["question"], key, confidence=1.0, user_confirmed=True, source="user")
        reuse_status = 'policy_blocked' if requested_reuse is True and not save_for_future_use else 'not_requested'
        if save_for_future_use:
            try:
                from src.workflow.answer_learning import learn_answer
                reuse_status = learn_answer(self.store, row, self._human_answer(question_id), key=key,
                    profile_id=str(getattr(profile, 'profile_id', '') or ''),
                    reuse_scope=reuse_scope, aliases=approved_aliases)
            except ValueError:
                reuse_status = 'invalid_reuse_scope'
            if reuse_status != 'saved':
                with self.store.transaction() as conn:
                    conn.execute('UPDATE human_application_answers SET save_for_future=0 WHERE answer_id=?', (answer_id,))
        if reuse_status == 'saved' and key and profile is not None:
            save_answer_metadata(self.store,profile.profile_id,
                AnswerMetadata(canonical_key=key,source='user_response',source_reference=question_id,
                               user_approved=True,safe_for_auto_use=True))
        self._event(row["workflow_id"], "application_question_user_answered", {"question_id": question_id, "canonical_key": key})
        result = {"status": "resolved", "question_id": question_id, "answer_id": answer_id, 'reuse_status': reuse_status}
        if reuse_status=='saved' and key.startswith('years_'):
            from src.workflow.answer_learning import experience_reuse_provenance
            result['reuse_provenance']=experience_reuse_provenance(self.store,answer_id)
        return result

    def mark_saved_for_future(self, question_id: str, *, actor_id: str = "user", profile: CandidateProfile | None = None,
                              reuse_scope: dict[str, Any] | None = None,
                              approved_aliases: list[str] | None = None) -> dict[str, Any]:
        """Explicitly promote an already-answered question's answer for reuse.

        This never happens automatically: only a deliberate user action marks the
        durable human answer as reusable. When a profile is supplied, an approved
        ``AnswerMetadata`` row is recorded so the resolver can reuse it, and the
        answer lands in the durable answer vault (same as the web UI's
        resolve-time save) — except for demographic keys, which are refused.
        """
        row = self.get_question(question_id)
        if row is None:
            raise ApplicationQuestionError(f"unknown question: {question_id}")
        if row['status'] != 'resolved':
            raise ApplicationQuestionError('only the current resolved question can be promoted')
        human = self._human_answer(question_id)
        if human is None:
            raise ApplicationQuestionError("question has no human answer to save")
        answer = json.loads(human["value_json"] or '""')
        key = str(row.get("canonical_key") or "")
        policy = reusable_answer_policy(key)
        if not policy["allow_save"]:
            # Demographic answers are never promoted to durable reuse — the
            # refusal is user-visible (Telegram echoes it) rather than a
            # silent no-op that would falsely claim "Saved for future".
            raise ApplicationQuestionError(str(policy["note"] or "demographic answers are never saved for future use"))
        from src.workflow.answer_learning import reuse_decision, learn_answer
        profile_id = str(getattr(profile, 'profile_id', '') or '')
        if not reuse_decision(self.store,row,key,True,profile_id):
            raise ApplicationQuestionError('reuse is disabled by the category policy')
        try:
            reuse_status = learn_answer(self.store,row,human,key=key,profile_id=profile_id,
                                         reuse_scope=reuse_scope,aliases=approved_aliases)
        except ValueError as exc:
            raise ApplicationQuestionError(str(exc)) from exc
        now = utc_now()
        with self.store.transaction() as conn:
            conn.execute(
                "UPDATE human_application_answers SET save_for_future = ? WHERE answer_id = ?",
                (int(reuse_status=='saved'),human["answer_id"]),
            )
        if reuse_status == 'saved' and key and profile is not None:
            save_answer_metadata(
                self.store,
                profile.profile_id,
                AnswerMetadata(
                    canonical_key=key,
                    source="user_response",
                    source_reference=question_id,
                    user_approved=True,
                    safe_for_auto_use=True,
                    updated_at=now,
                ),
            )
        self._event(row["workflow_id"], "application_question_saved_for_future" if reuse_status=='saved' else 'application_question_reuse_not_saved',
                    {"question_id": question_id, "canonical_key": key, 'reuse_status':reuse_status})
        # The answer value is NOT echoed back: callers already hold it, and
        # responses/logs must avoid sensitive application answers.
        result={"status": "saved_for_future" if reuse_status == 'saved' else 'workflow_only',
                "question_id": question_id, "canonical_key": key, 'reuse_status': reuse_status}
        if reuse_status=='saved' and key.startswith('years_'):
            from src.workflow.answer_learning import experience_reuse_provenance
            result['reuse_provenance']=experience_reuse_provenance(self.store,human['answer_id'])
        return result

    def set_reuse_policy(self, canonical_key: str, *, country_code: str, mode: str,
                         sensitive_authorized: bool = False, profile_id: str = '',
                         purpose: str = '', actor_id: str = 'user') -> dict[str, Any]:
        """Explicit category-level permission; it approves reuse, not an answer."""
        from src.agents.answer_resolver import SENSITIVE_KEYS
        if canonical_key not in CANONICAL_CATEGORIES or mode not in {'allow', 'ask', 'never'}:
            raise ApplicationQuestionError('unknown category or reuse mode')
        country = str(country_code).strip().upper()
        if not re.fullmatch(r'[A-Z]{2}', country):
            raise ApplicationQuestionError('a concrete country is required')
        if mode == 'allow' and canonical_key in SENSITIVE_KEYS and sensitive_authorized is not True:
            raise ApplicationQuestionError('sensitive reuse requires explicit category authorization')
        if CANONICAL_CATEGORIES[canonical_key][0] == 'consent' and not purpose:
            raise ApplicationQuestionError('consent policy requires an exact purpose')
        with self.store.transaction() as conn:
            conn.execute('INSERT INTO answer_reuse_policies VALUES (?,?,?,?,?,?,?,?) '
                'ON CONFLICT(canonical_key,profile_id,country_code,purpose) DO UPDATE SET '
                'mode=excluded.mode,sensitive_authorized=excluded.sensitive_authorized,actor_id=excluded.actor_id,updated_at=excluded.updated_at',
                (canonical_key,profile_id,country,purpose,mode,int(sensitive_authorized),actor_id,utc_now()))
        return {'status': 'saved', 'canonical_key': canonical_key, 'country_code': country, 'mode': mode}

    def correct_question(self, question_id: str, answer: Any, **kwargs: Any) -> dict[str, Any]:
        """New question revision; old human evidence remains append-only."""
        from src.workflow.answer_learning import evidence_for
        row = self.get_question(question_id)
        if row is None:
            raise ApplicationQuestionError('unknown question')
        if row['status'] == 'superseded':
            raise ApplicationQuestionError('question was superseded; use the current question revision')
        if kwargs.get('workflow_id') and kwargs['workflow_id'] != row['workflow_id']:
            raise ApplicationQuestionError('question belongs to a different workflow')
        evidence = evidence_for(self.store, question_id).get('field', {})
        preserved={key:value for key,value in evidence.items() if key in BrowserField.model_fields and key!='value'}
        preserved.update(field_id=row['browser_field_id'],label=row['question'],control=row['control'],required=bool(row['required']),frame=evidence.get('frame') or 'main')
        field = BrowserField.model_validate(preserved)
        replacement = self.record_resolution(workflow_id=row['workflow_id'], plan_id=row['plan_id'],
            field=field, context=row.get('page_context', ''),
            resolution=QuestionResolution(status=ResolutionStatus.NEEDS_INPUT, question_text=row['question'],
                canonical_key=row['canonical_key'], options=json.loads(row['options_json'] or '[]'),
                options_complete=bool(row['options_complete']), mismatch=True, issue_kind='validation_error',
                validation_message='Explicit human correction ' + utc_now()))
        return self.resolve_question(replacement, answer, **kwargs)

    def _native_observation(self, row: dict[str, Any], bridge: Any, context: str,
                            _option_evidence: dict[str, Any] | None = None) -> tuple[Any, dict[str, Any]]:
        from src.workflow.answer_learning import evidence_for, digest
        from src.agents.answer_resolver import normalize_question
        from urllib.parse import urlsplit, unquote
        stored_evidence = evidence_for(self.store, row['question_id'])
        original = stored_evidence.get('field', {})
        state = bridge.page_state()
        if not context or urlsplit(state.url).scheme != 'https' or context != str(row.get('page_context') or ''):
            raise ApplicationQuestionError('native observation lost its application/page scope')
        expected,actual = urlsplit(stored_evidence.get('source_url') or ''),urlsplit(state.url)
        if (expected.scheme != 'https' or actual.netloc.casefold() != expected.netloc.casefold()
                or actual.username is not None or expected.username is not None):
            raise ApplicationQuestionError('native observation left the recorded application origin')
        from src.workflow.workday_duplicate import requisition_id
        target_req = requisition_id(stored_evidence['source_url'])
        if target_req:
            site = lambda path: path.split('/job/',1)[0].rstrip('/').split('/')[-1].casefold()
            owns_posting = requisition_id(state.url) == target_req and site(expected.path)==site(actual.path)
        else:
            base = unquote(expected.path).rstrip('/').casefold()
            here = unquote(actual.path).rstrip('/').casefold()
            owns_posting = here == base or here.startswith(base + '/')
        if not owns_posting:
            raise ApplicationQuestionError('native observation left the recorded application posting')
        anchors = self.page_anchors(row['workflow_id'])
        if context:
            headings = list(state.active_headings or state.headings)
            marker = ''
            for heading in headings:
                match = re.search(r'\b(\d{1,2})\s+of\s+(\d{1,2})\b',heading)
                if match:
                    marker = match.group(1)+'of'+match.group(2)
                    break
            if not headings or anchors.get(context) != page_anchor_key(state.url,marker,headings[0]):
                raise ApplicationQuestionError('native observation does not prove the recorded questionnaire page')
        observed = bridge.list_fields()
        if any(f.visible and not f.disabled and f.input_type=='password' for f in observed):
            raise ApplicationQuestionError('authentication controls are not applicant-answer capture candidates')
        from src.agents.application_browser import FILLABLE_CONTROLS
        current_keys = {(normalize_question(f.group_label or f.label),f.control,f.name or '') for f in observed
            if f.visible and not f.disabled and not f.readonly and f.control in FILLABLE_CONTROLS and f.control!='file_upload'}
        recorded = {}
        for question in self.list_questions(row['workflow_id']):
            ctx = question.get('page_context') or ''
            if not ctx or question['status']=='superseded' or anchors.get(ctx)!=anchors.get(context):
                continue
            signature = str(question.get('field_signature') or '').split('|')
            recorded.setdefault(ctx,set()).add((normalize_question(question['question']),question['control'],signature[2] if len(signature)>2 else ''))
        candidates = [ctx for ctx,keys in recorded.items() if current_keys and current_keys<=keys]
        if candidates != [context]:
            raise ApplicationQuestionError('native field inventory does not uniquely prove the recorded page context')
        fields = [f for f in observed if f.visible and not f.disabled and not f.readonly
                  and f.control == row['control'] and f.frame == (original.get('frame') or 'main')]
        name = original.get('name')
        if name:
            fields = [f for f in fields if f.name == name]
        else:
            fields = [f for f in fields if normalize_question(f.group_label or f.label) == normalize_question(row['question'])]
        if not fields or any(f.invalid or f.input_type == 'password' or f.control == 'file_upload' for f in fields):
            raise ApplicationQuestionError('native field ownership/readback is unavailable')
        if any(f.group_label and normalize_question(f.group_label) != normalize_question(row['question']) for f in fields):
            raise ApplicationQuestionError('native question ownership changed')
        if any(not f.group_label and normalize_question(f.label) != normalize_question(row['question']) for f in fields):
            raise ApplicationQuestionError('native control no longer proves the recorded question label')
        offered = [o.label or o.value for o in fields[0].options if not o.disabled]
        if row['control']=='radio' or (fields[0].control=='checkbox' and fields[0].multiple):
            if len(fields)!=len({normalize_question(f.label) for f in fields}):
                raise ApplicationQuestionError('native option ownership is ambiguous across repeated labels')
        complete = all(f.options_complete for f in fields)
        if _option_evidence is not None:
            current = {'name':fields[0].name,'frame':fields[0].frame,'control':fields[0].control,'value':fields[0].value}
            if len(fields)!=1 or current != _option_evidence['owner']:
                raise ApplicationQuestionError('native option observation changed its selected value or owner')
            offered = _option_evidence['options']
            complete = True
        elif row['control']=='combobox' and (not offered or not complete) and len(fields)==1:
            probe = getattr(bridge,'field_options_snapshot',None)
            if callable(probe):
                snapshot = probe(fields[0].field_id)
                if snapshot.get('complete') is not True or snapshot.get('diag',{}).get('popup_dismissal_unverified'):
                    raise ApplicationQuestionError('native options are incomplete or popup ownership is unverified')
                owner = {'name':fields[0].name,'frame':fields[0].frame,'control':fields[0].control,'value':fields[0].value}
                return self._native_observation(row,bridge,context,
                    _option_evidence={'owner':owner,'options':snapshot.get('options') or []})
        if row['control'] in {'select','combobox','radio','multiselect','listbox'} or fields[0].multiple:
            if not complete or not offered:
                raise ApplicationQuestionError('native options are incomplete; refresh options')
            if len(offered)!=len({str(o).strip().casefold() for o in offered}):
                raise ApplicationQuestionError('native options have ambiguous duplicate labels')
            if option_set_hash(offered) != row['options_hash']:
                raise ApplicationQuestionError('native options changed; refresh the question')
        if row['control'] == 'radio':
            selected = [f for f in fields if f.checked]
            if len(selected) != 1:
                raise ApplicationQuestionError('native radio choice is unverified')
            value = selected[0].label
        elif fields[0].control in {'multiselect','listbox'} and fields[0].multiple:
            value = [o.label or o.value for o in fields[0].options if o.selected and not o.disabled]
        elif fields[0].control == 'checkbox' and fields[0].multiple:
            value = [f.label for f in fields if f.checked]
        elif (row['control']=='textbox' and len(fields)==3
                and {normalize_question(f.label) for f in fields}=={'month','day','year'}):
            from datetime import date
            components={normalize_question(f.label):str(f.value or '').strip() for f in fields}
            try:
                if (not re.fullmatch(r'\d{4}',components['year'])
                        or not all(re.fullmatch(r'\d{1,2}',components[k]) for k in ('month','day'))):
                    raise ValueError('incomplete date components')
                value=date(int(components['year']),int(components['month']),int(components['day'])).isoformat()
            except ValueError as exc:
                raise ApplicationQuestionError('native date needs complete valid calendar components') from exc
        elif len(fields) != 1:
            raise ApplicationQuestionError('native field ownership is ambiguous')
        else:
            value = fields[0].checked if row['control'] in {'checkbox','toggle'} else fields[0].value
        if row['control']=='select' and fields[0].options:
            exact=[o.label or o.value for o in fields[0].options if not o.disabled and o.value==value]
            if len(exact)==1:
                value=exact[0]
        if row['required'] and value in (None, '', []):
            raise ApplicationQuestionError('native answer is missing')
        if isinstance(value,str) and re.fullmatch(r'(select one|choose|choose an option)',value.strip(),re.I):
            raise ApplicationQuestionError('native answer is a placeholder, not a decision')
        values = value if isinstance(value, list) else [value]
        if offered and any(v not in offered for v in values):
            raise ApplicationQuestionError('native answer is not an offered option')
        info = bridge.session_info()
        if not info.get('session_id'):
            raise ApplicationQuestionError('native observation needs a session identity')
        from src.agents.application_browser import is_verification_field
        if any(is_verification_field(f) for f in fields):
            raise ApplicationQuestionError('verification controls are not applicant-answer capture candidates')
        human = self._human_answer(row['question_id'])
        return value, {'url': state.url, 'headings': list(state.active_headings or state.headings),
            'frame': fields[0].frame, 'name': fields[0].name or '', 'control': row['control'],
            'question': normalize_question(fields[0].group_label or fields[0].label),
            'section': fields[0].section or '', 'required':fields[0].required,'multiple':fields[0].multiple,
            'members':[list(member) for member in sorted((normalize_question(f.label),f.frame,f.name or '') for f in fields)],
            'page_context': context, 'options_hash': option_set_hash(offered),
            'session_id': info['session_id'], 'human_answer_id':human['answer_id'] if human else '',
            'constraints_hash': digest(stored_evidence.get('constraints',{}))}

    def capture_native_candidate(self, question_id: str, bridge: Any, *, context: str = '',
                                 operator_confirmed_input: bool = False, actor_id: str = 'user') -> dict[str, Any]:
        from src.workflow.answer_learning import packed
        import uuid
        row = self.get_question(question_id)
        if row is None:
            raise ApplicationQuestionError('unknown question')
        value, evidence = self._native_observation(row, bridge, context)
        candidate_id = 'native_' + uuid.uuid4().hex
        with self.store.transaction() as conn:
            conn.execute('INSERT INTO native_answer_candidates VALUES (?,?,?,?,?,?,?,?,?)',
                (candidate_id,question_id,row['workflow_id'],packed(value),packed(evidence),
                 int(operator_confirmed_input is True),actor_id,'candidate',utc_now()))
        return {'candidate_id': candidate_id, 'status': 'candidate', 'question_id': question_id}

    def approve_native_candidate(self, candidate_id: str, bridge: Any, *, operator_confirmed_input: bool,
                                 saved_readback: bool, actor_id: str = 'user', **kwargs: Any) -> dict[str, Any]:
        with self.store.transaction() as conn:
            found = conn.execute('SELECT * FROM native_answer_candidates WHERE candidate_id=?', (candidate_id,)).fetchone()
        if found is None or found['status'] != 'candidate':
            raise ApplicationQuestionError('unknown or already consumed native candidate')
        if operator_confirmed_input is not True or saved_readback is not True:
            raise ApplicationQuestionError('native approval needs confirmed operator authorship and saved readback')
        candidate = dict(found)
        row = self.get_question(candidate['question_id'])
        if row is None or row['status'] == 'superseded':
            raise ApplicationQuestionError('native candidate question was superseded')
        before = json.loads(candidate['evidence_json'])
        value, after = self._native_observation(row, bridge, before['page_context'])
        if before['session_id'] == after['session_id']:
            raise ApplicationQuestionError('native saved readback requires a fresh reopened session')
        if ({k:v for k,v in before.items() if k!='session_id'} != {k:v for k,v in after.items() if k!='session_id'}
                or value != json.loads(candidate['value_json'])):
            raise ApplicationQuestionError('native saved readback changed value, ownership, options or scope')
        if kwargs.get('workflow_id') and kwargs['workflow_id'] != row['workflow_id']:
            raise ApplicationQuestionError('native candidate belongs to another workflow')
        kwargs['workflow_id'] = row['workflow_id']
        resolver = self.correct_question if row['status'] == 'resolved' and self._human_answer(row['question_id']) is not None else self.resolve_question
        result = resolver(row['question_id'], value, actor_id=actor_id, **kwargs)
        from src.workflow.answer_learning import packed
        approved_evidence = {**before,'capture_authorship_confirmed':bool(candidate['authorship_confirmed']),
            'approval':{'actor_id':actor_id,'operator_confirmed_input':True,'saved_readback':True,
                        'verified_at':utc_now(),'readback':after}}
        with self.store.transaction() as conn:
            conn.execute("UPDATE native_answer_candidates SET status='approved',authorship_confirmed=1,evidence_json=? WHERE candidate_id=?",
                         (packed(approved_evidence),candidate_id))
        self._event(row['workflow_id'],'native_answer_approved',{'candidate_id':candidate_id,'question_id':result['question_id']})
        return result

    def _human_answer(self, question_id: str) -> dict[str, Any] | None:
        with self.store.transaction() as conn:
            row = conn.execute(
                "SELECT * FROM human_application_answers WHERE question_id = ? "
                "ORDER BY created_at DESC, answer_id DESC LIMIT 1", (question_id,),
            ).fetchone()
        return dict(row) if row else None

    def _event(self, workflow_id: str, event_type: str, payload: dict[str, Any]) -> None:
        try:
            self.store.record_workflow_events(workflow_id, [{"event_type": event_type, **payload}])
        except Exception:  # noqa: BLE001 - audit must not break service flow
            pass


def answer_from_row(row: dict[str, Any]) -> Any:
    raw = row.get("answer_value_json") or ""
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


__all__ = ["ApplicationQuestionError", "ApplicationQuestionService", "answer_from_row"]
