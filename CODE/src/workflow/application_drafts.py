"""Private, durable drafts for application questions (S4.1).

A draft is an unsubmitted, in-progress value the operator is typing. It is
stored server-side, bound to one question and the option set it was typed
against, and it NEVER:

- writes ``human_application_answers`` or resolves the question;
- authorizes reuse, marks a portal fill verified, or enqueues preparation;
- lives in browser storage.

A draft whose options changed is returned flagged ``stale`` and is never
applied as an answer.
"""

from __future__ import annotations

import json
from typing import Any

from src.workflow.domain import utc_now

#: Control types that may carry a draft. Matches the typed-control contract.
TYPED_CONTROLS = {"textbox", "textarea", "radio", "select", "combobox",
                  "listbox", "multiselect", "checkbox"}
MULTI_CONTROLS = {"multiselect", "listbox", "checkbox"}


class DraftError(ValueError):
    """A draft value is malformed or refused; the message is user-safe."""


def ensure_draft_table(store: Any) -> None:
    with store.transaction() as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS application_question_drafts ("
            "question_id TEXT PRIMARY KEY, "
            "workflow_id TEXT NOT NULL, "
            "options_hash TEXT NOT NULL DEFAULT '', "
            "revision INTEGER NOT NULL DEFAULT 1, "
            "value_json TEXT NOT NULL, "
            "updated_at TEXT NOT NULL)"
        )


def _normalise(control, value, options):
    from src.workflow.question_authority import normalise
    try:return normalise(control,value,options,draft=True)
    except ValueError as exc:raise DraftError(str(exc)) from exc


def save_draft(store, question, value, *, options_hash, expected_revision=None,
               question_revision=None, preferences=None):
    from src.workflow.question_authority import context_hash,revision,AtomicStore
    from src.workflow.application_questions import ApplicationQuestionService
    from uuid import uuid4
    ensure_draft_table(store)
    failure=''
    with store.transaction() as conn:
        current=ApplicationQuestionService(AtomicStore(store,conn)).get_question(question['question_id'])
        if current is None:raise DraftError('question no longer exists')
        qid=str(current['question_id']); wf=str(current['workflow_id'])
        row=conn.execute('SELECT * FROM application_question_drafts WHERE question_id=?',(qid,)).fetchone()
        observed=int(row['revision']) if row else 0
        if current['status'] not in {'needs_input','ambiguous','blocked'}:failure='question is no longer open'
        elif current['workflow_id']!=question['workflow_id'] or context_hash(current)!=context_hash(question):failure='question context changed'
        elif options_hash!=str(current.get('options_hash') or ''):failure='options changed; previous draft retained'
        elif question_revision is not None and question_revision!=revision(current):failure='question revision changed'
        elif expected_revision is not None and (type(expected_revision) is not int or expected_revision!=observed):failure='concurrent draft edit; conflict copy retained'
        typed=value
        if not failure:
            try:typed=_normalise(str(current.get('control') or ''),value,list(_options(current)))
            except DraftError as exc:failure=str(exc)
        prefs=preferences or {}
        if not isinstance(prefs,dict):raise DraftError('draft preferences must be an object')
        edit_id='draft_'+uuid4().hex;now=utc_now()
        conn.execute('INSERT INTO application_draft_edits VALUES (?,?,?,?,?,?,?,?,?,?,?)',
          (edit_id,qid,wf,json.dumps(typed,ensure_ascii=False),options_hash,context_hash(question),
           question_revision or revision(question),expected_revision,failure or 'saved',json.dumps(prefs),now))
        if not failure:
            conn.execute('INSERT INTO application_question_drafts VALUES (?,?,?,?,?,?) ON CONFLICT(question_id) DO UPDATE SET options_hash=excluded.options_hash,revision=excluded.revision,value_json=excluded.value_json,updated_at=excluded.updated_at',
             (qid,wf,options_hash,observed+1,json.dumps(typed,ensure_ascii=False),now))
            conn.execute('INSERT OR REPLACE INTO application_draft_context VALUES (?,?,?)',(qid,context_hash(current),revision(current)))
    if failure:raise DraftError(failure)
    return load_draft(store,current)


def load_draft(store,question):
    from src.workflow.question_authority import context_hash,revision
    ensure_draft_table(store)
    qid=str(question.get('question_id') or '')
    with store.transaction() as conn:
        row=conn.execute('SELECT * FROM application_question_drafts WHERE question_id=? AND workflow_id=?',(qid,str(question.get('workflow_id') or ''))).fetchone()
        ctx=conn.execute('SELECT * FROM application_draft_context WHERE question_id=?',(qid,)).fetchone()
        edits=[dict(x) for x in conn.execute("SELECT * FROM application_draft_edits WHERE question_id=? AND workflow_id=? ORDER BY created_at DESC",(qid,str(question.get('workflow_id') or '')))]
    conflicts=[{'edit_id':x['edit_id'],'value':json.loads(x['value_json']),'reason':x['reason'],'created_at':x['created_at']} for x in edits if x['reason']!='saved']
    if not row and not conflicts:return None
    latest=next((x for x in edits if x['reason']=='saved'),None)
    stale=not row or str(row['options_hash'])!=str(question.get('options_hash') or '') or not ctx or ctx['context_hash']!=context_hash(question) or ctx['question_revision']!=revision(question)
    return {'question_id':qid,'value':json.loads(row['value_json']) if row else conflicts[0]['value'],
            'revision':int(row['revision']) if row else 0,'stale':stale,'conflicts':conflicts,
            'preferences':json.loads(latest['preferences_json']) if latest else {},
            'updated_at':str(row['updated_at']) if row else conflicts[0]['created_at']}


def discard_draft(store: Any, question: dict[str, Any]) -> bool:
    ensure_draft_table(store)
    with store.transaction() as conn:
        cursor = conn.execute("DELETE FROM application_question_drafts WHERE question_id = ?",
                              (str(question.get("question_id") or ""),))
    return bool(cursor.rowcount)


def _options(question: dict[str, Any]) -> list[str]:
    raw = question.get("options_json")
    if raw is None:
        raw = question.get("options")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            raw = []
    out: list[str] = []
    for option in raw or []:
        label = option.get("label") or option.get("value") if isinstance(option, dict) else option
        if label is not None and str(label).strip():
            out.append(str(label))
    return out
