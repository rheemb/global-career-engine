"""Shared application-lifecycle control services (Phase 5).

These are the framework-agnostic operations behind the human-in-the-loop
application flow: final-plan review, ``APPLICATION_SUBMIT`` approval creation,
Needs-Input answering, and authorized submission. Both control planes (the Web
UI ``ui_server`` and the Telegram adapter) call exactly these functions, so no
business logic is duplicated in a chat adapter.

Hard rules (unchanged):
- this module never sends Telegram messages, never runs a browser directly, and
  never submits outside the authorized :class:`ApplicationExecutor` boundary;
- final submission only happens through an ``APPROVED`` ``APPLICATION_SUBMIT``
  approval plus a bound execution grant and the exact plan digest;
- live submit is disabled by default (dry-run).
"""

from __future__ import annotations

import json
import os
import sqlite3
import copy
from typing import Any

from src.workflow.domain import (
    ApprovalContext,
    ApprovalRequest,
    ApprovalType,
    ExecutionMode,
    TargetCountry,
    WorkflowStatus,
)

TELEGRAM_CHANNEL = "telegram"


def _job_meta(job_lookup: Any, workflow: Any, job_id: str) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    if job_lookup is not None and job_id:
        try:
            meta = dict(job_lookup(job_id) or {})
        except Exception:  # noqa: BLE001
            meta = {}
    if workflow is not None and getattr(workflow, "jd", None) is not None:
        meta.setdefault("company", workflow.jd.content.company)
        meta.setdefault("title", workflow.jd.content.title)
        meta.setdefault("url", workflow.jd.source.original_url)
        meta.setdefault("location", workflow.jd.content.location)
    return meta


def _context_extra(approval_row: dict[str, Any]) -> dict[str, Any]:
    try:
        context = json.loads(approval_row.get("context_json") or "{}")
    except (TypeError, ValueError):
        context = {}
    if not isinstance(context, dict):
        return {}
    extra = context.get("extra") or {}
    return dict(extra) if isinstance(extra, dict) else {}


# ---------------------------------------------------------------------------
# Review summaries
# ---------------------------------------------------------------------------


def workflow_review(store: Any, approval_service: Any, workflow_id: str, *, job_lookup: Any = None) -> dict[str, Any]:
    """A compact, honest review summary of a workflow's preparation state."""
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return {"ok": False, "error": f"workflow not found: {workflow_id}", "workflow_id": workflow_id}
    meta = _job_meta(job_lookup, workflow, getattr(workflow, "job_id", "") or "")

    match = getattr(workflow, "candidate_match", None)
    requirement_text: dict[str, str] = {}
    analysis = getattr(workflow, "jd_analysis", None)
    if analysis is not None:
        for requirement in getattr(analysis, "requirements", []) or []:
            requirement_text[str(getattr(requirement, "requirement_id", ""))] = str(getattr(requirement, "text", ""))
    gaps: list[dict[str, str]] = []
    if match is not None:
        for entry in getattr(match, "entries", []) or []:
            status = getattr(getattr(entry, "status", None), "value", getattr(entry, "status", ""))
            if str(status).upper() in {"PARTIAL", "MISSING"}:
                req_id = str(getattr(entry, "requirement_id", ""))
                gaps.append({"status": str(status).upper(), "text": requirement_text.get(req_id, req_id)})

    alignment = state.get("alignment_report") if isinstance(state, dict) else None
    versions = list(getattr(workflow, "resume_versions", []) or [])
    latest_version = versions[-1] if versions else None
    profile = str(getattr(workflow, "selected_profile_domain", "") or getattr(workflow, "selected_profile_id", "") or "")

    return {
        "ok": True,
        "workflow_id": workflow_id,
        "company": str(meta.get("company") or ""),
        "role": str(meta.get("title") or ""),
        "location": str(meta.get("location") or meta.get("country") or ""),
        "match": getattr(getattr(match, "overall", None), "value", "") if match is not None else "",
        "profile": profile,
        "alignment": getattr(alignment, "aggregate_score", None) if alignment is not None else None,
        "gaps": gaps,
        "resume_version": len(versions),
        "resume_digest": str(getattr(latest_version, "digest", "")) if latest_version is not None else "",
        "status": getattr(getattr(workflow, "status", None), "value", getattr(workflow, "status", "")),
    }


