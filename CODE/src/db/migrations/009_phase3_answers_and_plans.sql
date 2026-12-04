-- Phase 3: reusable application-answer metadata, semantic mappings,
-- application-question resolution audit data, and application-plan revision
-- binding. Values remain in candidate_profiles.payload_json as the profile
-- source of truth; this migration adds metadata and workflow-specific records.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS answer_metadata (
    profile_id         TEXT NOT NULL DEFAULT '',
    canonical_key      TEXT NOT NULL,
    category           TEXT NOT NULL DEFAULT '',
    sensitivity        TEXT NOT NULL DEFAULT '',
    source             TEXT NOT NULL DEFAULT 'profile',
    source_reference   TEXT NOT NULL DEFAULT '',
    user_approved      INTEGER NOT NULL DEFAULT 0,
    safe_for_auto_use  INTEGER NOT NULL DEFAULT 0,
    confidence         REAL NOT NULL DEFAULT 1.0,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (profile_id, canonical_key)
);

CREATE TABLE IF NOT EXISTS question_mappings (
    mapping_id          TEXT PRIMARY KEY,
    normalized_question TEXT NOT NULL UNIQUE,
    canonical_key       TEXT NOT NULL,
    confidence          REAL NOT NULL DEFAULT 1.0,
    user_confirmed      INTEGER NOT NULL DEFAULT 0,
    source              TEXT NOT NULL DEFAULT 'deterministic',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS human_application_answers (
    answer_id       TEXT PRIMARY KEY,
    question_id     TEXT NOT NULL UNIQUE,
    workflow_id     TEXT NOT NULL DEFAULT '',
    value_json      TEXT NOT NULL DEFAULT '""',
    actor_id        TEXT NOT NULL DEFAULT '',
    save_for_future INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS browser_sessions (
    session_id         TEXT PRIMARY KEY,
    workflow_id        TEXT NOT NULL DEFAULT '',
    url                TEXT NOT NULL DEFAULT '',
    step               INTEGER NOT NULL DEFAULT 0,
    page_fingerprint   TEXT NOT NULL DEFAULT '',
    storage_state_ref  TEXT NOT NULL DEFAULT '',
    last_snapshot_ref  TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL
);

ALTER TABLE application_questions ADD COLUMN browser_field_id TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN canonical_key TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN resolution_status TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN answer_source TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN answer_value_json TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN required INTEGER NOT NULL DEFAULT 1;
ALTER TABLE application_questions ADD COLUMN control TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN options_json TEXT NOT NULL DEFAULT '[]';
ALTER TABLE application_questions ADD COLUMN resolved_at TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN updated_at TEXT NOT NULL DEFAULT '';

ALTER TABLE application_plans ADD COLUMN plan_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE application_plans ADD COLUMN resume_artifact_digest TEXT NOT NULL DEFAULT '';
ALTER TABLE application_plans ADD COLUMN superseded_by TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_answer_metadata_key ON answer_metadata(canonical_key);
CREATE INDEX IF NOT EXISTS idx_question_mappings_question ON question_mappings(normalized_question);
CREATE INDEX IF NOT EXISTS idx_application_questions_workflow_status ON application_questions(workflow_id, status);
CREATE INDEX IF NOT EXISTS idx_application_plans_workflow_version ON application_plans(workflow_id, plan_version);
CREATE INDEX IF NOT EXISTS idx_browser_sessions_workflow ON browser_sessions(workflow_id, updated_at);
