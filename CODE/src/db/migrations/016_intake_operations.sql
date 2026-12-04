-- S3 additive intake identities, receipts and preview/import recovery.
CREATE TABLE IF NOT EXISTS intake_job_aliases(identity TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(job_id));
CREATE TABLE IF NOT EXISTS intake_sightings(
 sighting_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, source TEXT NOT NULL,
 original_url TEXT NOT NULL DEFAULT '', resolved_url TEXT NOT NULL DEFAULT '', canonical_url TEXT NOT NULL DEFAULT '',
 destination_country_code TEXT NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '',
 raw_json TEXT NOT NULL, jd_text TEXT NOT NULL DEFAULT '', occurred_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_intake_sightings_job ON intake_sightings(job_id,occurred_at);
CREATE TABLE IF NOT EXISTS intake_case_bindings(
 job_id TEXT PRIMARY KEY, application_case_id TEXT NOT NULL UNIQUE, workflow_id TEXT NOT NULL UNIQUE,
 destination_country_code TEXT NOT NULL DEFAULT '', region TEXT NOT NULL DEFAULT '', profile_json TEXT NOT NULL DEFAULT '{}',
 start_mode TEXT NOT NULL, start_state TEXT NOT NULL, start_command_id TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS intake_operations(
 operation_id TEXT PRIMARY KEY, owner TEXT NOT NULL, operation_key TEXT NOT NULL, request_hash TEXT NOT NULL,
 action TEXT NOT NULL, job_id TEXT NOT NULL DEFAULT '', workflow_id TEXT NOT NULL DEFAULT '', status TEXT NOT NULL,
 result_json TEXT NOT NULL DEFAULT '{}', error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(owner,operation_key)
);
CREATE TABLE IF NOT EXISTS import_previews(
 token TEXT PRIMARY KEY, owner TEXT NOT NULL, filename TEXT NOT NULL, file_hash TEXT NOT NULL, file_bytes BLOB NOT NULL,
 criteria_json TEXT NOT NULL, parser_version TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, rows_json TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS import_receipts(
 batch_id TEXT PRIMARY KEY, token TEXT NOT NULL UNIQUE, owner TEXT NOT NULL, operation_key TEXT NOT NULL,
 request_hash TEXT NOT NULL, filename TEXT NOT NULL, file_hash TEXT NOT NULL, file_bytes BLOB NOT NULL,
 criteria_json TEXT NOT NULL, rows_json TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
 UNIQUE(owner,operation_key)
);
CREATE TABLE IF NOT EXISTS import_row_attempts(
 attempt_id TEXT PRIMARY KEY, batch_id TEXT NOT NULL REFERENCES import_receipts(batch_id), row_number INTEGER NOT NULL,
 attempt_number INTEGER NOT NULL, status TEXT NOT NULL, raw_json TEXT NOT NULL, normalized_json TEXT NOT NULL,
 result_json TEXT NOT NULL DEFAULT '{}', error_code TEXT NOT NULL DEFAULT '', message TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL,
 UNIQUE(batch_id,row_number,attempt_number)
);
