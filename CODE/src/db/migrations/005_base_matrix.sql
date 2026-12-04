-- Phase 10 migration 005: Base Resume Matrix profile/version registry.
--
-- A base profile is a pinned (country_code, domain_id) identity; each version is
-- immutable and binds a document digest, evidence version and parser version.
-- Workflows pin an exact version; there is no silent "latest" resolution and no
-- US fallback.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS base_resume_profiles (
    profile_id   TEXT PRIMARY KEY,
    country_code TEXT NOT NULL,
    domain_id    TEXT NOT NULL,
    label        TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    UNIQUE (country_code, domain_id)
);

CREATE TABLE IF NOT EXISTS base_resume_versions (
    version_id       TEXT PRIMARY KEY,
    profile_id       TEXT NOT NULL,
    version          INTEGER NOT NULL,
    document_digest  TEXT NOT NULL,
    evidence_version TEXT NOT NULL DEFAULT '',
    parser_version   TEXT NOT NULL DEFAULT '',
    filename         TEXT NOT NULL DEFAULT '',
    source_locator   TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL,
    UNIQUE (profile_id, version),
    FOREIGN KEY (profile_id) REFERENCES base_resume_profiles(profile_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_base_versions_profile ON base_resume_versions(profile_id, version);
CREATE INDEX IF NOT EXISTS idx_base_versions_digest ON base_resume_versions(document_digest);
