"""Durable UI projections for the Legora-style grid (Phase 9).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/ui_data.py`` (durable
section only). The legacy dashboard/kanban/ATS-score paths are dropped: the
destination has no JSON approval store, no source-path assets, and no fabricated
scores.

Every projection reads the durable Phase 6/7 store and presents only what
actually exists. Alignment and base-resume columns are ``None``/``""`` until
Phases 10–11, never invented. These functions never send Telegram.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from src.workflow.domain import (
    MANUAL_STATUS_LABELS,
    MANUAL_WORKFLOW_STATUSES,
    WorkflowStatus,
    display_country,
    resume_country_code,
    workflow_destination_code,
    workflow_region,
)
from src.workflow import presentation
from src.workflow.previews import application_plan_review, artifact_preview

#: W9 (H5): the canonical status-phrase table lives in presentation.py so the
#: grid, drawer, Telegram cards and pipeline share one wording.


def _selected_domain(workflow: Any) -> str:
    from src.workflow.artifacts import _selected_domain as _impl

    return _impl(workflow)


def _workflow_state(store: Any, workflow_id: str) -> Any:
    try:
        state = store.load_graph_state(workflow_id) or {}
    except Exception:  # noqa: BLE001
        return None
    return state.get("workflow")


def _claim_issues(state: dict[str, Any]) -> list[dict[str, Any]]:
    report = state.get("claim_report")
    issues = []
    for claim in getattr(report, "claims", []) or []:
        status = str(getattr(getattr(claim, "support_status", None), "value", ""))
        if status not in {"UNSUPPORTED", "AMBIGUOUS"}:
            continue
        issues.append({
            "section": str(getattr(claim, "section", "") or ""),
            "status": status,
            "unsupported_spans": [str(span)[:160] for span in (getattr(claim, "unsupported_spans", []) or [])[:5]],
        })
    return issues[:20]

#: Canonical, ordered status options for the UI dropdowns.
STATUS_OPTIONS: list[dict[str, str]] = [
    {"value": value, "label": MANUAL_STATUS_LABELS[value]} for value in MANUAL_STATUS_LABELS
]

STATUS_PHRASE = presentation.STATUS_PHRASE
# Same manual-tracking set as outcome_projection; intent is never receipt proof.
MANUAL_TRACKING_STATUSES = frozenset({'APPLIED', 'INTERVIEW', 'OFFER', 'REJECTED_BY_EMPLOYER', 'SAVED', 'IGNORED'})


def capabilities_payload() -> dict[str, Any]:
    """Which later-phase capabilities the UI must show as unavailable."""
    try:
        from src.agents.llm import llm_status

        llm = llm_status()
    except Exception as exc:  # noqa: BLE001 - capability projection must never break the UI
        llm = {"enabled": False, "configured": False, "reason": str(exc), "deterministic_fallback": True}
    try:
        from src.agents.claim_validation import ats_mode_enabled

        ats_mode = bool(ats_mode_enabled())
    except Exception:  # noqa: BLE001
        ats_mode = False
    settings = load_ui_settings()
    if "ats_mode" in settings:
        ats_mode = bool(settings["ats_mode"])
    from src.workflow.graph import DEFAULT_MAX_ALIGNMENT_LOOPS, DEFAULT_MIN_JD_ALIGNMENT
    from src.agents.observability import INVOCATIONS_ENV as _PROMPT_LOG_ENV, logging_mode as _prompt_logging_mode, invocations_path

    choice_resolver = False
    try:
        from src.agents.answer_policy_pack import choice_resolver_enabled
        choice_resolver = choice_resolver_enabled('US')
    except Exception:  # noqa: BLE001
        choice_resolver = False
    interrupts = True
    try:
        from src.workflow.graph import interrupts_enabled

        interrupts = bool(interrupts_enabled())
    except Exception:  # noqa: BLE001
        interrupts = True
    return {
        "ok": True,
        "tailoring": True,
        "alignment": True,
        "base_matrix": True,
        "llm": llm,
        # W1 mode badge (G4): explicit, contract-level execution mode — the UI
        # must never have to infer it from `enabled`/`reason` fields.
        "llm_mode": ("model" if llm.get("enabled") else "deterministic"),
        # W8 (G19): agent-runtime section — real runtime values, read-only
        # where they are env-derived (the UI never edits .env live).
        "agent_runtime": {
            "provider": str(llm.get("provider") or ""),
            "model": str(llm.get("model") or ""),
            "mode": ("model" if llm.get("enabled") else "deterministic"),
            "min_jd_alignment": DEFAULT_MIN_JD_ALIGNMENT,
            "max_alignment_loops": DEFAULT_MAX_ALIGNMENT_LOOPS,
            "choice_resolver": choice_resolver,
            "interrupts": interrupts,
            "prompt_logging": {
                "level": _prompt_logging_mode(),
                "env": _PROMPT_LOG_ENV,
                "file": str(invocations_path()),
            },
        },
        # W7 (G23): ats_mode is the persisted UE-1 runtime setting; the
        # environment variable remains the fallback default when no setting
        # is stored (see src/workflow/worker.py precedence).
        "ats_mode": ats_mode,
        "application": True,
        "outreach": False,
        "telegram_from_ui": __import__('src.workflow.human_interaction', fromlist=['telegram_notifications_enabled']).telegram_notifications_enabled(),
        "unavailable": {
            "outreach": "Phase 13",
        },
    }


def _settings_path() -> Path:
    from src.paths import PROJECT_ROOT

    from src.paths import DATA_ROOT
    return DATA_ROOT / "settings.json"


def load_ui_settings() -> dict[str, Any]:
    path = _settings_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def save_ui_settings(settings: dict[str, Any]) -> dict[str, Any]:
    from src.workflow.settings_store import update
    return update(_settings_path(),lambda existing:existing.update(settings))


def _json_value(value: str, default: Any = None) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, ValueError):
        return default


def _job_for_workflow(store: Any, job_lookup: Any, workflow: Any) -> dict[str, Any]:
    return _job_meta(job_lookup, workflow, getattr(workflow, "job_id", "") if workflow is not None else "")


def _country_context(workflow: Any, *, case_country: str = "") -> dict[str, str]:
    """Single-source country/region projection for any workflow.

    ``country`` is the specific destination (``NL``) or, for region-only
    workflows, the template region (``EU``). ``resume_country`` is the registry
    key actually used for base-resume lookup. No country state is duplicated:
    everything derives from the durable ``WorkflowState``.
    """
    destination = workflow_destination_code(workflow)
    region = workflow_region(workflow) or str(case_country or "").strip().upper()
    country = destination or region
    return {
        "country": country,
        "region": region,
        "destination_country_code": destination,
        "target_country": region,
        "resume_country": resume_country_code(workflow) if workflow is not None else region,
    }


def _selected_profile_context(workflow: Any) -> dict[str, str]:
    return {
        "selected_profile_domain": str(getattr(workflow, "selected_profile_domain", "") or ""),
        "selected_profile_id": str(getattr(workflow, "selected_profile_id", "") or ""),
        "profile_selection_source": str(getattr(workflow, "profile_selection_source", "") or ""),
    }


def base_resume_status(store: Any, workflow_id: str, workflow: Any = None) -> dict[str, Any]:
    """Explicit base-resume state: used, missing, or pending.

    ``missing`` names the exact ``(country, domain)`` that has no registered
    base resume so the UI can say so instead of showing a blank field.
    """
    if workflow is None:
        workflow = _workflow_state(store, workflow_id)
    country = resume_country_code(workflow)
    domain = ""
    try:
        domain = _selected_domain(workflow)
    except Exception:  # noqa: BLE001
        domain = ""
    profile_id = ""
    try:
        draft = store.latest_resume_draft(workflow_id)
    except Exception:  # noqa: BLE001
        draft = None
    if draft:
        try:
            profile_id = base_resume_used(store, workflow_id, country, domain) if country else ""
        except Exception:  # noqa: BLE001
            profile_id = ""
        if profile_id:
            return {"state": "used", "profile_id": profile_id, "country": country, "domain": domain}
        return {"state": "missing", "profile_id": "", "country": country, "domain": domain}
    return {"state": "pending", "profile_id": "", "country": country, "domain": domain}


def _latest_plan(store: Any, workflow_id: str) -> Any | None:
    try:
        from src.workflow.application_plan_builder import ApplicationPlanBuilder

        return ApplicationPlanBuilder(store).latest_plan(workflow_id)
    except Exception:
        return None


def _question_rows(store: Any, workflow_id: str | None = None, *, status: str | None = None, statuses: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if workflow_id:
        clauses.append("workflow_id = ?")
        params.append(workflow_id)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if statuses:
        clauses.append(f"status IN ({', '.join('?' * len(statuses))})")
        params.extend(statuses)
    sql = "SELECT * FROM application_questions"
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    sql += " ORDER BY created_at, question_id"
    try:
        with store.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [dict(row) for row in rows]
    except Exception:
        return []


def approvals_payload(store: Any, approval_service: Any, *, job_lookup: Any = None, status: str | None = None) -> dict[str, Any]:
    rows = approval_service.list_approvals(status=status) if status else approval_service.list_approvals()
    approvals: list[dict[str, Any]] = []
    for row in rows:
        item = approval_projection(row,store=store)
        workflow = _workflow_state(store, item.get("workflow_id", ""))
        meta = _job_for_workflow(store, job_lookup, workflow)
        item["company"] = meta.get("company", "")
        item["role"] = meta.get("title", "")
        item.update(_country_context(workflow))
        item.update(_selected_profile_context(workflow))
        item["type_label"] = item["type_label"]
        approvals.append(item)
    return {"ok": True, "approvals": approvals, "pending_count": sum(1 for a in approvals if a.get("status") in {"PENDING", "HELD"})}


def _question_with_draft(row: dict[str, Any], store: Any = None) -> dict[str, Any]:
    """W14: a question row plus its (possibly empty) ``llm_draft`` pre-fill."""
    return {
        **row,
        "llm_draft": _llm_draft_of(row),
        "llm_draft_source": str(row.get("answer_source") or ""),
        "llm_suggestion": _llm_suggestion_of(row),
        "suggestion_available": _suggestion_available(row),
        "expected_answer": _json_value(row.get('expected_answer_json') or '', None),
        "expected_source": str(row.get('expected_source') or ''),
        "validation_message": str(row.get('validation_message') or ''),
        "question_revision": __import__('src.workflow.question_authority',fromlist=['revision']).revision(row),
        "options_hash": str(row.get('options_hash') or ''),
        "options_complete": bool(row.get('options_complete', 1)),
        "reason": str(row.get('mismatch_reason') or row.get('resolution_status') or ''),
        "options": _json_value(row.get('options_json') or '[]', []),
        # W18: the reusable-answer policy drives the save control's default
        # state (default-checked where safe, hidden for demographics).
        "save_policy": _save_policy_of(row,store),
        "mapping_choices": _mapping_choices(row),
    }


def _save_policy_of(row: dict[str, Any], store: Any = None) -> dict[str, Any]:
    """W18: the reusable-answer policy for a question row (failure-tolerant)."""
    try:
        from src.agents.answer_resolver import reusable_answer_policy

        if store is not None:
            from src.workflow.answer_learning import question_reuse_policy
            return question_reuse_policy(store,row)
        return reusable_answer_policy(str(row.get("canonical_key") or ""))
    except Exception:  # noqa: BLE001 - a policy failure must not break the card
        return {"allow_save": True, "default_save": False, "sensitive": False, "note": ""}


def _mapping_choices(row: dict[str, Any]) -> list[dict[str, str]]:
    """Only unmapped questions ask the operator to confirm reusable meaning."""
    if str(row.get('canonical_key') or '') not in {'', 'unknown'}:
        return []
    from src.agents.answer_resolver import CANONICAL_CATEGORIES

    return [{"key": key, "label": key.replace('_', ' ').title()} for key in CANONICAL_CATEGORIES]


def _suggestion_available(row: dict[str, Any]) -> bool:
    """G3: may the card offer "Suggest an option (DeepSeek)"?

    Non-sensitive option mismatches with a captured option set only — the
    same ONE policy function the suggester enforces; the server refuses
    everything else even if a stale button is clicked.
    """
    if str(row.get("mismatch_reason") or row.get("kind") or "") != "option_mismatch":
        return False
    try:
        options = json.loads(str(row.get("options_json") or "[]"))
    except (TypeError, ValueError):
        options = []
    if not isinstance(options, list) or len([o for o in options if str(o).strip()]) < 2:
        return False
    try:
        from src.agents.llm_resolve import is_sensitive_label

        return not is_sensitive_label(str(row.get("question") or ""))
    except Exception:  # noqa: BLE001 - a policy import failure hides the button
        return False


def _llm_suggestion_of(row: dict[str, Any]) -> dict[str, Any] | None:
    """G3: the card's advisory model suggestion — never a projected answer.

    Sensitive questions are refused at attach time; the payload re-checks the
    ONE policy function so a policy tightening hides stale suggestions too.
    An options-hash mismatch (drift since the proposal) renders nothing.
    """
    raw = str(row.get("suggestion_json") or "")
    if not raw:
        return None
    try:
        from src.agents.llm_resolve import is_sensitive_label

        if is_sensitive_label(str(row.get("question") or "")):
            return None
        payload = json.loads(raw)
    except Exception:  # noqa: BLE001 - a broken payload renders nothing
        return None
    if not isinstance(payload, dict) or not str(payload.get("proposed_exact_option") or "").strip():
        return None
    row_hash = str(row.get("suggestion_options_hash") or "")
    current_hash = str(row.get("options_hash") or "")
    if row_hash and current_hash and row_hash != current_hash:
        return None
    return {
        "proposed_exact_option": str(payload.get("proposed_exact_option") or ""),
        "reasoning": str(payload.get("reasoning") or ""),
        "confidence": float(payload.get("confidence") or 0.0),
        "provider": str(payload.get("provider") or "llm"),
        "model": str(payload.get("model") or ""),
        "options_hash": str(payload.get("options_hash") or row_hash),
        "outcome": str(row.get("suggestion_outcome") or ""),
    }


def _llm_draft_of(row: dict[str, Any]) -> str:
    """W14 (§2.7): the reviewable ``llm_draft`` pre-fill for a needs-input row.

    The draft is a suggestion for the card's editable textarea — never an
    answer value. Sensitive questions never carry one (policy exclusion at
    the drafter; belt-and-braces re-checked here).
    """
    if str(row.get("status") or "") != "needs_input":
        return ""
    if str(row.get("answer_source") or "") != "llm_draft":
        return ""
    try:
        from src.agents.llm_resolve import is_sensitive_label

        if is_sensitive_label(str(row.get("question") or "")):
            return ""
    except Exception:  # noqa: BLE001 - policy import failure hides nothing sensitive
        return ""
    raw = str(row.get("answer_value_json") or "")
    if not raw:
        return ""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    return str(value) if isinstance(value, str) else ""


def needs_input_payload(store: Any, *, job_lookup: Any = None, workflow_id: str | None = None) -> dict[str, Any]:
    questions = []
    question_workflows: set[str] = set()
    # A delisted/archived or manually advanced job retains its question/answer
    # history, but must no longer demand operator input on the active queue.
    inactive = {'SAVED', 'IGNORED', 'CANCELLED', 'APPLIED', 'INTERVIEW', 'OFFER',
                'REJECTED', 'REJECTED_BY_EMPLOYER'}
    pending_rows = []
    for row in _question_rows(store, workflow_id, status='needs_input') + _question_rows(store, workflow_id, status='ambiguous'):
        workflow = _workflow_state(store, str(row.get('workflow_id') or ''))
        status = str(getattr(getattr(workflow, 'status', None), 'value', '') or '')
        if status not in inactive:
            pending_rows.append(row)
    # W5 (G12): batch metadata per workflow — the UI renders ONE grouped card
    # per application ("Answer N questions for …") with a single Save All.
    batch_counts: dict[str, int] = {}
    for row in pending_rows:
        wf_id = str(row.get("workflow_id") or "")
        batch_counts[wf_id] = batch_counts.get(wf_id, 0) + 1
    for row in pending_rows:
        workflow = _workflow_state(store, row.get("workflow_id", ""))
        meta = _job_for_workflow(store, job_lookup, workflow)
        options = _json_value(row.get("options_json", "[]"), []) or []
        ctx = _country_context(workflow)
        question_workflows.add(str(row.get("workflow_id") or ""))
        questions.append({
            "kind": "application_question",
            "question_id": row.get("question_id", ""),
            "workflow_id": row.get("workflow_id", ""),
            "plan_id": row.get("plan_id", ""),
            "company": meta.get("company", ""),
            "role": meta.get("title", ""),
            "country": ctx["country"],
            "region": ctx["region"],
            "question": row.get("question", ""),
            "canonical_key": row.get("canonical_key", ""),
            "reason": row.get('mismatch_reason') or row.get("resolution_status", "") or row.get("kind", ""),
            "expected_answer": _json_value(row.get('expected_answer_json') or '', None),
            "expected_source": str(row.get('expected_source') or ''),
            "validation_message": str(row.get('validation_message') or ''),
            "question_revision": __import__('src.workflow.question_authority',fromlist=['revision']).revision(row),
            "options_hash": str(row.get('options_hash') or ''),
            "options_complete": bool(row.get('options_complete', 1)),
            "ats": str(row.get('ats') or ''),
            "page_path": str(row.get('page_path') or ''),
            "control": row.get("control", ""),
            "required": bool(row.get("required")),
            "options": options,
            "status": row.get("status", ""),
            "batch_count": batch_counts.get(str(row.get("workflow_id") or ""), 0),
            "llm_draft": _llm_draft_of(row),
            "llm_draft_source": str(row.get("answer_source") or ""),
            "llm_suggestion": _llm_suggestion_of(row),
            "suggestion_available": _suggestion_available(row),
            "save_policy": _save_policy_of(row,store),
            "mapping_choices": _mapping_choices(row),
            "created_at": row.get("created_at", ""),
        })
    for case in store.list_cases():
        case_workflow_id = str(case.get("workflow_id") or "")
        if not case_workflow_id or (workflow_id and case_workflow_id != workflow_id) or case_workflow_id in question_workflows:
            continue
        workflow = _workflow_state(store, case_workflow_id)
        if workflow is None:
            continue
        status = getattr(getattr(workflow, "status", None), "value", "")
        if status not in {"NEEDS_INPUT", "FAILED"}:
            continue
        error = workflow.errors[-1] if getattr(workflow, "errors", None) else None
        stage = str(getattr(error, "stage", "") or workflow.current_stage or "WORKFLOW")
        reason = str(getattr(error, "safe_message", "") or "The workflow stopped and needs operator review.")
        # W7 follow-up: stop kind drives the attention card's action buttons —
        # a login blocker is handled manually; other stops need code-level review.
        stop_reason_upper = str(reason).upper()
        stop_kind = ""
        if "LOGIN_REQUIRED" in stop_reason_upper:
            stop_kind = "LOGIN_REQUIRED"
        elif "CAPTCHA" in stop_reason_upper:
            stop_kind = "CAPTCHA"
        elif "OTP" in stop_reason_upper:
            stop_kind = "OTP"
        meta = _job_for_workflow(store, job_lookup, workflow)
        ctx = _country_context(workflow)
        questions.append({
            "kind": "workflow_attention",
            "stop_kind": stop_kind,
            "current_stage": stage,
            "stop_reason": reason,
            "question_id": "",
            "workflow_id": case_workflow_id,
            "plan_id": "",
            "company": meta.get("company", ""),
            "role": meta.get("title", ""),
            "country": ctx["country"],
            "region": ctx["region"],
            "question": f"Workflow stopped at {stage}",
            "canonical_key": "",
            "reason": reason,
            "claim_issues": _claim_issues(store.load_graph_state(case_workflow_id) or {}),
            "control": "notice",
            "required": False,
            "options": [],
            "status": status,
            "created_at": getattr(workflow, "updated_at", ""),
        })
    return {"ok": True, "questions": questions, "pending_count": len(questions)}


def option_mismatch_analytics_payload(store: Any, *, job_lookup: Any = None) -> dict[str, Any]:
    """G2: counts by ATS/key/employer, never approved or human answer text."""
    rows = []
    try:
        with store.transaction() as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT workflow_id, canonical_key, ats, status, question_id, suggestion_json, suggestion_outcome FROM application_questions "
                "WHERE kind = 'option_mismatch'"
            ).fetchall()]
    except Exception:  # noqa: BLE001 - analytics is read-only and optional
        return {"ok": True, "total": 0, "groups": []}
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in rows:
        workflow = _workflow_state(store, str(row.get('workflow_id') or ''))
        meta = _job_for_workflow(store, job_lookup, workflow)
        ats = str(row.get('ats') or '')
        if not ats and workflow is not None:
            from src.agents.ats_flow import detect_adapter

            url = str(getattr(getattr(getattr(workflow, 'jd', None), 'source', None), 'original_url', '') or '')
            adapter = detect_adapter(url)
            ats = adapter.name if adapter else 'other'
        key = (ats or 'other', str(row.get('canonical_key') or 'unmapped'), str(meta.get('company') or 'Unknown'))
        entry = groups.setdefault(key, {'ats': key[0], 'canonical_key': key[1], 'company': key[2],
                                        'asked': 0, 'resolved': 0, 'outstanding': 0, 'options_changed': 0,
                                        'suggestions_proposed': 0, 'suggestions_confirmed': 0,
                                        'suggestions_rejected': 0, 'suggestions_abstained': 0})
        entry['asked'] += 1
        # G3: suggestion outcomes count without any answer text.
        if str(row.get('suggestion_outcome') or '') == 'confirmed':
            entry['suggestions_confirmed'] += 1
        elif str(row.get('suggestion_outcome') or '') == 'rejected':
            entry['suggestions_rejected'] += 1
        elif str(row.get('suggestion_json') or ''):
            entry['suggestions_proposed'] += 1
        else:
            entry['suggestions_abstained'] += 1
        status = str(row.get('status') or '')
        if status == 'resolved':
            entry['resolved'] += 1
        elif status == 'superseded':
            entry['options_changed'] += 1
        else:
            entry['outstanding'] += 1
    return {'ok': True, 'total': len(rows),
            'groups': sorted(groups.values(), key=lambda row: (-row['asked'], row['ats'], row['canonical_key'], row['company']))}


def application_payload(store: Any, approval_service: Any, workflow_id: str, *, job_lookup: Any = None) -> dict[str, Any]:
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return {"ok": False, "error": f"workflow not found: {workflow_id}"}
    meta = _job_for_workflow(store, job_lookup, workflow)
    plan = _latest_plan(store, workflow_id)
    review = application_plan_review(plan, company=str(meta.get("company") or ""), role=str(meta.get("title") or "")) if plan is not None else None
    if review is not None:
        # W9 (H5): answer display is a shared rule — embed the rendered text.
        review = {
            **review,
            "questions": [
                {
                    **q,
                    "display": presentation.review_answer(q.get("value")),
                    "needs_confirmation": presentation.is_confirmation_needed(q.get("value")),
                }
                for q in (review.get("questions") or [])
            ],
        }
    questions = [_question_with_draft(row,store) for row in _question_rows(store, workflow_id)]
    receipts: list[dict[str, Any]] = []
    submissions: list[dict[str, Any]] = []
    try:
        with store.transaction() as conn:
            receipts = [dict(r) for r in conn.execute("SELECT * FROM application_receipts WHERE workflow_id = ? ORDER BY created_at", (workflow_id,)).fetchall()]
            submissions = [dict(r) for r in conn.execute("SELECT * FROM application_submissions WHERE workflow_id = ? ORDER BY created_at", (workflow_id,)).fetchall()]
    except Exception:
        pass
    approvals = [approval_projection(r,store=store) for r in approval_service.list_approvals(workflow_id=workflow_id)] if approval_service else []
    app_ctx = _country_context(workflow)
    latest_error = workflow.errors[-1] if getattr(workflow, "errors", None) else None
    # W11: durable session tape + Go Apply availability (projected session
    # states only — the canonical workflow status rules are untouched).
    session_events, session_state = _session_tape(store, workflow_id)
    workflow_status_value = str(getattr(getattr(workflow, "status", None), "value", workflow.status) or "")
    from src.workflow.application_destination import application_start_gate

    application_gate = application_start_gate(store, state, job_lookup=job_lookup, include_inspection=True)
    from src.workflow.session_manager import SessionAuthority
    session = next((r for r in SessionAuthority(store).projection()['sessions'] if r['workflow_id']==workflow_id), None)
    takeover_available = bool(session and session.get('live') and session.get('owner')=='human' and session.get('state')=='TAKEOVER')
    return {
        "canonical_session": session,
        "session_events": session_events,
        "session_state": session_state,
        **application_gate,
        "takeover_available": takeover_available,
        "ok": True,
        "workflow_id": workflow_id,
        "company": meta.get("company", ""),
        "role": meta.get("title", ""),
        "country": app_ctx["country"],
        "region": app_ctx["region"],
        "destination_country_code": app_ctx["destination_country_code"],
        "selected_profile_domain": str(getattr(workflow, "selected_profile_domain", "") or ""),
        "selected_profile_id": str(getattr(workflow, "selected_profile_id", "") or ""),
        "base_resume_status": base_resume_status(store, workflow_id, workflow),
        "application_url": getattr(getattr(workflow, "jd", None), "source", None).original_url if getattr(workflow, "jd", None) is not None else meta.get("url", ""),
        "status": getattr(getattr(workflow, "application_result", None), "status", "") or getattr(workflow.status, "value", workflow.status),
        "workflow_status": getattr(getattr(workflow, "status", None), "value", workflow.status),
        "current_stage": str(getattr(workflow, "current_stage", "") or ""),
        # Historical PREPARE_APPLICATION errors stay in the audit trail but
        # must not appear as a current stop after a newer successful review.
        "stop_reason": str(getattr(latest_error, "safe_message", "") or "") if workflow_status_value in {
            WorkflowStatus.NEEDS_INPUT.value, WorkflowStatus.FAILED.value, WorkflowStatus.RECONCILING.value,
        } else "",
        "result": getattr(workflow, "application_result", None).model_dump(mode="json") if getattr(workflow, "application_result", None) is not None else None,
        "questions": questions,
        "pending_questions": [q for q in questions if q.get("status") in {"needs_input", "ambiguous"}
                              and workflow_status_value not in {
                                  'SAVED', 'IGNORED', 'CANCELLED', 'APPLIED', 'INTERVIEW', 'OFFER',
                                  'REJECTED', 'REJECTED_BY_EMPLOYER'}],
        "plan": plan.model_dump(mode="json") if plan is not None else None,
        "final_review": review,
        "approvals": approvals,
        "receipts": receipts,
        "submissions": submissions,
        "outcomes": outcome_projection(workflow,receipts,submissions),
        "final_readiness": __import__("src.workflow.approval_readiness",fromlist=["final_readiness"]).final_readiness(store,plan),
    }


def _session_tape(store: Any, workflow_id: str, *, limit: int = 40) -> tuple[list[dict[str, Any]], str]:
    """W11: the durable session tape (APPLY_SESSION events) + latest state.

    Returns (events oldest→newest, latest session state ''). Events carry only
    what the tape shows: time, message, state badge class.
    """
    try:
        rows = store.list_events(workflow_id=workflow_id)
    except Exception:  # noqa: BLE001
        return [], ""
    import json as _json

    events: list[dict[str, Any]] = []
    latest_state = ""
    for row in rows:
        if str(row.get("event_type") or "") != "APPLY_SESSION_EVENT":
            continue
        try:
            payload = _json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        message = str(payload.get("message") or "")
        state = ""
        for known in ("APPLY_QUEUED", "APPLY_RUNNING", "WAITING_OTP", "TAKEOVER", "NEEDS_INPUT", "READY_FOR_FINAL_REVIEW", "BLOCKED", "FAILED"):
            if message.startswith(known):
                state = known
                break
        if state:
            latest_state = state
        badge = "info"
        if state in {"TAKEOVER", "WAITING_OTP", "NEEDS_INPUT"}:
            badge = "waiting"
        elif state == "READY_FOR_FINAL_REVIEW":
            badge = "ready"
        elif state in {"BLOCKED", "FAILED"}:
            badge = "blocked"
        elif message.startswith("filled ") or message.startswith("resolved "):
            badge = "fill"
        events.append({
            "occurred_at": str(row.get("occurred_at") or ""),
            "message": message,
            "state": state,
            "badge": badge,
        })
    return events[-max(1, int(limit)) :], latest_state


def home_payload(store: Any, approval_service: Any, *, job_lookup: Any = None) -> dict[str, Any]:
    grid = grid_rows(store, approval_service, job_lookup=job_lookup, page_size=200)
    approvals = approvals_payload(store, approval_service, job_lookup=job_lookup)
    needs = needs_input_payload(store, job_lookup=job_lookup)
    failed = [r for r in grid.get("rows", []) if r.get("status") in {"FAILED", "RECONCILING"}]
    active = [r for r in grid.get("rows", []) if r.get("status") in {"RUNNING", "WAITING_APPROVAL", "NEEDS_INPUT", "PDF_GENERATED", "READY"}][:10]
    return {
        "ok": True,
        "active_work": active,
        "needs_attention": {
            "pending_approvals": approvals["pending_count"],
            "pending_questions": needs["pending_count"],
            "failed_or_reconciling": len(failed),
        },
        "recent": grid.get("rows", [])[:10],
        "counts": {"workflows": grid.get("total", 0), "approvals": approvals["pending_count"], "needs_input": needs["pending_count"]},
    }


def health_payload(store: Any, approval_service: Any = None) -> dict[str, Any]:
    try:
        pending = len(store.list_commands(status="pending"))
        failed = len(store.list_commands(status="failed"))
        tables = store.table_names()
        schema_version = store.schema_version()
    except Exception as exc:
        return {"ok": False, "database": {"ok": False, "error": str(exc)}}
    from src.paths import legacy_project_state_db, state_db_path

    resolved_db = str(getattr(store, "db_path", state_db_path()))
    legacy_db = legacy_project_state_db()
    database_section: dict[str, Any] = {
        "ok": True,
        "schema_version": schema_version,
        "tables": len(tables),
        # Safe startup/process info: resolved canonical DB path (no secrets).
        # UI, worker, and Telegram poller must all resolve to this same file.
        "path": resolved_db,
        "legacy_project_db": str(legacy_db) if legacy_db is not None else "",
        "split_db_risk": bool(legacy_db is not None and str(legacy_db) != resolved_db),
    }
    browser_sessions = 0
    with store.transaction() as conn:
        try:
            browser_sessions = int(conn.execute("SELECT COUNT(*) FROM browser_sessions").fetchone()[0])
        except Exception:
            browser_sessions = 0
    telegram_rows = [row for row in store.list_outbox(status="pending") if row.get("channel") == "telegram"]
    telegram = {
        "from_ui": __import__('src.workflow.human_interaction', fromlist=['telegram_notifications_enabled']).telegram_notifications_enabled(),
        "configured": bool(os.environ.get("GCE_TELEGRAM_BOT_TOKEN") and os.environ.get("GCE_TELEGRAM_CHAT_ID")),
        "bot_token_configured": bool(os.environ.get("GCE_TELEGRAM_BOT_TOKEN")),
        "chat_id_configured": bool(os.environ.get("GCE_TELEGRAM_CHAT_ID")),
        "allowed_user_ids_configured": bool(os.environ.get("GCE_TELEGRAM_ALLOWED_USER_IDS")),
        "outbox_pending": len(telegram_rows),
        "outbox_retrying": sum(1 for row in telegram_rows if int(row.get("attempts") or 0) > 0),
        # W10: dead-lettered intents are visible in Settings health.
        "outbox_failed": len([row for row in store.list_outbox(status="failed") if row.get("channel") == "telegram"]),
    }
    try:
        from src.notifications.telegram_ingest import TelegramInbox

        cursor = TelegramInbox(store).cursor_info()
        telegram["next_offset"] = int(cursor.get("next_offset") or 0)
        telegram["lease_owner"] = str(cursor.get("lease_owner") or "")
        telegram["last_heartbeat"] = str(cursor.get("updated_at") or "")
    except Exception:  # noqa: BLE001 - health must never fail on a missing Telegram stack
        pass
    return {
        "ok": True,
        "database": database_section,
        "worker": {"pending_commands": pending, "failed_commands": failed},
        "browser": {"sessions": browser_sessions, "phase2_boundary": "BrowserAgent has no submit tool"},
        "pdf": {"renderer": "Node Playwright render-pdf.mjs"},
        "llm": capabilities_payload().get("llm", {}),
        "approvals": {"pending": len(durable_approvals(store, approval_service)) if approval_service else 0},
        "needs_input": {"pending": needs_input_payload(store).get("pending_count", 0)},
        "telegram": telegram,
        # W11 (T12): Go Apply session visibility in Settings health.
        "apply_sessions": _apply_sessions_health(store),
    }


def _canonical_apply_sessions(store: Any) -> dict[str, Any]:
    """Complete canonical session counts; legacy tape is unverified history."""
    from src.workflow.session_manager import SessionAuthority
    return SessionAuthority(store).projection()


def _apply_sessions_health(store: Any) -> dict[str, Any]:
    """Legacy tape-based health indicator; not proof of a live browser tab."""
    sessions: list[dict[str, Any]] = []
    try:
        rows = store.list_events()
    except Exception:  # noqa: BLE001 - health must never fail on tape read
        rows = []
    by_workflow: dict[str, dict[str, Any]] = {}
    for row in rows:
        if str(row.get("event_type") or "") != "APPLY_SESSION_EVENT":
            continue
        try:
            payload = json.loads(row.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        message = str(payload.get("message") or "")
        state = ""
        for known in ("APPLY_QUEUED", "APPLY_RUNNING", "WAITING_OTP", "TAKEOVER", "NEEDS_INPUT", "READY_FOR_FINAL_REVIEW", "BLOCKED", "FAILED"):
            if message.startswith(known):
                state = known
                break
        if not state:
            continue
        by_workflow[str(row.get("workflow_id") or "")] = {
            "session_state": state,
            "message": message[:120],
            "occurred_at": str(row.get("occurred_at") or ""),
        }
    sessions = sorted(by_workflow.values(), key=lambda item: item["occurred_at"], reverse=True)[:20]
    live = [s for s in sessions if s["session_state"] in {"APPLY_QUEUED", "APPLY_RUNNING", "WAITING_OTP", "TAKEOVER", "NEEDS_INPUT"}]
    result: dict[str, Any] = {"active": len(live), "sessions": sessions}
    # W19 ('continue tomorrow'): which saved tenant sessions exist, with age —
    # metadata only, so the operator can see resume support at a glance.
    try:
        from src.workflow.apply_session import saved_sessions_health

        saved = saved_sessions_health()
        result["resume_supported"] = bool(saved)
        result["saved_sessions"] = saved[:20]
    except Exception:  # noqa: BLE001 - health must never fail on storage read
        result["resume_supported"] = False
    return result


def _context_dict(row: dict[str, Any]) -> dict[str, Any]:
    try:
        context = json.loads(row.get("context_json") or "{}")
    except (TypeError, ValueError):
        context = {}
    if not isinstance(context, dict):
        context = {}
    return {
        "summary": str(context.get("summary") or ""),
        "artifact_refs": list(context.get("artifact_refs") or []),
        "artifact_digest": str(context.get("artifact_digest") or row.get("artifact_digest") or ""),
        "policy_version": str(context.get("policy_version") or ""),
        "extra": dict(context.get("extra") or {}),
    }


def _approval_actions(row: dict[str, Any]) -> list[str]:
    try:
        actions = json.loads(row.get("available_actions_json") or "[]")
    except (TypeError, ValueError):
        actions = []
    return [str(a) for a in actions] or ["APPROVE", "REJECT", "HOLD"]


def approval_projection(row: dict[str, Any], *, store: Any = None) -> dict[str, Any]:
    from src.workflow.approval_readiness import RENDER_SPEC_CHANGED, gate_kind, readiness
    context = _context_dict(row)
    check=readiness(store,row) if store is not None else {"gate_kind":gate_kind(row),"ready":None,"blockers":[]}
    return {
        **check,
        "render_spec_changed": RENDER_SPEC_CHANGED in check["blockers"],
        "type_label": {"MATCH":"Match review","RESUME_PACKAGE":"Resume Package","FINAL_SUBMIT":"Application Submit"}.get(check["gate_kind"],str(row.get("approval_type") or "Unknown").replace("_"," ").title()),
        "approval_id": row.get("approval_id", ""),
        "workflow_id": row.get("workflow_id", ""),
        "job_id": row.get("job_id", ""),
        "application_case_id": row.get("application_case_id", ""),
        "approval_type": row.get("approval_type", ""),
        "execution_mode": row.get("execution_mode", ""),
        "requested_action": row.get("requested_action", ""),
        "status": row.get("status", ""),
        "artifact_digest": row.get("artifact_digest", ""),
        "request_revision": int(row.get("request_revision") or 1),
        "legacy": int(row.get("legacy") or 0),
        "created_at": row.get("created_at", ""),
        "available_actions": _approval_actions(row),
        "summary": context["summary"],
        "context": context,
    }


def durable_approvals(
    store: Any,
    approval_service: Any,
    *,
    statuses: tuple[str, ...] | None = ("PENDING", "HELD"),
    limit: int = 50,
) -> list[dict[str, Any]]:
    if store is None or approval_service is None:
        return []
    cards: list[dict[str, Any]] = []
    try:
        rows = approval_service.list_approvals()
    except Exception:
        return []
    for row in rows:
        if statuses is not None and str(row.get("status")) not in statuses:
            continue
        cards.append(approval_projection(row,store=store))
        if len(cards) >= limit:
            break
    return cards


def _workflow_view(store: Any, approval_service: Any, workflow_id: str) -> dict[str, Any] | None:
    run = store.get_run(workflow_id)
    if run is None:
        return None
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    status_value = (workflow.status.value if workflow is not None else run.get("status", "")) or ""
    approvals = approval_service.list_approvals(workflow_id=workflow_id) if approval_service is not None else []
    commands = [c for c in store.list_commands() if c.workflow_id == workflow_id]
    artifacts = store.list_artifacts(workflow_id=workflow_id)
    alignment_report = state.get("alignment_report") if isinstance(state, dict) else None

    # ``workflow_source`` survives even where ``source`` is later overwritten
    # with the JD-source object (job_detail) — the drawer's DISCOVERY badge
    # reads it (stage 4).
    origin = store.workflow_source(workflow_id) if hasattr(store, "workflow_source") else "operator"
    return {
        "ok": True,
        "workflow_id": workflow_id,
        "thread_id": run.get("thread_id", ""),
        "application_case_id": run.get("application_case_id", ""),
        "source": origin,
        "workflow_source": origin,
        "execution_mode": (workflow.execution_mode.value if workflow is not None else run.get("execution_mode", "")) or "",
        "target_country": (workflow.target_country.value if workflow is not None else run.get("target_country", "")) or "",
        **_country_context(workflow, case_country=str(run.get("target_country") or "")),
        **_selected_profile_context(workflow),
        "job_id": (workflow.job_id if workflow is not None else run.get("job_id", "")) or "",
        "current_stage": (workflow.current_stage if workflow is not None else run.get("current_stage", "")) or "",
        "status": status_value,
        "status_detail": STATUS_PHRASE.get(status_value, status_value.lower() or "unknown"),
        "workflow_errors": [
            {"stage": str(error.stage), "reason": str(error.safe_message)}
            for error in (getattr(workflow, "errors", []) or [])[-3:]
        ] if workflow is not None else [],
        "disabled_stage": state.get("disabled_stage") or "",
        "updated_at": (workflow.updated_at if workflow is not None else run.get("updated_at", "")) or "",
        "created_at": (workflow.created_at if workflow is not None else run.get("created_at", "")) or "",
        "approvals": [approval_projection(row,store=store) for row in approvals],
        "pending_approval_count": sum(1 for row in approvals if str(row.get("status")) in {"PENDING", "HELD"}),
        "commands": [
            {"command_id": c.command_id, "command_type": c.command_type, "status": c.status, "created_at": c.created_at}
            for c in commands
        ],
        "queued_command_count": sum(1 for c in commands if c.status == "pending"),
        "running_command_count": sum(1 for c in commands if c.status == "leased"),
        "artifacts": [
            {"artifact_id": r.get("artifact_id", ""), "kind": r.get("kind", ""), "digest": r.get("digest", ""), "ref": r.get("ref", ""), "created_at": r.get("created_at", "")}
            for r in artifacts
        ],
        "artifact_preview": artifact_preview(state),
        "claim_issues": _claim_issues(state),
        # Phase 11: the explainable report when the workflow produced one; ``None``
        # means not available (never a fabricated score). Discovery priority in
        # the ETL scorer is a separate metric and is never surfaced here.
        "alignment": _alignment_payload(alignment_report),
    }


def _alignment_payload(report: Any) -> dict[str, Any] | None:
    if report is None:
        return None
    try:
        from src.agents.resume_alignment import alignment_payload

        return alignment_payload(report)
    except Exception:
        return None


def workflow_status_payload(store: Any, approval_service: Any, workflow_id: str) -> dict[str, Any]:
    view = _workflow_view(store, approval_service, workflow_id)
    if view is None:
        return {"ok": False, "error": f"workflow not found: {workflow_id}", "workflow_id": workflow_id}
    return view


def workflows_list_payload(store: Any, approval_service: Any) -> dict[str, Any]:
    workflows: list[dict[str, Any]] = []
    for case in cases:
        workflow_id = str(case.get("workflow_id") or "")
        if not workflow_id:
            continue
        view = _workflow_view(store, approval_service, workflow_id)
        if view is not None:
            workflows.append(view)
    return {"ok": True, "workflows": workflows}


def _cached_base_resume(
    store: Any,
    cache: dict[tuple[str, str], str],
    workflow_id: str,
    country: str,
    domain: str,
    draft_map: dict[str, dict[str, Any]] | None = None,
) -> str:
    """``base_resume_used`` with the registry resolution memoised per (country, domain).

    The per-workflow tailored-draft check is still performed, so the result is
    identical; only the repeated on-disk registry scan is shared.
    """
    country = str(country or "").strip().upper()
    if not country:
        return ""
    if draft_map is not None:
        draft = draft_map.get(workflow_id)
    else:
        try:
            draft = store.latest_resume_draft(workflow_id)
        except Exception:  # noqa: BLE001
            draft = None
    if not draft:
        return ""
    key = (country, str(domain or ""))
    if key not in cache:
        cache[key] = _resolve_base_resume_profile(country, domain)
    return cache[key]


def _resolve_base_resume_profile(country: str, domain: str) -> str:
    """Registry lookup for a base-resume profile id; ``""`` when none resolves."""
    try:
        from src.ingestion.registry import BaseResumeRegistry
        from src.workflow.artifacts import CONFIG_REGISTRY_ROOT, DATA_REGISTRY_ROOT

        for root in (DATA_REGISTRY_ROOT, CONFIG_REGISTRY_ROOT):
            if not root.exists():
                continue
            registry = BaseResumeRegistry(root)
            version = registry.resolve(country, domain)
            if version is None:
                versions = registry.list_versions(country_code=country)
                version = max(versions, key=lambda item: item.version) if versions else None
            if version is not None:
                return str(version.profile_id)
    except Exception:  # noqa: BLE001
        pass
    return ""


def base_resume_used(store: Any, workflow_id: str, country: str, domain: str = "") -> str:
    """The persisted base-resume profile id actually used, or ``""``.

    Only populated when the workflow produced a tailored draft (i.e. a base
    resume was actually applied). Uses the registry's real ``profile_id``.
    """
    country = str(country or "").strip().upper()
    if not country:
        return ""
    try:
        draft = store.latest_resume_draft(workflow_id)
    except Exception:  # noqa: BLE001
        draft = None
    if not draft:
        return ""
    if not domain:
        domain = _selected_domain(_workflow_state(store, workflow_id))
    try:
        from src.ingestion.registry import BaseResumeRegistry
        from src.workflow.artifacts import CONFIG_REGISTRY_ROOT, DATA_REGISTRY_ROOT

        for root in (DATA_REGISTRY_ROOT, CONFIG_REGISTRY_ROOT):
            if not root.exists():
                continue
            registry = BaseResumeRegistry(root)
            version = registry.resolve(country, domain)
            if version is None:
                versions = registry.list_versions(country_code=country)
                version = max(versions, key=lambda item: item.version) if versions else None
            if version is not None:
                return str(version.profile_id)
    except Exception:  # noqa: BLE001
        pass
    return ""


def _job_meta(job_lookup: Any, workflow: Any, job_id: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if job_lookup is not None and job_id:
        try:
            meta = dict(job_lookup(job_id) or {})
        except Exception:
            meta = {}
    if workflow is not None and workflow.jd is not None:
        meta.setdefault("company", workflow.jd.content.company)
        meta.setdefault("title", workflow.jd.content.title)
        meta.setdefault("url", workflow.jd.source.original_url)
        meta.setdefault("location", workflow.jd.content.location)
    return meta


def _grid_pdf_index(pdf_rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Latest PDF per workflow from rows already read in the grid's transaction.

    An approved PDF wins over a review PDF. The grid never rehashes files or reads approvals;
    the exact binding check stays in the drawer's detail view.
    """
    index: dict[str, dict[str, Any]] = {}
    for row in pdf_rows:
        kind = row.get("kind")
        if kind not in {"resume_pdf", "resume_review_pdf"}:
            continue
        wid = str(row.get("workflow_id") or "")
        if not wid:
            continue
        current = index.get(wid)
        # Approved PDFs take precedence over review PDFs; within a kind, the latest one wins.
        if current is not None and current["_approved"] and kind != "resume_pdf":
            continue
        index[wid] = {
            "_approved": kind == "resume_pdf",
            "pdf_url": f"/api/artifacts/{Path(str(row.get('ref') or '')).name}",
            "pdf_review_only": kind != "resume_pdf",
        }
    return {wid: {k: v for k, v in data.items() if k != "_approved"} for wid, data in index.items()}


