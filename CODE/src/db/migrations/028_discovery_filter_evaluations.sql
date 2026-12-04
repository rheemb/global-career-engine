-- Append-only evaluated observations. A same-run/source/listing duplicate must
-- not overwrite the original sighting or make a new eligible verdict unprovable.
CREATE TABLE discovery_filter_evaluations (
  evaluation_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  profile_id TEXT NOT NULL,
  canonical_apply_url TEXT NOT NULL,
  criteria_revision TEXT NOT NULL,
  status TEXT NOT NULL,
  reason TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  evaluated_at TEXT NOT NULL
);
CREATE INDEX idx_discovery_filter_evaluation_scope ON discovery_filter_evaluations
  (profile_id,canonical_apply_url,run_id,criteria_revision,status);
