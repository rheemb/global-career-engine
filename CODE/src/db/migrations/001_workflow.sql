-- Phase 6 migration 001: durable workflow domain storage.
--
-- This is the single transactional domain database. It is intentionally
-- separate from the existing Voyage SQLite schema (see
-- layoff_pilot/voyage/storage/sqlite_store.py), which is left untouched.
--
-- The LangGraph checkpoint saver (when the optional
-- ``langgraph-checkpoint-sqlite`` package is installed) owns its own tables;
-- this file owns the domain records, command inbox, node-attempt ledger,
-- checkpoints snapshot, events and outbox.
--
-- Idempotency notes:
--   * ``workflow_commands.dedupe_key`` makes enqueue idempotent.
--   * ``node_attempts`` is unique per (workflow_id, stage, attempt).
--   * ``workflow_checkpoints`` is unique per (workflow_id, sequence).
--   * ``job_revisions`` is unique per (job_id, revision).
--   * ``events.event_id`` is deterministic so replay does not duplicate rows.

PRAGMA foreign_keys = ON;

-- ---------------------------------------------------------------------------
-- Jobs, revisions, source cursors, ingestion batches
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS jobs (
    job_id           TEXT PRIMARY KEY,
    identity         TEXT NOT NULL UNIQUE,
    company          TEXT NOT NULL DEFAULT '',
    title            TEXT NOT NULL DEFAULT '',
    url              TEXT NOT NULL DEFAULT '',
    source           TEXT NOT NULL DEFAULT '',
    current_revision INTEGER NOT NULL DEFAULT 1,
    review_status    TEXT NOT NULL DEFAULT '',
    payload_json     TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS job_revisions (
    job_revision_id   TEXT PRIMARY KEY,
    job_id            TEXT NOT NULL,
    revision          INTEGER NOT NULL,
    content_hash      TEXT NOT NULL DEFAULT '',
    changed_fields    TEXT NOT NULL DEFAULT '[]',
    payload_json      TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (job_id, revision),
    FOREIGN KEY (job_id) REFERENCES jobs(job_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS source_cursors (
    source          TEXT PRIMARY KEY,
    cursor          TEXT NOT NULL DEFAULT '',
    metadata_json   TEXT NOT NULL DEFAULT '{}',
    last_success_at TEXT NOT NULL DEFAULT '',
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ingestion_batches (
    batch_id     TEXT PRIMARY KEY,
    source       TEXT NOT NULL DEFAULT '',
    cursor       TEXT NOT NULL DEFAULT '',
    total_rows   INTEGER NOT NULL DEFAULT 0,
    created      INTEGER NOT NULL DEFAULT 0,
    updated      INTEGER NOT NULL DEFAULT 0,
    unchanged    INTEGER NOT NULL DEFAULT 0,
    duplicates   INTEGER NOT NULL DEFAULT 0,
    invalid      INTEGER NOT NULL DEFAULT 0,
    occurred_at  TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Application cases, workflow runs, node attempts
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS application_cases (
    application_case_id TEXT PRIMARY KEY,
    workflow_id         TEXT NOT NULL UNIQUE,
    job_id              TEXT NOT NULL DEFAULT '',
    job_revision_id     TEXT NOT NULL DEFAULT '',
    execution_mode      TEXT NOT NULL DEFAULT '',
    target_country      TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_runs (
    workflow_id         TEXT PRIMARY KEY,
    application_case_id TEXT NOT NULL DEFAULT '',
    thread_id           TEXT NOT NULL,
    graph_version       TEXT NOT NULL DEFAULT '',
    current_stage       TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT '',
    state_json          TEXT NOT NULL,
    checkpoint_id       TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    FOREIGN KEY (application_case_id) REFERENCES application_cases(application_case_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS node_attempts (
    attempt_id   TEXT PRIMARY KEY,
    workflow_id  TEXT NOT NULL,
    command_id   TEXT NOT NULL DEFAULT '',
    stage        TEXT NOT NULL,
    attempt      INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'completed',
    detail       TEXT NOT NULL DEFAULT '',
    started_at   TEXT NOT NULL,
    finished_at  TEXT NOT NULL DEFAULT '',
    UNIQUE (workflow_id, stage, attempt)
);

-- Snapshot checkpoints for replay/reconciliation. The optional LangGraph
-- SqliteSaver owns its own thread tables; this table is our durable
-- application snapshot and the recovery anchor for a command.
CREATE TABLE IF NOT EXISTS workflow_checkpoints (
    checkpoint_id TEXT PRIMARY KEY,
    workflow_id   TEXT NOT NULL,
    thread_id     TEXT NOT NULL,
    command_id    TEXT NOT NULL DEFAULT '',
    sequence      INTEGER NOT NULL DEFAULT 0,
    stage         TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT '',
    state_json    TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    UNIQUE (workflow_id, sequence),
    FOREIGN KEY (workflow_id) REFERENCES workflow_runs(workflow_id) ON DELETE CASCADE
);

-- ---------------------------------------------------------------------------
-- Command inbox/outbox and lease ledger
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS workflow_commands (
    command_id       TEXT PRIMARY KEY,
    command_type     TEXT NOT NULL,
    workflow_id      TEXT NOT NULL DEFAULT '',
    dedupe_key       TEXT UNIQUE,
    payload_json     TEXT NOT NULL DEFAULT '{}',
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL DEFAULT 5,
    lease_owner      TEXT NOT NULL DEFAULT '',
    lease_expires_at TEXT NOT NULL DEFAULT '',
    available_at     TEXT NOT NULL DEFAULT '',
    result_json      TEXT NOT NULL DEFAULT '{}',
    error            TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    completed_at     TEXT NOT NULL DEFAULT ''
);

-- ---------------------------------------------------------------------------
-- Events, outbox, execution-attempt ledger
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS events (
    event_id     TEXT PRIMARY KEY,
    event_type   TEXT NOT NULL,
    workflow_id  TEXT NOT NULL DEFAULT '',
    job_id       TEXT NOT NULL DEFAULT '',
    identity     TEXT NOT NULL DEFAULT '',
    payload_json TEXT NOT NULL DEFAULT '{}',
    occurred_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outbox (
    outbox_id      TEXT PRIMARY KEY,
    channel        TEXT NOT NULL,
    workflow_id    TEXT NOT NULL DEFAULT '',
    dedupe_key     TEXT UNIQUE,
    payload_json   TEXT NOT NULL DEFAULT '{}',
    status         TEXT NOT NULL DEFAULT 'pending',
    attempts       INTEGER NOT NULL DEFAULT 0,
    delivery_error TEXT NOT NULL DEFAULT '',
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_attempts (
    execution_attempt_id TEXT PRIMARY KEY,
    workflow_id          TEXT NOT NULL DEFAULT '',
    action               TEXT NOT NULL,
    target               TEXT NOT NULL DEFAULT '',
    status               TEXT NOT NULL DEFAULT '',
    receipt_ref          TEXT NOT NULL DEFAULT '',
    detail_json          TEXT NOT NULL DEFAULT '{}',
    created_at           TEXT NOT NULL
);

-- Immutable result/artifact references. The primary key is deterministic from
-- (workflow_id, kind, digest, ref), so replay cannot create duplicate rows.
CREATE TABLE IF NOT EXISTS artifact_manifest (
    artifact_id   TEXT PRIMARY KEY,
    workflow_id   TEXT NOT NULL DEFAULT '',
    kind          TEXT NOT NULL DEFAULT '',
    digest        TEXT NOT NULL DEFAULT '',
    ref           TEXT NOT NULL DEFAULT '',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at    TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------

CREATE INDEX IF NOT EXISTS idx_job_revisions_job ON job_revisions(job_id, revision);
CREATE INDEX IF NOT EXISTS idx_cases_job ON application_cases(job_id);
CREATE INDEX IF NOT EXISTS idx_runs_stage ON workflow_runs(current_stage);
CREATE INDEX IF NOT EXISTS idx_attempts_workflow ON node_attempts(workflow_id, stage);
CREATE INDEX IF NOT EXISTS idx_checkpoints_command ON workflow_checkpoints(command_id);
CREATE INDEX IF NOT EXISTS idx_commands_status ON workflow_commands(status, available_at);
CREATE INDEX IF NOT EXISTS idx_events_workflow ON events(workflow_id, occurred_at);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, created_at);
CREATE INDEX IF NOT EXISTS idx_execution_workflow ON execution_attempts(workflow_id, created_at);
CREATE INDEX IF NOT EXISTS idx_artifacts_workflow ON artifact_manifest(workflow_id, created_at);

-- ---------------------------------------------------------------------------
-- ETL publication receipts (Phase 6 two-database seam)
-- ---------------------------------------------------------------------------
--
-- SQLite is authoritative. A committed DuckDB batch is published here exactly
-- once (``batch_id`` is the primary key); a replayed publish is a no-op. A
-- committed DuckDB batch with no receipt is reconciled by re-driving it. This is
-- idempotent publication, NOT a distributed transaction across the two engines.

CREATE TABLE IF NOT EXISTS etl_publications (
    batch_id     TEXT PRIMARY KEY,
    source       TEXT NOT NULL DEFAULT '',
    cursor       TEXT NOT NULL DEFAULT '',
    snapshot_id  TEXT NOT NULL DEFAULT '',
    record_count INTEGER NOT NULL DEFAULT 0,
    created      INTEGER NOT NULL DEFAULT 0,
    updated      INTEGER NOT NULL DEFAULT 0,
    unchanged    INTEGER NOT NULL DEFAULT 0,
    duplicates   INTEGER NOT NULL DEFAULT 0,
    invalid      INTEGER NOT NULL DEFAULT 0,
    published_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_etl_publications_published ON etl_publications(published_at);
