-- 012_discovery — job-discovery feature (plan doc 04 §1.1 / stage-1 file).
--
-- Q1.1 decision (2026-10-01, evidence-based): this schema has NO `workflows`
-- table — workflow state lives in workflow_checkpoints / application_cases as
-- encoded graph state. Origin marking therefore uses the separate
-- discovery_imports table keyed by workflow_id instead of an
-- ALTER TABLE workflows ADD COLUMN. Stage 3 stamps imports; the ui_data
-- projection joins this table to expose source=discovery.

CREATE TABLE IF NOT EXISTS discovery_profiles (
  profile_id TEXT PRIMARY KEY, name TEXT NOT NULL,
  role_query TEXT NOT NULL, country_name TEXT NOT NULL,
  country_code TEXT NOT NULL DEFAULT '', location_text TEXT DEFAULT '',
  remote_only INTEGER DEFAULT 0, posted_within_hours INTEGER DEFAULT 24,
  sites TEXT NOT NULL DEFAULT '["linkedin","indeed"]',
  xray_sites TEXT NOT NULL DEFAULT '[]',
  enabled INTEGER DEFAULT 1, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovery_runs (
  run_id TEXT PRIMARY KEY, trigger TEXT NOT NULL, mode TEXT NOT NULL,
  providers_json TEXT NOT NULL DEFAULT '[]',
  started_at TEXT NOT NULL, finished_at TEXT DEFAULT '',
  found INTEGER DEFAULT 0, new INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0,
  merged_duplicates INTEGER DEFAULT 0,
  per_provider_json TEXT NOT NULL DEFAULT '{}',
  cost_est REAL DEFAULT 0, error TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS discovery_jobs (
  canonical_apply_url TEXT PRIMARY KEY, profile_id TEXT, run_id TEXT,
  title TEXT DEFAULT '', company TEXT DEFAULT '', location TEXT DEFAULT '',
  sources TEXT NOT NULL DEFAULT '[]', listing_urls TEXT NOT NULL DEFAULT '[]',
  posted_age_hours INTEGER, score REAL, verdict TEXT DEFAULT 'new',
  skip_reason TEXT DEFAULT '', imported_workflow_id TEXT DEFAULT '',
  first_seen_at TEXT NOT NULL, last_seen_at TEXT NOT NULL,
  meta_json TEXT DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS discovery_imports (
  workflow_id TEXT PRIMARY KEY,
  canonical_apply_url TEXT NOT NULL,
  imported_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_discovery_jobs_verdict ON discovery_jobs(verdict, last_seen_at);
CREATE INDEX IF NOT EXISTS idx_discovery_jobs_profile ON discovery_jobs(profile_id);
