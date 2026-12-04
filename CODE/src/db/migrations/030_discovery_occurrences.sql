-- Phase 8 migration 030: durable discovery schedule and occurrence claims.
--
-- GCE-016. A discovery schedule produces a sequence of UTC occurrences. The
-- schedule row owns the cadence and the next occurrence it is responsible for;
-- the occurrence rows own the exactly-once claim, the attempt count and the
-- recorded outcome. The occurrence key is unique, so two workers ticking at
-- the same time cannot both own one occurrence and cannot skip one.
--
-- The occurrence key is also the discovery request key used by the existing
-- request-key ledger, so a worker that crashes between claiming and finishing
-- an occurrence cannot make the provider do the same work twice.

CREATE TABLE IF NOT EXISTS discovery_schedules (
    schedule_id          TEXT PRIMARY KEY,
    cadence_json         TEXT NOT NULL DEFAULT '{}',
    revision             INTEGER NOT NULL DEFAULT 1,
    enabled              INTEGER NOT NULL DEFAULT 1,
    next_occurrence_utc  TEXT NOT NULL DEFAULT '',
    last_occurrence_utc  TEXT NOT NULL DEFAULT '',
    last_status          TEXT NOT NULL DEFAULT '',
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS discovery_occurrences (
    occurrence_key    TEXT PRIMARY KEY,
    schedule_id       TEXT NOT NULL DEFAULT '',
    occurrence_utc    TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'claimed',
    attempts          INTEGER NOT NULL DEFAULT 1,
    request_key       TEXT NOT NULL DEFAULT '',
    run_id            TEXT NOT NULL DEFAULT '',
    claimed_by        TEXT NOT NULL DEFAULT '',
    claimed_at        TEXT NOT NULL DEFAULT '',
    finished_at       TEXT NOT NULL DEFAULT '',
    result_json       TEXT NOT NULL DEFAULT '{}',
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_discovery_occurrences_schedule
    ON discovery_occurrences(schedule_id, occurrence_utc);
CREATE INDEX IF NOT EXISTS idx_discovery_occurrences_status
    ON discovery_occurrences(status, occurrence_utc);