def grid_rows(
    store: Any,
    approval_service: Any,
    *,
    job_lookup: Any = None,
    query: str = "",
    country: str = "",
    status: str = "",
    sort: str = "updated_at",
    direction: str = "desc",
    page: int = 1,
    page_size: int = 25,
    unpaginated: bool = False,
    include_counts: bool = False,
) -> dict[str, Any]:
    """The high-density grid projection with server-side filter/sort/page."""
    # A batch projection must not rescan the job table once per workflow.
    snapshot = getattr(job_lookup, "__dict__", {}).get("_ui_read_snapshot")
    if callable(snapshot):
        job_lookup = snapshot()
    rows: list[dict[str, Any]] = []
    represented_job_ids: set[str] = set()
    # Stage-3 discovery marking (Q1.1): one lookup per call, set membership per row.
    # Discovery marker and receipt proof share one connection (connection budget).
    discovery_ids: set[str] = set()
    verified_workflows: set[str] = set()
    pdf_rows: list[dict[str, Any]] = []
    destination_rows: dict[str, dict[str, Any]] = {}
    # Session column: one projection per call, keyed by workflow (canonical session state).
    session_by_workflow: dict[str, str] = {}
    try:
        with store.transaction() as conn:
            discovery_ids = {str(r[0]) for r in conn.execute("SELECT workflow_id FROM discovery_imports").fetchall()}
            verified_workflows = {str(r[0]) for r in conn.execute("SELECT DISTINCT workflow_id FROM application_receipts WHERE action = 'submit_application' AND status = 'confirmed' AND COALESCE(confirmation_ref, '') <> ''").fetchall()}
            pdf_rows = [dict(r) for r in conn.execute("SELECT workflow_id, kind, ref, created_at, artifact_id FROM artifact_manifest WHERE kind IN ('resume_pdf', 'resume_review_pdf') ORDER BY created_at, artifact_id").fetchall()]
            destination_rows = {r["workflow_id"]: dict(r) for r in conn.execute(
                "SELECT workflow_id, metadata_json, digest FROM artifact_manifest "
                "WHERE kind='destination_proof' ORDER BY created_at, artifact_id"
            )}
    except Exception:  # noqa: BLE001 - the marker and proof must never break the grid
        discovery_ids = set()
        verified_workflows = set()
        pdf_rows = []
    try:
        from src.workflow.session_manager import SessionAuthority
        for session in SessionAuthority(store).projection().get("sessions", []):
            wid = str(session.get("workflow_id") or "")
            if wid and session.get("session_state"):
                session_by_workflow[wid] = str(session.get("session_state"))
    except Exception:  # noqa: BLE001 - a session lookup failure must never break the grid
        session_by_workflow = {}
    # One pass over all approvals, grouped by workflow (was one query per case).
    pending_by_workflow: dict[str, int] = {}
    if approval_service is not None:
        for approval in approval_service.list_approvals():
            if str(approval.get("status")) in {"PENDING", "HELD"}:
                wid = str(approval.get("workflow_id") or "")
                pending_by_workflow[wid] = pending_by_workflow.get(wid, 0) + 1
    # Base-resume lookups repeat per (workflow, country, domain); memoise per call.
    base_resume_cache: dict[tuple[str, str], str] = {}
    pdf_index: dict[str, dict[str, Any]] = {}
    # Batch only the native methods; injected/subclass lookups retain precedence.
    from src.db.workflow_store import WorkflowStore
    from src.workflow.application_destination import application_start_gate

    cases = store.list_cases()
    pending_questions = _question_rows(store, statuses=('needs_input', 'ambiguous')) if include_counts else []
    state_ids = sorted({str(r.get('workflow_id') or '') for r in cases + pending_questions} - {''})
    native_states = getattr(getattr(store, 'load_graph_state', None), '__func__', None) is WorkflowStore._ORIGINAL_LOAD_GRAPH_STATE
    native_batch = getattr(getattr(store, 'load_graph_states', None), '__func__', None) is WorkflowStore.load_graph_states
    graph_states = (store.load_graph_states(state_ids)
                    if native_states and native_batch else
                    {wid: store.load_graph_state(wid) or {} for wid in state_ids})
    native_drafts = getattr(getattr(store, 'latest_resume_draft', None), '__func__', None) is WorkflowStore._ORIGINAL_LATEST_RESUME_DRAFT
    draft_map = store.latest_resume_drafts() if native_drafts else None
    for case in cases:
        workflow_id = str(case.get("workflow_id") or "")
        if not workflow_id:
            continue
        state = graph_states.get(workflow_id) or {}
        workflow = state.get("workflow")
        job_id = str(case.get("job_id") or (workflow.job_id if workflow is not None else "") or "")
        if job_id:
            represented_job_ids.add(job_id)
        meta = _job_meta(job_lookup, workflow, job_id)
        ctx = _country_context(workflow, case_country=str(case.get("target_country") or ""))
        country_code = ctx["country"]
        selected_domain = ""
        try:
            selected_domain = _selected_domain(workflow)
        except Exception:  # noqa: BLE001
            selected_domain = ""
        workflow_source = "discovery" if workflow_id in discovery_ids else "operator"
        status_value = str(case.get("status") or (workflow.status.value if workflow is not None else "") or "")
        tracking_status = status_value.strip().upper()
        alignment = state.get("alignment_report") if isinstance(state, dict) else None
        source_url = ""
        gate = {}
        if workflow is not None and workflow.jd is not None:
            source_url = workflow.jd.source.original_url
        if workflow is not None and status_value == WorkflowStatus.PDF_GENERATED.value:
            gate = application_start_gate(store, state, job_lookup=job_lookup,
                                          proof_row=destination_rows.get(workflow_id), lookup_artifact=False)
        rows.append(
            {
                "id": workflow_id,
                "job_id": job_id,
                "company": str(meta.get("company") or ""),
                "role": str(meta.get("title") or ""),
                "country": country_code,
                "region": ctx["region"],
                "destination_country_code": ctx["destination_country_code"],
                "target_country": ctx["target_country"],
                "selected_profile_domain": str(getattr(workflow, "selected_profile_domain", "") or "") if workflow is not None else "",
                "selected_profile_id": str(getattr(workflow, "selected_profile_id", "") or "") if workflow is not None else "",
                "domain": selected_domain or str(meta.get("domain") or ""),
                **gate,
                "status": status_value,
                "status_detail": STATUS_PHRASE.get(status_value, status_value.lower() or "unknown"),
                "alignment": getattr(alignment, "aggregate_score", None) if alignment is not None else None,
                "base_resume": _cached_base_resume(store, base_resume_cache, workflow_id, ctx["resume_country"], selected_domain, draft_map) if country_code else "",
                "source_url": source_url,
                "source": workflow_source,
                "pending_approval_count": pending_by_workflow.get(workflow_id, 0),
                "session_state": session_by_workflow.get(workflow_id, ""),
                "manual_tracking": tracking_status if tracking_status in MANUAL_TRACKING_STATUSES else "",
                "verified_external": workflow_id in verified_workflows,
                "updated_at": str(case.get("updated_at") or (workflow.updated_at if workflow is not None else "") or ""),
                "created_at": str(case.get("created_at") or (workflow.created_at if workflow is not None else "") or ""),
                "is_job": False,
            }
        )

    # Surface imported jobs (intake) that have no workflow yet, so a bulk import
    # is visible in the grid. Inspecting such a row is read-only; workflow start is an explicit action.
    for job in store.list_jobs():
        job_id = str(job.get("job_id") or "")
        if not job_id or job_id in represented_job_ids:
            continue
        rows.append(
            {
                "id": job_id,
                "job_id": job_id,
                "company": str(job.get("company") or ""),
                "role": str(job.get("title") or ""),
                "country": str(job.get("target_country") or job.get("country") or ""),
                "domain": "",
                "status": "IMPORTED",
                "status_detail": "imported",
                "alignment": None,
                "base_resume": "",
                "source_url": str(job.get("url") or ""),
                "source": "discovery" if str(job.get("source") or "") == "discovery" else "operator",
                "pending_approval_count": 0,
                "session_state": "",
                "manual_tracking": "",
                "verified_external": False,
                "updated_at": str(job.get("updated_at") or job.get("created_at") or ""),
                "created_at": str(job.get("created_at") or ""),
                "is_job": True,
            }
        )

    q = str(query or "").strip().lower()
    if q:
        rows = [r for r in rows if q in " ".join([r["id"], r["company"], r["role"], r["country"], r["status"]]).lower()]
    if country:
        rows = [r for r in rows if r["country"].upper() == str(country).upper()]
    if status:
        rows = [r for r in rows if r["status"].upper() == str(status).upper()]

    reverse = str(direction).lower() != "asc"
    key = sort if sort in {"company", "role", "country", "status", "alignment", "updated_at", "base_resume"} else "updated_at"
    rows.sort(key=lambda r: (r.get(key) is None, r.get(key) if r.get(key) is not None else "", str(r.get("id") or "")), reverse=reverse)

    total = len(rows)
    page = 1 if unpaginated else max(1, int(page or 1))
    page_size = max(1, total) if unpaginated else max(1, min(200, int(page_size or 25)))
    start = (page - 1) * page_size
    counts = None
    if include_counts:
        inactive = {'SAVED', 'IGNORED', 'CANCELLED', 'APPLIED', 'INTERVIEW', 'OFFER', 'REJECTED', 'REJECTED_BY_EMPLOYER'}
        question_workflows = set()
        pending = 0
        for row in pending_questions:
            wid = str(row.get('workflow_id') or '')
            workflow = (graph_states.get(wid) or {}).get('workflow')
            current_status = str(getattr(getattr(workflow, 'status', None), 'value', '') or '')
            if current_status not in inactive:
                pending += 1
                question_workflows.add(wid)
        for case in cases:
            wid = str(case.get('workflow_id') or '')
            workflow = (graph_states.get(wid) or {}).get('workflow')
            if wid not in question_workflows and str(getattr(getattr(workflow, 'status', None), 'value', '') or '') in {'NEEDS_INPUT', 'FAILED'}:
                pending += 1
        counts = {'approvals': sum(pending_by_workflow.values()), 'needs_input': pending}
    page_rows = rows[start : start + page_size]
    if any(not row.get("is_job") for row in page_rows):
        pdf_index = _grid_pdf_index(pdf_rows)
    for row in page_rows:
        if not row.get("is_job") and row.get("id") in pdf_index:
            row.update(pdf_index[row["id"]])
    return {
        "ok": True,
        "rows": page_rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "capabilities": capabilities_payload(),
        **({"counts": counts} if counts is not None else {}),
    }


