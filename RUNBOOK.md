# M0 local operations

## Independent roots

Default runtime root: `%LOCALAPPDATA%\global-career-engine-next`.
Subdirectories: `db`, `data`, `config`, `sessions`, `logs`, `tmp`, `output`,
`backups`, `browser-profiles`, and separately installed `browser-binaries`.
UI loopback default is **8001**. No scheduled task is installed. Database-backed
worker locks use new DB files, not old task/lock namespaces. One browser slot is
retained. Never point overrides at the sibling operational repository or its
default LocalAppData root; these paths are rejected.

Startup may read only this runtime's `config/.env`, and accepts only `GCE_NEXT_*`
settings there. Root selection should be supplied before importing the package;
do not change runtime roots inside a running process. M0 ships no `.env`, private
documents, DB, sessions, live grants or provider/account configuration.

## Synthetic startup

First inspect ownership, without stopping anything:

```powershell
Get-NetTCPConnection -LocalPort 8001 -State Listen -ErrorAction SilentlyContinue
```

Use a different port or stop only a process you own if 8001 is occupied.
For a fresh synthetic area (do not select an existing private runtime):

```powershell
$env:PYTHONPATH = ''
$env:GCE_NEXT_RUNTIME_ROOT = "$env:LOCALAPPDATA\global-career-engine-next\manual-synthetic"
$env:GCE_NEXT_BROWSER_BINARIES_ROOT = "$env:LOCALAPPDATA\global-career-engine-next\browser-binaries"
$env:GCE_NEXT_ENABLE_DISCOVERY = '0'
$env:GCE_NEXT_AUTOPILOT_ENABLED = '0'
$env:GCE_NEXT_ENABLE_APPLICATION_PREP = '0'
$env:GCE_NEXT_ALLOW_LIVE_SUBMIT = '0'
.venv\Scripts\python.exe -B -m src.db.migrate --json
.venv\Scripts\python.exe -B -m src.ui --host 127.0.0.1 --port 8001
```

Use Ctrl+C to stop that owned UI. CLI/UI/worker entrypoints use the same new DB
resolver. Do not launch a real worker, poller, watcher or account helper as a smoke.
Foreign cwd: invoke the absolute new `.venv\Scripts\python.exe` path.

## Staged approval interfaces

This is a single local-owner deployment, not multi-user authentication. The loopback
UI and local CLI act as the local operator. To enable Telegram access, configure
`GCE_NEXT_TELEGRAM_ACCESS_ENABLED=1`, `GCE_NEXT_TELEGRAM_CHAT_ID`, a comma-separated
`GCE_NEXT_TELEGRAM_ALLOWED_USER_IDS`, `GCE_NEXT_TELEGRAM_ALLOWED_WORKFLOW_IDS`, and
`GCE_NEXT_TELEGRAM_BOT_TOKEN` in the private runtime configuration. Empty identity
or workflow lists deny access. `*` explicitly grants the configured users access
to all local workflows, including global commands and new intake. Do not grant it
when workflow-limited access is intended. Notification preference is separate:
`GCE_NEXT_TELEGRAM_NOTIFICATIONS_ENABLED=1` enables automatic delivery; otherwise
pending notifications remain undelivered while `/review <approval_id>` works for
an authorized workflow. A callback must match its actual delivered card and revision;
old unbound cards must be reviewed again.

Local CLI review and decision use the same database and shared approval service:

```powershell
.venv\Scripts\python.exe -B -m src.workflow.approval_service review --workflow-id WORKFLOW --approval-id APPROVAL
.venv\Scripts\python.exe -B -m src.workflow.approval_service decide --workflow-id WORKFLOW --approval-id APPROVAL --action hold --revision REVISION --artifact-digest DIGEST
```

Copy the exact displayed digest (an empty string if none) and revision. The CLI
queues the shared decision; it does not execute final submission. Telegram material
delivery/revision, per-workflow recovery, final submission parity and receipts remain
later staged work. Do not start a real Telegram poller as a test.

## Reviewed Passport surface

**Owner sequencing decision — November 10, 2026:** real HTTPS/proxy/IdP deployment
verification is scheduled after the main functionality is implemented and
integrated. Missing infrastructure does not block other authorized local/synthetic
development using verified contracts. The authentication behavior below is still
required: this is not permission to expose the backend, bypass signed identity,
or claim deployed authentication. Complete the deferred real-environment checks
before accepting the corresponding remote/shared-user deployment. See
[local development and deployment gates](docs/LOCAL_DEVELOPMENT_AND_DEPLOYMENT_GATES.md).

The Candidate Passport page at `/passport` has no local password or login. It is
served as a static shell, but every read or mutation under `/api/passport/` must
carry a principal assertion minted by a trusted authenticating reverse proxy.
The server fails closed with HTTP 503 when no review key is configured and HTTP
401 when the assertion is missing, stale or invalid. Do not expose the loopback
UI directly to an untrusted network.

The proxy sets `X-GCE-Principal`, `X-GCE-Principal-Timestamp` (Unix seconds) and
`X-GCE-Principal-Signature` (lowercase hex HMAC-SHA256). The signed message is
exactly:

```text
<principal>\n<unix_timestamp>\n<METHOD>\n<request_path>
```

Use the path only, without the query string. Assertions are accepted within 60
seconds. A mutation (`POST`) additionally needs `X-GCE-Passport-Intent: review`,
an `Origin` exactly matching `http://<Host>` or `https://<Host>`, and a
`Sec-Fetch-Site` value that is not cross-site. The proxy must preserve the
public `Host` and `Origin` headers so this check remains meaningful.

Configure a key of at least 32 bytes in the private runtime, preferably via
`GCE_NEXT_PASSPORT_REVIEW_KEY_FILE` pointing outside the source tree; the
single-line `GCE_NEXT_PASSPORT_REVIEW_KEY` form is also accepted. The server
records the verified principal on import previews, import receipts and fact
revisions. The browser cannot choose or override that principal.

The file picker is the only source selector: PDF or DOCX, at most 10 MB. The
upload is written to a private transient staging file for the existing Node
document bridge, parsed, and deleted; only bounded extracted text (at most
100,000 characters) remains in the short-lived preview. Imported facts stay
UNVERIFIED until an explicit proposal and `CONFIRM <revision>` decision.

Focused browser-boundary checks (synthetic only, including a real Chromium page
through a local signing proxy):

```powershell
.venv\Scripts\python.exe -B -m pytest CODE/tests/test_passport_browser.py -q -rs -p no:cacheprovider --tb=short
```

No production proxy, remote identity provider or real candidate document is
configured by this repository.

## Verification

Use a fresh runtime folder for synthetic testing. The commands below exercise
the shared contracts and manual destination verification from a source checkout.

```powershell
$env:GCE_NEXT_RUNTIME_ROOT = Join-Path (Get-Location) 'work/synthetic-runtime'
.venv/Scripts/python.exe -m pytest tests/test_m0_contracts.py CODE/tests/test_manual_destination_verification.py -q
```
