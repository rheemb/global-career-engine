-- Phase 13 migration 007: cited contacts, immutable outreach drafts, and
-- separate draft-creation vs send receipts.
--
-- Design notes (see target.md section 12 and the Phase 13 prompt):
--   * ``outreach_contacts`` records sourced contacts with citations. Emails are
--     stored only when a source supplied them; ``email_verified`` is never set
--     by generation, and ``uncertain`` flags unconfirmed affiliation.
--   * ``outreach_plans`` is an immutable draft bound to a contact, channel,
--     recipient, body and attachment digest; the ``draft_digest`` is what a
--     human approval binds to, so any edit invalidates the approval.
--   * ``outreach_drafts`` records a DRAFT_CREATED effect (e.g. a Gmail draft).
--   * ``outreach_sends`` is unique per plan so a crash/replay cannot duplicate a
--     known send; unknown outcomes are stored as ``reconciling``.
--   * ``outreach_attempts`` / ``outreach_receipts`` are the audit ledger.
--
-- Additive: does not modify 001-006.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS outreach_contacts (
    contact_id           TEXT PRIMARY KEY,
    workflow_id          TEXT NOT NULL DEFAULT '',
    company              TEXT NOT NULL DEFAULT '',
    name                 TEXT NOT NULL DEFAULT '',
    title                TEXT NOT NULL DEFAULT '',
    channel              TEXT NOT NULL DEFAULT '',
    email                TEXT NOT NULL DEFAULT '',
    email_verified       INTEGER NOT NULL DEFAULT 0,
    email_source         TEXT NOT NULL DEFAULT '',
    linkedin_url         TEXT NOT NULL DEFAULT '',
    source_type          TEXT NOT NULL DEFAULT '',
    source_name          TEXT NOT NULL DEFAULT '',
    source_url           TEXT NOT NULL DEFAULT '',
    confidence           REAL NOT NULL DEFAULT 0,
    affiliation_confirmed INTEGER NOT NULL DEFAULT 0,
    uncertain            INTEGER NOT NULL DEFAULT 1,
    citations_json       TEXT NOT NULL DEFAULT '[]',
    limitations_json     TEXT NOT NULL DEFAULT '[]',
    payload_json         TEXT NOT NULL,
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach_plans (
    plan_id             TEXT PRIMARY KEY,
    workflow_id         TEXT NOT NULL DEFAULT '',
    application_case_id TEXT NOT NULL DEFAULT '',
    job_id              TEXT NOT NULL DEFAULT '',
    job_revision_id     TEXT NOT NULL DEFAULT '',
    contact_id          TEXT NOT NULL DEFAULT '',
    channel             TEXT NOT NULL DEFAULT '',
    recipient           TEXT NOT NULL DEFAULT '',
    subject             TEXT NOT NULL DEFAULT '',
    body                TEXT NOT NULL DEFAULT '',
    draft_digest        TEXT NOT NULL DEFAULT '',
    attachment_digest   TEXT NOT NULL DEFAULT '',
    execution_mode      TEXT NOT NULL DEFAULT '',
    dry_run             INTEGER NOT NULL DEFAULT 1,
    payload_json        TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    UNIQUE (workflow_id, contact_id, channel, draft_digest)
);

CREATE TABLE IF NOT EXISTS outreach_drafts (
    draft_id          TEXT PRIMARY KEY,
    plan_id           TEXT NOT NULL DEFAULT '',
    workflow_id       TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'DRAFT_CREATED',
    provider_draft_id TEXT NOT NULL DEFAULT '',
    payload_json      TEXT NOT NULL DEFAULT '{}',
    created_at        TEXT NOT NULL,
    UNIQUE (plan_id)
);

CREATE TABLE IF NOT EXISTS outreach_sends (
    plan_id       TEXT PRIMARY KEY,
    workflow_id   TEXT NOT NULL DEFAULT '',
    status        TEXT NOT NULL DEFAULT 'reconciling',
    receipt_id    TEXT NOT NULL DEFAULT '',
    provider_message_id TEXT NOT NULL DEFAULT '',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach_attempts (
    attempt_id  TEXT PRIMARY KEY,
    plan_id     TEXT NOT NULL DEFAULT '',
    workflow_id TEXT NOT NULL DEFAULT '',
    effect      TEXT NOT NULL,
    status      TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS outreach_receipts (
    receipt_id          TEXT PRIMARY KEY,
    plan_id             TEXT NOT NULL DEFAULT '',
    workflow_id         TEXT NOT NULL DEFAULT '',
    action              TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT '',
    provider_message_id TEXT NOT NULL DEFAULT '',
    observed_url        TEXT NOT NULL DEFAULT '',
    detail_json         TEXT NOT NULL DEFAULT '{}',
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_outreach_contacts_workflow ON outreach_contacts(workflow_id, company);
CREATE INDEX IF NOT EXISTS idx_outreach_plans_workflow ON outreach_plans(workflow_id, created_at);
CREATE INDEX IF NOT EXISTS idx_outreach_attempts_plan ON outreach_attempts(plan_id, created_at);
CREATE INDEX IF NOT EXISTS idx_outreach_receipts_plan ON outreach_receipts(plan_id, created_at);