def recovery_inspection_payload(store: Any, approval_service: Any = None, event_store: Any = None) -> dict[str, Any]:
    """Phase 15: a redacted queue/reconciliation/observability snapshot."""
    if store is None:
        return {"ok": False, "error": "no workflow store configured"}
    from src.workflow.recovery import inspect

    return inspect(store, approval_service=approval_service, event_store=event_store)


def _evidence_rows(store: Any, workflow_id: str) -> dict[str, dict[str, Any]]:
    """Durable CandidateEvidence rows for a workflow, keyed by evidence id.

    Persisted by tailoring (``persist_tailoring`` → ``candidate_evidence``
    table). Lets the Pipeline view show the real supporting quote behind each
    EV reference instead of an opaque id.
    """
    rows: dict[str, dict[str, Any]] = {}
    wf=(store.load_graph_state(workflow_id) or {}).get("workflow")
    linked={eid for entry in getattr(getattr(wf,"candidate_match",None),"entries",[]) for eid in entry.evidence_ids}
    try:
        with store.transaction() as conn:
            found = conn.execute("SELECT evidence_id, payload_json FROM candidate_evidence").fetchall()
        for raw in found or []:
            row=dict(raw)
            if str(row.get("evidence_id") or "") not in linked:continue
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                continue
            rows[str(row.get("evidence_id") or "")] = {
                "evidence_id": str(row.get("evidence_id") or ""),
                "source_document": str(payload.get("source_document") or ""),
                "source_span": str(payload.get("source_span") or ""),
                "source_quote": str(payload.get("source_quote") or ""),
                "approved_skills": list(payload.get("approved_skills") or []),
            }
    except Exception:  # noqa: BLE001 - evidence lookup must never break the view
        return {}
    return rows


