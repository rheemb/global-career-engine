ALTER TABLE intake_job_aliases ADD COLUMN trusted INTEGER NOT NULL DEFAULT 0;

CREATE TABLE opportunities (
  opportunity_id TEXT PRIMARY KEY,
  employer_id TEXT NOT NULL DEFAULT '',
  issuer TEXT NOT NULL DEFAULT '',
  requisition_id TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX opportunity_verified_key ON opportunities(employer_id,issuer,requisition_id)
  WHERE employer_id!='';
CREATE TABLE opportunity_sources (
  source_key TEXT NOT NULL,
  opportunity_id TEXT NOT NULL REFERENCES opportunities(opportunity_id),
  PRIMARY KEY(source_key,opportunity_id)
);
CREATE TABLE opportunity_discovery (
  ledger_key TEXT PRIMARY KEY REFERENCES discovery_jobs(canonical_apply_url),
  opportunity_id TEXT NOT NULL REFERENCES opportunities(opportunity_id)
);
CREATE INDEX opportunity_discovery_owner ON opportunity_discovery(opportunity_id);
CREATE TABLE opportunity_jobs (
  job_id TEXT PRIMARY KEY REFERENCES jobs(job_id),
  opportunity_id TEXT NOT NULL REFERENCES opportunities(opportunity_id)
);
CREATE INDEX opportunity_jobs_owner ON opportunity_jobs(opportunity_id);
CREATE TABLE opportunity_decisions (
  decision_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL CHECK(kind IN ('review','merge','reverse','repost','distinct')),
  opportunity_id TEXT NOT NULL REFERENCES opportunities(opportunity_id),
  related_id TEXT NOT NULL REFERENCES opportunities(opportunity_id),
  actor TEXT NOT NULL,
  reason TEXT NOT NULL,
  evidence_json TEXT NOT NULL,
  reverses_id TEXT UNIQUE REFERENCES opportunity_decisions(decision_id),
  created_at TEXT NOT NULL,
  CHECK(opportunity_id!=related_id)
);
CREATE INDEX opportunity_decisions_owner ON opportunity_decisions(opportunity_id,related_id);

-- One opaque identity per existing association. Legacy URLs/keys do not confer
-- cross-record equivalence or destination authority.
CREATE TEMP TABLE opportunity_backfill(kind TEXT, owner_key TEXT, opportunity_id TEXT, created_at TEXT);
INSERT INTO opportunity_backfill
  SELECT 'discovery',canonical_apply_url,'opp_' || lower(hex(randomblob(16))),first_seen_at FROM discovery_jobs;
INSERT INTO opportunity_backfill
  SELECT 'intake',job_id,'opp_' || lower(hex(randomblob(16))),created_at FROM jobs;
INSERT INTO opportunities(opportunity_id,created_at)
  SELECT opportunity_id,created_at FROM opportunity_backfill;
INSERT INTO opportunity_discovery
  SELECT owner_key,opportunity_id FROM opportunity_backfill WHERE kind='discovery';
INSERT INTO opportunity_jobs
  SELECT owner_key,opportunity_id FROM opportunity_backfill WHERE kind='intake';
DROP TABLE opportunity_backfill;
