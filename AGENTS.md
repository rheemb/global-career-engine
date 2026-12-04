# Global Career Engine Next — staged implementation boundary

M0 (GCE-001, GCE-002, GCE-025 and the GCE-024 baseline) is complete; preserve its accepted baseline.
The initial staged GCE-023 identity/cross-interface approval correction is complete; preserve its evidence.
GCE-003 proof-bearing employer destination resolution is authorized, consuming GCE-004
hostname/redirect trust and the GCE-017 identity contract as dependencies.
GCE-005 and the GCE-026 protections required for its acceptance are authorized by the owner. GCE-006 is additionally authorized (2026-11-08) for local synthetic development using the existing resolver/question/Vault/learning services and GCE-005 fact contract. GCE-005/GCE-026 remain IN REVIEW, with real-IdP and other evidence limits unwaived; this does not authorize production use. Other roadmap work and the remainder of GCE-023 require separate authorization.
Owner sequencing decision (2026-11-10): build and integrate the main functionality first. Real HTTPS/trusted reverse-proxy/IdP deployment verification is deferred to deployment preparation/release hardening and is not a blocker to subsequent explicitly authorized local/synthetic tasks using the verified contracts. Keep authentication and authority safeguards unchanged; the deferred identity boundary must pass before accepting a remote/shared-user deployment that relies on it. GCE-005/GCE-026 are locally verified, with overall deployment acceptance still IN REVIEW / NOT ACCEPTED. See `docs/LOCAL_DEVELOPMENT_AND_DEPLOYMENT_GATES.md`; historical evidence is not rewritten and this decision does not authorize other roadmap implementation or live actions automatically.
The sibling operational repository is read-only. Never import its modules or data.
Use the `.venv`, `CODE/src`, `CODE/browser`, `UI` and synthetic LocalAppData roots.
Preserve one Python package tree and shared service authority.
Do not commit, push, send Telegram messages, access employer accounts or submit.

Read `docs/workday_regression_contract.md` before browser/question/authority changes.
Reproduce changes offline. Preserve fact scope, exact approvals, field ownership,
independent Review and final-submission gates. Never weaken a failing assertion.
Required Chromium skips cannot pass the gate. Record exact results and limitations.

Project Codex role smoke tasks may delegate to the seven configured roles, at most
two children concurrently, read-only synthetic tasks only. This permission is
limited to GCE-025 acceptance; implementation delegation requires a separate task.

GCE-003 gate stabilization is authorized (2026-11-02) and is separate from
implementation: reproduce before editing. Allowed edits are `UI/styles/*.css`,
`UI/app.js` and test-side diagnostics only. No assertion may be weakened, skipped,
xfailed or given a longer timeout to pass; no server, API, workflow, answer,
authority or submission behavior may change. Run one gate process at a time. A
named failure that does not reproduce in three isolated attempts is recorded as
unreproduced and the gate is rerun unchanged.

The GCE-003 live-destination limitation is recorded, not waived: this environment
exposes postings only and detail fetching stays disabled, so no production
VERIFIED_APPLICATION_DESTINATION observation exists. GCE-003 criteria 3 and 6 are
evidenced by synthetic provider responses and controlled local pages; a
rendered-application observation path remains deferred to GCE-005/GCE-008 under
separate authorization.