def _draft_tailoring_observability(draft, *, model_attempted=False):
    observation = dict((draft or {}).get("tailoring_observability") or {})
    if not draft or observation.get("source_binding_version"):
        return observation
    bullets = [bullet for section in draft.get("sections", [])
               if section.get("name", "").casefold() in {"experience", "projects"}
               for bullet in section.get("bullets", [])]
    if bullets and all(bullet.get("retained_from_source") for bullet in bullets):
        observation.update(bullets_changed=0, meaningful_jd_aligned_changes=0, details=[],
                           draft_origin="deterministic_fallback" if model_attempted else "deterministic")
        if model_attempted:
            observation["fallback_reason"] = "Model attempts were recorded. The saved deterministic draft preserves authored wording."
    return observation


def pipeline_payload(store: Any, workflow_id: str, *, job_lookup: Any = None) -> dict[str, Any]:
    """W8 (G19): everything the Pipeline view shows, computed server-side.

    Stages/attempts from ``node_attempts``, invocation summaries from durable
    ``LLM_INVOCATION`` event rows (no client inference — audit H5 lesson),
    policy flags, alignment gauge + loop counter, and the plain-language
    tailoring verdict that answers the acceptance question "why did tailoring
    change only 1 bullet?" for a historical run.
    """
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return {"ok": False, "error": f"workflow not found: {workflow_id}", "workflow_id": workflow_id}
    meta = _job_meta(job_lookup, workflow, workflow.job_id if workflow is not None else "")

    from src.workflow.visualizer import graph_metadata

    topology = graph_metadata()
    attempt_rows = store.list_node_attempts(workflow_id)
    attempts_by_stage: dict[str, list[dict[str, Any]]] = {}
    for row in attempt_rows:
        stage = str(getattr(row, "stage", "") or "")
        attempts_by_stage.setdefault(stage, []).append(
            {
                "attempt": int(getattr(row, "attempt", 0) or 0),
                "status": str(getattr(row, "status", "") or ""),
                "started_at": str(getattr(row, "started_at", "") or ""),
                "finished_at": str(getattr(row, "finished_at", "") or ""),
            }
        )
    current_stage = str(getattr(workflow, "current_stage", "") or "")
    current_index = topology_index(current_stage)
    stages = []
    for node in topology["nodes"]:
        stage_id = str(node["id"])
        stage_attempts = attempts_by_stage.get(stage_id, [])
        runs = len(stage_attempts)
        if stage_id in _topology_gates():
            if stage_id == "APPROVAL_GATE":
                state_label = "awaiting you" if str(getattr(getattr(workflow, "status", None), "value", "")) in {"WAITING_APPROVAL"} else "gate passed"
            else:
                state_label = "gate"
        elif runs:
            state_label = f"done x{runs}" if runs > 1 else "done"
        elif current_stage and stage_id == current_stage:
            state_label = "current"
        else:
            state_label = "pending"
        stages.append(
            {
                "id": stage_id,
                "index": int(node.get("index", 0)),
                "label": str(node.get("label", "")),
                "runs": runs,
                "state": state_label,
                "current": stage_id == current_stage,
                "gate": stage_id in _topology_gates(),
                "attempts": stage_attempts,
            }
        )

    # Invocation summaries from durable event rows (G4 sink → events table).
    invocations: list[dict[str, Any]] = []
    try:
        events = store.list_events(workflow_id=workflow_id, limit=200)
    except Exception:  # noqa: BLE001
        events = []
    for event in events:
        if str(event.get("event_type")) != "LLM_INVOCATION":
            continue
        try:
            payload = json.loads(event.get("payload_json") or "{}")
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            payload["occurred_at"] = str(event.get("occurred_at") or "")
            invocations.append(payload)
    invocations.sort(key=lambda item: str(item.get("occurred_at") or ""))
    invocation_count = len(invocations)
    model_calls = sum(1 for item in invocations if str(item.get("mode")) == "model")
    deterministic_calls = sum(1 for item in invocations if str(item.get("mode")) == "deterministic")
    failed_calls = sum(1 for item in invocations if not item.get("parsed_ok", True))

    # Policy verdict + flags.
    policy_result = getattr(workflow, "policy_result", None)
    policy_verdict = str(getattr(policy_result, "verdict", "") or "")
    policy_reasons = [str(r) for r in (getattr(policy_result, "reasons", []) or [])]
    jev = getattr(workflow, "jev_decision", None)
    jev_decision = str(getattr(jev, "decision", "") or getattr(jev, "decision_kind", "") or "")

    # Alignment gauge + ALIGN→TAILOR loop counter.
    alignment_report = state.get("alignment_report") if isinstance(state, dict) else None
    score = getattr(alignment_report, "aggregate_score", None) if alignment_report is not None else None
    score = float(score) if score is not None else None
    loops = 0
    floor = None
    below_floor_badge = ""
    loop_reasons: list[str] = []
    try:
        from src.workflow.graph import DEFAULT_MAX_ALIGNMENT_LOOPS, DEFAULT_MIN_JD_ALIGNMENT

        floor = float(DEFAULT_MIN_JD_ALIGNMENT) * 100
        loops = int(getattr(workflow, "attempts_by_stage", {}).get("EVALUATE_ALIGNMENT", 0) or 0)
    except Exception:  # noqa: BLE001
        loops = 0
    if score is not None and floor is not None and score < floor:
        below_floor_badge = "Below alignment floor — proceed with flags"
        loop_reasons.append(f"score {score:.0f}% below floor {floor:.0f}%")

    # Tailoring observability + the plain-language verdict (acceptance DoD).
    draft = None
    try:
        draft = store.latest_resume_draft(workflow_id)
    except Exception:  # noqa: BLE001
        draft = None
    obs = _draft_tailoring_observability(draft, model_attempted=any(
        call.get("stage") == "resume_tailoring" and call.get("mode") == "model" for call in invocations
    ))
    bullets_considered = int(obs.get("bullets_considered") or 0)
    bullets_changed = int(obs.get("bullets_changed") or 0)
    meaningful = int(obs.get("meaningful_jd_aligned_changes") or 0)
    if obs.get("draft_origin") and bullets_considered:
        tailoring_verdict = f"{bullets_changed} bullets rewritten. {meaningful} meaningful JD-aligned rewrites."
    elif bullets_considered:
        if meaningful == 0:
            tailoring_verdict = (
                f"Tailoring considered {bullets_considered} bullets and changed {bullets_changed}, but 0 changes were "
                "meaningful JD-aligned rewrites: your base resume already matched the JD's hard requirements "
                "with evidence-backed phrasing, so the conservative validator kept the original wording."
            )
        else:
            tailoring_verdict = (
                f"Tailoring changed {bullets_changed} of {bullets_considered} bullets; "
                f"{meaningful} were meaningful JD-aligned rewrites (the rest were wording-level only)."
            )
    else:
        tailoring_verdict = "Tailoring has not run yet for this workflow."
    jd_terms_applied = [str(t) for t in (obs.get("jd_terms_applied") or [])]
    enhanced_terms = [str(t) for t in (obs.get("enhanced_keywords") or [])]

    claim_issues = _claim_issues(state)
    evidence_index = _evidence_rows(store, workflow_id)
    flags = []
    for issue in claim_issues:
        for span in issue.get("unsupported_spans", [])[:3]:
            flags.append(
                {
                    "span": span,
                    "reason": issue.get("status", ""),
                    "section": issue.get("section", ""),
                }
            )

    return {
        "ok": True,
        "workflow_id": workflow_id,
        "company": str(meta.get("company") or ""),
        "role": str(meta.get("title") or ""),
        "country": _country_context(workflow)["country"],
        "execution_mode": str(getattr(getattr(workflow, "execution_mode", None), "value", "") or ""),
        "status": str(getattr(getattr(workflow, "status", None), "value", "") or ""),
        "current_stage": current_stage,
        "mode": capabilities_payload().get("llm_mode", "deterministic"),
        "graph_version": topology.get("graph_version", ""),
        "stages": stages,
        "attempts_by_stage": attempts_by_stage,
        "loop_counter": {"alignment_evaluations": loops, "max_alignment_loops": 2, "below_floor_badge": below_floor_badge, "reasons": loop_reasons},
        "invocations": invocations,
        "invocation_summary": {"total": invocation_count, "model": model_calls, "deterministic": deterministic_calls, "failed": failed_calls},
        "policy": {"verdict": policy_verdict, "reasons": policy_reasons, "jev_decision": jev_decision},
        "alignment": {"score": score, "floor": floor, "below_floor": bool(score is not None and floor is not None and score < floor), "breakdown": _alignment_payload(alignment_report)},
        "tailoring": {
            "bullets_considered": bullets_considered,
            "bullets_changed": bullets_changed,
            "meaningful_jd_aligned_changes": meaningful,
            "verdict": tailoring_verdict,
            "draft_origin": obs.get("draft_origin", ""),
            "fallback_reason": obs.get("fallback_reason", ""),
            "jd_terms_applied": jd_terms_applied,
            "enhanced_keywords": enhanced_terms,
        },
        "flags": flags,
        "flag_count": len(flags),
        "evidence": evidence_index,
        "approval_state": "awaiting" if str(getattr(getattr(workflow, "status", None), "value", "")) in {"WAITING_APPROVAL"} else "",
        "raw_state_available": True,
    }


