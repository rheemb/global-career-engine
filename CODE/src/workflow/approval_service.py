"""Durable approval domain service (Phase 7).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/approval_service.py``.

One transactional service owns every durable workflow approval:

- a unique ``approval_id`` per workflow gate, linked to the workflow, case and
  job, with an immutable request revision and artifact digest;
- append-only resolutions with compare-and-set transitions (PENDING/HELD ->
  APPROVED/REJECTED/CANCELLED/SUPERSEDED). HOLD never advances and remains
  resumable; duplicate updates are no-ops; stale/conflicting/terminal replays
  cannot authorize another action;
- exactly one durable resume command per resolution (deterministic dedupe key,
  written in the same transaction as the resolution);
- execution grants bound to ``(approval_id, action, target, artifact_digest,
  policy_version)`` that are consumed at most once and revoked when an artifact
  is superseded;
- non-destructive import of legacy JSON approvals with an explicit old-ID ->
  new-ID mapping. Imported legacy rows are marked ``legacy`` and can never
  issue a new grant or resume command.

This service never sends Telegram, runs a browser, sends outreach, or calls a
model. It is a domain/transaction layer only.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from src.db.workflow_store import WorkflowStore
from src.workflow.domain import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    ApprovalStatus,
    ApprovalType,
    ExecutionGrant,
    ExecutionMode,
    TargetCountry,
    utc_now,
)

logger = logging.getLogger("workflow.approval_service")

# Matches workflow.worker.COMMAND_RESUME. Kept as a literal here so this
# module never imports the worker (which imports the workflow service).
APPROVAL_RESUME_COMMAND = "RESUME_WORKFLOW"

ACTIVE_STATUSES = frozenset({ApprovalStatus.PENDING, ApprovalStatus.HELD})
TERMINAL_STATUSES = frozenset(
    {
        ApprovalStatus.APPROVED,
        ApprovalStatus.REJECTED,
        ApprovalStatus.SUPERSEDED,
        ApprovalStatus.CANCELLED,
        ApprovalStatus.EXPIRED,
    }
)

# Outcome statuses returned by :meth:`ApprovalService.resolve`.
OUTCOME_RESOLVED = "resolved"
OUTCOME_HELD = "held"
OUTCOME_DUPLICATE = "duplicate"
OUTCOME_CONFLICT = "conflict"
OUTCOME_STALE = "stale"
OUTCOME_NOT_FOUND = "not_found"
OUTCOME_LEGACY = "legacy_immutable"

_LEGACY_STATUS_MAP = {
    "pending": ApprovalStatus.PENDING,
    "approved": ApprovalStatus.APPROVED,
    "executed": ApprovalStatus.APPROVED,
    "rejected": ApprovalStatus.REJECTED,
    "held": ApprovalStatus.HELD,
}


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


@dataclass(frozen=True)
class ResolutionOutcome:
    status: str
    approval_id: str
    action: ApprovalAction
    approval_status: ApprovalStatus | None = None
    resume_command_id: str = ""
    grant_id: str = ""
    message: str = ""


def request_key_for(request: ApprovalRequest) -> str:
    """Deterministic idempotency key for an approval request."""
    return _det_id(
        "apreq",
        request.workflow_id,
        request.approval_type.value,
        request.requested_action,
        request.context.artifact_digest,
        str(request.request_revision),
        json.dumps(request.context.extra.get("package") or request.context.extra.get("match_identity"),sort_keys=True) if request.context.extra.get("package") or request.context.extra.get("match_identity") else "",
    )


def _grant_action_for(approval_type: ApprovalType) -> str:
    if approval_type is ApprovalType.APPLICATION_SUBMIT:
        return "submit_application"
    if approval_type is ApprovalType.APPLICATION:
        return "apply"
    if approval_type is ApprovalType.OUTREACH:
        return "send_outreach"
    return "approve_resume"


class ApprovalService:
    """Transactional, durable approval lifecycle over a :class:`WorkflowStore`."""

    def __init__(self, store: WorkflowStore, *, max_resume_attempts: int = 5) -> None:
        self.store = store
        self.max_resume_attempts = int(max_resume_attempts)

    # --- creation / reads ---------------------------------------------------

    def create_request(self, request: ApprovalRequest) -> ApprovalRequest:
        """Persist an approval request idempotently and return the stored form.

        Replaying the same gate (same request key) returns the existing record.
        A new request for the same workflow/type with a different artifact digest
        supersedes active (PENDING/HELD) siblings and revokes their unused grants.
        """
        from src.workflow.approval_readiness import prepare_package_request
        request = prepare_package_request(self.store, request)
        request_key = request_key_for(request)
        now = utc_now()
        with self.store.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ? OR request_key = ?",
                (request.approval_id, request_key),
            ).fetchone()
            if existing is not None:
                return self._row_to_request(existing)

            # A new artifact revision of the SAME gate (workflow, type, action)
            # supersedes prior active/approved revisions and revokes their
            # unused grants. Different gates (e.g. policy review vs resume
            # approval) share a type but not an action and are not affected.
            #
            # The superseded row keeps its own decision metadata (actor, time,
            # action). Only the lifecycle status changes; the original
            # disposition is archived in ``approval_supersessions`` so the
            # supersession event stays auditable without rewriting history.
            superseded = conn.execute(
                """
                SELECT approval_id, workflow_id, status, resolved_at, resolved_by, resolution
                FROM approvals
                WHERE workflow_id = ? AND approval_type = ? AND (requested_action = ? OR approval_type='APPLICATION_SUBMIT')
                  AND status IN ('PENDING', 'HELD', 'APPROVED')
                  AND COALESCE(request_key,'') <> ?
                """,
                (
                    request.workflow_id,
                    request.approval_type.value,
                    request.requested_action,
                    request_key,
                ),
            ).fetchall()
            for row in superseded:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO approval_supersessions
                    (supersession_id, approval_id, workflow_id, original_status, original_resolved_at,
                     original_resolved_by, original_resolution, superseded_at,
                     superseded_by_approval_id, superseded_by_request_key)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        _det_id("apsup", str(row["approval_id"]), request_key),
                        str(row["approval_id"]),
                        str(row["workflow_id"] or ""),
                        str(row["status"] or ""),
                        str(row["resolved_at"] or ""),
                        str(row["resolved_by"] or ""),
                        str(row["resolution"] or ""),
                        now,
                        request.approval_id,
                        request_key,
                    ),
                )
            conn.execute(
                """
                UPDATE approvals
                SET status = 'SUPERSEDED', superseded_by_request_key = ?, superseded_at = ?, updated_at = ?
                WHERE workflow_id = ? AND approval_type = ? AND (requested_action = ? OR approval_type='APPLICATION_SUBMIT')
                  AND status IN ('PENDING', 'HELD', 'APPROVED')
                  AND COALESCE(request_key,'') <> ?
                """,
                (
                    request_key,
                    now,
                    now,
                    request.workflow_id,
                    request.approval_type.value,
                    request.requested_action,
                    request_key,
                ),
            )
            conn.execute(
                """
                UPDATE execution_grants
                SET revoked_at = ?, revoked_reason = 'artifact superseded'
                WHERE revoked_at = '' AND used_at = ''
                  AND approval_id IN (
                    SELECT approval_id FROM approvals
                    WHERE workflow_id = ? AND approval_type = ? AND (requested_action = ? OR approval_type='APPLICATION_SUBMIT')
                      AND status = 'SUPERSEDED'
                  )
                """,
                (now, request.workflow_id, request.approval_type.value, request.requested_action),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO approvals
                (approval_id, request_key, workflow_id, application_case_id, job_id, approval_type,
                 execution_mode, target_country, status, requested_action, available_actions_json,
                 context_json, artifact_digest, artifact_refs_json, policy_version, request_revision,
                 legacy, legacy_id, legacy_source, created_at, updated_at, resolved_at, resolved_by,
                 resolution, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, '', '', ?, ?, '', '', '', ?)
                """,
                (
                    request.approval_id,
                    request_key,
                    request.workflow_id,
                    request.application_case_id,
                    request.job_id,
                    request.approval_type.value,
                    request.execution_mode.value,
                    request.target_country.value,
                    request.status.value,
                    request.requested_action,
                    json.dumps([action.value for action in request.available_actions]),
                    request.context.model_dump_json(),
                    request.context.artifact_digest,
                    json.dumps(list(request.context.artifact_refs)),
                    request.context.policy_version,
                    int(request.request_revision),
                    now,
                    now,
                    request.expires_at,
                ),
            )
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (request.approval_id,)).fetchone()
        return self._row_to_request(row) if row is not None else request

    def get(self, approval_id: str) -> ApprovalRequest | None:
        row = self.get_row(approval_id)
        return self._row_to_request(row) if row else None

    def get_row(self, approval_id: str) -> dict[str, Any] | None:
        with self.store._read() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        return dict(row) if row else None

    def list_approvals(self, *, workflow_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM approvals"
        clauses: list[str] = []
        params: list[Any] = []
        if workflow_id is not None:
            clauses.append("workflow_id = ?")
            params.append(workflow_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(str(status))
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at, approval_id"
        with self.store._read() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def list_resolutions(self, approval_id: str) -> list[dict[str, Any]]:
        with self.store._read() as conn:
            rows = conn.execute(
                "SELECT * FROM approval_resolutions WHERE approval_id = ? ORDER BY resolved_at, resolution_id",
                (approval_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_supersessions(self, approval_id: str) -> list[dict[str, Any]]:
        """Archived supersession events for one approval (append-only history)."""
        with self.store._read() as conn:
            rows = conn.execute(
                "SELECT * FROM approval_supersessions WHERE approval_id = ? ORDER BY superseded_at, supersession_id",
                (approval_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def superseded_by_new_revision(self, approval_id: str) -> bool:
        """True when this row was retired by a newer request revision.

        A row retired this way keeps its original decision as history and must
        never be re-adopted as the current gate decision. A row retired by an
        explicit EDIT/REGENERATE decision is not a revision supersession and
        keeps its ordinary replay semantics.
        """
        with self.store._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM approval_supersessions WHERE approval_id = ? LIMIT 1",
                (approval_id,),
            ).fetchone()
        return row is not None

    # --- resolution (compare-and-set) --------------------------------------

    def resolve(
        self,
        approval_id: str,
        action: ApprovalAction | str,
        *,
        actor_id: str = "",
        source: str = "",
        note: str = "",
        request_revision: int | None = None,
        expected_workflow_id: str | None = None,
        expected_artifact_digest: str | None = None,
        telegram_card: dict[str, str] | None = None,
    ) -> ResolutionOutcome:
        act = action if isinstance(action, ApprovalAction) else ApprovalAction(str(action).upper())
        now = utc_now()
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                return ResolutionOutcome(OUTCOME_NOT_FOUND, approval_id, act, message="unknown approval")

            if int(row["legacy"] or 0) == 1:
                return ResolutionOutcome(
                    OUTCOME_LEGACY,
                    approval_id,
                    act,
                    approval_status=ApprovalStatus(row["status"]),
                    message="legacy approvals are immutable and cannot authorize new actions",
                )

            stored_revision = int(row["request_revision"] or 1)
            if telegram_card is not None:
                card = conn.execute("SELECT * FROM telegram_messages WHERE message_key = ?", (f"approval:{approval_id}",)).fetchone()
                try:
                    displayed = json.loads(card["payload_json"] or "{}") if card else {}
                except (TypeError, ValueError):
                    displayed = {}
                if (not isinstance(displayed, dict) or card is None
                    or card["approval_id"] != approval_id or card["chat_id"] != telegram_card.get("chat_id")
                    or card["message_id"] != telegram_card.get("message_id")
                    or not isinstance(displayed.get("principals"), list)
                    or telegram_card.get("principal_id") not in displayed["principals"]
                    or displayed.get("workflow_id") != row["workflow_id"]
                    or displayed.get("request_revision") != stored_revision
                    or displayed.get("artifact_digest") != (row["artifact_digest"] or "")
                    or not isinstance(displayed.get("actions"), list) or act.value not in displayed["actions"]):
                    return ResolutionOutcome(OUTCOME_STALE, approval_id, act, message="displayed Telegram card changed")
            if (expected_workflow_id is not None and expected_workflow_id != row["workflow_id"]) or (
                expected_artifact_digest is not None and expected_artifact_digest != (row["artifact_digest"] or "")
            ):
                return ResolutionOutcome(OUTCOME_STALE, approval_id, act, message="displayed approval identity mismatch")
            try:
                permitted = json.loads(row["available_actions_json"] or "[]")
            except (TypeError, ValueError):
                permitted = []
            if not isinstance(permitted, list) or act.value not in permitted:
                return ResolutionOutcome("invalid", approval_id, act, message="action is not permitted for this approval")
            if request_revision is not None and int(request_revision) != stored_revision:
                return ResolutionOutcome(
                    OUTCOME_STALE,
                    approval_id,
                    act,
                    approval_status=ApprovalStatus(row["status"]),
                    message="request revision mismatch (stale decision)",
                )

            current = ApprovalStatus(row["status"])
            resolution_key = _det_id("apres", approval_id, str(stored_revision), act.value)
            existing = conn.execute(
                "SELECT * FROM approval_resolutions WHERE resolution_key = ?", (resolution_key,)
            ).fetchone()
            dedupe = f"resume:{row['workflow_id']}:{approval_id}:{act.value}:{stored_revision}"
            command_id = _det_id("cmd", dedupe)
            if existing is not None:
                command = conn.execute(
                    "SELECT command_id FROM workflow_commands WHERE command_id = ?", (command_id,)
                ).fetchone()
                return ResolutionOutcome(
                    OUTCOME_DUPLICATE,
                    approval_id,
                    act,
                    approval_status=current,
                    resume_command_id=command["command_id"] if command else "",
                    message="duplicate resolution ignored",
                )

            if current not in ACTIVE_STATUSES:
                return ResolutionOutcome(
                    OUTCOME_CONFLICT,
                    approval_id,
                    act,
                    approval_status=current,
                    message=f"approval is {current.value}; terminal/stale replay rejected",
                )

            if act is ApprovalAction.APPROVE:
                from src.workflow.approval_readiness import readiness
                from src.workflow.question_authority import AtomicStore
                check = readiness(AtomicStore(self.store, conn), dict(row), retire_changed=True)
                if not check["ready"]:
                    return ResolutionOutcome("blocked", approval_id, act, approval_status=current, message="; ".join(check["blockers"]))

            new_status = self._status_for_action(act)
            cursor = conn.execute(
                """
                UPDATE approvals
                SET status = ?, resolved_at = ?, resolved_by = ?, resolution = ?, updated_at = ?
                WHERE approval_id = ? AND status IN ('PENDING', 'HELD')
                """,
                (new_status.value, now, actor_id, act.value, now, approval_id),
            )
            if cursor.rowcount != 1:  # pragma: no cover - defensive under contention
                return ResolutionOutcome(OUTCOME_CONFLICT, approval_id, act, message="concurrent resolution lost")

            conn.execute(
                """
                INSERT OR IGNORE INTO approval_resolutions
                (resolution_id, resolution_key, approval_id, action, actor_id, source, note,
                 supersedes_revision, resolved_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _det_id("apresid", approval_id, str(stored_revision), act.value),
                    resolution_key,
                    approval_id,
                    act.value,
                    actor_id,
                    source,
                    note,
                    stored_revision,
                    now,
                ),
            )

            grant_id = ""
            if act is ApprovalAction.APPROVE:
                grant_id = self._insert_grant(conn, row, now)

            if act in {ApprovalAction.EDIT, ApprovalAction.REGENERATE, ApprovalAction.CANCEL}:
                self._revoke_approval_grants(conn, approval_id, now, reason=f"approval {act.value.lower()}")

            resume_command_id = ""
            if act is not ApprovalAction.HOLD:
                resume_command_id = self._insert_resume_command(conn, row, act, actor_id, source, note, stored_revision, now)

            status = OUTCOME_HELD if act is ApprovalAction.HOLD else OUTCOME_RESOLVED
            return ResolutionOutcome(
                status,
                approval_id,
                act,
                approval_status=new_status,
                resume_command_id=resume_command_id,
                grant_id=grant_id,
                message="held; remains resumable" if act is ApprovalAction.HOLD else "resolved",
            )

    @staticmethod
    def _status_for_action(action: ApprovalAction) -> ApprovalStatus:
        return {
            ApprovalAction.APPROVE: ApprovalStatus.APPROVED,
            ApprovalAction.REJECT: ApprovalStatus.REJECTED,
            ApprovalAction.HOLD: ApprovalStatus.HELD,
            ApprovalAction.EDIT: ApprovalStatus.SUPERSEDED,
            ApprovalAction.REGENERATE: ApprovalStatus.SUPERSEDED,
            ApprovalAction.SKIP: ApprovalStatus.REJECTED,
            ApprovalAction.CANCEL: ApprovalStatus.CANCELLED,
        }[action]

    # --- execution grants ---------------------------------------------------

    def issue_grant(
        self,
        approval_id: str,
        *,
        action: str = "",
        target: str = "",
        artifact_digest: str = "",
        policy_version: str = "",
    ) -> ExecutionGrant:
        now = utc_now()
        with self.store.transaction() as conn:
            row = conn.execute("SELECT * FROM approvals WHERE approval_id = ?", (approval_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown approval: {approval_id}")
            if int(row["legacy"] or 0) == 1:
                raise ValueError("legacy approvals cannot issue execution grants")
            if ApprovalStatus(row["status"]) is not ApprovalStatus.APPROVED:
                raise ValueError(f"approval {approval_id} is not APPROVED")
            from src.workflow.approval_readiness import readiness
            from src.workflow.question_authority import AtomicStore
            check=readiness(AtomicStore(self.store,conn),dict(row))
            if not check["ready"]:raise ValueError("; ".join(check["blockers"]))
            grant_id = self._insert_grant(
                conn,
                row,
                now,
                action=action,
                target=target,
                artifact_digest=artifact_digest,
                policy_version=policy_version,
            )
        return self.get_grant(grant_id)  # type: ignore[return-value]

    def active_grants(self, workflow_id: str) -> list[ExecutionGrant]:
        with self.store.transaction() as conn:
            rows = conn.execute(
                """
                SELECT grant_id, approval_id, workflow_id, action, target, artifact_digest, issued_at, used_at
                FROM execution_grants
                WHERE workflow_id = ? AND used_at = '' AND revoked_at = ''
                ORDER BY issued_at, grant_id
                """,
                (workflow_id,),
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def get_grant(self, grant_id: str) -> ExecutionGrant | None:
        with self.store.transaction() as conn:
            row = conn.execute(
                """
                SELECT grant_id, approval_id, workflow_id, action, target, artifact_digest, issued_at, used_at
                FROM execution_grants WHERE grant_id = ?
                """,
                (grant_id,),
            ).fetchone()
        return self._row_to_grant(row) if row else None

    def consume_grant(self, grant_id: str) -> bool:
        now = utc_now()
        with self.store.transaction() as conn:
            cursor = conn.execute(
                "UPDATE execution_grants SET used_at = ? WHERE grant_id = ? AND used_at = '' AND revoked_at = ''",
                (now, grant_id),
            )
        return cursor.rowcount == 1

    def revoke_grants(self, approval_id: str, *, reason: str = "") -> int:
        now = utc_now()
        with self.store.transaction() as conn:
            cursor = self._revoke_approval_grants(conn, approval_id, now, reason=reason or "revoked")
        return cursor

    def _revoke_approval_grants(self, conn: Any, approval_id: str, now: str, *, reason: str) -> int:
        cursor = conn.execute(
            "UPDATE execution_grants SET revoked_at = ?, revoked_reason = ? WHERE approval_id = ? AND revoked_at = ''",
            (now, reason, approval_id),
        )
        return cursor.rowcount

    def _insert_grant(
        self,
        conn: Any,
        approval_row: Any,
        now: str,
        *,
        action: str = "",
        target: str = "",
        artifact_digest: str = "",
        policy_version: str = "",
    ) -> str:
        approval_id = approval_row["approval_id"]
        approval_type = ApprovalType(approval_row["approval_type"])
        resolved_action = action or _grant_action_for(approval_type)
        resolved_target = target or approval_row["requested_action"]
        resolved_digest = artifact_digest or approval_row["artifact_digest"]
        resolved_policy = policy_version or approval_row["policy_version"]
        grant_id = _det_id("grant", approval_id, resolved_action, resolved_target, resolved_digest)
        conn.execute(
            """
            INSERT OR IGNORE INTO execution_grants
            (grant_id, approval_id, workflow_id, action, target, artifact_digest, policy_version,
             issued_at, used_at, revoked_at, revoked_reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, '', '', '')
            """,
            (
                grant_id,
                approval_id,
                approval_row["workflow_id"],
                resolved_action,
                resolved_target,
                resolved_digest,
                resolved_policy,
                now,
            ),
        )
        return grant_id

    @staticmethod
    def _row_to_grant(row: Any) -> ExecutionGrant:
        return ExecutionGrant(
            grant_id=row["grant_id"],
            approval_id=row["approval_id"],
            workflow_id=row["workflow_id"] or f"approval:{row['approval_id']}",
            action=row["action"],
            target=row["target"],
            artifact_digest=row["artifact_digest"],
            issued_at=row["issued_at"],
            used_at=row["used_at"],
        )

    # --- resume command (atomic with resolution) ---------------------------

    def _insert_resume_command(
        self,
        conn: Any,
        approval_row: Any,
        action: ApprovalAction,
        actor_id: str,
        source: str,
        note: str,
        request_revision: int,
        now: str,
    ) -> str:
        workflow_id = approval_row["workflow_id"]
        dedupe = f"resume:{workflow_id}:{approval_row['approval_id']}:{action.value}:{request_revision}"
        command_id = _det_id("cmd", dedupe)
        payload = {
            "decision": {
                "action": action.value,
                "actor_id": actor_id,
                "source": source,
                "note": note,
            },
            # The exact approval identity that was accepted. The worker resume
            # path binds to this revision instead of reconstructing whatever
            # revision the graph happened to be parked on.
            "approval_id": str(approval_row["approval_id"]),
            "request_revision": int(request_revision),
            "workflow_id": str(workflow_id),
        }
        conn.execute(
            """
            INSERT OR IGNORE INTO workflow_commands
            (command_id, command_type, workflow_id, dedupe_key, payload_json, status, attempts,
             max_attempts, lease_owner, lease_expires_at, available_at, result_json, error,
             created_at, updated_at, completed_at)
            VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, '', '', '', '{}', '', ?, ?, '')
            """,
            (
                command_id,
                APPROVAL_RESUME_COMMAND,
                workflow_id,
                dedupe,
                json.dumps(payload, ensure_ascii=False, sort_keys=True),
                self.max_resume_attempts,
                now,
                now,
            ),
        )
        return command_id

    # --- legacy import ------------------------------------------------------

    def import_legacy_records(
        self,
        records: Iterable[dict[str, Any]],
        *,
        source: str,
        country: str = "",
    ) -> int:
        """Import legacy JSON approvals non-destructively with explicit ID mapping.

        Re-running the same import is a no-op. Imported rows are marked
        ``legacy = 1`` and can never issue grants or resume commands.
        """
        imported = 0
        now = utc_now()
        with self.store.transaction() as conn:
            for record in records:
                if not isinstance(record, dict):
                    continue
                request = dict(record.get("request") or {})
                legacy_id = str(request.get("request_id") or record.get("request_id") or "").strip()
                if not legacy_id:
                    continue
                already = conn.execute(
                    "SELECT 1 FROM approval_legacy_map WHERE legacy_id = ? AND legacy_source = ?",
                    (legacy_id, source),
                ).fetchone()
                if already is not None:
                    continue
                job = dict(request.get("job") or {})
                metadata = dict(job.get("metadata") or {})
                approval_id = _det_id("apprlegacy", source, legacy_id)
                request_key = _det_id("apreqlegacy", source, legacy_id)
                status = _LEGACY_STATUS_MAP.get(str(record.get("status") or "pending").lower(), ApprovalStatus.PENDING)
                approval_type = self._legacy_enum(ApprovalType, metadata.get("approval_type"), ApprovalType.RESUME)
                execution_mode = self._legacy_enum(ExecutionMode, metadata.get("execution_mode"), ExecutionMode.AUTONOMOUS)
                target_country = self._legacy_enum(TargetCountry, metadata.get("target_country"), TargetCountry.US)
                workflow_id = str(metadata.get("workflow_id") or f"legacy:{source}:{legacy_id}")
                context = ApprovalContext(
                    summary=str(request.get("summary") or ""),
                    artifact_digest=str(metadata.get("artifact_digest") or ""),
                )
                created_at = str(record.get("created_at") or now)
                updated_at = str(record.get("updated_at") or now)
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO approvals
                    (approval_id, request_key, workflow_id, application_case_id, job_id, approval_type,
                     execution_mode, target_country, status, requested_action, available_actions_json,
                     context_json, artifact_digest, artifact_refs_json, policy_version, request_revision,
                     legacy, legacy_id, legacy_source, created_at, updated_at, resolved_at, resolved_by,
                     resolution, expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        approval_id,
                        request_key,
                        workflow_id,
                        "",
                        "",
                        approval_type.value,
                        execution_mode.value,
                        target_country.value,
                        status.value,
                        str(request.get("action") or ""),
                        json.dumps(["APPROVE", "REJECT", "HOLD"]),
                        context.model_dump_json(),
                        context.artifact_digest,
                        "[]",
                        "",
                        1,
                        1,
                        legacy_id,
                        source,
                        created_at,
                        updated_at,
                        updated_at,
                        "",
                        "imported legacy approval",
                        "",
                    ),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO approval_legacy_map
                    (legacy_id, legacy_source, country, approval_id, imported_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (legacy_id, source, country, approval_id, now),
                )
                imported += cursor.rowcount
        return imported

    def import_legacy_path(self, path: str | Path, *, source: str = "", country: str = "") -> int:
        file_path = Path(path)
        data = json.loads(file_path.read_text(encoding="utf-8") or "{}")
        approvals = data.get("approvals", {}) if isinstance(data, dict) else {}
        resolved_source = source or file_path.name
        return self.import_legacy_records(approvals.values(), source=resolved_source, country=country)

    def legacy_mapping(self) -> list[dict[str, Any]]:
        with self.store.transaction() as conn:
            rows = conn.execute(
                "SELECT * FROM approval_legacy_map ORDER BY imported_at, approval_id"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _legacy_enum(enum_type: Any, value: Any, default: Any) -> Any:
        try:
            return enum_type(str(value))
        except (ValueError, TypeError):
            return default

    # --- row -> domain ------------------------------------------------------

    @staticmethod
    def _row_to_request(row: Any) -> ApprovalRequest:
        context_raw = json.loads(row["context_json"] or "{}") if row["context_json"] else {}
        context = ApprovalContext.model_validate(context_raw) if context_raw else ApprovalContext()
        refs = json.loads(row["artifact_refs_json"] or "[]") if row["artifact_refs_json"] else []
        context = context.model_copy(
            update={
                "artifact_digest": row["artifact_digest"] or context.artifact_digest,
                "artifact_refs": list(refs) or context.artifact_refs,
            }
        )
        actions_raw = json.loads(row["available_actions_json"] or "[]") if row["available_actions_json"] else []
        actions = [ApprovalAction(item) for item in actions_raw] or [
            ApprovalAction.APPROVE,
            ApprovalAction.REJECT,
            ApprovalAction.HOLD,
        ]
        return ApprovalRequest(
            approval_id=row["approval_id"],
            workflow_id=row["workflow_id"] or f"legacy:{row['approval_id']}",
            job_id=row["job_id"] or "",
            application_case_id=row["application_case_id"] or "",
            approval_type=ApprovalService._safe_enum(ApprovalType, row["approval_type"], ApprovalType.RESUME),
            execution_mode=ApprovalService._safe_enum(ExecutionMode, row["execution_mode"], ExecutionMode.AUTONOMOUS),
            target_country=ApprovalService._safe_enum(TargetCountry, row["target_country"], TargetCountry.US),
            status=ApprovalService._safe_enum(ApprovalStatus, row["status"], ApprovalStatus.PENDING),
            requested_action=row["requested_action"] or "approve",
            available_actions=actions,
            context=context,
            request_revision=int(row["request_revision"] or 1),
            created_at=row["created_at"] or "",
            expires_at=row["expires_at"] or "",
            resolved_at=row["resolved_at"] or "",
            resolved_by=row["resolved_by"] or "",
            resolution=row["resolution"] or "",
        )

    @staticmethod
    def _safe_enum(enum_type: Any, value: Any, default: Any) -> Any:
        try:
            return enum_type(str(value))
        except (ValueError, TypeError):
            return default


def main(argv: list[str] | None = None) -> int:
    """Review or decide an exact approval as the local CLI operator; never execute it inline."""
    import argparse
    from src.paths import load_project_env, workflow_db_path
    from src.workflow.human_interaction import ui_projection

    parser = argparse.ArgumentParser(description=main.__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("review", "decide"):
        command = commands.add_parser(name)
        command.add_argument("--workflow-id", required=True)
        command.add_argument("--approval-id", required=True)
        if name == "decide":
            command.add_argument("--action", choices=("approve", "reject", "hold"), required=True)
            command.add_argument("--revision", type=int, required=True)
            command.add_argument("--artifact-digest", required=True, help="Exact displayed digest; use an empty string if none")
    args = parser.parse_args(argv)
    load_project_env()
    store = WorkflowStore(workflow_db_path())
    service = ApprovalService(store)
    request = service.get(args.approval_id)
    if request is None or request.workflow_id != args.workflow_id or store.get_run(args.workflow_id) is None:
        print(json.dumps({"ok": False, "status": "not_found"}))
        return 1
    if args.command == "review":
        print(json.dumps({"ok": True, "approval": ui_projection(request)}, sort_keys=True))
        return 0
    if request.approval_type is ApprovalType.APPLICATION_SUBMIT:
        print(json.dumps({"ok": False, "status": "unsupported", "message": "Final submission remains in its existing guarded path"}))
        return 1
    result = service.resolve(args.approval_id, args.action, actor_id="local-cli", source="cli",
                             request_revision=args.revision, expected_workflow_id=args.workflow_id,
                             expected_artifact_digest=args.artifact_digest)
    print(json.dumps({"ok": result.status in {OUTCOME_RESOLVED, OUTCOME_HELD, OUTCOME_DUPLICATE},
                      "status": result.status, "approval_id": result.approval_id,
                      "command_id": result.resume_command_id, "message": result.message}, sort_keys=True))
    return 0 if result.status in {OUTCOME_RESOLVED, OUTCOME_HELD, OUTCOME_DUPLICATE} else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "APPROVAL_RESUME_COMMAND",
    "ACTIVE_STATUSES",
    "TERMINAL_STATUSES",
    "OUTCOME_RESOLVED",
    "OUTCOME_HELD",
    "OUTCOME_DUPLICATE",
    "OUTCOME_CONFLICT",
    "OUTCOME_STALE",
    "OUTCOME_NOT_FOUND",
    "OUTCOME_LEGACY",
    "ResolutionOutcome",
    "request_key_for",
    "ApprovalService",
]
