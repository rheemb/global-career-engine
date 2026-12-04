-- S6 additive session authority. Tape and saved browser state remain history.
CREATE TABLE browser_session_workers (
 worker_id TEXT PRIMARY KEY, heartbeat REAL NOT NULL, lease_until REAL NOT NULL);
CREATE TABLE apply_sessions (
 session_id TEXT PRIMARY KEY, workflow_id TEXT NOT NULL UNIQUE, case_id TEXT NOT NULL,
 host TEXT NOT NULL, tenant_key TEXT NOT NULL, target_digest TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'QUEUED',
 owner TEXT NOT NULL DEFAULT 'none', worker_id TEXT NOT NULL DEFAULT '',
 generation INTEGER NOT NULL DEFAULT 0, slot INTEGER NOT NULL DEFAULT 0 CHECK(slot IN (0,1)),
 handle_live INTEGER NOT NULL DEFAULT 0 CHECK(handle_live IN (0,1)), lease_until REAL NOT NULL DEFAULT 0,
 heartbeat REAL NOT NULL DEFAULT 0, created_at REAL NOT NULL, updated_at REAL NOT NULL,
 observation_id TEXT NOT NULL DEFAULT '', resume_mode TEXT NOT NULL DEFAULT 'guarded_reopen',
 queue_reason TEXT NOT NULL DEFAULT '', requested_action TEXT NOT NULL DEFAULT '');
CREATE UNIQUE INDEX browser_session_host_lock ON apply_sessions(host) WHERE slot=1;
CREATE UNIQUE INDEX browser_session_application_lock ON apply_sessions(case_id) WHERE slot=1;
CREATE TABLE browser_session_controls (
 command_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES apply_sessions(session_id),
 generation INTEGER NOT NULL, action TEXT NOT NULL, operation_key TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'requested', created_at REAL NOT NULL, acknowledged_at REAL,
 result TEXT NOT NULL DEFAULT '', UNIQUE(session_id,operation_key));
CREATE INDEX browser_session_queue ON apply_sessions(state,created_at,session_id);

CREATE TABLE browser_session_prepare_intents (
 command_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES apply_sessions(session_id),
 generation INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'requested', created_at REAL NOT NULL);

-- Operator-requested, evidence-bound recovery. A claimed mutation is never replayed.
CREATE TABLE browser_session_recovery (
 command_id TEXT PRIMARY KEY, session_id TEXT NOT NULL REFERENCES apply_sessions(session_id),
 generation INTEGER NOT NULL, operation_key TEXT NOT NULL, action TEXT NOT NULL,
 status TEXT NOT NULL DEFAULT 'requested', payload_json TEXT NOT NULL DEFAULT '{}',
 result_json TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, updated_at REAL NOT NULL,
 UNIQUE(session_id,operation_key));
CREATE INDEX browser_session_recovery_pending ON browser_session_recovery(session_id,generation,status,created_at);