def topology_index(stage: str) -> int:
    try:
        from src.workflow.graph import NODE_ORDER

        return NODE_ORDER.index(stage) if stage in NODE_ORDER else -1
    except Exception:  # noqa: BLE001
        return -1


def _topology_gates() -> set[str]:
    """Human-gate stages (doc 03 §3.6: APPROVAL_GATE + OUTREACH_GATE)."""
    return {"APPROVAL_GATE", "OUTREACH_GATE"}


def proof_payload(store: Any, workflow_id: str, *, job_lookup: Any = None) -> dict[str, Any]:
    """W7 (A.2.3): read-only proof panel payload mirroring mockup-1's structured JSON.

    ``source`` / ``base_resume`` / ``extracted`` / ``alignment`` follow the
    mockup's four sections and report only what the durable store actually
    holds — a missing section is ``None`` (never a fabricated value). The
    projection reuses the artifact preview boundary (``previews.py``) so the
    immutable-version notes stay single-sourced.
    """
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return {"ok": False, "error": f"workflow not found: {workflow_id}", "workflow_id": workflow_id}
    meta = _job_meta(job_lookup, workflow, workflow.job_id if workflow is not None else "")
    jd = getattr(workflow, "jd", None)
    source: dict[str, Any] | None = None
    if jd is not None:
        analysis = getattr(workflow, "jd_analysis", None)
        requirements = list(getattr(analysis, "requirements", []) or [])
        required = [str(r.requirement_id) for r in requirements if getattr(getattr(r, "kind", None), "value", "") == "REQUIRED"]
        preferred = [str(r.requirement_id) for r in requirements if getattr(getattr(r, "kind", None), "value", "") == "PREFERRED"]
        source = {
            "url": str(getattr(getattr(jd, "source", None), "original_url", "") or meta.get("url", "")),
            "snapshot_id": str(getattr(jd, "source_hash", "") or ""),
            "ats": str(getattr(getattr(jd, "source", None), "ats", "") or ""),
            "company": str(getattr(getattr(jd, "content", None), "company", "") or meta.get("company", "")),
            "title": str(getattr(getattr(jd, "content", None), "title", "") or meta.get("title", "")),
            "requirements": {"required": required, "preferred": preferred},
        }
    country = resume_country_code(workflow)
    domain = ""
    try:
        domain = _selected_domain(workflow)
    except Exception:  # noqa: BLE001
        domain = ""
    draft = None
    try:
        draft = store.latest_resume_draft(workflow_id)
    except Exception:  # noqa: BLE001
        draft = None
    profile_id = ""
    if draft and country:
        try:
            profile_id = base_resume_used(store, workflow_id, country, domain)
        except Exception:  # noqa: BLE001
            profile_id = ""
    base_resume: dict[str, Any] | None = {
        "profile_id": profile_id,
        "country_code": country,
        "domain_id": domain,
        "version": int(getattr(workflow, "candidate_profile_version", 0) or 0),
        "evidence_version": str(getattr(workflow, "candidate_evidence_version", "") or ""),
        "state": base_resume_status(store, workflow_id, workflow),
    }
    matches = {str(getattr(entry, "requirement_id", "")): entry for entry in (getattr(getattr(workflow, "candidate_match", None), "entries", []) or [])}
    analysis = getattr(workflow, "jd_analysis", None)
    extracted: dict[str, Any] | None = None
    if analysis is not None:
        extracted = {
            "requirements": [
                {
                    "requirement_id": str(requirement.requirement_id),
                    "text": str(requirement.text),
                    "kind": str(getattr(getattr(requirement, "kind", None), "value", "") or ""),
                    "status": str(getattr(getattr(matches.get(str(requirement.requirement_id)), "status", None), "value", "NOT_EVALUATED") or "NOT_EVALUATED"),
                    "evidence_ids": list(getattr(matches.get(str(requirement.requirement_id)), "evidence_ids", []) or []),
                    "matched_terms": list(getattr(matches.get(str(requirement.requirement_id)), "matched_terms", []) or []),
                    "adjacency_used": str(getattr(matches.get(str(requirement.requirement_id)), "adjacency_used", "") or ""),
                }
                for requirement in (getattr(analysis, "requirements", []) or [])
            ]
        }
    alignment: dict[str, Any] | None = _alignment_payload(state.get("alignment_report")) if isinstance(state, dict) else None
    try:
        preview = artifact_preview(state)
    except Exception:  # noqa: BLE001
        preview = None
    return {
        "ok": True,
        "workflow_id": workflow_id,
        "schema": "proof-panel/v1",
        "source": source,
        "base_resume": base_resume,
        "extracted": extracted,
        "alignment": alignment,
        "artifact_preview": preview,
        "evidence": {k:v for k,v in _evidence_rows(store,workflow_id).items() if k in {eid for match in getattr(getattr(workflow,"candidate_match",None),"entries",[]) for eid in match.evidence_ids}},
    }


