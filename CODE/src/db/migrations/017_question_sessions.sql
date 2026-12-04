-- Additive S4 private edit/snapshot/receipt authority; no legacy answer rewrites.
CREATE TABLE IF NOT EXISTS application_question_drafts (
 question_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, options_hash TEXT NOT NULL DEFAULT '',
 revision INTEGER NOT NULL DEFAULT 1, value_json TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS application_draft_context (
 question_id TEXT PRIMARY KEY, context_hash TEXT NOT NULL, question_revision TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS application_draft_edits (
 edit_id TEXT PRIMARY KEY, question_id TEXT NOT NULL, workflow_id TEXT NOT NULL,
 value_json TEXT NOT NULL, options_hash TEXT NOT NULL, context_hash TEXT NOT NULL,
 question_revision TEXT NOT NULL, expected_revision INTEGER, reason TEXT NOT NULL,
 preferences_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS application_question_snapshots (
 snapshot_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, questions_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS application_answer_operations (
 operation_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL, request_hash TEXT NOT NULL,
 result_json TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS answer_vault_edit_history (
 edit_id TEXT PRIMARY KEY, identity_json TEXT NOT NULL, before_json TEXT NOT NULL,
 after_revision TEXT NOT NULL, actor TEXT NOT NULL, created_at TEXT NOT NULL);
