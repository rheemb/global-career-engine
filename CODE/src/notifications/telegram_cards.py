"""Compact Telegram message formatting (Phase 5).

Pure text builders: no transport, no database, no business logic. They render
already-resolved backend summaries into readable, professional messages. The
control plane is the durable store; these strings are presentation only.
"""

from __future__ import annotations

from typing import Any

#: Canonical answer keys worth surfacing in a final-review card. Everything else
#: is summarised by count so free-text answers are not dumped into chat.
_KEY_ANSWER_KEYS = frozenset(
    {
        "work_authorization",
        "work_auth",
        "authorized_to_work",
        "future_sponsorship",
        "sponsorship",
        "sponsorship_type",
        "relocation",
        "willing_to_relocate",
        "notice_period",
        "salary_expectation",
        "desired_salary",
        "remote",
        "remote_preference",
        "travel",
    }
)
_KEY_ANSWER_LABELS = {
    "work_authorization": "Work authorization",
    "work_auth": "Work authorization",
    "authorized_to_work": "Work authorization",
    "future_sponsorship": "Future sponsorship",
    "sponsorship": "Sponsorship",
    "sponsorship_type": "Sponsorship type",
    "relocation": "Relocation",
    "willing_to_relocate": "Relocation",
    "notice_period": "Notice period",
    "salary_expectation": "Salary expectation",
    "desired_salary": "Desired salary",
    "remote": "Remote preference",
    "remote_preference": "Remote preference",
    "travel": "Travel",
}


def short_digest(digest: str, *, head: int = 10, tail: int = 6) -> str:
    value = str(digest or "")
    if not value:
        return ""
    if ":" in value:
        value = value.split(":", 1)[1]
    if len(value) <= head + tail + 3:
        return value
    return f"{value[:head]}...{value[-tail:]}"


def _line(label: str, value: Any) -> str:
    return f"{label}: {value}" if str(value or "").strip() else ""


def format_resume_approval(summary: dict[str, Any]) -> str:
    parts = ["Resume package approval", ""]
    company = str(summary.get("company") or "Unknown company")
    role = str(summary.get("role") or "")
    parts.append(company)
    if role:
        parts.append(role)
    if summary.get("location"):
        parts.append(str(summary["location"]))
    parts.append("")

    metrics = []
    if summary.get("match"):
        metrics.append(f"Match: {summary['match']}")
    if summary.get("profile"):
        metrics.append(f"Profile: {summary['profile']}")
    if summary.get("alignment") is not None:
        metrics.append(f"Alignment: {summary['alignment']}")
    if metrics:
        parts.extend(metrics)
        parts.append("")

    gaps = list(summary.get("gaps") or [])
    if gaps:
        parts.append("Missing / partial:")
        for gap in gaps[:6]:
            parts.append(f"- {gap.get('text', '')} - {gap.get('status', '')}")
        parts.append("")

    if summary.get("resume_version"):
        parts.append(f"Resume: version {summary['resume_version']}")
        parts.append("")

    parts.append("Action:")
    parts.append("Review and decide whether preparation should continue.")
    return "\n".join(parts)


def format_needs_input(question: dict[str, Any]) -> str:
    parts = ["Application input required", ""]
    company = str(question.get("company") or "Unknown company")
    role = str(question.get("role") or "")
    parts.append(company)
    if role:
        parts.append(role)
    parts.append("")
    parts.append("Question:")
    parts.append(str(question.get("question") or ""))
    if question.get("reason"):
        parts.append("")
        parts.append(f"Reason: {question['reason']}")
    options = list(question.get("options") or [])
    if options:
        parts.append("")
        parts.append("Options:")
        for option in options:
            parts.append(f"- {option}")
    parts.append("")
    if options:
        parts.append("Choose an option below, or reply to this message with an answer.")
    else:
        parts.append("Reply to this message with your answer.")
    return "\n".join(parts)


