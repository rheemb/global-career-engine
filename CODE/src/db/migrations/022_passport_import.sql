-- GCE-005: previews and receipts only; candidate_evidence remains the existing store.
-- Preview text is private runtime data and does not authorize any fact.
CREATE TABLE IF NOT EXISTS passport_import_previews (
    preview_id TEXT PRIMARY KEY,
    source_label TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    source_text TEXT NOT NULL,
    parser_version TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);

-- Append-only metadata referencing the existing evidence store, not a replacement.
CREATE TABLE IF NOT EXISTS passport_fact_revisions (
    evidence_id TEXT NOT NULL,
    revision INTEGER NOT NULL CHECK (revision > 0),
    source_fingerprint TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('unverified','approved','revoked')),
    experience_json TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    PRIMARY KEY (evidence_id, revision),
    FOREIGN KEY (evidence_id) REFERENCES candidate_evidence(evidence_id)
);

CREATE TABLE IF NOT EXISTS passport_confirmation_requests (
    confirmation_id TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL,
    expected_revision INTEGER NOT NULL,
    proposal_digest TEXT NOT NULL,
    allowed_uses_json TEXT NOT NULL,
    future_reuse_approved INTEGER NOT NULL,
    expires_at TEXT,
    requested_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    FOREIGN KEY (evidence_id) REFERENCES candidate_evidence(evidence_id)
);

CREATE TABLE IF NOT EXISTS passport_legacy_imports (
    operation_key TEXT PRIMARY KEY,
    evidence_id TEXT NOT NULL,
    canonical_key TEXT NOT NULL,
    value_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (evidence_id) REFERENCES candidate_evidence(evidence_id)
);

CREATE TABLE IF NOT EXISTS passport_import_receipts (
    receipt_id TEXT PRIMARY KEY,
    operation_key TEXT NOT NULL UNIQUE,
    preview_id TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (preview_id) REFERENCES passport_import_previews(preview_id)
);
