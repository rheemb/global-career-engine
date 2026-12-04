"""Transactional SQLite domain store and durable workflow state (Phase 6).

W9 (audit H1): this facade composes the store from domain mixins —
``db.store.intake_domain`` (jobs/intake/ETL publications/source leases) and
``db.store.command_domain`` (the durable command inbox) over the shared kernel
in ``db.store.base``. The class name, constructor and every public method are
unchanged; callers keep importing from this module.
"""
from __future__ import annotations

# Public surface re-exports (unchanged contract).
import contextlib
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Iterator

import src.paths as paths
from src.db import sqlite_manager as db_util
from src.db.migrate import run_migrations

from src.db.store.base import (  # noqa: F401 - public re-exports
    COMMAND_DONE,
    COMMAND_FAILED,
    COMMAND_LEASED,
    COMMAND_PENDING,
    MIGRATIONS_DIR,
    SCHEMA_VERSION,
    Checkpoint,
    IntakePersistenceResult,
    NodeAttempt,
    PREPARE_COMMAND_TYPE,
    SourceState,
    WorkflowCommand,
    decode_graph_state,
    encode_graph_state,
    stable_job_id,
    utc_now,
)
from src.db.store.command_domain import CommandDomain  # noqa: F401
from src.db.store.intake_domain import IntakeDomain  # noqa: F401
from src.db.store.opportunity_domain import OpportunityDomain, assign_discovery, pending_review
from src.db.store.base import _deterministic_id  # noqa: F401 - core event helper
from src.workflow.domain import (
    ClaimReport,
    ResumeJDAlignmentReport,
    WorkflowState,
    WorkflowStatus,
)

logger = logging.getLogger("db.workflow_store")


