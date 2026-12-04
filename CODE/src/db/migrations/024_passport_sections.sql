-- Ownership/decision metadata only. Values remain in the existing versioned
-- candidate_profiles, candidate_evidence and answer_vault stores.
CREATE TABLE passport_profile_owners (
  profile_id TEXT PRIMARY KEY, principal TEXT NOT NULL, operation_key TEXT NOT NULL,
  created_at TEXT NOT NULL, UNIQUE(principal, operation_key)
);
CREATE TABLE passport_section_decisions (
  decision_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL REFERENCES passport_profile_owners(profile_id),
  principal TEXT NOT NULL, section TEXT NOT NULL, base_version INTEGER NOT NULL,
  base_digest TEXT NOT NULL, proposal_json TEXT NOT NULL, decision_hash TEXT NOT NULL,
  status TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL,
  confirmed_at TEXT, result_version INTEGER, evidence_id TEXT NOT NULL DEFAULT ''
);
CREATE INDEX ix_passport_section_current ON passport_section_decisions(profile_id, section, result_version);
