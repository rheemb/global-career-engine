-- Stage G4/G5: durable Workday tenant-behavior registry.
-- Tenant profiles are keyed by the canonical ATS tenant
-- (apply_session.tenant_key semantics: "<host>::<site>"), never by employer
-- display name alone. Observed facts only — no credentials, OTP values,
-- verification tokens, or session cookies are ever recorded here.

CREATE TABLE IF NOT EXISTS workday_tenants (
  tenant_key       TEXT PRIMARY KEY,          -- "<host>::<site>" canonical identity
  employer_name    TEXT NOT NULL DEFAULT '',  -- display name at observation time
  -- Flow classification (explicit states; unknown/not_observed are distinct):
  --   required | optional | offered_after_submission | not_observed | unknown | blocked
  account_flow     TEXT NOT NULL DEFAULT 'unknown',
  account_site     TEXT NOT NULL DEFAULT '',  -- "signin", "create", "guest", mixed…
  guest_apply      TEXT NOT NULL DEFAULT 'not_observed',
  email_verification TEXT NOT NULL DEFAULT 'not_observed',  -- required_before_apply | required_before_submit | not_observed | unknown
  verification_method TEXT NOT NULL DEFAULT 'not_observed', -- otp_code | email_link | both | not_observed | unknown
  resume_autofill  TEXT NOT NULL DEFAULT 'not_observed',      -- available | manual_only | not_observed | unknown
  sso_options      TEXT NOT NULL DEFAULT '',  -- comma-separated provider labels; empty = none observed
  captcha_present  TEXT NOT NULL DEFAULT 'not_observed',      -- yes | no | not_observed | unknown
  confidence       TEXT NOT NULL DEFAULT 'low',               -- low | medium | high
  status           TEXT NOT NULL DEFAULT 'needs_discovery',   -- needs_discovery | discovered | changed | needs_human
  occupation_json  TEXT NOT NULL DEFAULT '[]',                -- evidence bullet list (sanitized)
  last_success_workflow TEXT NOT NULL DEFAULT '',
  last_error       TEXT NOT NULL DEFAULT '',
  needs_human      INTEGER NOT NULL DEFAULT 0,
  first_observed_at TEXT NOT NULL DEFAULT '',
  last_verified_at  TEXT NOT NULL DEFAULT '',
  registered_at     TEXT NOT NULL DEFAULT '',                 -- UTC ISO when engine-observed account existed/created
  notes_json        TEXT NOT NULL DEFAULT '{}'                -- free-form extras, sanitized
);

CREATE TABLE IF NOT EXISTS workday_tenant_observations (
  observation_id  TEXT PRIMARY KEY,
  tenant_key      TEXT NOT NULL,
  workflow_id     TEXT NOT NULL DEFAULT '',
  observed_at     TEXT NOT NULL,
  facts_json      TEXT NOT NULL DEFAULT '{}',  -- {flow:'create_required', evidence:[...], page_path:'...'}
  reviewer        TEXT NOT NULL DEFAULT ''     -- '' = automated; else operator tag
);

CREATE INDEX IF NOT EXISTS idx_wd_obs_tenant
  ON workday_tenant_observations (tenant_key, observed_at);
