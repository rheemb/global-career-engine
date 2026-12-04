"""Transactional SQLite domain store and durable workflow state (Phase 6).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/workflow_store.py``.

This module is the durable half of the shared workflow. It provides:

- versioned, idempotent schema migrations (``migrations/*.sql``);
- deterministic job/revision/cursor persistence for :mod:`etl.intake`;
- application cases, workflow runs, node-attempt ledger, and snapshot
  checkpoints;
- a durable command inbox/outbox with atomic, recoverable leases;
- events, outbox, and an execution-attempt ledger;
- idempotent ETL publication receipts (``etl_publications``) for the two-database
  seam: SQLite is authoritative and consumes a committed DuckDB batch exactly
  once, with explicit reconciliation for any unpublished committed batch.

Design rules encoded here (see docs/architecture/decisions.md):

- The operational database defaults to a per-user *local*, non-synced directory
  (see :func:`paths.workflow_db_path`). Syncing a live SQLite/WAL
  file through OneDrive can corrupt it, so that is avoided by default.
- Graph checkpoint commits and domain commits do not share a transaction. This
  store therefore implements **replay/reconciliation**, never an exactly-once
  claim: a command records node attempts and a snapshot checkpoint, and an
  incomplete command is re-claimed (lease expiry) and replayed idempotently.
- The optional ``langgraph-checkpoint-sqlite`` package, when present, provides
  the LangGraph-native checkpointer via :func:`build_langgraph_checkpointer`.
  The snapshot checkpoint above is always available regardless.

This phase does not poll Telegram, start a scheduler, execute browsers, send
outreach, or answer chat. It only persists and recovers.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

import src.paths as paths
from src.db import sqlite_manager as db_util
from src.db.migrate import run_migrations
from src.etl import intake
from src.workflow.domain import (
    ApprovalRequest,
    ClaimReport,
    ResumeJDAlignmentReport,
    WorkflowState,
    WorkflowStatus,
)

logger = logging.getLogger("db.workflow_store")

# Staged migrations: 001 workflow, 002 approvals, 003 telegram,
# 004 resume evidence, 005 base matrix, 006 alignment, 007 applications,
# 008 outreach, 009 answers/plans, 010 telegram question correlation.
# As-built chain is 001-010 (see src/db/migrations/).
SCHEMA_VERSION = 10
# W9 (H1): the store split into db/store/; the migration chain stays in
# src/db/migrations/. Resolve relative to db/store/base.py -> db/migrations.
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"

COMMAND_PENDING = "pending"
COMMAND_LEASED = "leased"
COMMAND_DONE = "done"
#: W5 (G12): application-preparation runs release their dedupe key when they
#: reach a terminal status, so a later batch resume can enqueue a fresh prep
#: for the same workflow (the key is unique across ALL statuses otherwise).
PREPARE_COMMAND_TYPE = "PREPARE_APPLICATION"


def _command_type_is_prepare(conn, command_id: str) -> bool:
    row = conn.execute(
        "SELECT command_type FROM workflow_commands WHERE command_id = ?", (command_id,)
    ).fetchone()
    return bool(row) and row["command_type"] == PREPARE_COMMAND_TYPE
#: W5 (G12): application-preparation runs release their dedupe key when they
#: reach a terminal status, so a later batch resume can enqueue a fresh prep
#: for the same workflow (the key is unique across ALL statuses otherwise).
PREPARE_COMMAND_TYPE = "PREPARE_APPLICATION"
COMMAND_FAILED = "failed"


# ---------------------------------------------------------------------------
# Time helpers
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _shift_seconds(now_iso: str, seconds: float) -> str:
    return (_parse_iso(now_iso) + timedelta(seconds=float(seconds))).isoformat()


def stable_job_id(identity: str) -> str:
    return "job_" + hashlib.sha1(str(identity).encode("utf-8")).hexdigest()[:20]


def _deterministic_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


# ---------------------------------------------------------------------------
# Records
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkflowCommand:
    command_id: str
    command_type: str
    workflow_id: str
    payload: dict[str, Any]
    status: str
    attempts: int
    max_attempts: int
    lease_owner: str
    lease_expires_at: str
    available_at: str
    dedupe_key: str
    result: dict[str, Any]
    error: str
    created_at: str
    updated_at: str
    completed_at: str

    @property
    def terminal(self) -> bool:
        return self.status in {COMMAND_DONE, COMMAND_FAILED}


@dataclass(frozen=True)
class NodeAttempt:
    attempt_id: str
    workflow_id: str
    command_id: str
    stage: str
    attempt: int
    status: str
    detail: str
    started_at: str
    finished_at: str


@dataclass(frozen=True)
class Checkpoint:
    checkpoint_id: str
    workflow_id: str
    thread_id: str
    command_id: str
    sequence: int
    stage: str
    status: str
    state: dict[str, Any]
    created_at: str


@dataclass(frozen=True)
class IntakePersistenceResult:
    source: str
    cursor: str
    created: int
    updated: int
    unchanged: int
    duplicates: int
    invalid: int
    events: int = 0


@dataclass(frozen=True)
class SourceState:
    """Durable state for a scheduled source (cursor + lease + last snapshot)."""

    source: str
    cursor: str = ""
    watch: dict[str, Any] = field(default_factory=dict)
    last_success_at: str = ""
    lease_owner: str = ""
    lease_expires_at: str = ""


def _parse_json_obj(value: Any) -> dict[str, Any]:
    try:
        data = json.loads(value or "{}")
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


# ---------------------------------------------------------------------------
# Graph-state serialization
# ---------------------------------------------------------------------------


def _dump_model(model: Any) -> dict[str, Any] | None:
    if model is None:
        return None
    return json.loads(model.model_dump_json())


def encode_graph_state(state: dict[str, Any]) -> str:
    """Serialize a :class:`WorkflowGraphState` mapping to JSON."""
    payload: dict[str, Any] = {
        "workflow": json.loads(state["workflow"].model_dump_json()),
        "node_trace": list(state.get("node_trace") or []),
        "route": state.get("route", ""),
        "resume_entry": state.get("resume_entry", ""),
    }
    for key in ("claim_report", "alignment_report", "pending_approval"):
        dumped = _dump_model(state.get(key))
        if dumped is not None:
            payload[key] = dumped
    for key in ("approval_target", "approval_type", "approval_action", "disabled_stage", "approval_blocker"):
        if state.get(key) is not None:
            payload[key] = state[key]
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def decode_graph_state(blob: str) -> dict[str, Any]:
    """Reconstruct a :class:`WorkflowGraphState` mapping from JSON."""
    data = json.loads(blob)
    state: dict[str, Any] = {
        "workflow": WorkflowState.model_validate(data["workflow"]),
        "node_trace": list(data.get("node_trace") or []),
        "route": data.get("route", ""),
        "resume_entry": data.get("resume_entry", ""),
    }
    for key, model in (
        ("claim_report", ClaimReport),
        ("alignment_report", ResumeJDAlignmentReport),
        ("pending_approval", ApprovalRequest),
    ):
        raw = data.get(key)
        if raw:
            state[key] = model.model_validate(raw)
    for key in ("approval_target", "approval_type", "approval_action", "disabled_stage", "approval_blocker"):
        if data.get(key) is not None:
            state[key] = data[key]
    return state


# ---------------------------------------------------------------------------
# Store
# ---------------------------------------------------------------------------

