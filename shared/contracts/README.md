# M0 contract boundary

Canonical definitions: `CODE/src/workflow/contracts.py`; generated JSON Schema:
`shared/schemas/*.v1.json`. Regenerate with `python scripts/export_contracts.py`.
Schema validation checks wire shape; it never confers identity, fact, access or
submission authority. Existing domain enums and services remain authoritative.

October 30 decisions incorporated:
- Original provider observations and job_url/job_url_direct remain separate.
- Posting verification and application verification are independent. Legacy URL
  values default to UNRESOLVED; no backfill invents destination proof.
- Opportunity IDs are opaque; requisitions are issuer-qualified. Destination
  revisions reference original observations. GCE-017 implements merge/history.
- Experience type, amount/unit, intervals, temporal basis and provenance remain
  explicit, with unknown qualifiers preserved. Approval for a current answer is
  distinct from permission for future reuse. GCE-005/006 own storage/retrieval.
- Origin and automatic notifications are metadata, not access predicates.
  GCE-023 must authenticate ChannelContext and bind it to persisted workflow and
  approval revisions. Accepting client-provided principal_id alone is forbidden.
- Command expected_revision is compare-and-set input, operation_id is idempotency
  input. GCE-023 adapters consume existing authority; they must not add a second
  approval state machine. Conflicts map to HTTP 409.
- Browser envelope is the agreed v1 wrapper for later adapter integration. M0
  retains the existing NDJSON bridge and tests; it does not switch the live wire
  protocol or claim v1 messages are already enforced by Node.

Source-parity baseline is migrations 001–020. New additive migration 021 creates
only an immutable shared-schema revision registry, not another fact/authority store.
Explicit `register_contracts(connection)` seeds schemas within a caller transaction;
replay inserts nothing and a changed existing version raises a conflict.
Synthetic tests exercise fresh install, v19 upgrade, replay, integrity and row
preservation. No operational database or legacy authority is imported.
