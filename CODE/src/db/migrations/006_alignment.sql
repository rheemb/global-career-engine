-- Phase 11 migration 005: explainable resume/JD alignment reports.
--
-- Design notes (see target.md section 11 and the Phase 11 prompt):
--   * ``alignment_reports`` stores one immutable, versioned report per
--     (workflow, job revision, jd/evidence/scorer/artifact) combination. It
--     pins the JD hash, evidence version, scorer version and the original and
--     tailored artifact ids so the original-vs-tailored delta is reproducible.
--   * ``alignment_components`` stores each component's numerator, denominator,
--     weight, tailored score, original score and citations so the aggregate is
--     fully auditable. N/A components are stored with ``applicable = 0``.
--   * ``payload_json`` is the full domain report; the columns are projections
--     for querying. Rows are deterministic and idempotent (INSERT OR REPLACE).
--
-- Additive: does not modify 001-004.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS alignment_reports (
    report_id               TEXT PRIMARY KEY,
    workflow_id             TEXT NOT NULL DEFAULT '',
    job_revision_id         TEXT NOT NULL DEFAULT '',
    jd_hash                 TEXT NOT NULL DEFAULT '',
    evidence_version        TEXT NOT NULL DEFAULT '',
    scorer_version          TEXT NOT NULL DEFAULT '',
    original_artifact_id    TEXT NOT NULL DEFAULT '',
    tailored_artifact_id    TEXT NOT NULL DEFAULT '',
    original_score          REAL,
    tailored_score          REAL,
    aggregate_score         REAL,
    delta                   REAL,
    not_evaluable           INTEGER NOT NULL DEFAULT 0,
    formatting_valid        INTEGER NOT NULL DEFAULT 1,
    unsupported_claims_json TEXT NOT NULL DEFAULT '[]',
    critical_missing_json   TEXT NOT NULL DEFAULT '[]',
    payload_json            TEXT NOT NULL,
    created_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alignment_components (
    component_id      TEXT PRIMARY KEY,
    report_id         TEXT NOT NULL,
    name              TEXT NOT NULL,
    applicable        INTEGER NOT NULL DEFAULT 1,
    numerator         REAL NOT NULL DEFAULT 0,
    denominator       REAL NOT NULL DEFAULT 0,
    weight            REAL NOT NULL DEFAULT 0,
    score             REAL,
    original_score    REAL,
    citations_json    TEXT NOT NULL DEFAULT '[]',
    limitations_json  TEXT NOT NULL DEFAULT '[]',
    payload_json      TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (report_id, name),
    FOREIGN KEY (report_id) REFERENCES alignment_reports(report_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_alignment_reports_workflow ON alignment_reports(workflow_id, created_at);
CREATE INDEX IF NOT EXISTS idx_alignment_reports_revision ON alignment_reports(job_revision_id);
CREATE INDEX IF NOT EXISTS idx_alignment_components_report ON alignment_components(report_id);