class WorkflowStore(IntakeDomain, CommandDomain, OpportunityDomain):
    """Transactional, versioned SQLite domain store for the shared workflow."""

    def __init__(self, db_path: str | Path | None = None, *, auto_initialize: bool = True) -> None:
        raw = db_path if db_path is not None else paths.workflow_db_path()
        self._memory = str(raw) == ":memory:"
        self.db_path: Any = ":memory:" if self._memory else Path(raw)
        if not self._memory and paths.is_synced_or_project_path(self.db_path):
            logger.warning(
                "workflow DB path %s is inside a synced/project directory; "
                "prefer a local non-synced path via GCE_DB_DIR / GCE_STATE_DB_PATH",
                self.db_path,
            )
        if auto_initialize:
            self.initialize()

    # --- connection / transactions -----------------------------------------

    def is_restore_drill(self) -> bool:
        from src.db.backup import RESTORE_MARKER

        return not self._memory and (self.db_path.resolve().parent / RESTORE_MARKER).exists()

    def _connect(self) -> sqlite3.Connection:
        if self.is_restore_drill():
            url = self.db_path.resolve().as_uri() + "?mode=ro"
            conn = sqlite3.connect(url, uri=True, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        if not self._memory:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Centralized factory: WAL journaling + busy_timeout=5000 on every
        # connection so domain writes and the LangGraph checkpointer coexist.
        return db_util.connect_sqlite(
            self.db_path,
            row_factory=sqlite3.Row,
            isolation_level=None,
            foreign_keys=True,
        )

    @contextlib.contextmanager
    def _read(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """A write transaction with rollback on any error."""
        if self.is_restore_drill():
            raise ValueError("restore drill workflow state is read-only")
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    # --- migrations ---------------------------------------------------------

    def _migration_files(self) -> list[tuple[int, Path]]:
        files: list[tuple[int, Path]] = []
        for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
            match = re.match(r"(\d+)_", path.name)
            if match:
                files.append((int(match.group(1)), path))
        return sorted(files)

    def initialize(self) -> None:
        """Apply pending migrations via the shared, idempotent runner."""
        if self.is_restore_drill():
            return
        run_migrations(self.db_path, migrations_dir=MIGRATIONS_DIR, verbose=False)
        self._ensure_discovery_profile_columns()
        self._seed_discovery_defaults()

    def _ensure_discovery_profile_columns(self) -> None:
        with self.transaction() as conn:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(discovery_profiles)")}
            if "criteria_json" not in columns:
                conn.execute("ALTER TABLE discovery_profiles ADD COLUMN criteria_json TEXT NOT NULL DEFAULT '{}'")
            for field in ("title", "title_alternatives", "aliases", "curated_synonyms", "skills", "seniority", "experience",
                          "sector", "mode", "country", "authorization", "salary_min", "salary_max", "salary_currency",
                          "salary_type", "employment_types", "exclusions", "salary_hard_filter", "country_hard_filter",
                          "mode_hard_filter"):
                if field not in columns:
                    conn.execute(f"ALTER TABLE discovery_profiles ADD COLUMN {field} TEXT DEFAULT ''")

    def schema_version(self) -> int:
        with self._read() as conn:
            row = conn.execute("SELECT MAX(version) AS version FROM schema_migrations").fetchone()
        return int(row["version"] or 0)

    def applied_migrations(self) -> list[int]:
        with self._read() as conn:
            rows = conn.execute("SELECT version FROM schema_migrations ORDER BY version").fetchall()
        return [int(row["version"]) for row in rows]

    def table_names(self) -> set[str]:
        with self._read() as conn:
            rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        return {row["name"] for row in rows}
    def list_events(self, workflow_id: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM events"
        params: list[Any] = []
        if workflow_id is not None:
            query += " WHERE workflow_id = ?"
            params.append(workflow_id)
        query += " ORDER BY occurred_at, event_id"
        if limit is not None:
            query += " LIMIT ?"
            params.append(int(limit))
        with self._read() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        return [dict(row) for row in rows]

    def record_workflow_events(self, workflow_id: str, entries: list[dict[str, Any]]) -> int:
        """Append semantic, human-readable audit events for a workflow.

        Events are idempotent: the ``event_id`` is deterministic over the
        workflow, event type and payload, so replaying the same summaries does not
        duplicate rows. Returns the number of rows actually inserted.
        """
        written = 0
        now = utc_now()
        with self.transaction() as conn:
            for entry in entries:
                event_type = str(entry.get("event_type") or "AGENT_AUDIT")
                payload = {key: value for key, value in entry.items() if key not in {"event_type", "occurred_at"}}
                event_id = _deterministic_id("evt", workflow_id, event_type, json.dumps(payload, sort_keys=True, default=str))
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO events
                    (event_id, event_type, workflow_id, job_id, identity, payload_json, occurred_at)
                    VALUES (?, ?, ?, '', '', ?, ?)
                    """,
                    (
                        event_id,
                        event_type,
                        workflow_id,
                        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str),
                        str(entry.get("occurred_at") or now),
                    ),
                )
                written += cursor.rowcount
        return written

    # --- cases / runs / attempts / checkpoints -----------------------------

    def _ensure_case_in(self, conn: sqlite3.Connection, workflow: WorkflowState) -> str:
        application_case_id = workflow.application_case_id or f"case_{workflow.workflow_id}"
        now = utc_now()
        initial_state = encode_graph_state(
            {"workflow": workflow.model_copy(update={"application_case_id": application_case_id}), "node_trace": []}
        )
        status = workflow.status.value if hasattr(workflow.status, "value") else str(workflow.status)
        conn.execute(
            """
            INSERT OR IGNORE INTO application_cases
            (application_case_id, workflow_id, job_id, job_revision_id, execution_mode, target_country, status, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                application_case_id,
                workflow.workflow_id,
                workflow.job_id,
                workflow.job_revision_id,
                workflow.execution_mode.value,
                workflow.target_country.value,
                status,
                now,
                now,
            ),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO workflow_runs
            (workflow_id, application_case_id, thread_id, graph_version, current_stage, status, state_json, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                workflow.workflow_id,
                application_case_id,
                workflow.thread_id or workflow.workflow_id,
                workflow.graph_version,
                workflow.current_stage,
                status,
                initial_state,
                now,
                now,
            ),
        )
        return application_case_id

    def ensure_case(self, workflow: WorkflowState) -> str:
        with self.transaction() as conn:
            return self._ensure_case_in(conn, workflow)

    def get_case(self, workflow_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM application_cases WHERE workflow_id = ?", (workflow_id,)).fetchone()
        return dict(row) if row else None

    def get_case_for_job(self, job_id: str) -> dict[str, Any] | None:
        """Return the most recent application case for a job, if any."""
        if not job_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM application_cases WHERE job_id = ? ORDER BY created_at DESC, application_case_id DESC LIMIT 1",
                (str(job_id),),
            ).fetchone()
        return dict(row) if row else None

    def has_application_submission(self, workflow_id: str) -> bool:
        """True when an application submission exists for a workflow (Phase 12)."""
        if not workflow_id:
            return False
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM application_submissions WHERE workflow_id = ? LIMIT 1", (str(workflow_id),)
            ).fetchone()
        return row is not None

    def list_cases(self) -> list[dict[str, Any]]:
        with self._read() as conn:
            rows = conn.execute("SELECT * FROM application_cases ORDER BY created_at, workflow_id").fetchall()
        return [dict(row) for row in rows]

    def load_graph_states(self, workflow_ids: list[str] | None = None) -> dict[str, dict[str, Any]]:
        """Decoded graph state for every workflow run, read on one connection."""
        with self._read() as conn:
            rows = conn.execute("SELECT workflow_id, state_json FROM workflow_runs").fetchall()
        wanted = set(workflow_ids) if workflow_ids is not None else None
        return {str(row["workflow_id"]): decode_graph_state(row["state_json"]) for row in rows
                if wanted is None or str(row["workflow_id"]) in wanted}

    def latest_resume_drafts(self) -> dict[str, dict[str, Any]]:
        """Newest persisted draft payload per workflow, read on one connection.

        Same decoding rules as :meth:`latest_resume_draft`: unparseable or
        non-dict payloads map to nothing, so callers see identical results.
        """
        try:
            with self._read() as conn:
                rows = conn.execute(
                    "SELECT workflow_id, payload_json FROM resume_drafts "
                    "ORDER BY created_at DESC, draft_id DESC"
                ).fetchall()
        except sqlite3.OperationalError:
            return {}
        out: dict[str, dict[str, Any]] = {}
        seen: set[str] = set()
        for row in rows:
            wid = str(row["workflow_id"])
            if wid in seen:
                continue
            seen.add(wid)  # A malformed newest draft must not revive an older one.
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                out[wid] = payload
        return out

    def get_run(self, workflow_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)).fetchone()
        return dict(row) if row else None

    def load_graph_state(self, workflow_id: str) -> dict[str, Any] | None:
        run = self.get_run(workflow_id)
        if run is None:
            return None
        return decode_graph_state(run["state_json"])

    def save_checkpoint(
        self,
        workflow_id: str,
        thread_id: str,
        state: dict[str, Any],
        *,
        command_id: str = "",
    ) -> str:
        workflow: WorkflowState = state["workflow"]
        sequence = len(state.get("node_trace") or [])
        stage = workflow.current_stage
        status = workflow.status.value if hasattr(workflow.status, "value") else str(workflow.status)
        state_json = encode_graph_state(state)
        checkpoint_id = f"ckpt_{workflow_id}_{sequence}"
        now = utc_now()
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO workflow_checkpoints
                (checkpoint_id, workflow_id, thread_id, command_id, sequence, stage, status, state_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (checkpoint_id, workflow_id, thread_id, command_id, sequence, stage, status, state_json, now),
            )
            conn.execute(
                """
                UPDATE workflow_runs
                SET thread_id = ?, current_stage = ?, status = ?, state_json = ?, checkpoint_id = ?, updated_at = ?
                WHERE workflow_id = ?
                """,
                (thread_id, stage, status, state_json, checkpoint_id, now, workflow_id),
            )
            conn.execute(
                "UPDATE application_cases SET status = ?, updated_at = ? WHERE workflow_id = ?",
                (status, now, workflow_id),
            )
        return checkpoint_id

    # --- user-initiated status updates (manual, additive) -------------------

    def _insert_audit_event(
        self,
        conn: sqlite3.Connection,
        workflow_id: str,
        *,
        actor: str,
        message: str,
        now: str,
    ) -> None:
        payload = {"actor": str(actor or "ui"), "message": str(message or "")}
        event_id = _deterministic_id(
            "evt", workflow_id, "AGENT_AUDIT", json.dumps(payload, sort_keys=True, default=str), now
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO events
            (event_id, event_type, workflow_id, job_id, identity, payload_json, occurred_at)
            VALUES (?, 'AGENT_AUDIT', ?, '', '', ?, ?)
            """,
            (event_id, workflow_id, json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str), now),
        )

    def set_workflow_statuses(
        self,
        workflow_ids: list[str] | tuple[str, ...],
        status: WorkflowStatus | str,
        *,
        actor: str = "ui",
        note: str = "",
    ) -> int:
        """Set the same status on many workflows in ONE atomic transaction.

        Raises :class:`KeyError` (with the list of missing ids) and updates
        nothing when any workflow does not exist, so a bulk operation is
        all-or-nothing. Updates ``application_cases.status``,
        ``workflow_runs.status`` + ``state_json`` and ``updated_at`` together, and
        appends one ``AGENT_AUDIT`` event per workflow.
        """
        target = status if isinstance(status, WorkflowStatus) else WorkflowStatus(str(status))
        ids = [str(item).strip() for item in (workflow_ids or []) if str(item).strip()]
        if not ids:
            return 0
        now = utc_now()
        with self.transaction() as conn:
            missing = [
                wid
                for wid in ids
                if conn.execute("SELECT 1 FROM application_cases WHERE workflow_id = ?", (wid,)).fetchone() is None
            ]
            if missing:
                raise KeyError(missing)
            for wid in ids:
                previous = ""
                run = conn.execute("SELECT state_json FROM workflow_runs WHERE workflow_id = ?", (wid,)).fetchone()
                if run is not None:
                    try:
                        state = decode_graph_state(run["state_json"])
                        workflow = state["workflow"]
                        previous = workflow.status.value if hasattr(workflow.status, "value") else str(workflow.status)
                        workflow.status = target
                        state["workflow"] = workflow
                        conn.execute(
                            "UPDATE workflow_runs SET status = ?, state_json = ?, updated_at = ? WHERE workflow_id = ?",
                            (target.value, encode_graph_state(state), now, wid),
                        )
                    except Exception:  # noqa: BLE001 - decode drift must not lose the status write
                        conn.execute(
                            "UPDATE workflow_runs SET status = ?, updated_at = ? WHERE workflow_id = ?",
                            (target.value, now, wid),
                        )
                conn.execute(
                    "UPDATE application_cases SET status = ?, updated_at = ? WHERE workflow_id = ?",
                    (target.value, now, wid),
                )
                if previous and previous != target.value:
                    message = f"Status changed {previous} \u2192 {target.value}"
                else:
                    message = f"Status set to {target.value}"
                if note:
                    message = f"{message} ({note})"
                self._insert_audit_event(conn, wid, actor=actor, message=message, now=now)
        return len(ids)

    def set_workflow_status(
        self,
        workflow_id: str,
        status: WorkflowStatus | str,
        *,
        actor: str = "ui",
        note: str = "",
    ) -> int:
        """Set one workflow's status atomically. Returns 1 (or raises KeyError)."""
        return self.set_workflow_statuses([workflow_id], status, actor=actor, note=note)

    def _row_to_checkpoint(self, row: sqlite3.Row) -> Checkpoint:
        return Checkpoint(
            checkpoint_id=row["checkpoint_id"],
            workflow_id=row["workflow_id"],
            thread_id=row["thread_id"],
            command_id=row["command_id"],
            sequence=int(row["sequence"]),
            stage=row["stage"],
            status=row["status"],
            state=decode_graph_state(row["state_json"]),
            created_at=row["created_at"],
        )

    def checkpoint_for_command(self, command_id: str) -> Checkpoint | None:
        if not command_id:
            return None
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_checkpoints WHERE command_id = ? ORDER BY sequence DESC LIMIT 1",
                (command_id,),
            ).fetchone()
        return self._row_to_checkpoint(row) if row else None

    def latest_checkpoint(self, workflow_id: str) -> Checkpoint | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM workflow_checkpoints WHERE workflow_id = ? ORDER BY sequence DESC LIMIT 1",
                (workflow_id,),
            ).fetchone()
        return self._row_to_checkpoint(row) if row else None

    def list_checkpoints(self, workflow_id: str) -> list[Checkpoint]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM workflow_checkpoints WHERE workflow_id = ? ORDER BY sequence",
                (workflow_id,),
            ).fetchall()
        return [self._row_to_checkpoint(row) for row in rows]

    def record_node_attempts(self, workflow_id: str, command_id: str, trace: list[str]) -> int:
        """Record one row per node visit, idempotent per (workflow, stage, attempt)."""
        counter: dict[str, int] = {}
        now = utc_now()
        written = 0
        with self.transaction() as conn:
            for stage in trace:
                counter[stage] = counter.get(stage, 0) + 1
                attempt_id = _deterministic_id("att", workflow_id, stage, str(counter[stage]))
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO node_attempts
                    (attempt_id, workflow_id, command_id, stage, attempt, status, detail, started_at, finished_at)
                    VALUES (?, ?, ?, ?, ?, 'completed', '', ?, ?)
                    """,
                    (attempt_id, workflow_id, command_id, stage, counter[stage], now, now),
                )
                written += cursor.rowcount
        return written

    def list_node_attempts(self, workflow_id: str) -> list[NodeAttempt]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM node_attempts WHERE workflow_id = ? ORDER BY started_at, attempt_id",
                (workflow_id,),
            ).fetchall()
        return [
            NodeAttempt(
                attempt_id=row["attempt_id"],
                workflow_id=row["workflow_id"],
                command_id=row["command_id"],
                stage=row["stage"],
                attempt=int(row["attempt"]),
                status=row["status"],
                detail=row["detail"],
                started_at=row["started_at"],
                finished_at=row["finished_at"],
            )
            for row in rows
        ]

    # --- command inbox/outbox ----------------------------------------------

    def enqueue_outbox(
        self,
        channel: str,
        payload: dict[str, Any],
        *,
        dedupe_key: str = "",
        workflow_id: str = "",
    ) -> str:
        outbox_id = f"out_{uuid.uuid4().hex}"
        now = utc_now()
        with self.transaction() as conn:
            cursor = conn.execute(
                """
                INSERT OR IGNORE INTO outbox
                (outbox_id, channel, workflow_id, dedupe_key, payload_json, status, attempts, delivery_error, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', 0, '', ?, ?)
                """,
                (
                    outbox_id,
                    channel,
                    workflow_id,
                    dedupe_key or None,
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    now,
                    now,
                ),
            )
            if cursor.rowcount == 0 and dedupe_key:
                existing = conn.execute(
                    "SELECT outbox_id FROM outbox WHERE dedupe_key = ?", (dedupe_key,)
                ).fetchone()
                if existing is not None:
                    return str(existing["outbox_id"])
        return outbox_id

    def list_outbox(self, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM outbox"
        params: tuple[Any, ...] = ()
        if status:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY created_at, outbox_id"
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def record_execution_attempt(
        self,
        workflow_id: str,
        action: str,
        *,
        target: str = "",
        status: str = "attempted",
        receipt_ref: str = "",
        detail: dict[str, Any] | None = None,
    ) -> str:
        attempt_id = f"exec_{uuid.uuid4().hex}"
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO execution_attempts
                (execution_attempt_id, workflow_id, action, target, status, receipt_ref, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    attempt_id,
                    workflow_id,
                    action,
                    target,
                    status,
                    receipt_ref,
                    json.dumps(detail or {}, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                ),
            )
        return attempt_id

    def list_execution_attempts(self, workflow_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM execution_attempts"
        params: tuple[Any, ...] = ()
        if workflow_id is not None:
            query += " WHERE workflow_id = ?"
            params = (workflow_id,)
        query += " ORDER BY created_at, execution_attempt_id"
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def record_artifact(
        self,
        workflow_id: str,
        kind: str,
        *,
        digest: str = "",
        ref: str = "",
        metadata: dict[str, Any] | None = None,
        connection: sqlite3.Connection | None = None,
    ) -> str:
        """Record an immutable artifact reference; idempotent by content."""
        artifact_id = _deterministic_id("art", workflow_id, kind, digest, ref)
        with (self.transaction() if connection is None else contextlib.nullcontext(connection)) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO artifact_manifest
                (artifact_id, workflow_id, kind, digest, ref, metadata_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    artifact_id,
                    workflow_id,
                    kind,
                    digest,
                    ref,
                    json.dumps(metadata or {}, ensure_ascii=False, sort_keys=True),
                    utc_now(),
                ),
            )
        return artifact_id

    def list_artifacts(self, workflow_id: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT * FROM artifact_manifest"
        params: tuple[Any, ...] = ()
        if workflow_id is not None:
            query += " WHERE workflow_id = ?"
            params = (workflow_id,)
        query += " ORDER BY created_at, artifact_id"
        with self._read() as conn:
            rows = conn.execute(query, params).fetchall()
        return [dict(row) for row in rows]

    def latest_resume_draft(self, workflow_id: str) -> dict[str, Any] | None:
        """Return the newest persisted tailored draft payload for a workflow.

        Read-only convenience over the Phase 10 ``resume_drafts`` table. Returns
        ``None`` when no draft was ever persisted for the workflow.
        """
        if not workflow_id:
            return None
        try:
            with self._read() as conn:
                row = conn.execute(
                    "SELECT payload_json FROM resume_drafts WHERE workflow_id = ? "
                    "ORDER BY created_at DESC, draft_id DESC LIMIT 1",
                    (str(workflow_id),),
                ).fetchone()
        except sqlite3.OperationalError:
            return None
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def save_resume_draft(self, workflow_id: str, draft: dict[str, Any]) -> None:
        """Persist (create or replace) a tailored resume draft payload for a workflow.

        The draft payload is stored as JSON in ``resume_drafts.payload_json``.
        Calling with the same ``workflow_id`` replaces the previous draft
        (INSERT OR REPLACE on ``workflow_id``).
        """
        if not workflow_id:
            raise ValueError("workflow_id is required")
        if not isinstance(draft, dict):
            raise ValueError("draft must be a dict")
        now = utc_now()
        draft_id = "resume-draft-" + hashlib.sha256(f"{workflow_id}:{now}".encode()).hexdigest()[:20]
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO resume_drafts
                (draft_id, workflow_id, job_revision_id, country, locale, template_version,
                 profile_version, evidence_version, digest, retained_original, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    draft_id,
                    str(workflow_id),
                    str(draft.get("job_revision_id") or ""),
                    str(draft.get("country") or ""),
                    str(draft.get("locale") or ""),
                    str(draft.get("template_version") or ""),
                    str(draft.get("profile_version") or ""),
                    str(draft.get("evidence_version") or ""),
                    str(draft.get("digest") or ""),
                    int(bool(draft.get("retained_original"))),
                    json.dumps(draft, ensure_ascii=False, sort_keys=True),
                    now,
                ),
            )

    # --- discovery (migration 012) ------------------------------------------
    # Q1.1 decision (stage-1, 2026-10-01): there is no `workflows` table in
    # this schema (state lives in workflow_checkpoints / application_cases),
    # so discovery origin marking uses the discovery_imports table; Stage 3
    # stamps it and ui_data joins it. Q1.3: meta_json is capped at 4 KB.

    _DISCOVERY_META_MAX_BYTES = 4096
    _DISCOVERY_LISTING_URL_CAP = 20

    @staticmethod
    def _trim_meta_json(meta: Any) -> str:
        """Serialize provider metadata, capping at 4 KB (Q1.3).

        Oversized payloads collapse to a lossy stub that stays valid JSON so
        the ledger never stores multi-megabyte blobs.
        """
        try:
            text = json.dumps(meta if meta is not None else {}, ensure_ascii=False, sort_keys=True, default=str)
        except (TypeError, ValueError):
            text = "{}"
        if len(text.encode("utf-8")) <= WorkflowStore._DISCOVERY_META_MAX_BYTES:
            return text
        keys = sorted(meta.keys())[:64] if isinstance(meta, dict) else []
        stub = {
            "trimmed": True,
            "original_bytes": len(text.encode("utf-8")),
            "top_level_keys": keys,
        }
        return json.dumps(stub, ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _json_list(value: Any) -> list[str]:
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except (TypeError, ValueError):
                return []
            return [str(item) for item in parsed] if isinstance(parsed, list) else []
        return []

    def _seed_discovery_defaults(self) -> None:
        """Q1.2: seed the one default profile once (INSERT OR IGNORE — an
        operator's edits to the seeded row are never overwritten)."""
        try:
            with self.transaction() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO discovery_profiles
                    (profile_id, name, role_query, country_name, country_code, location_text,
                     remote_only, posted_within_hours, sites, xray_sites, enabled, criteria_json, created_at, updated_at)
                    VALUES ('data-engineer-us', 'Data Engineer · US', 'data engineer', 'usa', 'US', '',
                            0, 24, '["linkedin","indeed"]', '[]', 1, '{}', ?, ?)
                    """,
                    (utc_now(), utc_now()),
                )
        except sqlite3.OperationalError:
            # Migration 012 not present (should not happen after initialize).
            return

    def seed_discovery_defaults(self) -> None:
        """Public idempotent Q1.2 seed — the profiles endpoint calls this when
        the table is unexpectedly empty (e.g. rows deleted out of band)."""
        self._seed_discovery_defaults()

    # -- discovery_profiles --

    def upsert_discovery_profile(self, profile: dict[str, Any]) -> dict[str, Any]:
        from src.etl.discovery.recency import exact_hours
        from src.workflow.search_profiles import normalize_search_profile

        raw = normalize_search_profile(profile)
        if raw["mode"] and raw["mode"] not in {"remote", "onsite", "hybrid"}:
            raise ValueError("mode must be remote, onsite or hybrid")
        if raw["remote_only"] and raw["mode"] not in {"", "remote"}:
            raise ValueError("remote_only conflicts with a non-remote work mode")
        if raw["salary_min"] < 0 or raw["salary_max"] < 0:
            raise ValueError("salary bounds must be non-negative")
        if raw["salary_min"] and raw["salary_max"] and raw["salary_min"] > raw["salary_max"]:
            raise ValueError("salary_min must not exceed salary_max")
        if raw["salary_currency"] and not re.fullmatch(r"[A-Z]{3}", raw["salary_currency"]):
            raise ValueError("salary_currency must be a three-letter code")
        if raw["mode_hard_filter"] and not raw["mode"]:
            raise ValueError("mode is required when mode_hard_filter is enabled")
        if raw["country_hard_filter"] and not (raw["country"] or raw["country_code"]):
            raise ValueError("country is required when country_hard_filter is enabled")
        if raw["salary_hard_filter"] and not any((raw["salary_min"], raw["salary_max"], raw["salary_type"])):
            raise ValueError("salary criteria are required when salary_hard_filter is enabled")
        # Do not promote a legacy role_query into an explicit eligibility title
        # via the JSON fallback used when reading existing profile rows.
        criteria_json = json.dumps({**raw, "title": str(profile.get("title") or "").strip()}, ensure_ascii=False, sort_keys=True, default=str)
        row = {
            "profile_id": str(profile.get("profile_id") or raw.get("profile_id") or "").strip(),
            "name": str(profile.get("name") or raw.get("name") or "").strip(),
            "role_query": str(profile.get("role_query") or raw.get("role_query") or "").strip(),
            "country_name": str(profile.get("country_name") or raw.get("country_name") or raw.get("country") or "").strip().lower(),
            "country_code": str(profile.get("country_code") or raw.get("country_code") or "").strip().upper(),
            "location_text": str(profile.get("location_text") or raw.get("location_text") or ""),
            "remote_only": int(raw["remote_only"]),
            "posted_within_hours": exact_hours(profile.get("posted_within_hours", raw.get("posted_within_hours", 24))),
            "sites": json.dumps([str(s) for s in (profile.get("sites") or raw.get("sites") or ["linkedin", "indeed"])], ensure_ascii=False),
            "xray_sites": json.dumps([str(s) for s in (profile.get("xray_sites") or raw.get("xray_sites") or [])], ensure_ascii=False),
            "enabled": 1 if profile.get("enabled", True) else 0,
            "source_filter": str(profile.get("source_filter") or "").strip().lower(),
            "criteria_json": criteria_json,
            "title": str(profile.get("title") or "").strip(),
            "title_alternatives": json.dumps(raw.get("title_alternatives") or [], ensure_ascii=False),
            "aliases": json.dumps(raw.get("aliases") or [], ensure_ascii=False),
            "curated_synonyms": json.dumps(raw.get("curated_synonyms") or [], ensure_ascii=False),
            "skills": json.dumps(raw.get("skills") or [], ensure_ascii=False),
            "seniority": str(raw.get("seniority") or "").strip(),
            "experience": str(raw.get("experience") or "").strip(),
            "sector": str(raw.get("sector") or "").strip(),
            "mode": str(raw.get("mode") or "").strip(),
            "country": str(raw.get("country") or raw.get("country") or "").strip(),
            "authorization": str(raw.get("authorization") or "").strip(),
            "salary_min": str(raw.get("salary_min") or "").strip(),
            "salary_max": str(raw.get("salary_max") or "").strip(),
            "salary_currency": str(raw.get("salary_currency") or "").strip(),
            "salary_type": str(raw.get("salary_type") or "").strip(),
            "employment_types": json.dumps(raw.get("employment_types") or [], ensure_ascii=False),
            "exclusions": json.dumps(raw.get("exclusions") or [], ensure_ascii=False),
            "salary_hard_filter": 1 if raw.get("salary_hard_filter") else 0,
            "country_hard_filter": 1 if raw.get("country_hard_filter") else 0,
            "mode_hard_filter": 1 if raw.get("mode_hard_filter") else 0,
        }
        if not row["profile_id"]:
            raise ValueError("profile_id is required")
        if not row["name"]:
            raise ValueError("name is required")
        if not row["role_query"]:
            raise ValueError("role_query is required")
        now = utc_now()
        with self.transaction() as conn:
            if profile.get('expected_criteria_revision'):
                from src.etl.discovery.scopes import criteria_revision
                prior=conn.execute('SELECT * FROM discovery_profiles WHERE profile_id=?',(row['profile_id'],)).fetchone()
                if prior is None or criteria_revision(dict(prior))!=profile['expected_criteria_revision']:
                    raise ValueError('Saved search changed; refresh before saving criteria')
            if not row["source_filter"]:
                prior_source = conn.execute(
                    'SELECT source_filter FROM discovery_profiles WHERE profile_id=?', (row['profile_id'],)
                ).fetchone()
                row["source_filter"] = (prior_source['source_filter'] if prior_source else '') or 'all'
            if row["source_filter"] not in {"all", "careers", "boards"}:
                raise ValueError("source must be all, careers or boards")
            columns = [
                "profile_id", "name", "role_query", "country_name", "country_code", "location_text",
                "remote_only", "posted_within_hours", "sites", "xray_sites", "enabled", "source_filter",
                "criteria_json", "title", "title_alternatives", "aliases", "curated_synonyms", "skills",
                "seniority", "experience", "sector", "mode", "country", "authorization", "salary_min",
                "salary_max", "salary_currency", "salary_type", "employment_types", "exclusions",
                "salary_hard_filter", "country_hard_filter", "mode_hard_filter", "created_at", "updated_at",
            ]
            values = [
                row["profile_id"], row["name"], row["role_query"], row["country_name"], row["country_code"],
                row["location_text"], row["remote_only"], row["posted_within_hours"], row["sites"], row["xray_sites"],
                row["enabled"], row["source_filter"], row["criteria_json"], row["title"], row["title_alternatives"],
                row["aliases"], row["curated_synonyms"], row["skills"], row["seniority"], row["experience"],
                row["sector"], row["mode"], row["country"], row["authorization"], row["salary_min"], row["salary_max"],
                row["salary_currency"], row["salary_type"], row["employment_types"], row["exclusions"],
                row["salary_hard_filter"], row["country_hard_filter"], row["mode_hard_filter"], now, now,
            ]
            update_sql = ", ".join(f"{col} = excluded.{col}" for col in columns if col not in {"profile_id", "created_at"})
            conn.execute(
                f"INSERT INTO discovery_profiles ({', '.join(columns)}) VALUES ({', '.join('?' for _ in values)}) ON CONFLICT(profile_id) DO UPDATE SET {update_sql}",
                values,
            )
        saved = self.get_discovery_profile(row["profile_id"])
        assert saved is not None
        return saved

    def set_discovery_profile_source(self, profile_id: str, source_filter: str) -> dict[str, Any]:
        if source_filter not in {"all", "careers", "boards"}:
            raise ValueError("source must be all, careers or boards")
        with self.transaction() as conn:
            cur = conn.execute(
                "UPDATE discovery_profiles SET source_filter = ?, updated_at = ? WHERE profile_id = ?",
                (source_filter, utc_now(), str(profile_id)),
            )
            if cur.rowcount == 0:
                raise ValueError("discovery profile not found")
        saved = self.get_discovery_profile(profile_id)
        assert saved is not None
        return saved

    def get_discovery_profile(self, profile_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_profiles WHERE profile_id = ?",
                (str(profile_id),),
            ).fetchone()
        if row is None:
            return None
        out = dict(row)
        raw = out.pop("criteria_json", None)
        if isinstance(raw, str):
            try:
                extra = json.loads(raw)
                if isinstance(extra, dict):
                    for key, value in extra.items():
                        if key not in out or not out.get(key):
                            out[key] = value
            except (TypeError, ValueError):
                pass
        return out

    def list_discovery_profiles(self, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM discovery_profiles"
        if enabled_only:
            query += " WHERE enabled = 1"
        query += " ORDER BY name, profile_id"
        with self._read() as conn:
            rows = conn.execute(query).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            out = dict(row)
            raw = out.pop("criteria_json", None)
            if isinstance(raw, str):
                try:
                    extra = json.loads(raw)
                    if isinstance(extra, dict):
                        for key, value in extra.items():
                            if key not in out or not out.get(key):
                                out[key] = value
                except (TypeError, ValueError):
                    pass
            result.append(out)
        return result

    # -- discovery_runs --

    def record_discovery_run(self, trigger: str, mode: str, providers: list[str] | None = None) -> dict[str, Any]:
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        with self.transaction() as conn:
            conn.execute(
                """
                INSERT INTO discovery_runs (run_id, trigger, mode, providers_json, started_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (run_id, str(trigger), str(mode), json.dumps([str(p) for p in (providers or [])]), utc_now()),
            )
        run = self.get_discovery_run(run_id)
        assert run is not None  # just written
        return run

    def finish_discovery_run(
        self,
        run_id: str,
        *,
        found: int = 0,
        new: int = 0,
        skipped: int = 0,
        merged_duplicates: int = 0,
        per_provider: dict[str, Any] | None = None,
        cost_est: float = 0.0,
        error: str = "",
    ) -> dict[str, Any] | None:
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE discovery_runs SET finished_at = ?, found = ?, new = ?, skipped = ?,
                  merged_duplicates = ?, per_provider_json = ?, cost_est = ?, error = ?
                WHERE run_id = ?
                """,
                (
                    utc_now(), int(found), int(new), int(skipped), int(merged_duplicates),
                    json.dumps(per_provider or {}, ensure_ascii=False, sort_keys=True, default=str),
                    float(cost_est), str(error), str(run_id),
                ),
            )
        return self.get_discovery_run(run_id)

    def get_discovery_run(self, run_id: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute("SELECT * FROM discovery_runs WHERE run_id = ?", (str(run_id),)).fetchone()
        return dict(row) if row is not None else None

    def last_discovery_run(self) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_runs ORDER BY started_at DESC, run_id DESC LIMIT 1"
            ).fetchone()
        return dict(row) if row is not None else None

    # -- discovery_jobs --

    def upsert_discovery_job(self, job: dict[str, Any]) -> dict[str, Any]:
        """Insert a new ledger row or merge a repeat sighting.

        Merge semantics (Stage 2's ledger relies on this): union ``sources``,
        append new ``listing_urls`` (dedup, capped), keep the max score, fill
        empty title/company/location, keep the existing verdict (the ledger
        updates verdicts explicitly via :meth:`set_discovery_job_verdict`).
        """
        url = str(job.get("canonical_apply_url") or "").strip()
        if not url:
            raise ValueError("canonical_apply_url is required")
        sources = self._json_list(job.get("sources"))
        listing_urls = self._json_list(job.get("listing_urls"))
        meta_json = self._trim_meta_json(job.get("meta") or {})
        now = utc_now()
        with self.transaction() as conn:
            resolution = None
            opportunity_id = None
            if job.get('destination_resolution'):
                from src.etl.discovery.resolution import ResolutionResult, validate_resolution
                resolution = ResolutionResult.model_validate(job['destination_resolution'])
                if resolution.posting_verified:
                    validate_resolution(resolution, require_application=resolution.application_verified)
                opportunity_id, url = assign_discovery(conn, {**job, 'canonical_apply_url': url}, resolution)
                job = {**job, 'canonical_apply_url': url}
            existing = conn.execute(
                "SELECT sources, listing_urls, score, title, company, location, posted_age_hours"
                " FROM discovery_jobs WHERE canonical_apply_url = ?",
                (url,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO discovery_jobs
                    (canonical_apply_url, profile_id, run_id, title, company, location,
                     sources, listing_urls, posted_age_hours, score, verdict, skip_reason,
                     first_seen_at, last_seen_at, meta_json)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        url,
                        str(job.get("profile_id") or ""),
                        str(job.get("run_id") or ""),
                        str(job.get("title") or ""),
                        str(job.get("company") or ""),
                        str(job.get("location") or ""),
                        json.dumps(sources, ensure_ascii=False),
                        json.dumps(listing_urls, ensure_ascii=False),
                        int(job["posted_age_hours"]) if job.get("posted_age_hours") is not None else None,
                        float(job["score"]) if job.get("score") is not None else None,
                        str(job.get("verdict") or "new"),
                        str(job.get("skip_reason") or ""),
                        now, now, meta_json,
                    ),
                )
            else:
                merged_sources = sorted({*self._json_list(existing["sources"]), *sources})
                merged_urls = list(dict.fromkeys(self._json_list(existing["listing_urls"]) + listing_urls))
                merged_urls = merged_urls[: self._DISCOVERY_LISTING_URL_CAP]
                old_score = existing["score"]
                new_score = job.get("score")
                score = max(
                    (float(v) for v in (old_score, new_score) if v is not None),
                    default=None,
                )
                posted = job.get("posted_age_hours")
                conn.execute(
                    """
                    UPDATE discovery_jobs SET
                      sources = ?, listing_urls = ?, score = ?,
                      title = CASE WHEN title = '' THEN ? ELSE title END,
                      company = CASE WHEN company = '' THEN ? ELSE company END,
                      location = CASE WHEN location = '' THEN ? ELSE location END,
                      posted_age_hours = COALESCE(?, posted_age_hours),
                      meta_json = CASE WHEN ? = '{}' THEN meta_json ELSE ? END,
                      last_seen_at = ?
                    WHERE canonical_apply_url = ?
                    """,
                    (
                        json.dumps(merged_sources, ensure_ascii=False),
                        json.dumps(merged_urls, ensure_ascii=False),
                        score,
                        str(job.get("title") or ""),
                        str(job.get("company") or ""),
                        str(job.get("location") or ""),
                        int(posted) if posted is not None else None,
                        meta_json, meta_json,
                        now, url,
                    ),
                )
            if opportunity_id is None and existing is None:
                from src.db.store.opportunity_domain import _new
                opportunity_id = _new(conn)
            if opportunity_id is not None:
                conn.execute('INSERT OR IGNORE INTO opportunity_discovery VALUES (?,?)', (url, opportunity_id))
            from src.etl.discovery.scopes import record_sighting
            if job.get('record_sighting',True):record_sighting(conn, job)
            if resolution is not None:
                # Full observations/proof are immutable rows in the existing
                # sighting relation, not lossy 4 KB provider-display metadata.
                raw = resolution.model_dump_json()
                event = json.dumps([job.get('run_id'), raw], separators=(',', ':'))
                key = 'destination:' + __import__('hashlib').sha256(event.encode()).hexdigest()
                conn.execute('INSERT OR IGNORE INTO discovery_sightings VALUES (?,?,?,?,?,?,?,?)',
                    (key, str(job.get('profile_id') or ''), url, resolution.observation.provider,
                     resolution.source_url, str(job.get('criteria_revision') or ''), raw, utc_now()))
        saved = self.get_discovery_job(url)
        assert saved is not None  # just written
        return {**saved, 'new_ledger_row': existing is None}

    def get_discovery_job(self, canonical_apply_url: str) -> dict[str, Any] | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM discovery_jobs WHERE canonical_apply_url = ?",
                (str(canonical_apply_url),),
            ).fetchone()
        if row is None:
            return None
        job = dict(row)
        job["sources"] = self._json_list(job.get("sources"))
        job["listing_urls"] = self._json_list(job.get("listing_urls"))
        with self._read() as conn:
            rows = conn.execute("SELECT evidence_json FROM discovery_sightings WHERE canonical_apply_url=? AND run_id LIKE 'destination:%' ORDER BY rowid DESC", (str(canonical_apply_url),)).fetchall()
            link = conn.execute('SELECT opportunity_id FROM opportunity_discovery WHERE ledger_key=?',
                                (str(canonical_apply_url),)).fetchone()
            job['opportunity_id'] = link['opportunity_id'] if link else None
            job['identity_review'] = pending_review(conn, job['opportunity_id']) if link else []
        job['destination_resolutions'] = [json.loads(r['evidence_json']) for r in rows]
        job['destination_resolution'] = job['destination_resolutions'][0] if rows else None
        job['destination_status'] = (job['destination_resolution'] or {}).get('state', 'UNVERIFIED')
        return job

    def list_discovery_jobs(
        self,
        tab: str = "new",
        q: str = "",
        limit: int = 50,
        offset: int = 0,
        imported: bool | None = None,
    ) -> list[dict[str, Any]]:
        """Feed rows for the Discovery view. ``tab``: new | all | skipped
        (``all`` = non-skipped, per plan doc 04 §4.1).

        ``imported`` optionally filters on origin: ``True`` = only rows already
        stamped with a workflow (the Discovery imports panel), ``False`` = only
        un-imported rows, ``None`` = no filter.
        """
        clauses: list[str] = []
        params: list[Any] = []
        if tab == "new":
            clauses.append("verdict = 'new'")
        elif tab == "skipped":
            clauses.append("verdict = 'skipped'")
        else:
            clauses.append("verdict != 'skipped'")
        if imported is True:
            clauses.append("imported_workflow_id IS NOT NULL AND imported_workflow_id != ''")
        elif imported is False:
            clauses.append("(imported_workflow_id IS NULL OR imported_workflow_id = '')")
        needle = str(q or "").strip()
        if needle:
            clauses.append("(title LIKE ? OR company LIKE ? OR location LIKE ?)")
            like = f"%{needle}%"
            params.extend([like, like, like])
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        query = "SELECT * FROM discovery_jobs"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY last_seen_at DESC, canonical_apply_url LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._read() as conn:
            rows = conn.execute(query, tuple(params)).fetchall()
        jobs = []
        for row in rows:
            job = dict(row)
            job["sources"] = self._json_list(job.get("sources"))
            job["listing_urls"] = self._json_list(job.get("listing_urls"))
            jobs.append(job)
        return jobs

    def count_discovery_jobs_by_verdict(self) -> dict[str, int]:
        with self._read() as conn:
            rows = conn.execute(
                "SELECT verdict, COUNT(*) AS n FROM discovery_jobs GROUP BY verdict"
            ).fetchall()
        return {str(row["verdict"] or ""): int(row["n"]) for row in rows}

    def count_discovery_merged_jobs(self) -> int:
        """Rows whose sightings merged across more than one board — the
        canonical-apply-URL dedupe evidence behind the feed's ``⟐ N boards → 1
        apply page`` chip (summary ``counts.merged``)."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM discovery_jobs WHERE json_array_length(sources) > 1"
            ).fetchone()
        return int((row["n"] if row is not None else 0) or 0)

    def set_discovery_job_verdict(self, canonical_apply_url: str, verdict: str, skip_reason: str = "") -> dict[str, Any] | None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE discovery_jobs SET verdict = ?, skip_reason = ? WHERE canonical_apply_url = ?",
                (str(verdict), str(skip_reason or ""), str(canonical_apply_url)),
            )
        return self.get_discovery_job(canonical_apply_url)

    def skip_discovery_job_workspace(self, canonical_apply_url: str, reason: str) -> dict[str, Any] | None:
        canonical = str(canonical_apply_url or "").strip()
        if not canonical:
            raise ValueError("canonical_apply_url is required")
        detail = str(reason or "").strip() or "Not interested; skipped by operator."
        skip_reason = f"workspace-skip: {detail}"
        with self.transaction() as conn:
            row = conn.execute(
                "SELECT imported_workflow_id FROM discovery_jobs WHERE canonical_apply_url=?",
                (canonical,),
            ).fetchone()
            if row is None:
                return None
            imported = str(row["imported_workflow_id"] or "").strip()
            if not imported:
                imported_row = conn.execute(
                    "SELECT 1 FROM discovery_imports WHERE canonical_apply_url=? LIMIT 1",
                    (canonical,),
                ).fetchone()
                imported = "yes" if imported_row else ""
            if imported:
                raise ValueError("already imported into a workflow; cannot skip")
            pending = conn.execute(
                "SELECT 1 FROM discovery_import_attempts WHERE canonical_apply_url=? "
                "AND status IN ('extracting','queued') LIMIT 1",
                (canonical,),
            ).fetchone()
            if pending:
                raise ValueError("a discovery import is pending; Skip does not cancel its workflow")
            conn.execute(
                "UPDATE discovery_jobs SET verdict='skipped',skip_reason=?,workspace_skip_reason=?,"
                "workspace_skipped_at=? WHERE canonical_apply_url=?",
                (skip_reason, detail, utc_now(), canonical),
            )
            conn.execute(
                "UPDATE discovery_profile_matches SET verdict='skipped',skip_reason=? "
                "WHERE canonical_apply_url=?",
                (skip_reason, canonical),
            )
        return self.get_discovery_job(canonical)

    def mark_discovery_job_imported(self, canonical_apply_url: str, workflow_id: str) -> dict[str, Any] | None:
        """Stamp the workflow produced by an import; imported rows leave the New tab."""
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE discovery_jobs
                SET imported_workflow_id = COALESCE(NULLIF(imported_workflow_id, ''), ?), verdict = 'matched'
                WHERE canonical_apply_url = ?
                """,
                (str(workflow_id), str(canonical_apply_url)),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO discovery_imports (workflow_id, canonical_apply_url, imported_at)
                VALUES (?, ?, ?)
                """,
                (str(workflow_id), str(canonical_apply_url), utc_now()),
            )
            pending=conn.execute("SELECT 1 FROM discovery_import_attempts WHERE canonical_apply_url=? AND status IN ('extracting','queued')",(canonical_apply_url,)).fetchone()
            if not pending:
                original=conn.execute('SELECT profile_id,run_id FROM discovery_jobs WHERE canonical_apply_url=?',(canonical_apply_url,)).fetchone()
                conn.execute('''INSERT OR IGNORE INTO discovery_import_attempts
                  (attempt_id,request_digest,canonical_apply_url,profile_id,run_id,status,workflow_id,created_at,updated_at)
                  VALUES (?,?,?,?,?,'imported',?,?,?)''',
                  ('legacy:'+str(workflow_id),'legacy',str(canonical_apply_url),str(original['profile_id'] or '') if original else '',
                   str(original['run_id'] or '') if original else '',str(workflow_id),utc_now(),utc_now()))
        return self.get_discovery_job(canonical_apply_url)

    # -- discovery_imports (origin marking; Q1.1) --

    def workflow_source(self, workflow_id: str) -> str:
        """``discovery`` when the workflow came from a discovery import, else ``operator``."""
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM discovery_imports WHERE workflow_id = ?",
                (str(workflow_id),),
            ).fetchone()
        return "discovery" if row is not None else "operator"

    def list_discovery_import_workflow_ids(self) -> list[str]:
        with self._read() as conn:
            rows = conn.execute("SELECT workflow_id FROM discovery_imports ORDER BY imported_at").fetchall()
        return [str(row["workflow_id"]) for row in rows]


