"""Durable command inbox domain (W9, audit H1)."""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import timedelta

from src.db.store.base import (
    COMMAND_DONE,
    COMMAND_FAILED,
    COMMAND_LEASED,
    COMMAND_PENDING,
    PREPARE_COMMAND_TYPE,
    NodeAttempt,
    WorkflowCommand,
    _command_type_is_prepare,
    _deterministic_id,
    _parse_iso,
    _shift_seconds,
    utc_now,
)


class CommandLeaseMismatch(RuntimeError):
    """A worker tried to settle a command leased by someone else (W10)."""


class CommandDomain:
    """Methods were moved verbatim from WorkflowStore."""

    def enqueue_command(
        self,
        command_type: str,
        *,
        workflow_id: str = "",
        payload: dict[str, Any] | None = None,
        dedupe_key: str = "",
        max_attempts: int = 5,
        available_at: str = "",
    ) -> WorkflowCommand:
        dedupe = dedupe_key or None
        if dedupe:
            existing = self._command_by_dedupe(dedupe)
            if existing is not None:
                return existing
        command_id = f"cmd_{uuid.uuid4().hex}"
        now = utc_now()
        try:
            with self.transaction() as conn:
                conn.execute(
                    """
                    INSERT INTO workflow_commands
                    (command_id, command_type, workflow_id, dedupe_key, payload_json, status, attempts,
                     max_attempts, lease_owner, lease_expires_at, available_at, result_json, error,
                     created_at, updated_at, completed_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, '', '', ?, '{}', '', ?, ?, '')
                    """,
                    (
                        command_id,
                        command_type,
                        workflow_id,
                        dedupe,
                        json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                        int(max_attempts),
                        available_at,
                        now,
                        now,
                    ),
                )
        except sqlite3.IntegrityError:
            existing = self._command_by_dedupe(dedupe) if dedupe else None
            if existing is not None:
                return existing
            raise
        return self.get_command(command_id)  # type: ignore[return-value]

    def _command_by_dedupe(self, dedupe_key: str) -> WorkflowCommand | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_commands WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
        return self._row_to_command(row) if row else None

    def _row_to_command(self, row: sqlite3.Row) -> WorkflowCommand:
        return WorkflowCommand(
            command_id=row["command_id"],
            command_type=row["command_type"],
            workflow_id=row["workflow_id"],
            payload=json.loads(row["payload_json"] or "{}"),
            status=row["status"],
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            lease_owner=row["lease_owner"],
            lease_expires_at=row["lease_expires_at"],
            available_at=row["available_at"],
            dedupe_key=row["dedupe_key"] or "",
            result=json.loads(row["result_json"] or "{}"),
            error=row["error"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            completed_at=row["completed_at"],
        )

    def get_command(self, command_id: str) -> WorkflowCommand | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_commands WHERE command_id = ?", (command_id,)
            ).fetchone()
        return self._row_to_command(row) if row else None

    def update_pending_command_payload(self, command_id: str, payload: dict[str, Any]) -> bool:
        """Update a queued command only while it is still pending."""
        with self.transaction() as conn:
            cursor = conn.execute(
                "UPDATE workflow_commands SET payload_json = ?, updated_at = ? "
                "WHERE command_id = ? AND status = 'pending'",
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                    str(command_id),
                ),
            )
        return cursor.rowcount == 1

    def list_commands(self, status: str | None = None) -> list[WorkflowCommand]:
        query = "SELECT * FROM workflow_commands"
        params: tuple[Any, ...] = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY created_at, command_id"
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_command(row) for row in rows]

    def command_count(self) -> int:
        """Total command rows — the monotonic component of resume dedupe keys."""
        with self._read() as conn:
            row = conn.execute("SELECT COUNT(*) FROM workflow_commands").fetchone()
        return int(row[0]) if row else 0

    def claim_command(
        self,
        worker_id: str,
        lease_seconds: float = 60.0,
        now: str | None = None,
        *,
        exclude_workflow_ids: list[str] | tuple[str, ...] | None = None,
    ) -> WorkflowCommand | None:
        """Atomically claim one runnable (pending or lease-expired) command.

        ``exclude_workflow_ids`` keeps a concurrent pool from claiming a second
        command of a workflow it is already executing (per-workflow exclusivity
        within the claiming process); the guard is part of both the candidate
        scan and the guarded UPDATE, so exclusivity stays atomic.
        """
        now_iso = now or utc_now()
        expires = _shift_seconds(now_iso, lease_seconds)
        excluded = [str(w) for w in (exclude_workflow_ids or []) if str(w)]
        exclude_sql = ""
        params: dict[str, Any] = {"now": now_iso, "worker": worker_id, "expires": expires}
        if excluded:
            exclude_sql = " AND workflow_id NOT IN (%s)" % ", ".join(f":ex{i}" for i in range(len(excluded)))
            for i, wf in enumerate(excluded):
                params[f"ex{i}"] = wf
        candidate_sql = f"""
            SELECT command_id FROM workflow_commands
            WHERE ((status = 'pending' AND (available_at = '' OR available_at <= :now))
               OR (status = 'leased' AND lease_expires_at <> '' AND lease_expires_at <= :now)){exclude_sql}
            ORDER BY created_at, command_id
            LIMIT 1
        """
        update_sql = f"""
            UPDATE workflow_commands
            SET status = 'leased', lease_owner = :worker, lease_expires_at = :expires,
                attempts = attempts + 1, updated_at = :now
            WHERE command_id = :cid
              AND ((status = 'pending' AND (available_at = '' OR available_at <= :now))
                OR (status = 'leased' AND lease_expires_at <> '' AND lease_expires_at <= :now)){exclude_sql}
        """
        with self.transaction() as conn:
            row = conn.execute(
                candidate_sql, params
            ).fetchone()
            if row is None:
                return None
            cursor = conn.execute(
                update_sql,
                {**params, "cid": row["command_id"]},
            )
            if cursor.rowcount != 1:  # pragma: no cover - defensive under contention
                return None
            command_id = row["command_id"]
        return self.get_command(command_id)

    def renew_command(self, command_id: str, worker_id: str, lease_seconds: float = 60.0, now: str | None = None) -> bool:
        """Extend a live lease held by ``worker_id`` (heartbeat for long commands).

        A worker that is still executing a long command re-extends its lease so
        peer workers and the stale-lease watchdog never touch in-flight work.
        Ownership-guarded: returns ``False`` when the command is no longer
        leased by this worker (completed, failed, re-claimed, or settled) —
        the caller should stop working and let settlement fail honestly.
        """
        now_iso = now or utc_now()
        expires = _shift_seconds(now_iso, lease_seconds)
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE workflow_commands
                SET lease_expires_at = :expires, updated_at = :now
                WHERE command_id = :cid
                  AND status = 'leased'
                  AND lease_owner = :worker
                """,
                {"expires": expires, "now": now_iso, "cid": command_id, "worker": worker_id},
            )
            renewed = cursor.rowcount == 1
        return renewed

    def expire_leases(self, now: str | None = None) -> int:
        now_iso = now or utc_now()
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                UPDATE workflow_commands
                SET status = 'pending', lease_owner = '', lease_expires_at = '', updated_at = ?
                WHERE status = 'leased' AND lease_expires_at <> '' AND lease_expires_at <= ?
                """,
                (now_iso, now_iso),
            )
        return cursor.rowcount

    def complete_command(
        self,
        command_id: str,
        worker_id: str,
        result: dict[str, Any] | None = None,
    ) -> WorkflowCommand | None:
        now = utc_now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT status, command_type, lease_owner FROM workflow_commands WHERE command_id = ?", (command_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown command: {command_id}")
            if row["status"] == COMMAND_DONE:
                return None
            # W10 (release debt): a stray worker may not settle another
            # worker's leased command. Claims are atomic; settlement is now
            # owner-checked. Non-leased (pending/done/failed) rows settle
            # owner-free, preserving the operator/recovery helpers that have
            # always been allowed to finalize anything.
            if row["status"] == COMMAND_LEASED and str(row["lease_owner"] or "") != str(worker_id):
                raise CommandLeaseMismatch(f"command {command_id} is leased by '{row['lease_owner']}', not '{worker_id}'")
            conn.execute(
                """
                UPDATE workflow_commands
                SET status = 'done', result_json = ?, lease_owner = '', lease_expires_at = '',
                    error = '', completed_at = ?, updated_at = ?
                WHERE command_id = ?
                """,
                (json.dumps(result or {}, ensure_ascii=False, sort_keys=True), now, now, command_id),
            )
            if row["command_type"] == PREPARE_COMMAND_TYPE:
                self._release_prepare_dedupe(conn, command_id)
        return self.get_command(command_id)

    def fail_command(
        self,
        command_id: str,
        worker_id: str,
        error: str,
        *,
        retry: bool = True,
        available_at: str = "",
        now: str | None = None,
    ) -> WorkflowCommand | None:
        now_iso = now or utc_now()
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT attempts, max_attempts, status, lease_owner FROM workflow_commands WHERE command_id = ?",
                (command_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown command: {command_id}")
            # W10 (release debt): same owner-check as complete_command.
            if row["status"] == COMMAND_LEASED and str(row["lease_owner"] or "") != str(worker_id):
                raise CommandLeaseMismatch(f"command {command_id} is leased by '{row['lease_owner']}', not '{worker_id}'")
            attempts = int(row["attempts"])
            max_attempts = int(row["max_attempts"])
            if retry and attempts < max_attempts:
                conn.execute(
                    """
                    UPDATE workflow_commands
                    SET status = 'pending', lease_owner = '', lease_expires_at = '',
                        error = ?, available_at = ?, updated_at = ?
                    WHERE command_id = ?
                    """,
                    (error, available_at, now_iso, command_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE workflow_commands
                    SET status = 'failed', lease_owner = '', lease_expires_at = '',
                        error = ?, completed_at = ?, updated_at = ?
                    WHERE command_id = ?
                    """,
                    (error, now_iso, now_iso, command_id),
                )
                if _command_type_is_prepare(conn, command_id):
                    self._release_prepare_dedupe(conn, command_id)
        return self.get_command(command_id)

    @staticmethod
    def _release_prepare_dedupe(conn, command_id: str) -> None:
        """Free a terminal PREPARE command's dedupe key for the next batch.

        Releasing (NULLing) the key lets a later answered batch enqueue a fresh
        preparation for the same workflow instead of silently reusing the
        completed command. NULL keys are exempt from the UNIQUE constraint.
        """
        conn.execute(
            "UPDATE workflow_commands SET dedupe_key = NULL, updated_at = ? WHERE command_id = ?",
            (utc_now(), command_id),
        )

    def requeue_command(self, command_id: str, *, available_at: str = "", now: str | None = None) -> WorkflowCommand | None:
        """Reset a failed command to ``pending`` (idempotent; no-op when done)."""
        now_iso = now or utc_now()
        with self.transaction() as conn:
            row = conn.execute("SELECT status FROM workflow_commands WHERE command_id = ?", (command_id,)).fetchone()
            if row is None:
                raise KeyError(f"unknown command: {command_id}")
            if row["status"] == COMMAND_DONE:
                return None
            conn.execute(
                """
                UPDATE workflow_commands
                SET status = 'pending', lease_owner = '', lease_expires_at = '',
                    error = '', available_at = ?, updated_at = ?
                WHERE command_id = ?
                """,
                (available_at, now_iso, command_id),
            )
        return self.get_command(command_id)

    # --- outbox / execution ledger -----------------------------------------
