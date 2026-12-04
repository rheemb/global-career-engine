-- Astra-G3: DeepSeek suggestion evidence on the durable question row.
-- The suggestion is advisory metadata only: status/answers stay human-owned.
ALTER TABLE application_questions ADD COLUMN suggestion_json TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN suggestion_options_hash TEXT NOT NULL DEFAULT '';
ALTER TABLE application_questions ADD COLUMN suggestion_outcome TEXT NOT NULL DEFAULT '';