# Identity of the unmodified draft lookup; ui_data uses batched drafts only while
# the class still carries this exact function (tests and overrides keep theirs).
WorkflowStore._ORIGINAL_LATEST_RESUME_DRAFT = WorkflowStore.latest_resume_draft  # type: ignore[attr-defined]

# ---------------------------------------------------------------------------
# Optional durable LangGraph checkpointer
# ---------------------------------------------------------------------------


def build_langgraph_checkpointer(db_path: str | Path | None = None) -> Any | None:
    """Build a durable LangGraph SQLite saver when the optional package exists.

    Returns ``None`` when ``langgraph-checkpoint-sqlite`` is not installed. The
    snapshot checkpoints in :class:`WorkflowStore` remain the authoritative
    recovery anchor either way; this simply lets the compiled graph persist its
    own native thread state when available.
    """
    try:
        from langgraph.checkpoint.sqlite import SqliteSaver  # type: ignore
    except ImportError:
        return None
    target = str(db_path if db_path is not None else paths.workflow_db_path())
    conn = None
    try:
        # Same WAL + busy_timeout connection settings as the domain store, so
        # the checkpointer and the domain writer coexist during fan-out.
        conn = db_util.connect_sqlite(target, check_same_thread=False)
        return SqliteSaver(conn)
    except Exception:  # pragma: no cover - defensive against saver API drift
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        return None


__all__ = [
    "SCHEMA_VERSION",
    "MIGRATIONS_DIR",
    "COMMAND_PENDING",
    "COMMAND_LEASED",
    "COMMAND_DONE",
    "COMMAND_FAILED",
    "utc_now",
    "stable_job_id",
    "WorkflowCommand",
    "NodeAttempt",
    "Checkpoint",
    "IntakePersistenceResult",
    "SourceState",
    "encode_graph_state",
    "decode_graph_state",
    "WorkflowStore",
    "build_langgraph_checkpointer",
]

# Preserve explicit load overrides when the grid elects its native batch path.
WorkflowStore._ORIGINAL_LOAD_GRAPH_STATE = WorkflowStore.load_graph_state  # type: ignore[attr-defined]