def final_review(store: Any, approval_service: Any, workflow_id: str, *, job_lookup: Any = None) -> dict[str, Any] | None:
    """The final ``ApplicationPlan`` review payload for a workflow, or ``None``."""
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    from src.workflow.previews import application_plan_review

    builder = ApplicationPlanBuilder(store)
    plan = builder.latest_plan(workflow_id)
    if plan is None:
        return None
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    meta = _job_meta(job_lookup, workflow, getattr(workflow, "job_id", "") or "")
    from src.workflow.domain import display_country

    return application_plan_review(
        plan,
        company=str(meta.get("company") or ""),
        role=str(meta.get("title") or ""),
        country=display_country(workflow),
    )


def _invalid_plan_answer(plan: Any) -> bool:
    if plan.unresolved_questions:
        return True
    for field in plan.prepared_fields:
        item = field if isinstance(field, dict) else field.model_dump(mode="json")
        value = item.get("answer")
        if item.get("required") and (value is None or value == "" or isinstance(value, dict)):
            return True
    return any(answer.answer.strip().lower() in {"[object object]", "none"} for answer in plan.answers)


# ---------------------------------------------------------------------------
# Needs Input
# ---------------------------------------------------------------------------


def answer_question(store: Any, approval_service: Any, question_id: str, body: dict[str, Any], *, defer_preparation: bool = False) -> tuple[int, dict[str, Any]]:
    """Resolve a pending application question through the shared service."""
    from src.workflow.application_questions import ApplicationQuestionError, ApplicationQuestionService

    try:
        service = ApplicationQuestionService(store)
        resolve = service.correct_question if body.get('correct_existing') is True else service.resolve_question
        result = resolve(
            question_id,
            body.get("value"),
            workflow_id=str(body.get("workflow_id") or ""),
            actor_id=str(body.get("actor") or "human"),
            save_for_future_use=body.get("save_for_future_use"),
            canonical_key=str(body.get("canonical_key") or ""),
            expected_options_hash=str(body.get('options_hash') or ''),
            reuse_scope=body.get('reuse_scope'),
            approved_aliases=body.get('approved_aliases'),
        )
    except ApplicationQuestionError as exc:
        payload: dict[str, Any] = {"ok": False, "error": str(exc), "question_id": question_id}
        if 'options changed' in str(exc):
            from src.workflow import ui_data

            payload['refreshed_question'] = next(
                (card for card in ui_data.needs_input_payload(store).get('questions', [])
                 if card.get('question_id') == question_id),
                None,
            )
        return 409, payload
    payload: dict[str, Any] = {"ok": True, **result}
    workflow_id = str(body.get("workflow_id") or result.get("workflow_id") or "")
    if workflow_id and not defer_preparation:
        from src.workflow import ui_data

        payload["workflow"] = ui_data.workflow_status_payload(store, approval_service, workflow_id)
    # Both control planes (Web UI and Telegram) share this function, so a
    # resolved answer durably re-queues preparation — W5 (G12): BATCHED, once
    # per workflow, not per question. The workflow-level dedupe key (released
    # when a prep run terminates) keeps one live batch per workflow while
    # answers keep arriving; answering never auto-re-preps an incomplete batch.
    if not defer_preparation and str(result.get("status") or "") == "resolved":
        try:
            from src.workflow.application_questions import ApplicationQuestionService
            from src.workflow.worker import COMMAND_PREPARE

            pending = ApplicationQuestionService(store).list_questions(workflow_id)
            remaining = sum(1 for row in pending if int(row.get('required') or 0)
                            and str(row.get("status") or "") in {"needs_input", "ambiguous"})
            if remaining:
                payload["preparation_queued"] = False
                payload["batch_collecting"] = True
                payload["pending_questions"] = remaining
            else:
                store.enqueue_command(
                    COMMAND_PREPARE,
                    workflow_id=workflow_id,
                    payload={},
                    dedupe_key=f"prepare-batch:{workflow_id}",
                )
                payload["preparation_queued"] = True
                payload["batch_collecting"] = False
        except Exception:  # noqa: BLE001 - answering remains authoritative
            payload["preparation_queued"] = False
    return 200, payload


# ---------------------------------------------------------------------------
# Final submission approval
# ---------------------------------------------------------------------------