def _key_answers(questions: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    for question in questions:
        key = str(question.get("canonical_key") or "")
        if key not in _KEY_ANSWER_KEYS:
            continue
        label = _KEY_ANSWER_LABELS.get(key, key.replace("_", " ").title())
        value = question.get("display") if question.get("display") is not None else question.get("value")
        # W9 (H5): answer display is a shared rule (workflow.presentation) —
        # the payload's pre-rendered ``display`` keeps both channels identical.
        if isinstance(value, (dict, list)):
            try:
                from src.workflow.presentation import review_answer

                value = review_answer(value)
            except Exception:  # noqa: BLE001
                value = str(value)
        if value in (None, ""):
            continue
        lines.append(f"{label}: {value}")
    return lines


def format_final_review(review: dict[str, Any]) -> str:
    parts = ["Application submission approval", ""]
    parts.append(str(review.get("company") or "Unknown company"))
    if review.get("role"):
        parts.append(str(review["role"]))
    parts.append("")

    if review.get("application_url"):
        parts.append(f"Application: {review['application_url']}")
    parts.append(f"Plan: v{review.get('plan_version', 1)}")
    if review.get("resume"):
        parts.append(f"Resume: {review['resume']}")
    digest = short_digest(str(review.get("plan_digest") or ""))
    if digest:
        parts.append(f"Plan digest: {digest}")
    parts.append("")

    answers = _key_answers(list(review.get("questions") or []))
    if answers:
        parts.extend(answers)
        parts.append("")

    skipped = list(review.get("optional_fields_skipped") or [])
    if skipped:
        parts.append(f"Optional fields skipped: {len(skipped)}")
    parts.append(f"Required unanswered questions: {review.get('unresolved_count', 0)}")
    parts.append("")
    parts.append("Approve to submit this exact plan, or hold/reject.")
    return "\n".join(parts)


_PROGRESS_TEXT = {
    "job_created": "Job found",
    "job_updated": "Job updated",
    "jd_extracted": "Job description extracted",
    "jd_analyzed": "Job description analyzed",
    "resume_tailored": "Resume tailored",
    "resume_pdf_ready": "Resume PDF ready",
    "workflow_attention": "Workflow needs attention",
    "claims_validated": "Claims validated",
    "alignment_ready": "Alignment ready",
    "application_submitted": "Application submitted",
    "application_dry_run": "Application dry-run complete",
    "application_execution_failed": "Application was not submitted",
    "application_ready_for_review": "Application ready for final review",
    "outreach_sent": "Outreach sent",
    "workflow_completed": "Workflow completed",
    "workflow_failed": "Workflow failed",
    "application_prepare_failed": "Application preparation needs attention",
}


def format_progress(payload: dict[str, Any]) -> str:
    event_type = str(payload.get("event_type") or "")
    headline = _PROGRESS_TEXT.get(event_type, event_type.replace("_", " ").capitalize() or "Update")
    parts = [headline]
    if payload.get("company"):
        parts.append(str(payload["company"]))
    if payload.get("role"):
        parts.append(str(payload["role"]))
    summary = str(payload.get("summary") or "").strip()
    if summary and summary != headline:
        parts.append("")
        parts.append(summary)
    return "\n".join(parts)


def format_result(result: dict[str, Any]) -> str:
    status = str(result.get("status") or "").upper()
    reason = str(result.get("reason") or "")
    if status == "DRY_RUN":
        body = "Dry run completed - application was not externally submitted."
    elif status in {"VERIFIED", "CONFIRMED", "SUBMITTED"}:
        body = "Application submitted successfully."
        if result.get("confirmation_ref"):
            body += f"\nReference: {result['confirmation_ref']}"
    elif status == "RECONCILING":
        body = "Application outcome is unknown; reconciliation is required before any retry."
    elif status in {"NEEDS_INPUT", "BLOCKED"}:
        body = f"Application preparation needs attention: {reason or status}"
    elif status == "FAILED":
        body = f"Application was not submitted: {reason or 'execution failed'}"
    else:
        body = reason or f"Application status: {status or 'unknown'}"
    return body


def format_status(status: dict[str, Any]) -> str:
    state = "Paused" if status.get("paused") else "Running"
    database = dict(status.get("database") or {})
    parts = [
        f"Agent status: {state}",
        f"Telegram configured: {'yes' if status.get('telegram_configured') else 'no'}",
        f"Config token/chat/allowed-users: {'yes' if status.get('telegram_bot_token_configured') else 'no'}/{'yes' if status.get('telegram_chat_id_configured') else 'no'}/{'yes' if status.get('telegram_allowed_user_ids_configured') else 'no'}",
        f"DB path: {database.get('path', '')}",
        f"Active workflows: {status.get('active', 0)}",
        f"Worker commands pending/leased/failed: {status.get('pending_commands', 0)}/{status.get('leased_commands', 0)}/{status.get('failed_commands', 0)}",
        f"Pending resume approvals: {status.get('resume_approvals', 0)}",
        f"Pending submit approvals: {status.get('submit_approvals', 0)}",
        f"Needs input: {status.get('needs_input', 0)}",
        f"Outbox pending: {status.get('outbox_pending', 0)}",
        f"Reconciling: {status.get('reconciling', 0)}",
        f"Failed requiring attention: {status.get('failed', 0)}",
    ]
    if database.get("split_db_risk"):
        parts.append(f"WARNING: legacy DB also exists: {database.get('legacy_project_db', '')}")
    commands = list(status.get("command_samples") or [])
    if commands:
        parts.append("Queued worker commands:")
        for item in commands[:3]:
            target = str(item.get("target_country") or "")
            url = str(item.get("url") or "")[:80]
            parts.append(
                f"- {item.get('command_type', '')} {item.get('status', '')} attempts={item.get('attempts', 0)} "
                f"workflow={item.get('workflow_id', '')} region={target} {url}".rstrip()
            )
    failures = list(status.get("recent_failures") or [])
    if failures:
        parts.append("Recent failures:")
        for item in failures[:3]:
            parts.append(f"- {item.get('status', '')} {item.get('stage', '')}: {str(item.get('reason') or '')[:80]}")
    return "\n".join(parts)


def format_pending(pending: dict[str, Any]) -> str:
    approvals = list(pending.get("approvals") or [])
    questions = list(pending.get("questions") or [])
    commands = list(pending.get("commands") or [])
    resume_approvals = [a for a in approvals if str(a.get("approval_type")) != "APPLICATION_SUBMIT"]
    submit_approvals = [a for a in approvals if str(a.get("approval_type")) == "APPLICATION_SUBMIT"]

    parts = ["Pending actions", ""]
    parts.append(f"Resume approvals: {len(resume_approvals)}")
    for index, approval in enumerate(resume_approvals, start=1):
        parts.append(f"{index}. {approval.get('company') or 'Unknown'} - {approval.get('role') or ''}".rstrip())
    parts.append(f"Application submit approvals: {len(submit_approvals)}")
    for index, approval in enumerate(submit_approvals, start=1):
        parts.append(f"{index}. {approval.get('company') or 'Unknown'} - {approval.get('role') or ''}".rstrip())
    parts.append(f"Needs input: {len(questions)}")
    for index, question in enumerate(questions, start=1):
        text = str(question.get("question") or "")[:80]
        parts.append(f"{index}. {question.get('company') or 'Unknown'} - {text}")
    parts.append(f"Queued worker commands: {len(commands)}")
    for index, item in enumerate(commands, start=1):
        target = str(item.get("target_country") or "")
        url = str(item.get("url") or "")[:80]
        parts.append(
            f"{index}. {item.get('command_type', '')} {item.get('status', '')} "
            f"attempts={item.get('attempts', 0)} region={target} {url}".rstrip()
        )
    if not (resume_approvals or submit_approvals or questions or commands):
        parts.append("")
        parts.append("Nothing pending.")
    return "\n".join(parts)


def format_failures(failures: list[dict[str, Any]]) -> str:
    if not failures:
        return "No workflows requiring attention."
    parts = ["Workflows requiring attention", ""]
    for index, item in enumerate(failures, start=1):
        headline = f"{index}. {item.get('company') or 'Unknown'} - {item.get('role') or ''}".rstrip()
        parts.append(headline)
        detail = f"   {item.get('status', '')} @ {item.get('stage', '')}".rstrip()
        if detail.strip():
            parts.append(detail)
        # W10: dead-lettered outbox rows carry their workflow id so the
        # operator can inspect/queue via /pending + /destination etc.
        workflow_id = str(item.get("workflow_id") or "")
        if item.get("status") == "OUTBOX_DEAD_LETTER" and workflow_id:
            parts.append(f"   workflow: {workflow_id}")
        if item.get("reason"):
            parts.append(f"   {str(item['reason'])[:160]}")
    return "\n".join(parts)


def format_approval_footer(action: str, approval_id: str) -> str:
    labels = {
        "approve": "Approved",
        "reject": "Rejected",
        "hold": "Held",
        "edit": "Edit requested",
        "regenerate": "Regeneration requested",
        "cancel": "Cancelled",
    }
    label = labels.get(str(action or "").lower(), str(action or "").title())
    return f"{label}: {approval_id}"


def format_autopilot_digest(payload: dict[str, Any]) -> str:
    """W22 morning digest: what the autopilot did overnight (plan 12 §4 rung 3)."""
    mode = str(payload.get("mode") or "").upper() or "?"
    ts = str(payload.get("ts") or "")
    counts = payload.get("counts") if isinstance(payload.get("counts"), dict) else {}
    lines = [f"🤖 Autopilot night — {mode}" + (f" · {ts}" if ts else "")]
    lines.append(
        "picked {picked} · imported {imported} · reused {reused} · prepared {prepared} · failed {failed}".format(
            picked=int(counts.get("picked") or 0),
            imported=int(counts.get("imported") or 0),
            reused=int(counts.get("reused") or 0),
            prepared=int(counts.get("prepared") or 0),
            failed=int(counts.get("failed") or 0),
        )
    )
    picks = payload.get("picks") if isinstance(payload.get("picks"), list) else []
    for pick in picks[:8]:
        if not isinstance(pick, dict):
            continue
        score = pick.get("score")
        prefix = f"{score} · " if score is not None else ""
        lines.append(f"  {prefix}{pick.get('title') or '(untitled)'} — {pick.get('company') or '?'}")
    for err in list(payload.get("errors") or [])[:3]:
        if isinstance(err, dict):
            lines.append(f"  ✗ {err.get('canonical_apply_url') or '?'}: {err.get('error') or 'failed'}")
    pause = payload.get("pause")
    if isinstance(pause, dict) and pause:
        lines.append("")
        lines.append(f"⏸ PAUSED: {pause.get('reason') or 'failure threshold crossed'}")
        lines.append("Autopilot is disabled — investigate, then re-enable it in Settings.")
    lines.append("")
    lines.append("Morning batch: open Settings → Pipeline autopilot.")
    return "\n".join(lines)


__all__ = [
    "short_digest",
    "format_resume_approval",
    "format_needs_input",
    "format_final_review",
    "format_progress",
    "format_result",
    "format_status",
    "format_pending",
    "format_failures",
    "format_approval_footer",
    "format_autopilot_digest",
]
