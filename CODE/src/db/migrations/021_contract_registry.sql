-- Additive M0 contract registry; no candidate facts or authority are backfilled.
CREATE TABLE IF NOT EXISTS shared_contract_revisions (
    contract_name TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    schema_digest TEXT NOT NULL,
    schema_json TEXT NOT NULL,
    PRIMARY KEY (contract_name, schema_version)
);
