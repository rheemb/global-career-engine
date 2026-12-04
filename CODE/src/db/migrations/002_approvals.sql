-- Phase 7 migration 002: durable approvals, resolutions, execution grants,
-- and non-destructive legacy approval ID mapping.
--
-- Design notes (see target.md section 5 and the Phase 7 prompt):
--   * One durable approval record per (workflow, gate). ``request_key`` is a
--     deterministic function of the workflow, approval type, requested action,
--     artifact digest and request revision, so a replayed graph node returns the
--     existing request instead of creating a second one.
--   * ``approval_resolutions`` is append-only history; ``resolution_key`` is
--     deterministic per (approval, revision, action) so duplicate callbacks are
--     idempotent no-ops.
--   * ``execution_grants`` bind a human approval to an exact action/target/
--     artifact digest. ``used_at``/``revoked_at`` are compare-and-set guards so a
--     grant can be consumed at most once and an artifact edit revokes it.
--   * ``approval_legacy_map`` records the explicit old-ID -> new-ID mapping for
--     imported legacy JSON approvals. Imported legacy rows set ``legacy = 1`` and
--     can never issue a new execution grant or resume command.
--
-- This migration is additive. It does not modify 001_workflow.sql.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS approvals (
    approval_id         TEXT PRIMARY KEY,
    request_key         TEXT UNIQUE,
    workflow_id         TEXT NOT NULL DEFAULT '',
    application_case_id TEXT NOT NULL DEFAULT '',
    job_id              TEXT NOT NULL DEFAULT '',
    approval_type       TEXT NOT NULL,
    execution_mode      TEXT NOT NULL DEFAULT '',
    target_country      TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'PENDING',
    requested_action    TEXT NOT NULL DEFAULT '',
    available_actions_json TEXT NOT NULL DEFAULT '[]',
    context_json        TEXT NOT NULL DEFAULT '{}',
    artifact_digest     TEXT NOT NULL DEFAULT '',
    artifact_refs_json  TEXT NOT NULL DEFAULT '[]',
    policy_version      TEXT NOT NULL DEFAULT '',
    request_revision    INTEGER NOT NULL DEFAULT 1,
    legacy              INTEGER NOT NULL DEFAULT 0,
    legacy_id           TEXT NOT NULL DEFAULT '',
    legacy_source       TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    resolved_at         TEXT NOT NULL DEFAULT '',
    resolved_by         TEXT NOT NULL DEFAULT '',
    resolution          TEXT NOT NULL DEFAULT '',
    expires_at          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS approval_resolutions (
    resolution_id       TEXT PRIMARY KEY,
    resolution_key      TEXT UNIQUE,
    approval_id         TEXT NOT NULL,
    action              TEXT NOT NULL,
    actor_id            TEXT NOT NULL DEFAULT '',
    source              TEXT NOT NULL DEFAULT '',
    note                TEXT NOT NULL DEFAULT '',
    supersedes_revision INTEGER NOT NULL DEFAULT 1,
    resolved_at         TEXT NOT NULL,
    FOREIGN KEY (approval_id) REFERENCES approvals(approval_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS execution_grants (
    grant_id        TEXT PRIMARY KEY,
    approval_id     TEXT NOT NULL,
    workflow_id     TEXT NOT NULL DEFAULT '',
    action          TEXT NOT NULL DEFAULT '',
    target          TEXT NOT NULL DEFAULT '',
    artifact_digest TEXT NOT NULL DEFAULT '',
    policy_version  TEXT NOT NULL DEFAULT '',
    issued_at       TEXT NOT NULL,
    used_at         TEXT NOT NULL DEFAULT '',
    revoked_at      TEXT NOT NULL DEFAULT '',
    revoked_reason  TEXT NOT NULL DEFAULT '',
    UNIQUE (approval_id, action, target, artifact_digest)
);

CREATE TABLE IF NOT EXISTS approval_legacy_map (
    legacy_id     TEXT NOT NULL,
    legacy_source TEXT NOT NULL,
    country       TEXT NOT NULL DEFAULT '',
    approval_id   TEXT NOT NULL,
    imported_at   TEXT NOT NULL,
    PRIMARY KEY (legacy_id, legacy_source)
);

CREATE INDEX IF NOT EXISTS idx_approvals_workflow ON approvals(workflow_id, approval_type, status);
CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, created_at);
CREATE INDEX IF NOT EXISTS idx_resolutions_approval ON approval_resolutions(approval_id, resolved_at);
CREATE INDEX IF NOT EXISTS idx_grants_workflow ON execution_grants(workflow_id, action);
CREATE INDEX IF NOT EXISTS idx_grants_active ON execution_grants(used_at, revoked_at);
CREATE INDEX IF NOT EXISTS idx_legacy_map_new ON approval_legacy_map(approval_id);
