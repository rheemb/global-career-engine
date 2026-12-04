-- Phase 10 migration 004: evidence/profile versions, resume versions, claim
-- reports and immutable tailored drafts.
--
-- Design notes (see target.md section 10 and the Phase 10 prompt):
--   * ``candidate_profiles`` / ``candidate_evidence`` are versioned so a changed
--     base profile invalidates derived artifacts. Evidence rows are immutable
--     content references (generated resume text is never stored here).
--   * ``resume_versions`` binds a tailored draft to an immutable digest and its
--     claim report; ``resume_drafts`` stores the structured draft payload.
--   * ``claim_reports`` / ``resume_claims`` store the validator verdict per
--     claim so unsupported/ambiguous claims can block approval.
--   * ``country_templates`` records the explicitly configured US/EU template
--     binding (there is no silent fallback).
--
-- Additive: does not modify 001-003.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS candidate_profiles (
    profile_id        TEXT NOT NULL,
    profile_version   INTEGER NOT NULL,
    evidence_version  TEXT NOT NULL DEFAULT '',
    full_name         TEXT NOT NULL DEFAULT '',
    payload_json      TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    PRIMARY KEY (profile_id, profile_version)
);

CREATE TABLE IF NOT EXISTS candidate_evidence (
    evidence_id         TEXT PRIMARY KEY,
    source_document     TEXT NOT NULL DEFAULT '',
    source_hash         TEXT NOT NULL DEFAULT '',
    verification_status TEXT NOT NULL DEFAULT 'UNVERIFIED',
    employer            TEXT NOT NULL DEFAULT '',
    approved_by         TEXT NOT NULL DEFAULT '',
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resume_versions (
    version_id       TEXT PRIMARY KEY,
    workflow_id      TEXT NOT NULL DEFAULT '',
    job_revision_id  TEXT NOT NULL DEFAULT '',
    kind             TEXT NOT NULL DEFAULT 'TAILORED',
    parent_id        TEXT NOT NULL DEFAULT '',
    digest           TEXT NOT NULL DEFAULT '',
    claim_report_id  TEXT NOT NULL DEFAULT '',
    artifact_refs_json TEXT NOT NULL DEFAULT '[]',
    payload_json     TEXT NOT NULL,
    created_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resume_drafts (
    draft_id         TEXT PRIMARY KEY,
    workflow_id      TEXT NOT NULL DEFAULT '',
    job_revision_id  TEXT NOT NULL DEFAULT '',
    country          TEXT NOT NULL DEFAULT '',
    locale           TEXT NOT NULL DEFAULT '',
    template_version TEXT NOT NULL DEFAULT '',
    profile_version  INTEGER NOT NULL DEFAULT 1,
    evidence_version TEXT NOT NULL DEFAULT '',
    digest           TEXT NOT NULL,
    retained_original INTEGER NOT NULL DEFAULT 0,
    payload_json     TEXT NOT NULL,
    created_at       TEXT NOT NULL,
    UNIQUE (workflow_id, job_revision_id, digest)
);

CREATE TABLE IF NOT EXISTS claim_reports (
    report_id          TEXT PRIMARY KEY,
    resume_version_id  TEXT NOT NULL DEFAULT '',
    unsupported_count  INTEGER NOT NULL DEFAULT 0,
    ambiguous_count    INTEGER NOT NULL DEFAULT 0,
    payload_json       TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS resume_claims (
    claim_id           TEXT PRIMARY KEY,
    report_id          TEXT NOT NULL DEFAULT '',
    resume_version_id  TEXT NOT NULL DEFAULT '',
    section            TEXT NOT NULL DEFAULT '',
    support_status     TEXT NOT NULL DEFAULT 'UNSUPPORTED',
    payload_json       TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS country_templates (
    region           TEXT PRIMARY KEY,
    locale           TEXT NOT NULL DEFAULT '',
    template_version TEXT NOT NULL DEFAULT '',
    template_ref     TEXT NOT NULL DEFAULT '',
    layout_json      TEXT NOT NULL DEFAULT '{}',
    updated_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evidence_employer ON candidate_evidence(employer, verification_status);
CREATE INDEX IF NOT EXISTS idx_resume_versions_workflow ON resume_versions(workflow_id, created_at);
CREATE INDEX IF NOT EXISTS idx_resume_drafts_workflow ON resume_drafts(workflow_id, job_revision_id);
CREATE INDEX IF NOT EXISTS idx_claim_reports_version ON claim_reports(resume_version_id);
CREATE INDEX IF NOT EXISTS idx_resume_claims_report ON resume_claims(report_id);
