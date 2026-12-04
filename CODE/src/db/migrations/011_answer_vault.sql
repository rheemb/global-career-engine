-- W5 (G11/G12): the answer vault — durable, inspectable, owner-owned
-- application answers, keyed by canonical question key. The candidate profile
-- payload remains the source of truth for resume facts; the vault stores
-- APPLICATION answers only (work authorization, sponsorship, salary
-- expectations, ...), every row individually editable/visible in
-- Settings -> Answer Vault (doc 04 §4.1.1: no silent black box).
--
-- Precedence when resolving an application answer:
--   human answer for this workflow > vault > approved profile answers.
-- Sensitive demographic keys are NEVER seeded automatically (04 §4.1.3) —
-- seeding skips them regardless of input.

CREATE TABLE IF NOT EXISTS answer_vault (
    canonical_key   TEXT NOT NULL,
    profile_id      TEXT NOT NULL DEFAULT '',
    country_code    TEXT NOT NULL DEFAULT '',
    answer          TEXT NOT NULL,
    source          TEXT NOT NULL DEFAULT 'profile_seed',
    source_note     TEXT NOT NULL DEFAULT '',
    user_approved   INTEGER NOT NULL DEFAULT 1,
    safe_for_auto_use INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (canonical_key, profile_id, country_code)
);

CREATE INDEX IF NOT EXISTS idx_answer_vault_profile ON answer_vault(profile_id, canonical_key);