def answer_questions_batch(store: Any, approval_service: Any, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    """W5 (G12): Save All — resolve a grouped answer session in one call.

    ``body["answers"]`` maps question_id -> {"value": ..., "save_for_future_use": bool}.
    Each answer runs through the same per-question validation as the single
    route; an invalid entry does not abort the batch (it is reported and the
    question stays pending — an honest partial success). When nothing is left
    pending, exactly ONE batch preparation is enqueued for the workflow.
    """
    from src.workflow.application_questions import ApplicationQuestionService
    if body.get('snapshot_id') is not None:
        from src.workflow.question_sessions import submit
        return submit(store, approval_service, body)

    entries = body.get("answers")
    if not isinstance(entries, dict) or not entries:
        return 400, {"ok": False, "error": "answers must be a non-empty mapping of question_id -> answer"}
    results: dict[str, Any] = {}
    workflow_id = str(body.get("workflow_id") or "")
    resolved_count = 0
    # S4.2: when the client sends the snapshot it rendered, only those questions
    # may be saved, each pinned to the outer application and its displayed
    # options. Without a snapshot the legacy behaviour is unchanged.
    snapshot = body.get("snapshot")
    if snapshot is not None:
        if not isinstance(snapshot, dict) or not workflow_id:
            return 400, {"ok": False, "error": "a snapshot requires an outer workflow_id and a mapping of question_id -> options_hash"}
        if not isinstance(snapshot.get("questions"), dict):
            return 400, {"ok": False, "error": "snapshot.questions must be a mapping of question_id -> options_hash"}
    for question_id, entry in entries.items():
        entry_body = dict(entry) if isinstance(entry, dict) else {"value": entry}
        question = ApplicationQuestionService(store).get_question(str(question_id))
        if snapshot is not None:
            shown = snapshot["questions"]
            if str(question_id) not in shown:
                results[str(question_id)] = {"status": 409, "ok": False, "error": "question was not in the reviewed list; reload before saving"}
                continue
            if question is not None and str(question.get("workflow_id") or "") != workflow_id:
                results[str(question_id)] = {"status": 409, "ok": False, "error": "question belongs to a different application"}
                continue
            if str(entry_body.get("workflow_id") or workflow_id) != workflow_id:
                results[str(question_id)] = {"status": 409, "ok": False, "error": "an entry cannot change its application"}
                continue
            entry_body["options_hash"] = str(shown[str(question_id)] or "")
        if (question is not None and not int(question.get('required') or 0)
                and entry_body.get('value') in (None, '', [])):
            results[str(question_id)] = {'status': 200, 'ok': True, 'skipped_optional': True}
            continue
        entry_body.setdefault("workflow_id", workflow_id)
        if body.get("actor"):
            entry_body.setdefault("actor", body["actor"])
        status, result = answer_question(store, approval_service, str(question_id), entry_body)
        results[str(question_id)] = {"status": status, **{k: v for k, v in result.items() if k in {"ok", "error", "workflow_id", "refreshed_question", "reuse_status"}}}
        if status == 200 and str(result.get("workflow") or "") != "skipped":
            resolved_count += 1
        if not workflow_id:
            workflow_id = str(result.get("workflow_id") or "")
    pending = ApplicationQuestionService(store).list_questions(workflow_id) if workflow_id else []
    remaining = sum(1 for row in pending if int(row.get('required') or 0)
                    and str(row.get("status") or "") in {"needs_input", "ambiguous"})
    batch_enqueued = False
    if workflow_id and not remaining:
        try:
            from src.workflow.worker import COMMAND_PREPARE

            store.enqueue_command(
                COMMAND_PREPARE,
                workflow_id=workflow_id,
                payload={},
                dedupe_key=f"prepare-batch:{workflow_id}",
            )
            batch_enqueued = True
        except Exception:  # noqa: BLE001 - answering remains authoritative
            batch_enqueued = False
    return 200, {
        "ok": True,
        "results": results,
        "resolved": resolved_count,
        "pending_questions": remaining,
        "preparation_queued": batch_enqueued,
        "batch_collecting": bool(remaining),
    }


def request_submit_approval(store: Any, approval_service: Any, plan_id: str) -> tuple[int, dict[str, Any]]:
    """Create an ``APPLICATION_SUBMIT`` approval bound to the exact plan."""
    from src.workflow.application_plan_builder import ApplicationPlanBuilder
    from src.workflow import ui_data

    builder = ApplicationPlanBuilder(store)
    plan = builder.get_plan(plan_id)
    if plan is None:
        return 404, {"ok": False, "error": f"plan not found: {plan_id}"}
    latest = builder.latest_plan(plan.workflow_id)
    if latest is not None and latest.plan_digest != plan.plan_digest:
        return 409, {
            "ok": False,
            "error": "plan changed; review latest plan before submit",
            "latest_plan_id": latest.plan_id,
            "latest_digest": latest.plan_digest,
        }
    if _invalid_plan_answer(plan):
        return 409, {"ok": False, "error": "plan contains an invalid answer; prepare a new plan before submit"}
    from src.workflow.approval_readiness import final_readiness
    blockers=final_readiness(store,plan,retire_changed=True)
    if blockers:return 409,{"ok":False,"error":"; ".join(blockers),"blockers":blockers,"gate_kind":"FINAL_SUBMIT"}
    request = ApprovalRequest(
        workflow_id=plan.workflow_id,
        job_id=plan.job_id,
        application_case_id=plan.application_case_id,
        approval_type=ApprovalType.APPLICATION_SUBMIT,
        execution_mode=ExecutionMode(plan.execution_mode),
        target_country=TargetCountry(plan.target_country),
        requested_action=plan.plan_digest,
        context=ApprovalContext(
            summary=f"Final application submit approval for plan v{plan.plan_version}",
            artifact_digest=plan.plan_digest,
            artifact_refs=[plan.plan_id],
            extra={"plan_id": plan.plan_id, "plan_version": plan.plan_version, "plan_digest": plan.plan_digest, "resume_digest": plan.resume_digest},
        ),
        request_revision=plan.plan_version,
    )
    stored = approval_service.create_request(request)
    return 200, {"ok": True, "approval": ui_data.approval_projection(approval_service.get_row(stored.approval_id) or {})}


# ---------------------------------------------------------------------------
# Authorized execution
# ---------------------------------------------------------------------------


def execute_approved_application(store: Any, approval_service: Any, approval_row: dict[str, Any], *, executor: Any = None) -> dict[str, Any]:
    """Execute an ``APPLICATION_SUBMIT`` approval through ``ApplicationExecutor`` only."""
    durable=approval_service.get_row(str(approval_row.get('approval_id') or '')) or {}
    if durable.get('status')!='APPROVED' or durable.get('approval_type')!='APPLICATION_SUBMIT':
        return {'executed':False,'status':'BLOCKED','stale':durable.get('status') in {'SUPERSEDED','EXPIRED'},'reason':'Final approval is stale/superseded; review the current plan' if durable.get('status') in {'SUPERSEDED','EXPIRED'} else 'A durable approved final-submission identity is required'}
    approval_row=durable
    extra = _context_extra(approval_row)
    plan_id = str(extra.get("plan_id") or "")
    if not plan_id:
        return {"executed": False, "reason": "approval has no bound plan_id"}
    try:
        from src.workflow.application_plan_builder import ApplicationPlanBuilder
        from src.workflow.application_executor import ApplicationExecutor

        builder = ApplicationPlanBuilder(store)
        plan = builder.get_plan(plan_id)
        if plan is None:
            return {"executed": False, "reason": f"plan not found: {plan_id}"}
        if _invalid_plan_answer(plan):
            return {"executed": False, "status": "BLOCKED", "reason": "plan contains an invalid or unconfirmed answer; prepare a new plan"}
        # Stale-plan guard: never submit a plan that is no longer the latest.
        # Both id and digest must match (consistent with request_submit_approval).
        latest = builder.latest_plan(plan.workflow_id)
        if latest is not None and (latest.plan_id != plan.plan_id or latest.plan_digest != plan.plan_digest):
            return {
                "executed": False,
                "stale": True,
                "reason": "Application changed since this approval was created. Please review the updated plan.",
                "latest_plan_id": latest.plan_id,
            }
        from src.workflow.approval_readiness import readiness
        check=readiness(store,approval_row,retire_changed=True)
        if not check["ready"]:return {"executed":False,"status":"BLOCKED","reason":"; ".join(check["blockers"]),"blockers":check["blockers"]}
        if executor is None:
            executor = ApplicationExecutor(store=store, approval_service=approval_service, dry_run=True, live_enabled=False)
        # G4 session 3 (2026-10-12): the live gate requires a candidate profile
        # built exactly like preparation builds it (human > vault > base
        # resume). Build it only for a live-enabled executor — the dry-run
        # path stays profile-free and unchanged.
        profile = None
        live_capable = bool(getattr(executor, "live_enabled", False)) and not bool(getattr(executor, "dry_run", True))
        if live_capable:
            try:
                from src.workflow.worker import _live_submit_profile

                state_for_profile = store.load_graph_state(plan.workflow_id) or {}
                workflow_for_profile = state_for_profile.get("workflow")
                if workflow_for_profile is not None:
                    profile = _live_submit_profile(store, workflow_for_profile)
            except Exception:  # noqa: BLE001 - no profile → the executor's own honest BLOCKED
                profile = None
        # Only a built profile is forwarded — fake/standalone executors keep
        # their exact call signature, and the executor's own "live submit
        # requires a candidate profile" block stays the honest failure when
        # the profile could not be constructed.
        exec_kwargs: dict[str, Any] = {
            "approval_service": approval_service,
            "submit": True,
            "approval_id": str(approval_row.get("approval_id") or ""),
        }
        if profile is not None:
            exec_kwargs["profile"] = profile
        result = executor.execute(plan, **exec_kwargs)
        state = store.load_graph_state(plan.workflow_id) or {}
        workflow = state.get("workflow")
        if workflow is not None and hasattr(executor, "application_result"):
            workflow = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
            workflow.application_result = executor.application_result(result)
            store.save_checkpoint(
                workflow.workflow_id,
                workflow.thread_id or workflow.workflow_id,
                {**state, "workflow": workflow},
                command_id="application-submit",
            )
        return {
            "executed": True,
            "status": result.status,
            "plan_id": result.plan_id,
            "receipt_id": result.receipt_id,
            "confirmation_ref": result.confirmation_ref,
            "reason": result.reason,
            "browser_called": result.browser_called,
        }
    except Exception as exc:  # noqa: BLE001 - surface as a structured failure
        return {"executed": False, "reason": str(exc)}


# ---------------------------------------------------------------------------
# Notifications / operator summaries
# ---------------------------------------------------------------------------


def enqueue_telegram_outbox(
    store: Any,
    *,
    workflow_id: str,
    kind: str,
    payload: dict[str, Any] | None = None,
    dedupe_key: str = "",
) -> str:
    body = {"kind": str(kind), "workflow_id": str(workflow_id), **(payload or {})}
    return store.enqueue_outbox(TELEGRAM_CHANNEL, body, dedupe_key=dedupe_key, workflow_id=str(workflow_id))


def _pending_approval_rows(approval_service: Any) -> list[dict[str, Any]]:
    try:
        rows = approval_service.list_approvals() if approval_service is not None else []
    except Exception:  # noqa: BLE001
        rows = []
    return [row for row in rows if str(row.get("status")) in {"PENDING", "HELD"}]


def _command_projection(command: Any) -> dict[str, Any]:
    payload = getattr(command, "payload", {}) or {}
    return {
        "command_id": str(getattr(command, "command_id", "") or ""),
        "command_type": str(getattr(command, "command_type", "") or ""),
        "workflow_id": str(getattr(command, "workflow_id", "") or ""),
        "status": str(getattr(command, "status", "") or ""),
        "attempts": int(getattr(command, "attempts", 0) or 0),
        "created_at": str(getattr(command, "created_at", "") or ""),
        "available_at": str(getattr(command, "available_at", "") or ""),
        "lease_owner": str(getattr(command, "lease_owner", "") or ""),
        "lease_expires_at": str(getattr(command, "lease_expires_at", "") or ""),
        "error": str(getattr(command, "error", "") or ""),
        "url": str(payload.get("url") or ""),
        "target_country": str(payload.get("target_country") or ""),
    }


def agent_status(store: Any, approval_service: Any = None) -> dict[str, Any]:
    """Concise operator status for ``/status``."""
    from src.workflow import agent_control, ui_data

    cases = store.list_cases()
    statuses: dict[str, int] = {}
    for case in cases:
        status = str(case.get("status") or "").upper()
        statuses[status] = statuses.get(status, 0) + 1

    approvals = _pending_approval_rows(approval_service)
    resume_approvals = sum(1 for r in approvals if str(r.get("approval_type")) != ApprovalType.APPLICATION_SUBMIT.value)
    submit_approvals = sum(1 for r in approvals if str(r.get("approval_type")) == ApprovalType.APPLICATION_SUBMIT.value)
    needs = ui_data.needs_input_payload(store)
    commands = store.list_commands()
    pending_commands = [c for c in commands if c.status == "pending"]
    leased_commands = [c for c in commands if c.status == "leased"]
    failed_commands = [c for c in commands if c.status == "failed"]
    from src.paths import describe_state_db

    database = describe_state_db()
    control = agent_control.control_state()
    return {
        "paused": control["paused"],
        "paused_by": control["paused_by"],
        "telegram_configured": bool(os.environ.get("GCE_TELEGRAM_BOT_TOKEN") and os.environ.get("GCE_TELEGRAM_CHAT_ID")),
        "telegram_bot_token_configured": bool(os.environ.get("GCE_TELEGRAM_BOT_TOKEN")),
        "telegram_chat_id_configured": bool(os.environ.get("GCE_TELEGRAM_CHAT_ID")),
        "telegram_allowed_user_ids_configured": bool(os.environ.get("GCE_TELEGRAM_ALLOWED_USER_IDS")),
        "active": len(cases),
        "statuses": statuses,
        "running": statuses.get("RUNNING", 0),
        "waiting_approval": statuses.get("WAITING_APPROVAL", 0),
        "resume_approvals": resume_approvals,
        "submit_approvals": submit_approvals,
        "needs_input": needs.get("pending_count", 0),
        "reconciling": statuses.get("RECONCILING", 0),
        "failed": statuses.get("FAILED", 0),
        "pending_commands": len(pending_commands),
        "leased_commands": len(leased_commands),
        "failed_commands": len(failed_commands),
        "command_samples": [_command_projection(c) for c in pending_commands[:3]],
        "database": database,
        "outbox_pending": len(store.list_outbox(status="pending")),
        "outbox_failed": len(store.list_outbox(status="failed")),
        "recent_failures": recent_failures(store, limit=3),
    }


def pending_actions(store: Any, approval_service: Any, *, job_lookup: Any = None, limit: int = 20) -> dict[str, Any]:
    """Actionable items for ``/pending``: resume approvals, submit approvals, input."""
    from src.workflow import ui_data

    meta_cache: dict[str, dict[str, Any]] = {}

    def meta_for(workflow_id: str) -> dict[str, Any]:
        if workflow_id not in meta_cache:
            workflow = (store.load_graph_state(workflow_id) or {}).get("workflow")
            meta_cache[workflow_id] = _job_meta(job_lookup, workflow, getattr(workflow, "job_id", "") or "")
        return meta_cache[workflow_id]

    items: list[dict[str, Any]] = []
    for row in _pending_approval_rows(approval_service)[:limit]:
        projection = ui_data.approval_projection(row)
        meta = meta_for(str(row.get("workflow_id") or ""))
        projection["company"] = meta.get("company", "")
        projection["role"] = meta.get("title", "")
        items.append(projection)
    needs = ui_data.needs_input_payload(store, job_lookup=job_lookup).get("questions", [])
    commands = [_command_projection(c) for c in store.list_commands(status="pending")[:limit]]
    return {
        "ok": True,
        "approvals": items,
        "questions": needs[:limit],
        "commands": commands,
        "pending_approvals": len(items),
        "pending_questions": len(needs),
        "pending_commands": len(commands),
    }


def recent_failures(store: Any, *, job_lookup: Any = None, limit: int = 10) -> list[dict[str, Any]]:
    """Recent workflows that need attention (failed / reconciling)."""
    failures: list[dict[str, Any]] = []
    for case in store.list_cases():
        workflow_id = str(case.get("workflow_id") or "")
        status = str(case.get("status") or "").upper()
        if status not in {"FAILED", "RECONCILING", "NEEDS_INPUT"}:
            continue
        state = store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
        meta = _job_meta(job_lookup, workflow, getattr(workflow, "job_id", "") or "")
        errors = list(getattr(workflow, "errors", []) or [])
        reason = ""
        if errors:
            last = errors[-1]
            reason = str(getattr(last, "safe_message", "") or getattr(last, "message", "") or "")
        elif getattr(workflow, "jd", None) is not None:
            diagnostics = list(getattr(workflow.jd, "diagnostics", []) or [])
            reason = next((str(getattr(d, "reason", "") or "") for d in reversed(diagnostics) if getattr(d, "reason", "")), "")
        if status == "NEEDS_INPUT" and not reason:
            continue
        failures.append(
            {
                "workflow_id": workflow_id,
                "company": str(meta.get("company") or ""),
                "role": str(meta.get("title") or ""),
                "stage": str(getattr(workflow, "current_stage", "") or ""),
                "status": status,
                "reason": reason,
            }
        )
        if len(failures) >= limit:
            break
    # W10 (release debt): dead-lettered outbox intents are operational
    # failures too — surface them on /failures and in health so a poison
    # message is visible instead of silently parked in the outbox table.
    for row in store.list_outbox(status="failed"):
        if len(failures) >= limit:
            break
        if str(row.get("channel") or "") != TELEGRAM_CHANNEL:
            continue
        workflow_id = str(row.get("workflow_id") or "")
        meta: dict[str, Any] = {}
        if workflow_id:
            state = store.load_graph_state(workflow_id) or {}
            workflow = state.get("workflow")
            meta = _job_meta(job_lookup, workflow, getattr(workflow, "job_id", "") or "")
        failures.append(
            {
                "workflow_id": workflow_id,
                "company": str(meta.get("company") or ""),
                "role": str(meta.get("title") or ""),
                "stage": "OUTBOX",
                "status": "OUTBOX_DEAD_LETTER",
                "reason": str(row.get("delivery_error") or "outbox delivery failed repeatedly"),
            }
        )
    return failures


def pause_workflow(store: Any, workflow_id: str, *, actor: str = "", reason: str = "") -> dict[str, Any]:
    """Pause one workflow/draft/session; never change the global worker state."""
    workflow_id = str(workflow_id or "").strip()
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return {"ok": False, "reason": "workflow not found", "workflow_id": workflow_id}
    if str(getattr(workflow, "status", "")).upper().endswith("COMPLETED") or getattr(workflow, "status", None) in {
        WorkflowStatus.CANCELLED, WorkflowStatus.IGNORED, WorkflowStatus.APPLIED,
    }:
        return {"ok": False, "reason": "terminal workflow cannot be paused", "workflow_id": workflow_id}
    prior_status = str(getattr(workflow.status, "value", workflow.status))
    control = dict(state.get("gce023_workflow_control") or {})
    if bool(control.get("paused")):
        return {"ok": True, "changed": False, "paused": True, "workflow_id": workflow_id}
    workflow = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
    workflow.status = WorkflowStatus.SAVED
    control = {"paused": True, "prior_status": prior_status, "actor": str(actor or ""), "reason": str(reason or "")}
    updated = {**state, "workflow": workflow, "gce023_workflow_control": control}
    store.save_checkpoint(workflow_id, getattr(workflow, "thread_id", "") or workflow_id, updated)
    session_control: dict[str, Any] = {}
    try:
        from src.workflow.session_manager import SessionAuthority
        session_control = SessionAuthority(store).request_control(
            workflow_id, "later", generation=_session_generation(store, workflow_id),
            operation_key=f"gce023-pause:{workflow_id}",
        )
    except (AttributeError, KeyError, ValueError, sqlite3.Error):
        session_control = {"status": "no_live_session", "detail": "no live owned session was available"}
    try:
        from src.workflow.recovery import record_audit
        record_audit(store, "gce023_workflow_paused", correlation_ids={"workflow_id": workflow_id, "correlation_id": actor},
                     message="paused one workflow", extra={"reason": reason, "session_control": session_control})
    except Exception:
        pass
    return {"ok": True, "changed": True, "paused": True, "workflow_id": workflow_id, "session_control": session_control}


def _session_generation(store: Any, workflow_id: str) -> int:
    with store._read() as conn:
        row = conn.execute("SELECT generation FROM apply_sessions WHERE workflow_id=?", (workflow_id,)).fetchone()
    return int(row["generation"]) if row is not None else 1


def resume_workflow(store: Any, workflow_id: str, *, actor: str = "", reason: str = "", observation_id: str = "") -> dict[str, Any]:
    """Request resume of one paused workflow/session; live tabs require a fresh observation."""
    workflow_id = str(workflow_id or "").strip()
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    control = dict(state.get("gce023_workflow_control") or {})
    if workflow is None:
        return {"ok": False, "reason": "workflow not found", "workflow_id": workflow_id}
    if not bool(control.get("paused")):
        return {"ok": True, "changed": False, "paused": False, "workflow_id": workflow_id}
    try:
        prior = WorkflowStatus(str(control.get("prior_status") or "READY"))
    except ValueError:
        prior = WorkflowStatus.READY
    workflow = workflow.model_copy(deep=True) if hasattr(workflow, "model_copy") else copy.deepcopy(workflow)
    workflow.status = prior
    remaining = dict(control)
    remaining["paused"] = False
    remaining["resumed_by"] = str(actor or "")
    remaining["resume_reason"] = str(reason or "")
    updated = {**state, "workflow": workflow, "gce023_workflow_control": remaining}
    store.save_checkpoint(workflow_id, getattr(workflow, "thread_id", "") or workflow_id, updated)
    session_control: dict[str, Any] = {}
    try:
        from src.workflow.session_manager import SessionAuthority
        session_control = SessionAuthority(store).request_control(
            workflow_id, "resume", generation=_session_generation(store, workflow_id),
            operation_key=f"gce023-resume:{workflow_id}",
        )
    except (AttributeError, KeyError, ValueError, sqlite3.Error):
        session_control = {"status": "not_live", "detail": "no live recovery control; guarded reopen only"}
    try:
        from src.workflow.recovery import record_audit
        record_audit(store, "gce023_workflow_resume_requested", correlation_ids={"workflow_id": workflow_id, "correlation_id": actor},
                     message="requested resume of one workflow", extra={"reason": reason, "observation_id": observation_id,
                                                                       "session_control": session_control})
    except Exception:
        pass
    return {"ok": True, "changed": True, "paused": False, "workflow_id": workflow_id, "session_control": session_control}


def takeover_workflow(store: Any, workflow_id: str, *, actor: str = "", reason: str = "", operation_key: str = "") -> dict[str, Any]:
    """Request human takeover only for the exact live application session."""
    workflow_id = str(workflow_id or "").strip()
    state = store.load_graph_state(workflow_id) or {}
    if state.get("workflow") is None:
        return {"ok": False, "reason": "workflow not found", "workflow_id": workflow_id}
    key = str(operation_key or f"gce023-takeover:{workflow_id}")
    try:
        from src.workflow.session_manager import SessionAuthority
        control = SessionAuthority(store).request_control(
            workflow_id, "takeover", generation=_session_generation(store, workflow_id),
            operation_key=key,
        )
    except ValueError as exc:
        detail = str(exc)
        lowered = detail.lower()
        if ("session unavailable" in lowered or "requires an agent-owned live tab" in lowered
                or "no live tab" in lowered or "browser closure unconfirmed" in lowered):
            return {"ok": False, "reason": "no live owned session was available",
                    "handoff": "operator review required", "workflow_id": workflow_id,
                    "outcome": "no_live_session"}
        return {"ok": False, "reason": f"unsupported recovery: {detail}",
                "handoff": "operator review required", "workflow_id": workflow_id,
                "outcome": "unsupported_recovery"}
    except AttributeError as exc:
        return {"ok": False, "reason": "no live owned session was available",
                "handoff": "operator review required", "workflow_id": workflow_id,
                "outcome": "no_live_session"}
    except (KeyError, sqlite3.Error) as exc:
        return {"ok": False, "reason": f"unsupported recovery: {exc}",
                "handoff": "operator review required", "workflow_id": workflow_id,
                "outcome": "unsupported_recovery"}
    try:
        from src.workflow.recovery import record_audit
        record_audit(store, "gce023_workflow_takeover_requested", correlation_ids={"workflow_id": workflow_id, "correlation_id": actor},
                     message="requested takeover of the exact workflow session", extra={"reason": reason, "control": control})
    except Exception:
        pass
    return {"ok": True, "changed": True, "workflow_id": workflow_id, "control": control,
            "handoff": "takeover requested; worker acknowledgment and fresh observation required"}


__all__ = [
    "TELEGRAM_CHANNEL",
    "workflow_review",
    "final_review",
    "answer_question",
    "request_submit_approval",
    "execute_approved_application",
    "enqueue_telegram_outbox",
    "agent_status",
    "pending_actions",
    "recent_failures",
    "pause_workflow",
    "resume_workflow",
    "takeover_workflow",
]
