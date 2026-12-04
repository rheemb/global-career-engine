-- G2: durable, field-specific mismatch evidence. Sensitive values stay in
-- the local state DB (never in events/model prompts); prior answers stay put.
ALTER TABLE application_questions ADD COLUMN expected_answer_json TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN expected_source TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN mismatch_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN validation_message TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN options_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN options_complete INTEGER NOT NULL DEFAULT 1;
ALTER TABLE application_questions ADD COLUMN field_signature TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN ats TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN page_path TEXT NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS idx_application_questions_mismatch
ON application_questions(kind, workflow_id, canonical_key, status);
