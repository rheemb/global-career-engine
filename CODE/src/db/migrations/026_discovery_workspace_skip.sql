ALTER TABLE discovery_jobs ADD COLUMN workspace_skip_reason TEXT NOT NULL DEFAULT '';
ALTER TABLE discovery_jobs ADD COLUMN workspace_skipped_at TEXT NOT NULL DEFAULT '';
