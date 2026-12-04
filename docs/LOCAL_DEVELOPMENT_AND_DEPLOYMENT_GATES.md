# Owner decision: main functionality first; authentication deployment later

Decision recorded November 10, 2026. Scope: engineering sequencing and acceptance classification; documentation only.

## Current decision

The owner directs development to prioritize the main application functionality.
**Real HTTPS / trusted authenticating reverse-proxy / identity-provider (IdP)
deployment verification is deferred until the main functionality is implemented
and integrated. Its absence is not an immediate blocker to subsequent authorized
local/synthetic development.**

Deferral means **later verification**, not that authentication has passed or that
its safeguards may be removed. The deferred checks must be completed before
accepting the corresponding authenticated/network-accessible deployment and
before any production/shared-user release that relies on that identity boundary.
They belong in deployment preparation/release hardening, not in a loop that
prevents unrelated core functionality from being built.

This decision supersedes older *sequencing* instructions to supply a real proxy
and IdP as the immediate next action. It does not rewrite historical results,
remove an acceptance criterion, waive P0 authority invariants, or authorize live
account/submission activity.

## Status and next-stage progression

| Area | Current treatment |
|---|---|
| GCE-005 / GCE-026 local implementation | Locally verified by independent re-review and focused 140 / full 141. Subsequent local tasks may consume these verified contracts and authority boundaries. |
| GCE-005 / GCE-026 overall acceptance | **IN REVIEW / NOT ACCEPTED for the unverified deployment/external scope.** Record **local verification complete; real authentication deployment deferred** rather than describing missing infrastructure as unfinished local code. Other recorded evidence limits remain visible. |
| Next local engineering stage | May proceed once its task-specific scope is authorized and its actual local dependencies are satisfied. Do not wait solely for real proxy/IdP availability. |
| Entire M1 or overall project/release acceptance | Not automatically complete. Other M1 work and any applicable deployment/release criteria still require their own evidence and disposition. |
| Remote/shared-user authenticated Passport operation | Not accepted by the local tests. Reopen the deployment checklist before relying on that capability. |

For the next M1 work, assess remaining local GCE-004/GCE-017 and GCE-014/GCE-015
minimums against existing code/evidence. This document does not automatically
authorize implementation of all four or start another roadmap item.

## What remains required during local development

- Preserve the shared services, explicit human approval, provenance, exact scope,
  revision/revocation, cross-principal isolation and final-submission boundaries.
- Continue required unit, integration, hostile-content and local Chromium checks,
  independent review, and applicable serial focused/full gates for behavior changes.
- Local fixtures may use synthetic identities and signing to test the application
  boundary. They must remain labelled synthetic, not real login evidence.
- Keep the local-owner UI/CLI deployment boundary. Do not expose the loopback
  backend or describe the whole application as multi-user authenticated.
- Do not disable authentication, trust caller-provided identity headers, put a
  private signing key in browser code, or add a temporary bypass to advance work.

The existing `/api/passport/` endpoints still require the designed signed
principal assertion. Missing configuration/authentication must continue to fail
closed. **Deferring infrastructure does not make that browser API usable without
authentication.** If immediate normal Passport browser use requires a different
local-owner authentication mode, propose and authorize that design separately;
it is not implemented or approved by this documentation decision.

If a future feature genuinely requires the authenticated deployed surface to be
exercised now, identify that concrete dependency and ask the owner whether to
bring forward deployment verification or use an approved local-only development
path. Do not claim a blocked live/deployed capability is verified.

## Deferred checklist — perform after core functionality, before deployment sign-off

1. Provide an authorized isolated HTTPS deployment, real authenticating reverse
   proxy and IdP, and two distinct synthetic accounts with stable principal IDs.
   A private/local staging environment is sufficient; public internet exposure or
   paid enterprise infrastructure is not inherently required.
2. Keep the backend inaccessible to untrusted direct callers; configure the
   private key correctly; strip caller-supplied principal headers and mint signed,
   method/path/time-bound assertions only after authenticating the reviewer.
   Preserve the intended public Host and Origin handling.
3. Record anonymous/expired-session denial, forged/stale assertion rejection,
   cross-origin mutation denial and correct identity separation.
4. Verify Alice can preview/select/import/confirm/revoke her synthetic fact while
   Bob cannot read, confirm, revoke or acquire it by repeating the import.
   Denials must create no approval or execution-grant side effects.
5. Retain redacted request/status/state evidence, source/configuration versions,
   environment/date/browser and actor pseudonyms. Never capture keys or tokens.
6. Review the evidence against the existing GCE-005/GCE-026 criteria and record
   the owner's deployment acceptance disposition. Keep separate real-provider,
   live Workday/tenant and production/submission requirements separately authorized.

See [joint criterion assessment](GCE-005_026_CRITERION_ASSESSMENT.md),
[checkpoint](handoff/GCE-005_CHECKPOINT.md) and the operational
[RUNBOOK](../RUNBOOK.md). No new task IDs or parallel authentication system are
introduced by this scheduling decision.

## Evidence/history and testing impact of this decision

Existing receipts, manifests, reviewer reports, seals and historical checkpoint
entries are not edited. Older statements that real authentication is unverified
remain true; older instructions to wait for it before *local* progression are
superseded by this dated owner decision.

This change edits documentation, including `AGENTS.md`, and no application,
test, runtime configuration or authentication behavior. `AGENTS.md` is part of
the gate inventory, so the current documentation hash will differ from the
historical 628-file 140/141 manifest. Those successful receipts remain evidence
for their exact recorded snapshot; do not claim their manifest is the newly
edited tree. A docs-only scheduling change does not require rerunning the broad
behavioral gates. The next behavior-changing task records a fresh inventory as
normal.
