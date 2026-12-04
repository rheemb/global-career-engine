-- Phase 8 migration 029: durable supersession history for durable approvals.
--
-- A newer request revision of the same gate supersedes older rows. The older
-- row keeps its own decision metadata (actor, time, action) so a historical
-- decision is never rewritten, and the supersession event itself is archived
-- here together with the disposition that was in force at that moment.
--
-- Rows that never had a separate resolution audit (imported legacy rows and
-- digest-only rows) keep exactly the fields they already had; nothing is
-- fabricated for them.

CREATE TABLE IF NOT EXISTS approval_supersessions (
    supersession_id            TEXT PRIMARY KEY,
    approval_id                TEXT NOT NULL,
    workflow_id                TEXT NOT NULL DEFAULT '',
    original_status            TEXT NOT NULL DEFAULT '',
    original_resolved_at       TEXT NOT NULL DEFAULT '',
    original_resolved_by       TEXT NOT NULL DEFAULT '',
    original_resolution        TEXT NOT NULL DEFAULT '',
    superseded_at              TEXT NOT NULL,
    superseded_by_approval_id  TEXT NOT NULL DEFAULT '',
    superseded_by_request_key  TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_supersessions_approval
    ON approval_supersessions(approval_id, superseded_at);

ALTER TABLE approvals ADD COLUMN superseded_by_request_key TEXT NOT NULL DEFAULT '';
ALTER TABLE approvals ADD COLUMN superseded_at TEXT NOT NULL DEFAULT '';
