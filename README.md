# Global Career Engine Next

Global Career Engine Next is a local-first job search and application workbench. It brings job discovery, résumé tailoring, and application review into one workspace so you can see which evidence a draft uses and which decisions still need your approval.

## What it does

- **Discover and review jobs.** Search with configured providers or import a posting by URL. Review deduplicated results against saved search criteria.
- **Tailor and review a résumé.** Start from a registered DOCX résumé. Compare the draft with the source, preview the selected regional template, and review the exact PDF package before approval. Deterministic tailoring is available without a model key. Optional model-assisted rewrites use the résumé evidence and job description.
- **Verify application destinations.** Check supported postings against the observed employer form. The Application view can show destination and alignment blockers and, for supported public Greenhouse forms, display observed questions before application preparation.
- **Prepare supported applications.** The browser workflow can pause for missing answers or human review. Application preparation and final submission have separate approval and safety controls. Coverage varies by ATS and page layout.

## Run locally on Windows

Use Python 3.11+ and Node.js with npm. From the checkout root in PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements-m0.lock.txt
.venv\Scripts\python.exe -m pip install --no-deps -e .
npm.cmd --prefix CODE/browser ci --ignore-scripts --no-audit --no-fund
$env:PLAYWRIGHT_BROWSERS_PATH = Join-Path $env:LOCALAPPDATA 'global-career-engine-next\browser-binaries'
.venv\Scripts\python.exe -m playwright install chromium

$env:GCE_NEXT_ENABLE_DISCOVERY = '0'
$env:GCE_NEXT_AUTOPILOT_ENABLED = '0'
$env:GCE_NEXT_ENABLE_APPLICATION_PREP = '0'
$env:GCE_NEXT_ALLOW_LIVE_SUBMIT = '0'
.venv\Scripts\python.exe -B -m src.ui --host 127.0.0.1 --port 8001
```

Open [the local workspace](http://127.0.0.1:8001). Use synthetic data for the first run. For the worker, runtime configuration, and testing commands, see the [runbook](RUNBOOK.md).

## Configuration and data

Copy [.env.example](.env.example) into the runtime configuration directory as `.env`. On Windows the default path is `%LOCALAPPDATA%\global-career-engine-next\config\.env`. Use `GCE_NEXT_*` settings. Keep provider credentials, profile details, résumés, portal credentials, browser state, and workflow databases in the private runtime directory.

The source checkout includes generic configuration and synthetic fixtures. See the [deployment gates](docs/LOCAL_DEVELOPMENT_AND_DEPLOYMENT_GATES.md) for local and remote deployment limits.

## Repository layout

| Path | Contents |
| --- | --- |
| `CODE/src/` | Python workflows, discovery providers, résumé tooling, and persistence |
| `CODE/browser/` | Playwright tooling and document processing |
| `UI/` | Local browser workspace |
| `config/` | Shared policies, country settings, and templates |
| `shared/` | Versioned contracts and schemas |
| `CODE/tests/`, `tests/` | Synthetic test cases and fixtures |
| `docs/` | Runbooks, system constraints, and feature proposals |

The HTTPS browser egress tests generate a short-lived test certificate. Put OpenSSL on PATH or set `GCE_NEXT_TEST_OPENSSL` to the executable.
