-- Phase 12 migration 006: application plans, effect attempts, questions and
-- verifiable submission receipts.
--
-- Design notes (see target.md sections 4 and 12, and the Phase 12 prompt):
--   * ``application_plans`` is an immutable, authorized plan binding the case,
--     job revision, exact approved resume digest and candidate-answer revision.
--   * ``application_attempts`` records each browser effect (read/fill/upload/
--     submit/authorize) so permissions are auditable and scope-distinguished.
--   * ``application_questions`` records unknown/changed questions, CAPTCHA and
--     login barriers that require human input; answers are never fabricated.
--   * ``application_submissions`` is unique per plan, so a worker crash after
--     submit cannot cause a duplicate application on replay.
--   * ``application_receipts`` stores observable confirmation/uncertainty.
--
-- Additive: does not modify 001-005.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS application_plans (
    plan_id             TEXT PRIMARY KEY,
    workflow_id         TEXT NOT NULL DEFAULT '',
    application_case_id TEXT NOT NULL DEFAULT '',
    job_id              TEXT NOT NULL DEFAULT '',
    job_revision_id     TEXT NOT NULL DEFAULT '',
    apply_url           TEXT NOT NULL DEFAULT '',
    ats                 TEXT NOT NULL DEFAULT '',
    resume_digest       TEXT NOT NULL DEFAULT '',
    answer_revision     INTEGER NOT NULL DEFAULT 1,
    target_country      TEXT NOT NULL DEFAULT '',
    dry_run             INTEGER NOT NULL DEFAULT 1,
    plan_digest         TEXT NOT NULL DEFAULT '',
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS application_attempts (
    attempt_id   TEXT PRIMARY KEY,
    plan_id      TEXT NOT NULL DEFAULT '',
    workflow_id  TEXT NOT NULL DEFAULT '',
    effect       TEXT NOT NULL,
    status       TEXT NOT NULL,
    detail_json  TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS application_questions (
    question_id  TEXT PRIMARY KEY,
    plan_id      TEXT NOT NULL DEFAULT '',
    workflow_id  TEXT NOT NULL DEFAULT '',
    question     TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL DEFAULT 'unknown',
    status       TEXT NOT NULL DEFAULT 'needs_input',
    created_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS application_submissions (
    plan_id      TEXT PRIMARY KEY,
    workflow_id  TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'reconciling',
    receipt_id   TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS application_receipts (
    receipt_id       TEXT PRIMARY KEY,
    plan_id          TEXT NOT NULL DEFAULT '',
    workflow_id      TEXT NOT NULL DEFAULT '',
    action           TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT '',
    confirmation_ref TEXT NOT NULL DEFAULT '',
    observed_url     TEXT NOT NULL DEFAULT '',
    screenshot_ref   TEXT NOT NULL DEFAULT '',
    detail_json      TEXT NOT NULL DEFAULT '{}',
    created_at       TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_application_attempts_plan ON application_attempts(plan_id, created_at);
CREATE INDEX IF NOT EXISTS idx_application_questions_plan ON application_questions(plan_id, status);
CREATE INDEX IF NOT EXISTS idx_application_receipts_plan ON application_receipts(plan_id, created_at);
CREATE INDEX IF NOT EXISTS idx_application_plans_workflow ON application_plans(workflow_id, created_at);
