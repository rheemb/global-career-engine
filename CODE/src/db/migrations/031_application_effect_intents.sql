-- Durable pre-dispatch submit intent. One plan may acquire one external-effect
-- intent; a retry must reconcile it rather than dispatch a second submit.
CREATE TABLE IF NOT EXISTS application_effect_intents (
    intent_id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL UNIQUE,
    workflow_id TEXT NOT NULL,
    plan_version INTEGER NOT NULL,
    plan_digest TEXT NOT NULL,
    approval_id TEXT NOT NULL,
    approval_revision INTEGER NOT NULL,
    grant_id TEXT NOT NULL UNIQUE,
    effect TEXT NOT NULL CHECK (effect = 'submit'),
    status TEXT NOT NULL DEFAULT 'prepared',
    created_at TEXT NOT NULL,
    CHECK (plan_version > 0),
    CHECK (approval_revision > 0),
    CHECK (plan_digest <> ''),
    CHECK (grant_id <> '')
);
CREATE INDEX IF NOT EXISTS idx_effect_intents_workflow
    ON application_effect_intents(workflow_id, created_at);
