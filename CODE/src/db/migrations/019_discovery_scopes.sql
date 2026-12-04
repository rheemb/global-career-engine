-- S7 additive relations. Canonical listing IDs and legacy API tables are retained.
CREATE TABLE IF NOT EXISTS discovery_search_runs (
  run_id TEXT PRIMARY KEY, request_key TEXT UNIQUE, request_digest TEXT NOT NULL,
  status TEXT NOT NULL, as_of TEXT NOT NULL, requests_json TEXT NOT NULL,
  result_json TEXT NOT NULL DEFAULT '{}', updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS discovery_profile_matches (
  profile_id TEXT NOT NULL, canonical_apply_url TEXT NOT NULL,
  run_id TEXT NOT NULL DEFAULT '', criteria_revision TEXT NOT NULL DEFAULT '',
  verdict TEXT NOT NULL, skip_reason TEXT NOT NULL DEFAULT '',
  sources_json TEXT NOT NULL DEFAULT '[]', evidence_json TEXT NOT NULL DEFAULT '{}',
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  PRIMARY KEY(profile_id,canonical_apply_url)
);
CREATE TABLE IF NOT EXISTS discovery_sightings (
  run_id TEXT NOT NULL, profile_id TEXT NOT NULL, canonical_apply_url TEXT NOT NULL,
  source TEXT NOT NULL, listing_url TEXT NOT NULL, criteria_revision TEXT NOT NULL,
  evidence_json TEXT NOT NULL, observed_at TEXT NOT NULL,
  PRIMARY KEY(run_id,profile_id,canonical_apply_url,source,listing_url)
);
CREATE TABLE IF NOT EXISTS discovery_import_attempts (
  attempt_id TEXT PRIMARY KEY, operation_key TEXT UNIQUE, request_digest TEXT NOT NULL,
  canonical_apply_url TEXT NOT NULL, profile_id TEXT NOT NULL DEFAULT '', run_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL, workflow_id TEXT NOT NULL DEFAULT '', job_id TEXT NOT NULL DEFAULT '',
  case_id TEXT NOT NULL DEFAULT '', created_workflow INTEGER NOT NULL DEFAULT 0,
  reused INTEGER NOT NULL DEFAULT 0, result_json TEXT NOT NULL DEFAULT '{}',
  error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS discovery_profile_drafts (
  profile_id TEXT PRIMARY KEY, content_json TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_discovery_sightings_scope ON discovery_sightings(profile_id,run_id);
CREATE INDEX IF NOT EXISTS idx_discovery_attempt_scope ON discovery_import_attempts(profile_id,run_id,created_at);
-- Only the one historically recorded profile is known. No invented memberships,
-- timestamp precision, created/reused outcomes or historical run sightings.
INSERT OR IGNORE INTO discovery_profile_matches
 (profile_id,canonical_apply_url,run_id,verdict,skip_reason,sources_json,first_seen_at,last_seen_at)
 SELECT profile_id,canonical_apply_url,COALESCE(run_id,''),verdict,COALESCE(skip_reason,''),sources,first_seen_at,last_seen_at
 FROM discovery_jobs WHERE COALESCE(profile_id,'')!='';
INSERT OR IGNORE INTO discovery_import_attempts
 (attempt_id,request_digest,canonical_apply_url,profile_id,run_id,status,workflow_id,created_at,updated_at)
 SELECT 'legacy:'||i.workflow_id,'legacy',i.canonical_apply_url,COALESCE(j.profile_id,''),COALESCE(j.run_id,''),
 'imported',i.workflow_id,i.imported_at,i.imported_at FROM discovery_imports i
 LEFT JOIN discovery_jobs j ON j.canonical_apply_url=i.canonical_apply_url;