def job_detail(store: Any, approval_service: Any, workflow_id: str, *, job_lookup: Any = None) -> dict[str, Any]:
    """Drawer payload: workflow view + audit trail + evidence + traceability."""
    view = _workflow_view(store, approval_service, workflow_id)
    if view is None:
        return {"ok": False, "error": f"workflow not found: {workflow_id}"}
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    meta = _job_meta(job_lookup, workflow, workflow.job_id if workflow is not None else "")
    attempts = store.list_node_attempts(workflow_id)
    events = store.list_events(workflow_id=workflow_id, limit=100)
    view["job"] = meta
    view["audit"] = [
        {
            "stage": attempt.stage,
            "attempt": attempt.attempt,
            "status": attempt.status,
            "started_at": attempt.started_at,
            "finished_at": attempt.finished_at,
        }
        for attempt in attempts
    ]
    view["events"] = [
        {"event_type": e.get("event_type", ""), "occurred_at": e.get("occurred_at", ""), "payload": e.get("payload_json", "")}
        for e in events
    ]
    artifacts = store.list_artifacts(workflow_id=workflow_id)
    pdf_artifact = next((row for row in reversed(artifacts) if row.get("kind") == "resume_pdf"), None)
    if pdf_artifact is None:
        pdf_artifact = next((row for row in reversed(artifacts) if row.get("kind") == "resume_review_pdf"), None)
    if pdf_artifact is not None:
        try:
            metadata = json.loads(pdf_artifact.get("metadata_json") or "{}")
        except (TypeError, ValueError):
            metadata = {}
        if not isinstance(metadata, dict):
            metadata = {}
        view["pdf_artifact_id"] = pdf_artifact.get("artifact_id", "")
        view["pdf_url"] = f"/api/artifacts/{Path(str(pdf_artifact.get('ref') or '')).name}"
        view["pdf_review_only"] = pdf_artifact.get("kind") == "resume_review_pdf"
        if not view["pdf_review_only"]:
            from src.workflow.resume_provenance import verify_resume_binding
            valid,reason=verify_resume_binding(store,workflow,pdf_artifact)
            view["pdf_review_only"]=not valid
            view["pdf_blocker"]=reason
        view["pdf_digest"]=pdf_artifact.get("digest", "")
        view["pdf_provenance"] = metadata.get("resume_binding") or {}
        view["pdf_review_revision"] = (view["pdf_provenance"].get("approval_revision")
                                       or (metadata.get("review_request") or {}).get("request_revision"))
        view["original_bullets"] = list(metadata.get("original_bullets") or [])
        view["tailored_bullets"] = list(metadata.get("tailored_bullets") or [])
    else:
        view["pdf_artifact_id"] = ""
        view["pdf_url"] = ""
        view["pdf_review_only"] = False
        view["original_bullets"] = []
        view["tailored_bullets"] = []

    # --- Dynamic resume diff (parsed base resume + persisted tailored draft) ---
    try:
        draft = store.latest_resume_draft(workflow_id)
    except Exception:  # noqa: BLE001
        draft = None
    view["resume_diff"] = []
    view["resume_preview_url"] = ""
    view["fonts"] = (draft or {}).get("fonts") or {}
    if draft:
        # On-demand tailored-PDF preview: available as soon as a draft exists,
        # independent of whether the worker has recorded a final artifact yet.
        view["resume_preview_url"] = f"/api/workflows/{workflow_id}/resume-preview.pdf"
        base_path = None
        country = resume_country_code(workflow)
        try:
            from src.workflow.artifacts import resolve_base_resume

            base_path = __import__("src.workflow.intake_profiles",fromlist=["workflow_base"]).workflow_base(workflow,country,_selected_domain(workflow)) if getattr(workflow,"intake_profile_binding",{}) else resolve_base_resume(country, _selected_domain(workflow))
        except Exception:  # noqa: BLE001
            base_path = None
        try:
            from src.workflow.review import build_resume_diff

            view["resume_diff"] = build_resume_diff(base_path, draft)
        except Exception:  # noqa: BLE001
            view["resume_diff"] = []

    # --- Alignment breakdown (exact required/preferred math) ---
    try:
        from src.workflow.review import build_alignment_breakdown, ensure_alignment

        report = ensure_alignment(store, workflow_id, state)
        view["alignment_breakdown"] = build_alignment_breakdown(report, getattr(workflow, "jd_analysis", None))
    except Exception:  # noqa: BLE001
        view["alignment_breakdown"] = None

    # --- Semantic agent audit trail ---
    semantic: list[dict[str, Any]] = []
    for event in events:
        if str(event.get("event_type")) != "AGENT_AUDIT":
            continue
        try:
            payload = json.loads(event.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        if isinstance(payload, dict) and payload.get("message"):
            semantic.append(
                {
                    "actor": str(payload.get("actor") or "AGENT"),
                    "message": str(payload.get("message") or ""),
                    "occurred_at": str(event.get("occurred_at") or ""),
                }
            )
    try:
        from src.workflow.review import semantic_audit_entries

        derived = semantic_audit_entries(state, draft)
    except Exception:  # noqa: BLE001
        derived = []
    derived_by_actor = {str(entry.get("actor") or ""): entry for entry in derived if entry.get("actor")}
    semantic = [entry for entry in semantic if str(entry.get("actor") or "") not in derived_by_actor]
    semantic.extend(derived_by_actor.values())
    # Display in pipeline order (recorded events share a timestamp).
    _actor_order = {
        "JD_EXTRACTOR": 0,
        "JD_ANALYZER": 1,
        "JD_SNAPSHOT": 2,
        "CANDIDATE_MATCHER": 3,
        "RESUME_TAILOR": 4,
        "CLAIM_VALIDATOR": 5,
        "ALIGNMENT": 6,
        "RENDERER": 7,
    }
    semantic.sort(key=lambda entry: _actor_order.get(str(entry.get("actor") or ""), 99))
    view["audit_log"] = semantic

    # Persisted JD snapshot (technical skills/responsibilities). Survives URL expiry.
    try:
        from src.workflow.review import build_jd_snapshot

        view["jd_snapshot"] = build_jd_snapshot(getattr(workflow, "jd_analysis", None)) if workflow is not None else None
        if view["jd_snapshot"] is not None and workflow is not None:
            analysis = getattr(workflow, "jd_analysis", None)
            matches = {
                str(entry.requirement_id): entry
                for entry in (getattr(workflow.candidate_match, "entries", []) or [])
            }
            view["jd_snapshot"]["requirements"] = [
                {
                    "requirement_id": requirement.requirement_id,
                    "text": requirement.text,
                    "kind": requirement.kind.value,
                    "skills": list(requirement.skills),
                    "tools": list(requirement.tools),
                    "status": getattr(matches.get(requirement.requirement_id, None), "status", None).value
                    if matches.get(requirement.requirement_id, None) is not None
                    else "NOT_EVALUATED",
                    "evidence_ids": list(getattr(matches.get(requirement.requirement_id, None), "evidence_ids", []) or []),
                    # W2 (G6): named terms + adjacency path for the Evidence tab.
                    "matched_terms": list(getattr(matches.get(requirement.requirement_id, None), "matched_terms", []) or []),
                    "adjacency_used": str(getattr(matches.get(requirement.requirement_id, None), "adjacency_used", "") or ""),
                    "rationale": str(getattr(matches.get(requirement.requirement_id, None), "rationale", "") or ""),
                }
                for requirement in (getattr(analysis, "requirements", []) or [])
            ]
            view["candidate_matches"] = view["jd_snapshot"]["requirements"]
    except Exception:  # noqa: BLE001
        view["jd_snapshot"] = None

    # Base Resume Used + canonical status options for the UI dropdowns.
    _country = resume_country_code(workflow)
    view["base_resume_used"] = base_resume_used(store, workflow_id, _country)
    view["base_resume_profile_id"] = view["base_resume_used"]
    view["base_resume_status"] = base_resume_status(store, workflow_id, workflow)
    invocations = [_json_value(event.get("payload_json"), {}) for event in events
                   if event.get("event_type") == "LLM_INVOCATION"]
    view["tailoring_observability"] = _draft_tailoring_observability(draft, model_attempted=any(
        isinstance(call, dict) and call.get("stage") == "resume_tailoring" and call.get("mode") == "model"
        for call in invocations
    ))
    view["status_options"] = STATUS_OPTIONS

    view["audit_trail"] = [
        f"{a.get('started_at', '')} {a.get('stage', '')} · attempt {a.get('attempt', '')} · {a.get('status', '')}".strip()
        for a in view["audit"]
    ] + [
        f"{e.get('occurred_at', '')} {e.get('event_type', '')}".strip()
        for e in view["events"]
    ]
    if workflow is not None and workflow.jd is not None:
        view["source"] = {
            "url": workflow.jd.source.original_url,
            "resolved_url": workflow.jd.source.resolved_url,
            "ats": workflow.jd.source.ats,
            "status": workflow.jd.status.value,
            "method": workflow.jd.method.value,
            "source_hash": workflow.jd.source_hash,
            "diagnostics": [d.reason for d in workflow.jd.diagnostics],
        }
    else:
        view["source"] = None
    # W9 (H5): shared view models ride in the payload — the frontend renders
    # them instead of recomputing business rules in the browser.
    view["view_models"] = {
        "next_action": presentation.next_action(view),
        "pdf_trust": presentation.pdf_trust(view),
    }
    return view


__all__ = [
    "STATUS_PHRASE",
    "capabilities_payload",
    "load_ui_settings",
    "save_ui_settings",
    "approval_projection",
    "approvals_payload",
    "needs_input_payload",
    "application_payload",
    "home_payload",
    "health_payload",
    "durable_approvals",
    "workflow_status_payload",
    "workflows_list_payload",
    "grid_rows",
    "job_detail",
    "proof_payload",
    "pipeline_payload",
    "recovery_inspection_payload",
]


def outcome_projection(workflow,receipts,submissions):
    """Do not upgrade manual intent, dry-run artifacts or uncertainty into receipt proof."""
    history=[]
    for receipt in receipts:
        verified=receipt.get('action')=='submit_application' and receipt.get('status')=='confirmed' and bool(receipt.get('confirmation_ref'))
        status='VERIFIED' if verified else 'DRY_RUN' if receipt.get('status')=='dry_run' else 'RECONCILING' if receipt.get('status')=='reconciling' else 'UNVERIFIED'
        history.append({'status':status,'verified_external':verified,'receipt_id':receipt.get('receipt_id'),
                        'plan_id':receipt.get('plan_id'),'confirmation_ref':receipt.get('confirmation_ref') if verified else '',
                        'label':'Verified external submission' if verified else 'Internal dry run — not submitted' if status=='DRY_RUN' else 'Uncertain — reconcile before retry' if status=='RECONCILING' else 'Unverified historical record'})
    current=str(getattr(workflow.status,'value',workflow.status)).strip().upper()
    verified_external=any(h['verified_external'] for h in history)
    return {'manual_tracking':current if current in MANUAL_TRACKING_STATUSES else '',
            'manual_label':('Manually tracked Applied — see independent verified receipt evidence' if verified_external else 'Manually tracked Applied — no verified receipt') if current=='APPLIED' else '',
            'execution_status':str(getattr(getattr(workflow,'application_result',None),'status','') or ''),
            'history':history,'requires_reconciliation':any(s.get('status') in {'submitted','reconciling'} for s in submissions),
            'verified_external':verified_external}
