"""Zero-Telegram UI server and Legora-style grid/drawer API (Phase 9).

Provenance: refactored from ``layoff-pilot/src/layoff_pilot/ui_server.py`` onto
the destination's durable services. The legacy JSON approval store, country
kanban, action-planner, legacy readers, and ``compute_ats_score`` paths are
deliberately omitted (no JSON approval authority, no board layouts, no fake
scores). Later-phase capabilities return explicit ``unavailable`` responses.

Guarantees:
- the server stamps :class:`~workflow.domain.ExecutionMode.UI`; a request body can
  never set or change the execution mode;
- automatic Telegram notifications are an explicit preference independent of
  workflow origin; delivery is separately subject to channel/workflow access;
- approvals are resolved through :class:`~workflow.approval_service.ApprovalService`
  with the displayed ``request_revision``; a resolution only *queues* the resume
  command (it never executes the workflow inline).

An injected context is required for live workflow starts (tests inject a
service factory). The default factory builds the real shared graph; starting a
workflow that lacks a JD will attempt extraction, so an operator must configure
a URL/fetcher. No network occurs at import time.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import tempfile
import threading
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

import src.workflow.application_control as application_control
import src.workflow.autopilot as autopilot
import src.workflow.daily_use as daily_use
import src.workflow.discovery_settings as discovery_settings
import src.workflow.passport_web as passport_web
import src.workflow.ui_data as ui_data
from src.db.workflow_store import WorkflowStore
from src.etl.discovery.catalogs import jobspy_boards, jobspy_countries
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import ApprovalContext, ApprovalRequest, ApprovalType, ExecutionMode, InitiatorSource, TargetCountry, WorkflowInitiator, new_id
from src.workflow.human_interaction import HumanInteractionRouter, telegram_notifications_enabled
from src.workflow.service import WorkflowService
from src.workflow.visualizer import graph_metadata

from src.paths import UI_ROOT, PROJECT_ROOT, DATA_ROOT
BASE_RESUME_ROOT = DATA_ROOT / "base_resumes"
DEFAULT_JOB_REVISION_SUFFIX = "rev1"

#: Release-hardening caps: the server buffers uploads in memory, so bound them.
#: These are intentionally modest; the UI imports small CSV/Excel job lists and
#: single PDF/DOCX resumes.
MAX_REQUEST_BODY_BYTES = 20 * 1024 * 1024
MAX_IMPORT_FILE_BYTES = 10 * 1024 * 1024
MAX_RESUME_UPLOAD_BYTES = 15 * 1024 * 1024

#: Admin template editing is an explicit, fail-closed local capability. No key
#: means no writes, regardless of origin or request shape.
TEMPLATE_ADMIN_KEY_ENV = "GCE_NEXT_TEMPLATE_ADMIN_KEY"
TEMPLATE_ADMIN_HEADER = "X-GCE-Template-Admin-Key"
MAX_TEMPLATE_BYTES = 64 * 1024

#: Stage-3 discovery import: fallback batch cap (real cap comes from
#: ``discovery.batch_import_cap`` in data/settings.json) and the canonical
#: extraction-failure reason shared by the manual-URL and import paths.
DEFAULT_BATCH_IMPORT_CAP = 10
USABLE_JD_ERROR = "Unable to extract a usable job description from this URL."


class BadRequest(Exception):
    """A malformed client request (mapped to HTTP 400)."""


class RequestTooLarge(Exception):
    """A client request exceeding the server's body caps (mapped to HTTP 413)."""


def _parse_header(line: str) -> tuple[str, dict[str, str]]:
    """Parse a Content-Type-style header into ``(main_value, params)``.

    Local, minimal replacement for ``cgi.parse_header`` (removed in Python
    3.13). Semantics preserved: the main value is stripped and lowercased,
    parameters are ``key=value`` pairs split on ``;``, values may be quoted,
    and parameter keys keep their original case.
    """
    parts = line.split(";")
    key = parts[0].strip().lower()
    params: dict[str, str] = {}
    for part in parts[1:]:
        part = part.strip()
        if not part:
            continue
        name, sep, value = part.partition("=")
        if not sep:
            continue
        params[name] = value.strip().strip('"')  # unquote
    return key, params

_ACTION_ALIASES = {"approve": "APPROVE", "reject": "REJECT", "hold": "HOLD", "edit": "EDIT", "regenerate": "REGENERATE", "skip": "SKIP", "cancel": "CANCEL"}


@dataclass
class UIWorkflowContext:
    store: Any
    approval_service: Any
    router: Any
    service_factory: Callable[[Any], Any]
    job_lookup: Callable[[str], Any] | None = None
    worker_factory: Callable[[Any], Any] | None = None
    application_executor: Any = None
    passport_auth: Any = None
    passport_staging_root: Path | None = None


_CONTEXT: UIWorkflowContext | None = None
#: Request headers are carried out-of-band so route_get/route_post keep their
#: original two-argument contract (fixture servers wrap those functions).
_HEADERS_CONTEXT = threading.local()


def _request_headers(fallback: Any = None) -> Any:
    if fallback is not None:
        return fallback
    return getattr(_HEADERS_CONTEXT, "headers", None)


def set_ui_workflow_context(context: UIWorkflowContext | None) -> None:
    """Inject a workflow context (tests) or reset it (``None``)."""
    global _CONTEXT
    _CONTEXT = context


def get_ui_workflow_context() -> UIWorkflowContext:
    global _CONTEXT
    if _CONTEXT is None:
        _CONTEXT = build_ui_workflow_context()
    return _CONTEXT


def _default_service_factory(store: Any, approval_service: Any, fetcher: Any = None) -> Callable[[Any], Any]:
    """W9 (H2): thin adapter — the single factory lives in workflow.bootstrap."""
    from src.workflow.bootstrap import default_service_factory

    return default_service_factory(store, approval_service, fetcher)


def build_ui_workflow_context(
    *,
    store: Any | None = None,
    approval_service: Any | None = None,
    router: Any | None = None,
    service_factory: Callable[[Any], Any] | None = None,
    job_lookup: Callable[[str], Any] | None = None,
    worker_factory: Callable[[Any], Any] | None = None,
    application_executor: Any = None,
    passport_auth: Any = None,
    passport_staging_root: Path | None = None,
    fetcher: Any = None,
) -> UIWorkflowContext:
    store = store if store is not None else WorkflowStore()
    approval_service = approval_service if approval_service is not None else ApprovalService(store)
    # Automatic notification is optional and independent of UI origin.
    router = router if router is not None else HumanInteractionRouter(store, telegram_enabled=telegram_notifications_enabled())
    service_factory = service_factory if service_factory is not None else _default_service_factory(store, approval_service, fetcher)
    job_lookup = job_lookup if job_lookup is not None else _store_job_lookup(store)
    return UIWorkflowContext(
        store=store,
        approval_service=approval_service,
        router=router,
        service_factory=service_factory,
        job_lookup=job_lookup,
        worker_factory=worker_factory,
        application_executor=application_executor,
        passport_auth=passport_auth if passport_auth is not None else passport_web.PassportAuth.from_environment(),
        passport_staging_root=passport_staging_root,
    )


# ---------------------------------------------------------------------------
# Responses
# ---------------------------------------------------------------------------


def _json_response(payload: dict, status: int = 200) -> tuple[int, str, bytes]:
    return status, "application/json; charset=utf-8", json.dumps(payload, indent=2).encode("utf-8")


def _text_response(text: str, status: int = 200, content_type: str = "text/plain; charset=utf-8") -> tuple[int, str, bytes]:
    return status, content_type, text.encode("utf-8")


def _parse_action(value: Any) -> str | None:
    key = str(value or "").strip().lower()
    if key in _ACTION_ALIASES:
        return _ACTION_ALIASES[key]
    upper = key.upper()
    return upper if upper in set(_ACTION_ALIASES.values()) else None


# ---------------------------------------------------------------------------
# Server-owned résumé render spec and template administration
# ---------------------------------------------------------------------------


def _header_value(headers: Any, name: str) -> str:
    if headers is None:
        return ""
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name, "")
        if value:
            return str(value)
    for key, value in getattr(headers, "items", lambda: [])():
        if str(key).casefold() == name.casefold():
            return str(value or "")
    return ""


def _template_admin_authorized(headers: Any) -> bool:
    """Fail closed: a configured 32+ byte key and an exact constant-time match."""
    key = os.environ.get(TEMPLATE_ADMIN_KEY_ENV, "").strip()
    presented = _header_value(_request_headers(headers), TEMPLATE_ADMIN_HEADER).strip()
    return len(key) >= 32 and bool(presented) and hmac.compare_digest(presented, key)


def _template_catalog() -> dict[str, Any]:
    from src.ingestion.country_templates import load_country_templates
    from src.workflow.artifacts import ALLOWED_FONT_FAMILIES, FONT_POINT_BOUNDS, _raw_template_config

    raw = _raw_template_config().get("templates") or {}
    rows = []
    for region, template in sorted(load_country_templates().items()):
        entry = raw.get(region) if isinstance(raw, dict) else {}
        entry = entry if isinstance(entry, dict) else {}
        rows.append({
            "region": region, "locale": template.locale,
            "template_version": template.template_version,
            "template_revision": str(entry.get("template_revision") or ""),
            "template_ref": template.template_ref,
            "page_size": template.page_size, "margins": template.margins,
        })
    return {
        "ok": True, "templates": rows,
        "font_families": sorted(ALLOWED_FONT_FAMILIES),
        "font_bounds": FONT_POINT_BOUNDS,
        "admin_configured": len(os.environ.get(TEMPLATE_ADMIN_KEY_ENV, "").strip()) >= 32,
    }


def _render_spec_payload(store: Any, workflow_id: str) -> tuple[int, str, bytes]:
    from src.workflow.artifacts import render_spec_digest, render_spec_from_draft
    from src.workflow.domain import workflow_region

    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return _json_response({"ok": False, "error": "no workflow state for this id"}, 404)
    draft = store.latest_resume_draft(workflow_id) or {}
    spec = render_spec_from_draft(draft)
    return _json_response({
        "ok": True, "workflow_id": workflow_id,
        "render_spec": spec, "render_spec_digest": render_spec_digest(spec),
        "workflow_region": workflow_region(workflow),
        "destination_country": str(getattr(workflow, "destination_country_code", "") or ""),
        "preview_url": f"/api/workflows/{workflow_id}/resume-preview.pdf",
    })


def _save_render_spec(workflow_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    """Validate and persist owner typography without changing facts or authority."""
    from src.workflow.artifacts import (RenderSpecError, normalize_fonts, render_spec_digest,
                                        render_spec_from_draft)
    from src.workflow.domain import workflow_region

    context = get_ui_workflow_context()
    store = context.store
    state = store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    if workflow is None:
        return _json_response({"ok": False, "error": "no workflow state for this id"}, 404)
    draft = store.latest_resume_draft(workflow_id) or {}
    if not draft:
        return _json_response({"ok": False, "error": "no resume draft for this workflow"}, 404)
    region = str(body.get("region") or draft.get("country") or "").strip().upper()
    if region != workflow_region(workflow):
        return _json_response({
            "ok": False,
            "error": "The template region is independent of the destination country; start a workflow with the requested region.",
        }, 409)
    try:
        fonts = normalize_fonts(body["fonts"] if "fonts" in body else draft.get("fonts") or {})
    except RenderSpecError as exc:
        return _json_response({"ok": False, "error": str(exc)}, 400)
    if fonts == (draft.get("fonts") or {}):
        spec = render_spec_from_draft(draft)
        return _json_response({"ok": True, "changed": False, "render_spec": spec,
                               "render_spec_digest": render_spec_digest(spec)})
    draft["fonts"] = fonts
    store.save_resume_draft(workflow_id=workflow_id, draft=draft)
    spec = render_spec_from_draft(draft)
    return _json_response({
        "ok": True, "changed": True, "render_spec": spec,
        "render_spec_digest": render_spec_digest(spec), "approval_invalidated": True,
        "preview_url": f"/api/workflows/{workflow_id}/resume-preview.pdf",
    })


def _template_sample_payload(region: str, workflow_id: str = "") -> tuple[int, str, bytes]:
    """Render a template preview.

    With a workflow_id the preview uses that workflow's real draft and pinned
    base résumé; without one it is a clearly synthetic pre-upload sample.
    """
    from src.ingestion.country_templates import MissingCountryTemplateError, get_country_template
    from src.workflow.artifacts import (MaterialFormatError, RenderSpecError, _canonical_resume_html,
                                        _canonical_template, _selected_domain, render_template_sample,
                                        validate_template_html)

    if workflow_id:
        store = get_ui_workflow_context().store
        state = store.load_graph_state(workflow_id) or {}
        workflow = state.get("workflow")
        draft = store.latest_resume_draft(workflow_id) or {}
        if workflow is None or not draft:
            return _json_response({"ok": False, "error": "no current workflow draft for this template preview"}, 404)
        try:
            template = _canonical_template(draft)
            if template is None:
                template = get_country_template(draft.get("country") or region)
            from src.workflow.domain import resume_country_code
            from src.workflow.intake_profiles import workflow_base

            country = resume_country_code(workflow)
            domain = (draft.get("domain") or "").strip() or _selected_domain(workflow)
            binding = getattr(workflow, "intake_profile_binding", {}) or {}
            base_path = workflow_base(workflow, country, domain)
            if base_path is None or not Path(base_path).is_file():
                error = "the pinned base résumé is unavailable" if binding else "the base résumé is unavailable"
                return _json_response({"ok": False, "error": error}, 409)
            html = _canonical_resume_html(Path(base_path), draft, template)
        except (MissingCountryTemplateError, MaterialFormatError, OSError, ValueError) as exc:
            return _json_response({"ok": False, "error": str(exc)}, 409)
        return _json_response({"ok": True, "region": template.region, "html": html, "actual": True,
                               "base_profile_id": binding.get("profile_id", ""), "base_filename": Path(base_path).name})

    try:
        template = get_country_template(region)
        shell = template.require_template_file().read_text(encoding="utf-8")
        sample = render_template_sample(validate_template_html(shell), region=template.region)
    except (MissingCountryTemplateError, OSError, RenderSpecError) as exc:
        return _json_response({"ok": False, "error": str(exc)}, 409)
    return _json_response({"ok": True, "region": template.region, "html": sample, "actual": False})


def _preview_template_payload(region: str, html: Any) -> tuple[int, str, bytes]:
    from src.ingestion.country_templates import MissingCountryTemplateError, get_country_template
    from src.workflow.artifacts import RenderSpecError, render_template_sample, validate_template_html

    try:
        template = get_country_template(region)
        shell = validate_template_html(html)
        sample = render_template_sample(shell, region=template.region)
    except (MissingCountryTemplateError, RenderSpecError) as exc:
        return _json_response({"ok": False, "error": str(exc)}, 400)
    return _json_response({"ok": True, "region": template.region, "html": sample, "published": False})


def _set_template_pointer(region: str, ref: str, revision: str) -> None:
    """Update only the published pointer for one region, atomically."""
    import yaml

    path = PROJECT_ROOT / "config" / "country_templates.yaml"
    lines = path.read_text(encoding="utf-8").splitlines()
    starts = [index for index, line in enumerate(lines) if line.strip() == f"{region}:" and line.startswith("  ")]
    if len(starts) != 1:
        raise ValueError("template region could not be located uniquely")
    start = starts[0]
    end = next((index for index in range(start + 1, len(lines))
                if lines[index].startswith("  ") and lines[index].strip() and not lines[index].startswith("   ")), len(lines))
    block = lines[start:end]
    ref_rows = [index for index, line in enumerate(block) if line.strip().startswith("template_ref:")]
    if len(ref_rows) != 1:
        raise ValueError("template_ref could not be located uniquely")
    block[ref_rows[0]] = f"    template_ref: {ref}"
    revision_rows = [index for index, line in enumerate(block) if line.strip().startswith("template_revision:")]
    if revision_rows:
        block[revision_rows[0]] = f"    template_revision: {revision}"
    else:
        block.insert(ref_rows[0] + 1, f"    template_revision: {revision}")
    updated = lines[:start] + block + lines[end:]
    parsed = yaml.safe_load("\n".join(updated)) or {}
    entries = parsed.get("templates") or {}
    if not isinstance(entries, dict) or str(entries.get(region, {}).get("template_ref")) != ref \
            or str(entries.get(region, {}).get("template_revision")) != revision:
        raise ValueError("the updated template configuration did not validate")
    handle = tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n",
                                         dir=str(path.parent), prefix=".country-templates-", delete=False)
    try:
        handle.write("\n".join(updated) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        os.replace(handle.name, path)
    except Exception:
        handle.close()
        Path(handle.name).unlink(missing_ok=True)
        raise


def _publish_template(region: str, html: Any, headers: Any) -> tuple[int, str, bytes]:
    from src.ingestion.country_templates import MissingCountryTemplateError, get_country_template
    from src.workflow.artifacts import RenderSpecError, validate_template_html

    if not _template_admin_authorized(headers):
        return _json_response({"ok": False, "error": "template admin authorization required"}, 403)
    try:
        template = get_country_template(region)
    except MissingCountryTemplateError as exc:
        return _json_response({"ok": False, "error": str(exc)}, 400)
    try:
        shell = validate_template_html(html)
    except RenderSpecError as exc:
        return _json_response({"ok": False, "error": str(exc)}, 400)
    revision = hashlib.sha256(shell.encode("utf-8")).hexdigest()[:16]
    relative = f"config/templates/cv-template-{template.region.lower()}.{revision}.html"
    destination = PROJECT_ROOT / relative
    try:
        descriptor = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(shell)
    except FileExistsError:
        if destination.read_text(encoding="utf-8") != shell:
            return _json_response({"ok": False, "error": "immutable revision collision"}, 409)
    try:
        _set_template_pointer(template.region, relative, revision)
    except (OSError, ValueError) as exc:
        return _json_response({"ok": False, "error": f"template publication failed: {exc}"}, 409)
    return _json_response({"ok": True, "region": template.region, "template_revision": revision,
                           "template_ref": relative, "published_bytes": len(shell.encode("utf-8"))})


def _target_country(body: dict[str, Any]) -> TargetCountry:
    from src.workflow.intake_coordinator import destination
    return TargetCountry(destination(body, for_start=True, legacy_default=body.get('intake_contract')!='s3')['region'])


def _destination_country(body: dict[str, Any]) -> str:
    from src.workflow.intake_coordinator import destination
    return destination(body, legacy_default=body.get('intake_contract')!='s3')['country']


def _job_url(body: dict[str, Any]) -> str:
    return str(body.get("job_url") or body.get("url") or "").strip()


def _job_lookup_from_store(store: Any, job_id: str, *, rows: Any = None) -> dict[str, Any] | None:
    if not job_id:
        return None
    source_rows = getattr(store, "list_jobs", lambda: [])() if rows is None else rows
    for row in source_rows:
        if str(row.get("job_id") or "") == str(job_id):
            try:
                payload = json.loads(row.get("payload_json") or "{}")
            except (TypeError, ValueError):
                payload = {}
            payload.setdefault("company", row.get("company") or "")
            payload.setdefault("title", row.get("title") or "")
            payload.setdefault("url", row.get("url") or "")
            payload.setdefault("id", job_id)
            return payload
    return None


def _store_job_lookup(store: Any) -> Any:
    """Live single-record lookup with a fresh, request-local batch read option."""
    def lookup(job_id: str) -> dict[str, Any] | None:
        return _job_lookup_from_store(store, job_id)

    def read_snapshot() -> Any:
        rows = {str(row.get("job_id") or ""): row for row in getattr(store, "list_jobs", lambda: [])()}
        def snapshot_lookup(job_id: str) -> dict[str, Any] | None:
            row = rows.get(str(job_id))
            return _job_lookup_from_store(store, job_id, rows=[row] if row is not None else [])
        return snapshot_lookup

    setattr(lookup, "_ui_read_snapshot", read_snapshot)
    return lookup


def _prepare_manual_url(context: UIWorkflowContext, body: dict[str, Any]) -> dict[str, Any]:
    from src.agents.ats_flow.lever import LEVER_HOST, lever_route
    from src.etl.url_import import UrlImporter
    from src.etl.jd_extraction import default_browser_fetcher
    from src.etl.intake import canonicalize_url
    from src.workflow.intake_coordinator import destination
    url=_job_url(body)
    if not url:raise ValueError('job_url is required')

    extraction_url = url
    route = lever_route(url)
    if route is not None and route[2] == 'apply':
        board, posting, _ = route
        extraction_url = f'https://{LEVER_HOST}/{board}/{posting}'
    analysis=UrlImporter(browser_fetcher=default_browser_fetcher).analyze(extraction_url)
    if analysis.extraction_status not in {'SUCCESS','PARTIAL'} or not analysis.jd_text.strip():raise ValueError('Unable to extract a usable job description from this URL.')
    scope=destination(body,for_start=True,legacy_default=body.get('intake_contract')!='s3')
    job=analysis.as_job();job.update(country=scope['country'],destination_country_code=scope['country'],target_country=scope['region'])
    from src.etl.url_trust import classify_trusted_ats_host
    if classify_trusted_ats_host(url):
        job["destination_status"] = "unverified"
    if extraction_url != url:
        # Keep the operator's application URL as the intake destination.
        job.update(url=url, original_url=url, resolved_url=url, apply_url=url,
                   canonical_url=canonicalize_url(url), extraction_resolved_url=analysis.resolved_url or extraction_url)
    for key in ('company','title'):
        if body.get(key):job[key]=str(body[key])
    return job


def _persist_manual(context,job,source):
    from src.etl.intake import ingest_jobs_durable,job_identity
    ingest_jobs_durable([job],store=context.store,source=source,cursor=str(job.get('url') or ''))
    row=context.store.get_job(job_identity(job))
    if row is None:raise ValueError('Imported job could not be matched; workflow was not started.')
    return str(row['job_id']),f"{row['job_id']}:{row['current_revision']}"


def _ingest_manual_url(context: UIWorkflowContext, body: dict[str, Any]) -> tuple[dict[str, Any],str,str]:
    job=_prepare_manual_url(context,body);jid,rid=_persist_manual(context,job,'ui_manual_url');return job,jid,rid


def _manual_jd_requested(body: dict[str, Any]) -> bool:
    return bool(str(body.get("job_description") or "").strip())


def _manual_synthetic_url(company: str, title: str) -> str:
    from src.etl.intake import canonicalize_url
    import re as _re

    slug = _re.sub(r"[^a-z0-9]+", "-", f"{company} {title}".lower()).strip("-") or "job"
    return canonicalize_url(f"https://manual.local/{slug[:120]}") or f"https://manual.local/{slug[:120]}"


def _manual_jd_artifact_path(workflow_id: str) -> Path:
    from src.workflow.artifacts import ARTIFACT_ROOT

    return ARTIFACT_ROOT / f"{workflow_id}_jd.md"


def _save_manual_jd_artifact(workflow_id: str, text: str) -> str:
    path = _manual_jd_artifact_path(workflow_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(text or ""), encoding="utf-8")
    return f"/api/artifacts/{path.name}"


def _build_manual_jd_result(body: dict[str, Any], *, url: str) -> Any:
    """Build a SUCCESS JD extraction directly from pasted text (no URL fetch)."""
    from src.workflow.domain import (
        JDExtractionContent,
        JDExtractionMethod,
        JDExtractionResult,
        JDExtractionSource,
        JDExtractionStatus,
    )

    return JDExtractionResult(
        status=JDExtractionStatus.SUCCESS,
        source=JDExtractionSource(original_url=url, resolved_url=url, ats="manual"),
        content=JDExtractionContent(
            title=str(body.get("title") or "").strip(),
            company=str(body.get("company") or "").strip(),
            location=str(body.get("location") or "").strip(),
            plain_text=str(body.get("job_description") or "").strip(),
        ),
        confidence=1.0,
        method=JDExtractionMethod.MANUAL,
    )


def _prepare_manual_jd(body):
    from src.workflow.intake_coordinator import destination
    scope=destination(body,for_start=True,legacy_default=body.get('intake_contract')!='s3')
    company=str(body.get('company') or '').strip() or 'Unknown company';title=str(body.get('title') or '').strip() or 'Manual JD'
    return {'company':company,'title':title,'url':_manual_synthetic_url(company,title),'location':str(body.get('location') or ''),'country':scope['country'],'destination_country_code':scope['country'],'target_country':scope['region'],'job_description':str(body.get('job_description') or ''),'posting_reference':str(body.get('posting_reference') or ''),'source':'ui_manual_jd','source_kind':'manual_jd'}


def _ingest_manual_jd(context: UIWorkflowContext, body: dict[str, Any]) -> tuple[str,str,str]:
    job=_prepare_manual_jd(body);jid,rid=_persist_manual(context,job,'ui_manual_jd');return job['url'],jid,rid


def _file_intake(action,body):
    from src.workflow import file_intake
    from src.workflow.intake_coordinator import IntakeConflict
    try:return _json_response(getattr(file_intake,action)(get_ui_workflow_context().store,body))
    except IntakeConflict as exc:return _json_response({'ok':False,'error':str(exc),'error_code':exc.code},exc.status)


def _import_file(body):
    # Legacy one-call source-only import, with additive durable receipts.
    from src.workflow import file_intake
    from src.workflow.intake_coordinator import IntakeConflict
    file=body.get('file') or {}
    if len(file.get('content') or b'')>MAX_IMPORT_FILE_BYTES:return _json_response({'ok':False,'error':'file exceeds the 10 MB import limit'},413)
    try:
        store=get_ui_workflow_context().store
        if body.get('operation_key'):
            with store._read() as conn:
                previous=conn.execute('SELECT * FROM import_receipts WHERE owner=? AND operation_key=?',('local',str(body['operation_key']))).fetchone()
            if previous:
                import hashlib
                if previous['file_hash']!=hashlib.sha256(file.get('content') or b'').hexdigest() or json.loads(previous['criteria_json'])!=file_intake.criteria(body):
                    raise IntakeConflict('operation_conflict','This operation key belongs to different file contents/defaults.')
                return _json_response(file_intake.confirm(store,{**body,'preview_token':previous['token'],'file_hash':previous['file_hash']}))
        preview=file_intake.preview(store,body)
        return _json_response(file_intake.confirm(store,{**body,'preview_token':preview['preview_token'],'file_hash':preview['file_hash']}))
    except IntakeConflict as exc:return _json_response({'ok':False,'error':str(exc),'error_code':exc.code},exc.status)


def _export_workflows_csv() -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    from src.workflow.csv_export import workflows_csv

    body = workflows_csv(context.store, context.approval_service, job_lookup=context.job_lookup)
    return 200, "text/csv; charset=utf-8", body


def _export_resumes_csv() -> tuple[int, str, bytes]:
    from src.workflow.csv_export import resumes_csv

    body = resumes_csv(_resume_rows())
    return 200, "text/csv; charset=utf-8", body


def _workflow_rows_payload(context: UIWorkflowContext, *, sort: str = "updated_at", direction: str = "desc", page: int = 1, page_size: int = 200, complete: bool = False) -> dict[str, Any]:
    # W7 (A.1.1): the grid sort params are forwarded — the server is the single
    # sort authority and the UI headers mirror it via aria-sort.
    grid = ui_data.grid_rows(
        context.store,
        context.approval_service,
        job_lookup=context.job_lookup,
        sort=sort,
        direction=direction,
        page=page,
        page_size=page_size,
        unpaginated=complete, include_counts=complete,
    )
    workflows = [
        {
            "workflow_id": row.get("id", ""),
            "id": row.get("id", ""),
            "job_id": row.get("job_id", ""),
            "company": row.get("company", ""),
            "role": row.get("role", ""),
            "country": row.get("country", ""),
            "region": row.get("region", ""),
            "destination_country_code": row.get("destination_country_code", ""),
            "target_country": row.get("target_country", ""),
            "domain": row.get("domain", ""),
            "selected_profile_domain": row.get("selected_profile_domain", ""),
            "status": row.get("status", ""),
            "status_detail": row.get("status_detail", ""),
            "manual_tracking": row.get("manual_tracking", ""),
            "verified_external": row.get("verified_external", False),
            "alignment": row.get("alignment"),
            "alignment_score": row.get("alignment"),
            "go_apply_available": row.get("go_apply_available", False),
            "application_blockers": row.get("application_blockers", []),
            "base_resume": row.get("base_resume", ""),
            "base_resume_profile_id": row.get("base_resume", ""),
            "source_url": row.get("source_url", ""),
            "source": row.get("source", "operator"),
            "pending_approval_count": row.get("pending_approval_count", 0),
            "updated_at": row.get("updated_at", ""),
            "is_job": row.get("is_job", False),
            "record_type": "source_job" if row.get("is_job") else "workflow",
            "linked_workflow_id": None if row.get("is_job") else row.get("id"),
        }
        for row in grid.get("rows", [])
    ]
    return {"ok": True, "workflows": workflows, "rows": workflows, "total": grid.get("total", len(workflows)), "page": grid.get("page", page), "page_size": grid.get("page_size", page_size), **({"counts": grid["counts"], "complete": True} if complete else {})}


def _resume_rows() -> list[dict[str, Any]]:
    from src.ingestion.registry import BaseResumeRegistry

    registry = BaseResumeRegistry(BASE_RESUME_ROOT)
    rows = []
    for item in registry.list_versions():
        rows.append(
            {
                "profile_id": item.profile_id,
                "country": item.key.country_code,
                "domain": item.key.domain_id.value,
                "version": item.version,
                "filename": item.filename,
                "created_at": item.created_at,
                "parser_version": item.parser_version,
                "evidence_version": item.evidence_version,
                "document_digest": item.document_digest,
            }
        )
    return rows


def _domain_id(value: str) -> str:
    key = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if key in {"dataengineer", "data_engineer", "data_engineering", "data"}:
        return "data_engineering"
    if key in {"dataanalyst", "data_analyst", "analytics", "analyst"}:
        return "analytics"
    return key


def _upload_resume(body: dict[str, Any]) -> tuple[int, str, bytes]:
    file_info = body.get("file") if isinstance(body, dict) else None
    if not isinstance(file_info, dict) or not file_info.get("content"):
        return _json_response({"ok": False, "error": "file is required"}, 400)
    if len(file_info["content"]) > MAX_RESUME_UPLOAD_BYTES:
        return _json_response({"ok": False, "error": f"file exceeds the {MAX_RESUME_UPLOAD_BYTES // (1024 * 1024)} MB resume limit"}, 413)
    filename = Path(str(file_info.get("filename") or "resume")).name
    suffix = Path(filename).suffix.lower()
    if suffix not in {".pdf", ".docx"}:
        return _json_response({"ok": False, "error": "file must be PDF or DOCX"}, 400)
    country = str(body.get("target_country") or "").strip().upper()
    if country == "UK":
        country = "GB"
    domain = _domain_id(str(body.get("target_domain") or "").strip())
    if not country or not domain:
        return _json_response({"ok": False, "error": "target_country and target_domain are required"}, 400)

    BASE_RESUME_ROOT.mkdir(parents=True, exist_ok=True)
    safe_stem = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in Path(filename).stem).strip("_") or "resume"
    target = BASE_RESUME_ROOT / f"{country}_{domain}_{os.urandom(4).hex()}_{safe_stem}{suffix}"
    target.write_bytes(file_info["content"])
    print(f"[ui_server] saved base resume upload path={target}")

    parser_version = "document-bridge/v1"
    parse_warning = ""
    try:
        from src.ingestion.document_bridge import DocumentBridge

        parsed = DocumentBridge().parse(target, request_id=f"ui-upload:{target.name}")
        parser_version = getattr(parsed, "parser_version", parser_version) or parser_version
        print(f"[ui_server] document bridge parsed filename={filename} parser_version={parser_version}")
    except Exception as exc:  # noqa: BLE001 - still register the immutable base document bytes
        parse_warning = str(exc)
        print(f"[ui_server] document bridge parse failed filename={filename}: {exc}")

    from src.ingestion.registry import BaseResumeRegistry
    from src.workflow.domain import utc_now

    registered = BaseResumeRegistry(BASE_RESUME_ROOT).register(
        target,
        country_code=country,
        domain_id=domain,
        parser_version=parser_version,
        evidence_version="evidence/v1",
        created_at=utc_now(),
        filename=target.name,
    )
    payload = {"profile_id": registered.profile_id, "status": "registered"}
    if parse_warning:
        payload["parse_warning"] = parse_warning
    return _json_response(payload)


# ---------------------------------------------------------------------------
# Workflow handlers
# ---------------------------------------------------------------------------


def _start_workflow(body: dict[str, Any]) -> tuple[int, str, bytes]:
    from src.workflow.intake_coordinator import (destination,lookup_job,reserve_case,complete_inline,IntakeConflict)
    context=get_ui_workflow_context()
    try:
        job_id=str(body.get('job_id') or '').strip()
        job=None;external_job=None
        if job_id:
            try:job=lookup_job(context.store,job_id)
            except IntakeConflict:
                # Compatibility: server-injected job repositories are trusted, client IDs alone are not.
                external_job=context.job_lookup(job_id) if context.job_lookup and body.get('intake_contract')!='s3' else None
                if not isinstance(external_job,dict) or not external_job.get('company') or not external_job.get('title'):raise
                job={**external_job,'job_id':job_id,'job_revision_id':str(body.get('job_revision_id') or job_id+':1')}
        scope=destination(body,job,for_start=True,legacy_default=body.get('intake_contract')!='s3')
        options={**body,'destination_country_code':scope['country'],'target_country':scope['region']}
        prepared=None
        if not job_id:
            if _manual_jd_requested(body):prepared=_prepare_manual_jd(options)
            elif _job_url(body):prepared=_prepare_manual_url(context,options)
            else:return _json_response({'ok':False,'error':'A job URL, pasted JD or existing source job is required.'},400)
        from src.workflow.intake_coordinator import digest,normalize_source
        from src.etl import intake
        options['_request_hash']=digest(body)
        mode='queued' if body.get('start_mode')=='queued' else 'inline'
        with context.store.transaction() as conn:
            operation_key=str(body.get('operation_key') or '')
            if operation_key:
                prior=conn.execute('SELECT request_hash FROM intake_operations WHERE owner=? AND operation_key=?',('local',operation_key)).fetchone()
                if prior and prior['request_hash']!=options['_request_hash']:
                    raise IntakeConflict('operation_conflict','This operation key belongs to different intake contents/options.')
            if external_job is not None:
                materialized=normalize_source({**external_job,'country':scope['country'],'target_country':scope['region'],'raw_source':dict(external_job)},source='legacy_job_repository')
                context.store._upsert_job(conn,materialized,stored_job_id=job_id)
                job={**materialized,'job_id':job_id,'job_revision_id':job['job_revision_id']}
            if prepared is not None:
                context.store.ingest_jobs_atomic([prepared],source=str(prepared.get('source') or 'ui_manual_url'),connection=conn)
                identity=intake.job_identity(normalize_source(prepared,source='ui'))
                row=context.store.find_intake_job(conn, identity)
                if row is None:raise ValueError('Source record is unavailable; no workflow was started.')
                job={**json.loads(row['payload_json']),'job_id':row['job_id'],'job_revision_id':f"{row['job_id']}:{row['current_revision']}"}
            wf,result,created=reserve_case(context.store,job,options,mode=mode,connection=conn)
        if not created:
            payload=ui_data.workflow_status_payload(context.store,context.approval_service,wf.workflow_id)
            return _json_response({**payload,**result})
        if mode=='queued':return _json_response(result,202)
        if _manual_jd_requested(body):
            artifact=_save_manual_jd_artifact(wf.workflow_id,str(job.get('job_description') or ''))
            wf.jd=_build_manual_jd_result({**job,'job_description':job.get('job_description','')},url=artifact)
        service=context.service_factory({**job,'target_country':scope['region'],'destination_country_code':scope['country'],'intake_profile_binding':wf.intake_profile_binding})
        try:
            state=service.start(execution_mode=wf.execution_mode,target_country=wf.target_country,initiator=wf.initiator,workflow_id=wf.workflow_id,application_case_id=wf.application_case_id,job_id=wf.job_id,job_revision_id=wf.job_revision_id,destination_country_code=wf.destination_country_code,jd=wf.jd,**({'intake_profile_binding':wf.intake_profile_binding} if wf.intake_profile_binding else {}))
        except Exception:
            complete_inline(context.store,result,error='Workflow start failed; inspect the existing case before retrying.')
            raise
        complete_inline(context.store,result)
        payload=ui_data.workflow_status_payload(context.store,context.approval_service,wf.workflow_id)
        return _json_response({**payload,**result,'status':'started' if _job_url(body) else payload.get('status','started'),'workflow_status':payload.get('status',''),'next_action':'open_workflow'})
    except IntakeConflict as exc:
        return _json_response({'ok':False,'error':str(exc),'error_code':exc.code,'conflicts':[exc.details] if exc.details else []},exc.status)
    except ValueError as exc:
        return _json_response({'ok':False,'error':str(exc)},400)


def _go_apply(workflow_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    """W11 (T6): the Go Apply trigger — enqueue the initiated PREPARE run.

    Durable and idempotent: the server-side dedupe key makes a double-click a
    no-op (returns the existing command). Nothing executes inside the click;
    the worker drains the queue.
    """
    context = get_ui_workflow_context()
    workflow_id = str(workflow_id or "").strip()
    state = context.store.load_graph_state(workflow_id) if workflow_id else None
    if not state:
        return _json_response({"ok": False, "error": f"workflow not found: {workflow_id}"}, 404)
    worker = _worker_for_ui(context)
    if worker is None or not hasattr(worker, "enqueue_go_apply"):
        return _json_response({"ok": False, "error": "no worker configured for Go Apply"}, 503)
    from src.workflow.application_destination import application_start_gate

    resume = bool(body.get("resume"))
    graph = getattr(getattr(worker, "service", None), "graph", None)
    gate = application_start_gate(context.store, state, job_lookup=context.job_lookup, resume=resume,
                                  min_alignment=getattr(graph, "min_jd_alignment", None))
    if not gate["go_apply_available"]:
        return _json_response({"ok": False, **gate, "error": ". ".join(gate["application_blockers"])}, 409)
    command = worker.enqueue_go_apply(workflow_id, resume=resume, proof_digest=gate["destination_proof_digest"])
    return _json_response({
        "ok": True,
        "workflow_id": workflow_id,
        "command_id": command.command_id,
        "dedupe_key": command.dedupe_key,
        "status": command.status,
        "resume": resume,
    })


# ---------------------------------------------------------------------------
# Discovery import / skip (plan doc 04 §3; stage 3)
# ---------------------------------------------------------------------------


def _run_url_import(url: str) -> Any:
    """Shared extraction boundary (manual-URL start + discovery import).

    Identical semantics to ``_ingest_manual_url``: the browser fallback stays
    in the chain for bot challenges; unusable extraction raises ``ValueError``
    with the canonical operator-facing reason.
    """
    from src.etl.jd_extraction import default_browser_fetcher
    from src.etl.url_import import UrlImporter
    from src.workflow.domain import JDExtractionStatus

    analysis = UrlImporter(browser_fetcher=default_browser_fetcher).analyze(url)
    if analysis.extraction_status not in {JDExtractionStatus.SUCCESS.value, JDExtractionStatus.PARTIAL.value} or not analysis.jd_text.strip():
        reason = next((w for w in analysis.warnings if w and w != "ok"), "")
        raise ValueError(reason or USABLE_JD_ERROR)
    return analysis


def _ingest_url_job(context: Any, analysis: Any, options: dict | None=None) -> dict[str, Any]:
    from src.workflow.intake_coordinator import destination,lookup_job
    scope=destination(options or {},for_start=True,legacy_default=False)
    job=analysis.as_job();job.update(source='discovery',country=scope['country'],destination_country_code=scope['country'],target_country=scope['region'])
    jid,rid=_persist_manual(context,job,'discovery')
    return {**lookup_job(context.store,jid),'job_revision_id':rid}


def _extract_candidates(job: dict[str, Any]) -> list[str]:
    """Q3.1 candidate order: canonical apply URL first, then the listing URLs.

    "Richest" listing = the one whose source name looks JD-bearing (grep/indeed
    style); when no signal exists the order is stable (store order).
    """
    candidates = [str(job.get("canonical_apply_url") or "").strip()]
    for listing in list(job.get("listing_urls") or []):
        url = str(listing or "").strip()
        if url and url not in candidates:
            candidates.append(url)
    return [c for c in candidates if c]


def _discovery_import_one(job: dict[str, Any], body: dict[str, Any], *, is_retry: bool = False) -> tuple[int, dict[str, Any]]:
    """HTTP-shaped import for one ledger row (W21: wrapper over the
    context-taking implementation used by the nightly autopilot scheduler)."""
    return _discovery_import_one_for(get_ui_workflow_context(), job, body, is_retry=is_retry)


def _discovery_import_one_for(context: Any, job: dict[str, Any], body: dict[str, Any], *, is_retry: bool = False) -> tuple[int, dict[str, Any]]:
    from src.etl.discovery.scopes import begin_import,finish_import
    try:
        attempt,created=begin_import(context.store,job,body)
    except ValueError as exc:
        return 409,{'ok':False,'error':str(exc)}
    if not created:
        saved=json.loads(attempt['result_json'])
        return int(saved.pop('http_status',202)),{**saved,'ok':saved.get('ok',True),'discovery_attempt_id':attempt['attempt_id'],'import_state':attempt['status'],'replayed':True,
            'historical_receipt':True,'current_eligibility_verified':False}
    try:
        status,payload=_discovery_import_execute_for(context,job,body,is_retry=is_retry)
    except Exception as exc:
        status,payload=500,{'ok':False,'error':f'{type(exc).__name__}: Discovery import failed; inspect isolated/server evidence.'}
    if status<400 and payload.get('ok') and payload.get('workflow_id'):
        context.store.mark_discovery_job_imported(job['canonical_apply_url'],payload['workflow_id'])
    return status,finish_import(context.store,attempt,status,payload)


def _require_current_discovery(conn, ledger_job, resolution):
    from src.db.store.opportunity_domain import pending_review
    from src.etl.discovery.resolution import validate_resolution
    from src.workflow.intake_coordinator import IntakeConflict
    latest = conn.execute("""
        SELECT evidence_json FROM discovery_sightings WHERE canonical_apply_url=?
        AND run_id LIKE 'destination:%' ORDER BY rowid DESC LIMIT 1
    """, (ledger_job['canonical_apply_url'],)).fetchone()
    if latest is None or json.loads(latest['evidence_json']).get('evidence_digest') != resolution.evidence_digest:
        raise IntakeConflict('destination_changed_review', 'The verified observation changed during import. Review it and retry.')
    try:
        validate_resolution(resolution)
    except ValueError as exc:
        raise IntakeConflict('destination_changed_review', 'The verified observation is no longer current.') from exc
    if pending_review(conn, ledger_job['opportunity_id']):
        raise IntakeConflict('opportunity_identity_review', 'Resolve the opportunity identity conflict before importing.')


def _check_discovery_reuse(conn, workflow, resolution):
    from src.etl.discovery.resolution import validate_resolution
    from src.etl.intake import canonicalize_url
    from src.workflow.intake_coordinator import IntakeConflict

    artifact = conn.execute("""
        SELECT metadata_json FROM artifact_manifest
        WHERE workflow_id=? AND kind='destination_proof' ORDER BY created_at DESC,artifact_id DESC LIMIT 1
    """, (workflow.workflow_id,)).fetchone()
    value = None
    if artifact:
        binding = json.loads(artifact['metadata_json'])
        if binding.get('job_id') == workflow.job_id and binding.get('job_revision_id') == workflow.job_revision_id:
            value = binding.get('destination_resolution')
    if not artifact:
        revision = conn.execute('SELECT payload_json FROM job_revisions WHERE job_id=? AND job_revision_id=?',
                                (workflow.job_id, workflow.job_revision_id)).fetchone()
        if revision:
            value = json.loads(revision['payload_json']).get('destination_resolution')
    try:
        bound = validate_resolution(value, identity=resolution.identity)
        if canonicalize_url(bound.apply_url) == canonicalize_url(resolution.apply_url):
            return
    except (ValueError, TypeError):
        pass
    raise IntakeConflict('destination_changed_review',
        'Review the saved application destination before reusing this workflow.',
        workflow_id=workflow.workflow_id)


def _discovery_import_execute_for(context: Any, job: dict[str, Any], body: dict[str, Any], *, is_retry: bool = False) -> tuple[int, dict[str, Any]]:
    """Import one ledger row into the normal workflow pipeline.

    Reuses the existing start path exactly: durable intake (source=
    ``discovery``) -> ``service.start`` with UI mode + UI initiator — the same
    ingest -> extract -> score chain as ``/api/workflows/start`` with a job
    URL. Extraction candidates follow the Q3.1 decision (canonical first, then
    listing URLs). Nothing here auto-applies; approval gates are untouched.
    """
    store = context.store
    canonical = str(job.get("canonical_apply_url") or "").strip()
    # Internal scheduler callers may supply only the URL. Resolve the saved
    # ledger context before deriving country, candidates, origin or reuse.
    extraction_job=job
    ledger_job=store.get_discovery_job(canonical)
    if ledger_job:job={**job,**ledger_job}
    # Only service-owned persisted evidence may promote a sighting. A request
    # payload, canonical label, imported flag or readable JD is not authority.
    from src.etl.discovery.resolution import validate_resolution
    try:
        resolution = validate_resolution((ledger_job or {}).get('destination_resolution'))
    except (ValueError, TypeError) as exc:
        return 409, {'ok': False, 'error_code': 'destination_unverified',
                     'error': 'Verified application destination proof required: ' + str(exc),
                     'canonical_apply_url': canonical}
    if (ledger_job or {}).get('identity_review'):
        return 409, {'ok': False, 'error_code': 'opportunity_identity_review',
                     'error': 'Resolve the recorded opportunity identity conflict before importing.',
                     'opportunity_id': ledger_job['opportunity_id']}
    allowed_sources = {resolution.source_url, resolution.posting_url, resolution.apply_url,
                       *(page.url for page in resolution.evidence)}
    extraction_job = {**job, 'canonical_apply_url': resolution.apply_url,
                      'listing_urls': [url for url in job.get('listing_urls', []) if url in allowed_sources]}
    if body.get('discovery_profile_id'):
        job={**job,'profile_id':str(body['discovery_profile_id'])}

    from src.workflow.intake_coordinator import destination,IntakeConflict,lookup_job,reserve_case,complete_inline
    criteria=dict(body)
    if not any(criteria.get(k) for k in ('country','destination_country_code','target_country')):
        profile=next((p for p in store.list_discovery_profiles() if str(p.get('profile_id'))==str(job.get('profile_id'))),{})
        criteria['country']=profile.get('country_code') or profile.get('country') or job.get('country') or ''
    # Reuse inherits the existing case's explicit template region, never a
    # guessed US/EU mapping for countries (such as GB) without a default region.
    if job.get('imported_workflow_id') and not (criteria.get('template_region') or criteria.get('target_country')):
        owned=(store.load_graph_state(str(job['imported_workflow_id'])) or {}).get('workflow')
        if owned is not None:criteria['template_region']=owned.target_country.value
    try:
        scope=destination(criteria,for_start=True,legacy_default=False)
        criteria.update(destination_country_code=scope['country'],target_country=scope['region'])
    except IntakeConflict as exc:return exc.status,{'ok':False,'error':str(exc),'error_code':exc.code}
    # An imported flag is not authority to ignore incoming destination/profile conflicts.
    existing=str(job.get('imported_workflow_id') or '')
    if existing:
        state=store.load_graph_state(existing) or {};wf=state.get('workflow')
        if wf is None:return 409,{'ok':False,'error':'Existing workflow is unavailable; no replacement was started.'}
        try:
            saved=lookup_job(store,wf.job_id)
            with store.transaction() as conn:
                _require_current_discovery(conn, ledger_job, resolution)
                selected,result,_=reserve_case(store,saved,criteria,connection=conn)
                _check_discovery_reuse(conn, selected, resolution)
            return 200,{**result,'canonical_apply_url':canonical}
        except IntakeConflict as exc:return exc.status,{'ok':False,'error':str(exc),'error_code':exc.code,**exc.details}

    # 2. extraction candidates (Q3.1): canonical apply URL first, then listings
    candidates = _extract_candidates(extraction_job)
    analysis = None
    last_reason = USABLE_JD_ERROR
    for attempt, url in enumerate(candidates):
        try:
            analysis = _run_url_import(url)
            break
        except ValueError as exc:
            last_reason = str(exc) or USABLE_JD_ERROR
            analysis = None
            if attempt + 1 >= len(candidates):
                break

    if analysis is None or not analysis.jd_text.strip():
        return 502, {
            "ok": False,
            "error": f"Could not extract a usable job description from {canonical} (or its listing URLs). {last_reason}",
            "canonical_apply_url": canonical,
            "tried_urls": candidates,
        }

    # Resolve source/case before any graph invocation. The first request owns the start.
    ingest_url=analysis.url
    if ingest_url not in allowed_sources or (analysis.resolved_url and analysis.resolved_url not in allowed_sources):
        return 409, {'ok': False, 'error_code': 'destination_extraction_changed',
                     'error': 'The extracted posting differs from the verified observation.'}
    source=analysis.as_job();source.update(source='discovery',country=scope['country'],destination_country_code=scope['country'],target_country=scope['region'])
    source.update(url=resolution.apply_url, apply_url=resolution.apply_url,
                  resolved_url=resolution.apply_url, extraction_resolved_url=analysis.resolved_url or ingest_url)
    source.update(destination_resolution=resolution.model_dump(mode='json'),
                  destination_identity=resolution.identity.model_dump(),
                  source_observation=resolution.observation.model_dump(mode='json'))
    from src.etl import intake
    from src.workflow.intake_coordinator import normalize_source,digest
    try:
        criteria['_request_hash']=digest({**body,'canonical_apply_url':canonical})
        with store.transaction() as conn:
            owner = ledger_job['opportunity_id']
            from src.db.store.opportunity_domain import link_discovery_job
            _require_current_discovery(conn, ledger_job, resolution)
            store.ingest_jobs_atomic([source], source='discovery', connection=conn, discovery_opportunity_id=owner)
            key=intake.job_identity(normalize_source(source,source='discovery'))
            row=store.find_intake_job(conn, key)
            saved={**json.loads(row['payload_json']),'job_id':row['job_id'],'job_revision_id':f"{row['job_id']}:{row['current_revision']}"}
            try:
                link_discovery_job(conn, saved['job_id'], owner, resolution)
            except ValueError as exc:
                raise IntakeConflict('opportunity_identity_review', str(exc)) from exc
            wf,result,created=reserve_case(store,saved,criteria,mode='queued' if body.get('start_mode')=='queued' else 'inline',initiator=WorkflowInitiator(source=InitiatorSource.UI,actor_id='discovery'),connection=conn)
            if created:
                store.record_artifact(wf.workflow_id, 'destination_proof', digest=resolution.evidence_digest,
                    ref=resolution.observation.observation_id,
                    metadata={'job_id': wf.job_id, 'job_revision_id': wf.job_revision_id,
                              'destination_resolution': resolution.model_dump(mode='json')}, connection=conn)
            else:
                _check_discovery_reuse(conn, wf, resolution)
        workflow_id=wf.workflow_id;job_id=wf.job_id;job_revision_id=wf.job_revision_id
        if created and body.get('start_mode')!='queued':
            service=context.service_factory({**saved,'target_country':scope['region'],'destination_country_code':scope['country'],'intake_profile_binding':wf.intake_profile_binding})
            service.start(execution_mode=wf.execution_mode,target_country=wf.target_country,initiator=wf.initiator,workflow_id=wf.workflow_id,application_case_id=wf.application_case_id,job_id=wf.job_id,job_revision_id=wf.job_revision_id,destination_country_code=wf.destination_country_code,jd=wf.jd,**({'intake_profile_binding':wf.intake_profile_binding} if wf.intake_profile_binding else {}))
            complete_inline(store,result)
    except IntakeConflict as exc:return exc.status,{'ok':False,'error':str(exc),'error_code':exc.code,**exc.details}

    # 5. stamp origin (Q1.1: discovery_imports table) + record Q3.1 evidence
    if not workflow_id:
        return 502, {"ok": False, "error": "workflow start returned no workflow_id", "canonical_apply_url": canonical}
    store.mark_discovery_job_imported(canonical, workflow_id)
    try:
        meta = json.loads(str(job.get("meta_json") or "{}"))
    except (TypeError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    meta["ingest_input_url"] = ingest_url
    meta["ingest_fallback_from"] = "" if ingest_url == canonical else canonical
    store.upsert_discovery_job({
        'record_sighting':False,
        "canonical_apply_url": canonical,
        "profile_id": str(job.get("profile_id") or ""),
        "run_id": str(job.get("run_id") or ""),
        "title": str(job.get("title") or ""),
        "company": str(job.get("company") or ""),
        "location": str(job.get("location") or ""),
        "sources": list(job.get("sources") or []),
        "listing_urls": list(job.get("listing_urls") or []),
        "score": job.get("score"),
        "posted_age_hours": job.get("posted_age_hours"),
        "meta": meta,
    })
    return 200, {
        **result,
        "ok": True,
        "workflow_id": workflow_id,
        "reused": result["reused"],
        "command_id": result["command_id"],
        "status": result["status"] if body.get("start_mode")=="queued" else "imported",
        "canonical_apply_url": canonical,
        "job_id": job_id,
        "input_url": ingest_url,
        "execution_mode": wf.execution_mode.value,
    }


def _discovery_import(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """POST /api/discovery/jobs/import — single + batch form (batch capped)."""
    context = get_ui_workflow_context()
    store = context.store
    canonical = str(body.get("canonical_apply_url") or "").strip()
    urls = body.get("canonical_apply_urls")
    if not canonical and not isinstance(urls, list):
        return _json_response({"ok": False, "error": "canonical_apply_url or canonical_apply_urls is required"}, 400)
    if isinstance(urls, list):
        if not urls:
            return _json_response({"ok": False, "error": "canonical_apply_urls must not be empty"}, 400)
        cap = int(discovery_settings.load_discovery_settings().get("batch_import_cap", DEFAULT_BATCH_IMPORT_CAP))
        if len(urls) > cap:
            return _json_response(
                {"ok": False, "error": f"{len(urls)} URLs exceeds the batch import cap ({cap})"},
                400,
            )
        results = []
        imported = 0
        reused = 0
        failed = 0
        for entry in urls:
            url = str(entry or "").strip()
            row = store.get_discovery_job(url)
            if row is None:
                results.append({"canonical_apply_url": url, "ok": False, "error": "discovery job not found"})
            else:
                status, payload = _discovery_import_one(row, body)
                results.append({"canonical_apply_url": url, **payload})
                if payload.get("ok") and payload.get("reused"):
                    reused += 1
                elif payload.get("ok"):
                    imported += 1
                else:
                    failed += 1
        return _json_response({"ok": True, "imported": imported, "reused": reused, "failed": failed, "results": results})
    row = store.get_discovery_job(canonical)
    if row is None:
        return _json_response({"ok": False, "error": f"discovery job not found: {canonical}"}, 404)
    status, payload = _discovery_import_one(row, body)
    return _json_response(payload, status)


def _autopilot_preview() -> tuple[int, str, bytes]:
    """POST /api/autopilot/preview — read-only report of tonight's would-run
    batch (plan doc 12 §2). Never imports; works while the gates are closed
    so the operator can see the batch before opting in (W20 Q1)."""
    context = get_ui_workflow_context()
    return _json_response(autopilot.preview_run(context.store))


def _discovery_skip(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """POST /api/discovery/jobs/skip — operator "not interested" (verdict skipped + reason)."""
    context = get_ui_workflow_context()
    store = context.store
    canonical = str(body.get("canonical_apply_url") or "").strip()
    if not canonical:
        return _json_response({"ok": False, "error": "canonical_apply_url is required"}, 400)
    row = store.get_discovery_job(canonical)
    if row is None:
        return _json_response({"ok": False, "error": f"discovery job not found: {canonical}"}, 404)
    reason = str(body.get("reason") or "").strip()
    if body.get('profile_id'):
        reason = reason or "Skipped by operator in this saved search."
        with store.transaction() as conn:
            owned=conn.execute("SELECT 1 FROM discovery_import_attempts WHERE profile_id=? AND canonical_apply_url=? AND status IN ('extracting','queued','imported','created','reused')",(str(body['profile_id']),canonical)).fetchone()
            if owned:return _json_response({'ok':False,'error':'This saved search has a pending or successful import; Skip does not cancel its workflow.'},409)
            changed=conn.execute("UPDATE discovery_profile_matches SET verdict='skipped',skip_reason=? WHERE profile_id=? AND canonical_apply_url=?",(reason,str(body['profile_id']),canonical)).rowcount
        if not changed:return _json_response({'ok':False,'error':'listing is not in that saved search'},404)
        return _json_response({'ok':True,'canonical_apply_url':canonical,'verdict':'skipped','skip_reason':reason})
    try:
        job=store.skip_discovery_job_workspace(canonical,reason)
    except ValueError as exc:
        return _json_response({"ok":False,"error":str(exc)},409)
    if job is None:
        return _json_response({"ok":False,"error":f"discovery job not found: {canonical}"},404)
    return _json_response({"ok": True, "canonical_apply_url": canonical, "verdict": job.get("verdict"), "skip_reason": job.get("workspace_skip_reason") or job.get("skip_reason")})


# ---------------------------------------------------------------------------
# Discovery view API (plan doc 04 §4; stage 4)
# ---------------------------------------------------------------------------


def _discovery_counts(store: Any) -> dict[str, int]:
    """Feed tab counts: ``all`` = non-skipped (04 §4.1); ``merged`` = rows whose
    sightings merged across >1 board (canonical-apply-URL dedupe evidence)."""
    by_verdict = store.count_discovery_jobs_by_verdict()
    skipped = int(by_verdict.get("skipped", 0))
    total = sum(int(count) for count in by_verdict.values())
    return {
        "new": int(by_verdict.get("new", 0)),
        "all": max(total - skipped, 0),
        "skipped": skipped,
        "merged": int(store.count_discovery_merged_jobs()),
    }


def _decode_discovery_profile(profile: dict[str, Any]) -> dict[str, Any]:
    """API view of a ``discovery_profiles`` row (JSON columns decoded, flags bool)."""
    out = dict(profile)
    raw_json = out.pop("criteria_json", None)
    if isinstance(raw_json, str):
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, dict):
                for key, value in parsed.items():
                    if key not in out or out.get(key) in (None, ""):
                        out[key] = value
        except (TypeError, ValueError):
            pass
    for key in ("sites", "xray_sites", "title_alternatives", "aliases", "curated_synonyms", "skills", "employment_types", "exclusions"):
        raw = out.get(key)
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = []
            out[key] = [str(item) for item in parsed] if isinstance(parsed, list) else []
        elif not isinstance(raw, list):
            out[key] = []
    out["enabled"] = bool(out.get("enabled", 1))
    out["remote_only"] = bool(out.get("remote_only", 0))
    out["posted_within_hours"] = int(out.get("posted_within_hours") or 24)
    for key in ("salary_min", "salary_max"):
        raw = out.get(key)
        out[key] = int(raw) if raw not in (None, "") else 0
    for key in ("salary_hard_filter", "country_hard_filter", "mode_hard_filter"):
        out[key] = str(out.get(key) or "").strip().lower() in {"1", "true", "yes", "on"}
    return out


def _decode_discovery_run(run: dict[str, Any] | None) -> dict[str, Any] | None:
    """API view of a ``discovery_runs`` row (providers/per_provider decoded)."""
    if not run:
        return None
    out = dict(run)
    for key, empty in (("providers_json", []), ("per_provider_json", {})):
        raw = out.pop(key, None)
        if isinstance(raw, str):
            try:
                parsed = json.loads(raw)
            except (TypeError, ValueError):
                parsed = empty
        else:
            parsed = empty if raw is None else raw
        out[key.replace("_json", "")] = parsed
    return out


def _discovery_import_destinations(context: Any, scoped: dict) -> None:
    from src.workflow import presentation
    from src.workflow.session_manager import SessionAuthority
    sessions={s['workflow_id']:s for s in SessionAuthority(context.store).projection().get('sessions',[])}
    cached={}
    for item in [*scoped.get('imports',[]),*scoped.get('import_attempts',[]),*scoped.get('rows',[])]:
        if item.get('canonical_apply_url') and not item.get('title'):
            listing=context.store.get_discovery_job(item['canonical_apply_url']) or {}
            item.update(title=listing.get('title',''),company=listing.get('company',''))
        workflow_id=str(item.get('workflow_id') or item.get('imported_workflow_id') or '')
        if not workflow_id:continue
        if workflow_id not in cached:
            detail=ui_data.workflow_status_payload(context.store,context.approval_service,workflow_id)
            application=ui_data.application_payload(context.store,context.approval_service,workflow_id)
            # The application payload carries S5's complete gate projections.
            detail={**detail,'approvals':application.get('approvals') or detail.get('approvals',[])}
            cached[workflow_id]=presentation.discovery_destination(detail,application,sessions.get(workflow_id))
        item['workflow_destination']=cached[workflow_id]


def _discovery_summary(params: dict[str,list[str]] | None = None) -> tuple[int, str, bytes]:
    """GET /api/discovery/summary — counts + last run + boards + usage line."""
    context = get_ui_workflow_context()
    store = context.store
    profiles = store.list_discovery_profiles()
    boards: list[str] = []
    for profile in profiles:
        if not profile.get("enabled", 1):
            continue
        for site in _decode_discovery_profile(profile).get("sites", []):
            if site not in boards:
                boards.append(site)
    payload = {
        "ok": True,
        "counts": _discovery_counts(store),
        "last_run": _decode_discovery_run(store.last_discovery_run()),
        "boards": boards,
        "usage_line": str(discovery_settings.settings_payload().get("usage_line") or ""),
    }
    from src.etl.discovery.scopes import parse_scope,projection,latest_request
    try:
        scoped=projection(store,parse_scope(store,params))
    except ValueError as exc:return _json_response({'ok':False,'error':str(exc)},400)
    _discovery_import_destinations(context,scoped)
    last_request=latest_request(store,scoped['scope'])
    last_scan=latest_request(store,scoped['scope'],successful_only=True)
    if last_scan:
        detail=_decode_discovery_run(store.get_discovery_run(last_scan['run_id'])) or {}
        outcomes=detail.get('per_provider') or {}
        profile_id=scoped['scope'].get('profile_id')
        if profile_id:
            selected={}
            for name,raw_entry in outcomes.items():
                entry=dict(raw_entry or {})
                coverage=entry.get('coverage')
                if isinstance(coverage,dict):
                    profile_coverage=next((item for item in coverage.get('profiles',[])
                                           if item.get('profile_id')==profile_id),None)
                    if profile_coverage:
                        entry['coverage']={key:profile_coverage.get(key) for key in ('complete','pages','items','boards')}
                selected[name]=entry
            outcomes=selected
        last_scan['per_provider']=outcomes
    return _json_response({**payload,**{k:v for k,v in scoped.items() if k!='rows'},'last_request':last_request,'last_scan':last_scan})


def _discovery_jobs(params: dict[str, list[str]]) -> tuple[int, str, bytes]:
    """GET /api/discovery/jobs?tab=new|all|skipped&q=&page=&page_size=&imported=

    Paginated ledger rows for the feed; ``imported=1`` narrows to rows already
    stamped with a workflow (the Discovery imports panel).
    """
    context = get_ui_workflow_context()
    store = context.store
    tab = str(params.get("tab", ["new"])[0] or "new").strip().lower()
    if tab not in {"new", "all", "skipped", "imported"}:
        return _json_response({"ok": False, "error": "tab must be one of new, all, skipped"}, 400)
    try:
        page = max(1, int(str(params.get("page", ["1"])[0] or "1")))
        page_size = max(1, min(int(str(params.get("page_size", ["50"])[0] or "50")), 200))
    except (TypeError, ValueError):
        return _json_response({"ok": False, "error": "page and page_size must be integers"}, 400)
    imported_raw = str(params.get("imported", [""])[0] or "").strip().lower()
    imported: bool | None = None
    if imported_raw in {"1", "true", "only"}:
        imported = True
    elif imported_raw in {"0", "false"}:
        imported = False
    elif imported_raw:
        return _json_response({"ok": False, "error": "imported must be 1 or 0"}, 400)
    needle = str(params.get("q", [""])[0] or "")
    from src.etl.discovery.scopes import parse_scope,projection
    try:
        scope=parse_scope(store,params)
        scoped=projection(store,scope,tab=tab,q=needle,page=page,page_size=page_size,imported=imported)
    except ValueError as exc:return _json_response({'ok':False,'error':str(exc)},400)
    _discovery_import_destinations(context,scoped)
    # Default legacy rows retain their old tab/imported meanings. The additive
    # scoped projection is explicit; scoped clients opt in with profile/run.
    if scope['kind']!='workspace' or tab=='imported':
        return _json_response({'ok':True,**scoped,'counts':_discovery_counts(store),'tab':tab,'q':needle})
    rows = store.list_discovery_jobs(tab=tab, q=needle, limit=page_size, offset=(page - 1) * page_size, imported=imported)
    from src.etl.discovery.scopes import legacy_total
    total=legacy_total(store,tab=tab,q=needle,imported=imported)
    for row in rows:
        raw_meta = row.pop("meta_json", None)
        try:
            row["meta"] = json.loads(raw_meta) if raw_meta else {}
        except (TypeError, ValueError):
            row["meta"] = {}
    return _json_response(
        {
            "ok": True,
            "rows": rows,
            "tab": tab,
            "q": needle,
            "page": page,
            "page_size": page_size,
            "counts": _discovery_counts(store),
            **{k:v for k,v in scoped.items() if k not in {'rows'}},
            'total':total,'legacy_row_contract':True,
            'visible_range':{'from':(page-1)*page_size+1 if rows else 0,'to':(page-1)*page_size+len(rows)},
        }
    )


def _discovery_run(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """POST /api/discovery/run — one synchronous discovery cycle (Q4.1).

    ETL, never a workflow command: delegates to ``runner.run_discovery`` and
    returns its run summary; the client shows a spinner for the wall-time.
    """
    context = get_ui_workflow_context()
    store = context.store
    profile_id = str(body.get("profile_id") or "").strip()
    profiles = store.list_discovery_profiles()
    if profile_id:
        profiles = [row for row in profiles if str(row.get("profile_id") or "") == profile_id]
        if not profiles:
            return _json_response({"ok": False, "error": f"discovery profile not found: {profile_id}"}, 404)
    profiles = [row for row in profiles if row.get("enabled", 1)]
    if profile_id and not profiles:
        return _json_response({"ok": False, "error": f"discovery profile is disabled: {profile_id}"}, 400)
    expected_revision = str(body.get("expected_criteria_revision") or "").strip()
    if profile_id and not expected_revision:
        return _json_response(
            {"ok": False, "error": "saved search revision is required; refresh its preview before running"},
            409,
        )
    if profile_id:
        from src.etl.discovery.scopes import criteria_revision

        if criteria_revision(profiles[0]) != expected_revision:
            return _json_response(
                {"ok": False, "error": "saved search changed since its preview; refresh the search before running"},
                409,
            )
    if not profiles:
        return _json_response(
            {"ok": False, "error": "no enabled discovery profiles — create one first (POST /api/discovery/profiles)"},
            400,
        )
    from src.etl.discovery.runner import run_discovery  # imported at call time so tests can patch the seam

    try:
        summary = run_discovery(profiles, "manual", store,**({'request_id':str(body['request_id'])} if body.get('request_id') else {}))
    except ValueError as exc:
        return _json_response({'ok':False,'error':str(exc)},409)
    except Exception as exc:  # noqa: BLE001 - surface runner failures honestly, never crash the server
        return _json_response({"ok": False, "error": f"{type(exc).__name__}: {exc}"}, 500)
    return _json_response({"ok": True, "run": summary, "counts": _discovery_counts(store)})


def _discovery_profiles() -> tuple[int, str, bytes]:
    """GET /api/discovery/profiles — rows (JSON columns decoded) + board catalog."""
    store = get_ui_workflow_context().store
    from src.etl.discovery.scopes import criteria_revision,read_draft
    rows = [{**_decode_discovery_profile(row),'criteria_revision':criteria_revision(row)} for row in store.list_discovery_profiles()]
    return _json_response({"ok": True, "profiles": rows, "boards": list(jobspy_boards()),'selected_profile_id':read_draft(store,'__selection__')['content'].get('selected_profile_id','')})


def _discovery_profile_source(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """POST /api/discovery/profiles/source — persist the Source selection only.

    Changing Source never runs a search, enables a provider or spends budget.
    """
    from src.etl.discovery.scopes import criteria_revision

    store = get_ui_workflow_context().store
    profile_id = str(body.get("profile_id") or "").strip()
    source = str(body.get("source") or "").strip().lower()
    if not profile_id:
        return _json_response({"ok": False, "error": "profile_id is required"}, 400)
    try:
        saved = store.set_discovery_profile_source(profile_id, source)
    except ValueError as exc:
        return _json_response({"ok": False, "error": str(exc)}, 400)
    return _json_response({
        "ok": True,
        "profile": {**_decode_discovery_profile(saved), "criteria_revision": criteria_revision(saved)},
    })


def _discovery_profile_upsert(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """POST /api/discovery/profiles — upsert one profile (stage-4 §2.1).

    Validation: ``sites`` ⊆ ``jobspy_boards()``, country ∈ the JobSpy country
    catalog (a code alone re-derives the name). Partial bodies merge onto the
    existing row; an unexpectedly empty table is re-seeded with the Q1.2
    default first so the Discovery view always has a profile to edit.
    """
    from src.etl.discovery.scopes import criteria_revision

    context = get_ui_workflow_context()
    store = context.store
    existing = store.list_discovery_profiles()
    seeded = False
    if not existing:
        store.seed_discovery_defaults()
        existing = store.list_discovery_profiles()
        seeded = True

    profile_id = str(body.get("profile_id") or "").strip()
    if not profile_id and len(existing) == 1:
        profile_id = str(existing[0].get("profile_id") or "")
    if not profile_id:
        return _json_response({"ok": False, "error": "profile_id is required"}, 400)

    current = next((row for row in existing if str(row.get("profile_id") or "") == profile_id), None)
    base = _decode_discovery_profile(current) if current is not None else {}
    fields = {key: value for key, value in body.items() if key != "profile_id" and value is not None}

    if "sites" in fields:
        sites = fields["sites"]
        if not isinstance(sites, list) or any(not isinstance(site, str) or not site.strip() for site in sites):
            return _json_response({"ok": False, "error": "sites must be a list of board names"}, 400)
        boards = set(jobspy_boards())
        lowered = [site.strip().lower() for site in sites]
        unknown = sorted({site for site in lowered if site not in boards})
        if unknown:
            return _json_response(
                {"ok": False, "error": f"unknown board(s): {', '.join(unknown)} — valid: {', '.join(jobspy_boards())}"},
                400,
            )
        fields["sites"] = lowered

    body_has_code = "country_code" in fields
    body_has_name = "country_name" in fields
    if body_has_code:
        base.pop("country_name", None)  # re-derived from the submitted code
    if body_has_name:
        base.pop("country_code", None)
    if body_has_code or body_has_name:
        code = str(fields.get("country_code") or "").strip().upper()
        name = str(fields.get("country_name") or "").strip().lower()
        if body_has_name and not name:
            return _json_response({"ok": False, "error": "country_name must not be empty"}, 400)
        entries = jobspy_countries()
        by_code = {entry["code"]: entry for entry in entries}
        by_name = {entry["name"]: entry for entry in entries}
        if code and code not in by_code:
            return _json_response({"ok": False, "error": f"unknown country code: {code}"}, 400)
        if name and name not in by_name:
            return _json_response({"ok": False, "error": f"unknown country: {name}"}, 400)
        if code and name and by_code[code]["name"] != name:
            return _json_response({"ok": False, "error": f"country_code {code} disagrees with country_name {name}"}, 400)
        if code and not name:
            fields["country_name"] = by_code[code]["name"]
        if name and not code:
            fields["country_code"] = by_name[name]["code"]

    merged = {**base, **fields}
    merged["profile_id"] = profile_id
    try:
        saved = store.upsert_discovery_profile(merged)
    except ValueError as exc:
        return _json_response({"ok": False, "error": str(exc)}, 409 if str(exc).startswith('Saved search changed') else 400)
    return _json_response(
        {
            "ok": True,
            "seeded": seeded,
            "profile": {**_decode_discovery_profile(saved), "criteria_revision": criteria_revision(saved)},
            "profiles": [
                {**_decode_discovery_profile(row), "criteria_revision": criteria_revision(row)}
                for row in store.list_discovery_profiles()
            ],
        }
    )


def _discovery_xray_preview(params: dict[str, list[str]]) -> tuple[int, str, bytes]:
    """GET /api/discovery/xray/preview?sites=&role=&location= — composed query
    (pure function; repeated ``sites`` params or a comma list both accepted)."""
    from src.etl.discovery.xray import profile_xray_preview, xray_preview

    sites: list[str] = []
    for chunk in params.get("sites") or [""]:
        sites.extend(part.strip() for part in str(chunk).split(","))
    sites = [site for site in sites if site]
    role = str(params.get("role", [""])[0] or "")
    location = str(params.get("location", [""])[0] or "")
    profile_id = str(params.get('profile_id', [''])[0])
    profile = get_ui_workflow_context().store.get_discovery_profile(profile_id) if profile_id else None
    try:
        hours = params.get('posted_within_hours', [(profile or {}).get('posted_within_hours', 24)])[0]
        if profile:
            criteria = _decode_discovery_profile(profile)
            has_criteria_patch = bool(params.get("criteria"))
            if has_criteria_patch:
                raw_criteria = str(params["criteria"][0] or "")
                if len(raw_criteria.encode("utf-8")) > 16384:
                    return _json_response({"ok": False, "error": "preview criteria exceeds 16KB"}, 400)
                try:
                    criteria_patch = json.loads(raw_criteria)
                except (TypeError, ValueError):
                    return _json_response({"ok": False, "error": "preview criteria must be valid JSON"}, 400)
                if not isinstance(criteria_patch, dict):
                    return _json_response({"ok": False, "error": "preview criteria must be an object"}, 400)
                criteria.update(criteria_patch)
            if "sites" in params and not has_criteria_patch:
                criteria["xray_sites"] = sites
            if "role" in params and not has_criteria_patch:
                criteria["role_query"] = role
                criteria["title"] = role
            if "location" in params and not has_criteria_patch:
                criteria["location_text"] = location
            preview = profile_xray_preview(criteria, hours)
            sites = criteria.get("xray_sites") or []
            role = str(criteria.get("role_query") or "")
            location = str(criteria.get("location_text") or "")
            from src.etl.discovery.scopes import criteria_revision
            preview["saved_criteria_revision"] = criteria_revision(profile)
            preview["preview_matches_saved_profile"] = preview["criteria_revision"] == preview["saved_criteria_revision"]
        else:
            preview = xray_preview(sites, role, location, hours)
    except ValueError as exc:
        return _json_response({'ok':False,'error':str(exc)},400)
    return _json_response({"ok": True, **preview, "sites": sites, "role": role, "location": location})


def _worker_for_ui(context: Any) -> Any:
    """A worker-shaped object for enqueueing durable commands from the UI.

    The UI never executes workflows inline; it only enqueues. The worker may
    carry the env-built preparation service (which records the richer session
    events); a bare WorkflowWorker still enqueues correctly.
    """
    try:
        state_any = getattr(context, "store", None)
        if state_any is None:
            return None
        service = None
        factory = getattr(context, "service_factory", None)
        if factory is not None:
            try:
                service = factory({})
            except Exception:  # noqa: BLE001
                service = None
        if service is None:
            from src.workflow.worker import _service_for_store

            service = _service_for_store(context.store)
        worker_factory = getattr(context, "worker_factory", None)
        if worker_factory is not None:
            try:
                return worker_factory(service)
            except Exception:  # noqa: BLE001
                pass
        from src.workflow.worker import _application_preparation_from_env, WorkflowWorker

        return WorkflowWorker(context.store, service, application_preparation=_application_preparation_from_env(context.store))
    except Exception:  # noqa: BLE001 - enqueue capability must degrade honestly
        return None


def _process_queued_commands(workflow_id: str) -> list[dict[str, Any]]:
    context = get_ui_workflow_context()
    state = context.store.load_graph_state(workflow_id) or {}
    workflow = state.get("workflow")
    job = context.job_lookup(workflow.job_id) if (context.job_lookup and workflow is not None and workflow.job_id) else None
    if workflow is not None:
        job = {
            **(job or {}),
            "target_country": getattr(getattr(workflow, "target_country", None), "value", ""),
            "destination_country_code": getattr(workflow, "destination_country_code", ""),
        }
    service = context.service_factory(job)
    worker = context.worker_factory(service) if context.worker_factory is not None else None
    if worker is None:
        from src.workflow.worker import WorkflowWorker

        worker = WorkflowWorker(context.store, service)
    results = worker.process_all(limit=20)
    return [
        {"command_id": r.command_id, "status": r.status, "executed": r.executed, "node_trace": list(r.node_trace)}
        for r in results
    ]


def _resolve_approval(body: dict[str, Any], *, workflow_id_hint: str = "") -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    approval_id = str(body.get("approval_id") or "").strip()
    if not approval_id:
        return _json_response({"ok": False, "error": "approval_id is required"}, 400)
    action = _parse_action(body.get("action"))
    if action is None:
        return _json_response({"ok": False, "error": "action must be approve|reject|hold|edit|regenerate|skip|cancel"}, 400)
    selected=context.approval_service.get_row(approval_id) or {}
    named=str(workflow_id_hint or body.get('workflow_id') or '')
    if named and selected and named!=str(selected.get('workflow_id') or ''):
        return _json_response({'ok':False,'error':'approval belongs to a different workflow'},409)
    revision = body.get("request_revision")
    if revision is not None:
        try:revision=int(revision)
        except (ValueError,TypeError):return _json_response({'ok':False,'error':'request_revision must be an integer'},400)
    outcome = context.approval_service.resolve(
        approval_id,
        action,
        actor_id=str(body.get("actor") or "ui"),
        source="ui",
        note=str(body.get("note") or ""),
        request_revision=int(revision) if revision is not None else None,
    )
    row = context.approval_service.get_row(approval_id) or {}
    workflow_id = str(workflow_id_hint or body.get("workflow_id") or row.get("workflow_id") or "").strip()
    # A resolution only QUEUES the resume command (durably, atomically). The UI
    # never executes the workflow inline; draining is an explicit ``/run`` action
    # (or the Phase 14 worker). This keeps "approved" distinct from "applied".
    if workflow_id and context.store.get_run(workflow_id) is not None:
        payload = ui_data.workflow_status_payload(context.store, context.approval_service, workflow_id)
    else:
        payload = {"ok": True, "approval_id": approval_id, "workflow_id": workflow_id}
    payload["resolution"] = {
        "status": outcome.status,
        "action": outcome.action.value,
        "approval_status": outcome.approval_status.value if outcome.approval_status else "",
        "resume_command_id": outcome.resume_command_id,
        "grant_id": outcome.grant_id,
        "message": outcome.message,
    }
    # Execute exactly once: only the resolving transition runs the executor.
    # A duplicate replay returns the recorded resolution without side effects.
    if outcome.status == "resolved" and outcome.action.value == "APPROVE" and str(row.get("approval_type") or "") == ApprovalType.APPLICATION_SUBMIT.value:
        payload["application_execution"] = _execute_approved_application(context, row)
    status = 200 if outcome.status in {"resolved", "held", "duplicate"} else 404 if outcome.status == "not_found" else 409
    return _json_response(payload, status)


def _execute_approved_application(context: UIWorkflowContext, approval_row: dict[str, Any]) -> dict[str, Any]:
    """Execute an APPLICATION_SUBMIT approval through the shared control service."""
    return application_control.execute_approved_application(
        context.store,
        context.approval_service,
        approval_row,
        executor=context.application_executor,
    )


def _answer_needs_input(question_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    status, payload = application_control.answer_question(context.store, context.approval_service, question_id, body)
    return _json_response(payload, status)


def _question_for_draft(store: Any, question_id: str, workflow_id: str) -> dict[str, Any] | None:
    """Load the question only when it belongs to the workflow the client named."""
    from src.workflow.application_questions import ApplicationQuestionService

    row = ApplicationQuestionService(store).get_question(question_id)
    if row is None or not workflow_id or str(row.get("workflow_id") or "") != workflow_id:
        return None
    return row


def _save_question_draft(question_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    """Private, server-stored draft for one open question (S4.1). Never an answer."""
    from src.workflow.application_drafts import DraftError, save_draft

    context = get_ui_workflow_context()
    question = _question_for_draft(context.store, question_id, str(body.get("workflow_id") or ""))
    if question is None:
        return _json_response({"ok": False, "error": "question not found in this application"}, 404)
    if type(body.get('draft_revision')) is not int or not isinstance(body.get('question_revision'),str):
        return _json_response({'ok':False,'error':'draft and question revisions are required'},400)
    try:
        draft = save_draft(context.store, question, body.get("value"),
                           options_hash=str(body.get("options_hash") or ""),
                           expected_revision=body.get("draft_revision"),
                           question_revision=body.get("question_revision"), preferences=body.get("preferences"))
    except DraftError as exc:
        return _json_response({"ok": False, "error": str(exc)}, 409)
    return _json_response({"ok": True, "draft": draft})


def _get_question_draft(question_id: str, workflow_id: str) -> tuple[int, str, bytes]:
    from src.workflow.application_drafts import load_draft

    context = get_ui_workflow_context()
    question = _question_for_draft(context.store, question_id, workflow_id)
    if question is None:
        return _json_response({"ok": False, "error": "question not found in this application"}, 404)
    return _json_response({"ok": True, "draft": load_draft(context.store, question)})


def _load_option_suggester(store: Any) -> Any | None:
    """G3: build the suggester from env config; off/absent → None.

    Opt-in via ``GCE_APPLY_SUGGESTER=1`` (mirrors GCE_APPLY_DRAFTER). An
    explicit provider override (``GCE_SUGGEST_MODEL``) is reserved; without a
    configured provider the suggester abstains honestly.
    """
    enabled = str(os.environ.get("GCE_APPLY_SUGGESTER", "")).strip().lower() in {"1", "true", "yes", "on"}
    if not enabled:
        return None
    try:
        from src.agents.option_suggester import OptionSuggester

        return OptionSuggester(store=store)
    except Exception:  # noqa: BLE001 - suggestions are an enhancement, never a dependency
        return None


def _suggest_for_question(question_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    """Ask-for-suggestion on one card: propose (validated) or abstain honestly.

    The suggestion never resolves the question; the operator's Save stays the
    only path to a persisted answer.
    """
    context = get_ui_workflow_context()
    from src.workflow.application_questions import ApplicationQuestionService

    service = ApplicationQuestionService(context.store)
    suggester = _load_option_suggester(context.store)
    if suggester is None:
        return _json_response({"ok": True, "abstained": True,
                               "reason": "suggestions are disabled (GCE_APPLY_SUGGESTER off or no provider)"})
    row = service.get_question(question_id)
    if row is None:
        return _json_response({"ok": False, "error": f"unknown question: {question_id}"}, 404)
    options = [str(o) for o in _json_list(row.get("options_json"))]
    try:
        result = suggester.suggest(
            question=str(row.get("question") or ""),
            expected=_expected_text(row),
            options=options,
            options_hash=str(row.get("options_hash") or ""),
            workflow_id=str(row.get("workflow_id") or ""),
            canonical_key=str(row.get("canonical_key") or ""),
            options_complete=bool(row.get("options_complete", 1)),
            question_id=question_id,
        )
    except Exception as exc:  # noqa: BLE001 - a suggestion failure is an abstention
        return _json_response({"ok": True, "abstained": True, "reason": str(exc)[:200]})
    payload = _suggestion_payload(context.store, question_id)
    if result.status != "suggested":
        payload["abstained"] = True
        payload["reason"] = result.reason
    return _json_response(payload)


def _dismiss_suggestion(question_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    """Reject: clears the advisory suggestion and records the outcome."""
    context = get_ui_workflow_context()
    from src.agents.option_suggester import OptionSuggester
    from src.workflow.application_questions import ApplicationQuestionService

    service = ApplicationQuestionService(context.store)
    try:
        OptionSuggester(store=context.store).reject(question_id)
    except Exception:  # noqa: BLE001 - analytics must never break the card
        pass
    service.clear_suggestion(question_id)
    return _json_response({"ok": True, "cleared": True})


def _suggestion_payload(store: Any, question_id: str) -> dict[str, Any]:
    from src.workflow import ui_data as _ui_data
    from src.workflow.application_questions import ApplicationQuestionService

    row = ApplicationQuestionService(store).get_question(question_id) or {}
    return {"ok": True, "question_id": question_id, "llm_suggestion": _ui_data._llm_suggestion_of(row)}


def _json_list(raw: Any) -> list[Any]:
    try:
        value = json.loads(str(raw or "[]"))
        return value if isinstance(value, list) else []
    except (TypeError, ValueError):
        return []


def _expected_text(row: dict[str, Any]) -> str:
    raw = str(row.get("expected_answer_json") or "")
    if not raw:
        return ""
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return raw
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _answer_needs_input_batch(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """W5 (G12): Save All — resolve a whole grouped answer session at once."""
    context = get_ui_workflow_context()
    status, payload = application_control.answer_questions_batch(context.store, context.approval_service, body)
    return _json_response(payload, status)


def _answer_vault_payload() -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    from src.agents.answer_vault import vault_payload

    from src.workflow.vault_control import browse
    return _json_response(browse(context.store))


def _seed_vault(body: dict[str, Any]) -> tuple[int, str, bytes]:
    """Settings button: seed the vault from my_profile.yaml (+country seeds)."""
    context = get_ui_workflow_context()
    from src.agents.answer_vault import seed_vault_from_profile

    try:
        payload = seed_vault_from_profile(
            context.store,
            country_code=str(body.get("country_code") or ""),
        )
    except Exception as exc:  # noqa: BLE001 - ProfileError surfaces as 409
        return _json_response({"ok": False, "error": str(exc)}, 409)
    return _json_response(payload)


def _request_application_submit_approval(plan_id: str) -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    status, payload = application_control.request_submit_approval(context.store, context.approval_service, plan_id)
    return _json_response(payload, status)


def _run_workflow(workflow_id: str) -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    if context.store.get_run(workflow_id) is None:
        return _json_response({"ok": False, "error": f"workflow not found: {workflow_id}"}, 404)
    payload: dict[str, Any] = {}
    try:
        payload["executed"] = _process_queued_commands(workflow_id)
        if payload["executed"]:
            from src.workflow.worker import _finalize_workflow, _approved_resume_apply_stop

            state = context.store.load_graph_state(workflow_id) or {}
            workflow = state.get('workflow')
            current_status = str(getattr(getattr(workflow, 'status', None), 'value', ''))
            blocked = current_status in {'NEEDS_INPUT', 'FAILED', 'RECONCILING', 'WAITING_APPROVAL', 'HELD', 'CANCELLED'}
            # Match the normal worker's finalization rule. Completing a
            # candidate-review command does not approve the newly created
            # tailored-resume gate or authorize browser preparation.
            if workflow is not None and (not blocked or (
                    current_status == 'NEEDS_INPUT' and _approved_resume_apply_stop(context.store, workflow_id))):
                _finalize_workflow(context.store, workflow_id)
    except Exception as exc:  # noqa: BLE001 - surface without a 500
        payload["executed"] = []
        payload["execution_error"] = str(exc)
    payload.update(ui_data.workflow_status_payload(context.store, context.approval_service, workflow_id))
    return _json_response(payload)


# ---------------------------------------------------------------------------
# Manual workflow status updates (additive; automated transitions untouched)
# ---------------------------------------------------------------------------


def _update_workflow_status(workflow_id: str, body: dict[str, Any]) -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    from src.workflow.domain import parse_manual_status

    status = parse_manual_status(body.get("status"))
    if status is None:
        return _json_response({"success": False, "error": "Invalid workflow status"}, 400)
    if not workflow_id or context.store.get_run(workflow_id) is None:
        return _json_response({"success": False, "error": f"workflow not found: {workflow_id}"}, 404)
    try:
        context.store.set_workflow_status(workflow_id, status, actor=str(body.get("actor") or "ui"), note=str(body.get("note") or ""))
    except KeyError:
        return _json_response({"success": False, "error": f"workflow not found: {workflow_id}"}, 404)
    print(f"[ui_server] status workflow_id={workflow_id} new_status={status.value}")
    return _json_response({"workflow_id": workflow_id, "new_status": status.value, "success": True})


def _bulk_update_status(body: dict[str, Any]) -> tuple[int, str, bytes]:
    context = get_ui_workflow_context()
    from src.workflow.domain import parse_manual_status

    raw_ids = body.get("workflow_ids")
    ids = [str(item).strip() for item in raw_ids if str(item).strip()] if isinstance(raw_ids, list) else []
    if not ids:
        return _json_response({"success": False, "error": "workflow_ids must be a non-empty list"}, 400)
    status = parse_manual_status(body.get("status"))
    if status is None:
        return _json_response({"success": False, "error": "Invalid workflow status"}, 400)
    try:
        updated = context.store.set_workflow_statuses(ids, status, actor=str(body.get("actor") or "ui"))
    except KeyError as exc:
        missing = list(exc.args[0]) if exc.args and isinstance(exc.args[0], (list, tuple)) else []
        return _json_response(
            {"success": False, "error": "workflows not found", "missing_workflow_ids": missing}, 404
        )
    print(f"[ui_server] bulk-status updated={updated} new_status={status.value}")
    return _json_response({"updated_count": updated, "success": True})


def route_patch(path: str, body: dict[str, Any] | None = None) -> tuple[int, str, bytes]:
    body = body or {}
    if path == "/api/workflows/bulk-status":
        return _bulk_update_status(body)
    if path.startswith("/api/workflows/") and path.endswith("/status"):
        workflow_id = path[len("/api/workflows/") : -len("/status")].strip("/")
        return _update_workflow_status(workflow_id, body)
    return _json_response({"ok": False, "error": "route not found"}, 404)


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _phase4_workflow_route(path, write=False):
    parts = path.strip("/").split("/")
    allowed = {"tracking"} if write else {"tracking", "receipts", "match"}
    if len(parts) == 4 and parts[:2] == ["api", "workflows"] and parts[3] in allowed:
        return parts[2:]
    return None


def _is_private_render_spec_route(path: str) -> bool:
    """Read/write surfaces for the server-owned render spec are local-only."""
    if path.startswith("/api/admin/templates") or path == "/api/templates/sample":
        return True
    parts = path.strip("/").split("/")
    return (len(parts) == 4 and parts[:2] == ["api", "workflows"]
            and parts[3] in {"render-spec", "font", "resume-preview.pdf",
                             "verify-application-destination", "go-apply", "go-apply-resume"})


def _phase4_projection(store, workflow_id, view):
    from src.workflow.tracking import TrackingService, project_records

    workflow = (store.load_graph_state(workflow_id) or {}).get("workflow")
    if workflow is None:
        return _json_response({"ok": False, "error": "Workflow not found"}, 404)
    if view == "match":
        from src.workflow.matching import explanation_payload

        payload = explanation_payload(store, workflow_id)
        return _json_response(payload, 200 if payload["ok"] else 404)
    tracking = TrackingService(store)
    history = tracking.records(workflow_id)
    projection = project_records(history)
    if projection["workflow"]["stage"] == "UNSET":
        projection["workflow"]["stage"] = workflow.current_stage
    if view == "tracking":
        from src.workflow.question_authority import digest

        return _json_response({"ok": True, "projection": projection, "history": history,
                               "tracking_revision": digest([workflow.updated_at, history])})
    with store._read() as conn:
        receipts = [dict(row) for row in conn.execute(
            "SELECT receipt_id,plan_id,action,status,confirmation_ref,created_at FROM application_receipts "
            "WHERE workflow_id=? ORDER BY created_at,receipt_id", (workflow_id,))]
        submissions = [dict(row) for row in conn.execute(
            "SELECT plan_id AS submission_id,status,receipt_id FROM application_submissions WHERE workflow_id=? "
            "ORDER BY created_at,plan_id", (workflow_id,))]
    return _json_response({"ok": True, "receipts": receipts, "submissions": submissions,
                           "outcomes": projection["outcome"], "submission_claim": projection["submission"],
                           "requires_reconciliation": any(row["status"] == "reconciling" for row in submissions)})


def _phase4_tracking_write(store, workflow_id, body):
    from src.workflow.question_authority import AtomicStore
    from src.workflow.tracking import TrackingService

    with store.transaction() as conn:
        bound = AtomicStore(store, conn)
        workflow = (bound.load_graph_state(workflow_id) or {}).get("workflow")
        if workflow is None:
            return _json_response({"ok": False, "error": "Workflow not found"}, 404)
        from src.workflow.question_authority import digest

        service = TrackingService(bound)
        if body.get("expected_revision") != digest([workflow.updated_at, service.records(workflow_id)]):
            return _json_response({"ok": False, "error": "Workflow changed. Reload before saving."}, 409)
        kind = body.get("kind")
        if kind == "stage":
            service.set_stage(workflow_id, body.get("stage"), note=body.get("note", ""))
        elif kind == "outcome":
            service.record_outcome(workflow_id, body.get("outcome"), note=body.get("note", ""))
        elif kind == "contact":
            service.add_contact(workflow_id, **{key: body.get(key, "") for key in ("contact_id", "name", "email", "role", "company")})
        elif kind == "note":
            service.add_note(workflow_id, body.get("text"))
        elif kind == "reminder":
            service.schedule_reminder(workflow_id, reminder_id=body.get("reminder_id"),
                                      label=body.get("label"), due_at=body.get("due_at"),
                                      timezone_name=body.get("timezone", "UTC"))
        elif kind == "submission_claim":
            service.claim_submission(workflow_id, manual_attestation=body.get("manual_attestation"))
        else:
            raise ValueError("Unsupported tracking operation")
        return _phase4_projection(bound, workflow_id, "tracking")


def route_get(path: str, query: str = "", headers: Any = None) -> tuple[int, str, bytes]:
    headers = _request_headers(headers)
    context = get_ui_workflow_context()
    params = parse_qs(query or "")

    if path in {"/tracking", "/receipts", "/health", "/match"}:
        page = UI_ROOT / "pages" / (path[1:] + ".html")
        return _text_response(page.read_text(encoding="utf-8"), content_type="text/html; charset=utf-8")
    if path == "/api/health/components":
        from src.workflow.domain import utc_now
        from src.workflow.health import collect_health

        report = collect_health(context.store, ui_last_seen=utc_now())
        for component in report["components"].values():
            for key in ("path", "error", "integrity"):
                component.pop(key, None)
            for key in ("missing", "digest_mismatch"):
                if key in component:
                    component[key + "_count"] = len(component.pop(key))
        return _json_response(report)
    if path == "/api/admin/templates":
        if not _template_admin_authorized(headers):
            return _json_response({"ok": False, "error": "template admin authorization required"}, 403)
        return _json_response(_template_catalog())

    if path.startswith("/api/admin/templates/"):
        if not _template_admin_authorized(headers):
            return _json_response({"ok": False, "error": "template admin authorization required"}, 403)
        from src.ingestion.country_templates import MissingCountryTemplateError, get_country_template

        region = path.rsplit("/", 1)[-1].strip().upper()
        try:
            template = get_country_template(region)
            shell = template.require_template_file().read_text(encoding="utf-8")
        except (MissingCountryTemplateError, OSError) as exc:
            return _json_response({"ok": False, "error": str(exc)}, 409)
        return _json_response({"ok": True, "region": template.region, "html": shell})

    if path == "/api/templates/sample":
        params = parse_qs(query or "")
        region = (params.get("region") or [""])[0]
        workflow_id = (params.get("workflow_id") or [""])[0]
        return _template_sample_payload(region, workflow_id)

    connected = _phase4_workflow_route(path)
    if connected:
        return _phase4_projection(context.store, *connected)

    if path == "/":
        daily_use.record_use_safe()  # operator presence: opening the UI counts toward the daily-use gate (plan 11 §5)
        # Versioned assets keep the legacy instance untouched until an explicit restart.
        index = UI_ROOT / "shell-s8.html"
        if not index.exists():index=UI_ROOT/'shell-s7.html'
        if not index.exists():
            index = UI_ROOT / "shell-s6.html"
        if not index.exists():index=UI_ROOT/'index.html'
        if not index.exists():
            return _json_response({"ok": False, "error": "index.html missing"}, 404)
        html = index.read_text(encoding="utf-8")
        if str(os.environ.get("GCE_UI_VARIANT", "current")).strip().lower() == "reviewed":
            # Opt-in complete presentation variant. Current remains the default;
            # business services and S1 protections are shared by both variants.
            html = html.replace("</head>", '<link rel="stylesheet" href="/static/styles/reviewed.css?v=s2-20261025"></head>', 1)
        return _text_response(html, content_type="text/html; charset=utf-8")

    if path.startswith("/static/"):
        rel = path[len("/static/") :].lstrip("/")
        candidate = (UI_ROOT / rel).resolve()
        if not str(candidate).startswith(str(UI_ROOT.resolve()) + os.sep) or not candidate.is_file():
            return _json_response({"ok": False, "error": "asset not found"}, 404)
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        return 200, content_type, candidate.read_bytes()

    if path.startswith('/api/workflows/') and '/apply-recovery/' in path:
        segments = [s for s in path[len('/api/workflows/'):].split('/') if s]
        if len(segments) == 3 and segments[1] == 'apply-recovery':
            from src.workflow.session_manager import SessionAuthority
            try:
                return _json_response({'ok':True,'recovery':SessionAuthority(context.store).recovery_status(segments[0],segments[2])})
            except ValueError as exc:
                return _json_response({'ok':False,'error':str(exc)},404)
    if path == "/api/apply-sessions":
        return _json_response(ui_data._canonical_apply_sessions(context.store))

    if path == "/api/health":
        payload = ui_data.health_payload(context.store, context.approval_service)
        payload.update({"product": "global-career-engine", "execution_mode": "UI", "telegram_from_ui": telegram_notifications_enabled()})
        return _json_response(payload)

    if path == "/api/home":
        return _json_response(ui_data.home_payload(context.store, context.approval_service, job_lookup=context.job_lookup))

    if path == "/api/approvals":
        return _json_response(ui_data.approvals_payload(context.store, context.approval_service, job_lookup=context.job_lookup, status=str(params.get("status", [""])[0]) or None))

    if path == '/api/answer-vault':
        return _answer_vault_payload()
    if path == "/api/needs-input":
        payload=ui_data.needs_input_payload(context.store, job_lookup=context.job_lookup)
        from src.workflow.question_sessions import saved_summaries
        payload['saved_answers']=saved_summaries(context.store)
        return _json_response(payload)

    if path.startswith("/api/needs-input/") and path.endswith("/draft"):
        question_id = path[len("/api/needs-input/") : -len("/draft")].strip("/")
        workflow_id = (parse_qs(query or "").get("workflow_id") or [""])[0]
        return _get_question_draft(question_id, workflow_id)

    if path == '/api/option-mismatches':
        return _json_response(ui_data.option_mismatch_analytics_payload(context.store, job_lookup=context.job_lookup))

    if path == "/api/capabilities":
        return _json_response(ui_data.capabilities_payload())

    if path == "/api/discovery/settings":
        last=_decode_discovery_run(context.store.last_discovery_run())
        return _json_response({**discovery_settings.settings_payload(),'last_provider_outcomes':(last or {}).get('per_provider',{}),**discovery_health_payload(context.store)})
    if path == "/api/discovery/health":
        return _json_response({'ok':True,**discovery_health_payload(context.store)})
    if path == '/api/discovery/draft':
        from src.etl.discovery.scopes import read_draft
        return _json_response({'ok':True,**read_draft(context.store,str(params.get('profile_id',[''])[0]))})

    if path == "/api/autopilot/settings":
        return _json_response(autopilot.autopilot_settings_payload())

    if path == "/api/daily-use":
        return _json_response(daily_use.usage_summary())

    if path == "/api/discovery/summary":
        return _discovery_summary(params)

    if path == "/api/discovery/jobs":
        return _discovery_jobs(params)
    if path == '/api/discovery/opportunity':
        opportunity = get_ui_workflow_context().store.get_opportunity((params.get('opportunity_id') or [''])[0])
        return _json_response({'ok': True, **opportunity} if opportunity else
                              {'ok': False, 'error': 'Opportunity is unavailable.'}, 200 if opportunity else 404)

    if path == "/api/discovery/profiles":
        return _discovery_profiles()

    if path == "/api/discovery/xray/preview":
        return _discovery_xray_preview(params)

    if path == "/api/graph":
        return _json_response({"ok": True, "graph": graph_metadata()})

    if path == "/api/recovery":
        payload = ui_data.recovery_inspection_payload(context.store, context.approval_service)
        payload.setdefault("ok", True)
        return _json_response(payload)

    # W9 (H7): the orphaned /api/grid/jobs* surface is deleted. /api/workflows
    # is the canonical grid contract (same projection, richer row fields).

    if path.startswith("/api/intake/operations/"):
        with context.store._read() as conn:
            operation=conn.execute('SELECT * FROM intake_operations WHERE operation_id=? AND owner=?',(path.rsplit('/',1)[-1],'local')).fetchone()
        if operation is None:return _json_response({'ok':False,'error':'Operation unavailable.'},404)
        return _json_response({**json.loads(operation['result_json']),'operation_status':operation['status'],'error':operation['error']})

    if path.startswith("/api/jobs/import-batches/"):
        from src.workflow.file_intake import receipt
        from src.workflow.intake_coordinator import IntakeConflict
        try:return _json_response(receipt(context.store,path.rsplit("/",1)[-1]))
        except IntakeConflict as exc:return _json_response({"ok":False,"error":str(exc)},exc.status)

    if path == "/api/intake/profiles":
        from src.workflow.intake_profiles import eligible
        from src.workflow.intake_coordinator import IntakeConflict
        try:return _json_response({"ok":True,"profiles":eligible(params.get("destination_country_code",[""])[0])})
        except IntakeConflict as exc:return _json_response({"ok":False,"error":str(exc)},exc.status)

    if path == "/api/resumes":
        return _json_response(_resume_rows())

    if path == "/api/resumes/export-csv":
        return _export_resumes_csv()

    if path == "/api/workflows/export-csv":
        return _export_workflows_csv()

    if path in {"/api/jobs/import-template", "/api/jobs/import-template.csv"}:
        from src.etl.file_importer import template_csv

        return 200, "text/csv; charset=utf-8", template_csv()

    if path == "/api/jobs/import-template.xlsx":
        from src.etl.file_importer import template_xlsx

        return 200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", template_xlsx()

    if path.startswith("/api/artifacts/"):
        from src.workflow.artifacts import ARTIFACT_ROOT

        rel = path[len("/api/artifacts/") :].strip("/")
        root = ARTIFACT_ROOT.resolve()
        candidate = (ARTIFACT_ROOT / rel).resolve()
        if not str(candidate).startswith(str(root) + os.sep) or not candidate.is_file():
            return _json_response({"ok": False, "error": "artifact not found"}, 404)
        content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
        if candidate.suffix.lower() == ".md":
            content_type = "text/markdown; charset=utf-8"
        return 200, content_type, candidate.read_bytes()

    if path.startswith("/api/source-jobs/"):
        job_id = path[len("/api/source-jobs/"):].strip("/")
        job = next((row for row in context.store.list_jobs() if str(row.get("job_id")) == job_id), None)
        if job is None:
            return _json_response({"ok": False, "error": "source job not found"}, 404)
        try:
            record = json.loads(job.get("payload_json") or "{}")
        except (ValueError, TypeError):
            record = {}
        return _json_response({
            "ok": True, "record_type": "source_job", "job_id": job_id, "workflow_id": None,
            "job": {"company": job.get("company", ""), "title": job.get("title", ""), "url": job.get("url", "")},
            "country": record.get("country") or "",
            "destination_country_code": record.get("destination_country_code") or record.get("country") or "",
            "template_region": record.get("target_country") or "",
            "status": "IMPORTED", "status_detail": "Not started", "approvals": [],
            "source": {"url": job.get("url", ""), "text": record.get("job_description") or record.get("description") or ""},
            "available_actions": ["inspect_source", "start_workflow"],
        })

    if path == "/api/workflows":
        try:
            page_number = max(1, int(params.get("page", ["1"])[0]))
            page_size = max(1, min(200, int(params.get("page_size", ["200"])[0])))
        except (ValueError, TypeError):
            return _json_response({"ok": False, "error": "page and page_size must be integers"}, 400)
        return _json_response(_workflow_rows_payload(
            context,
            sort=str(params.get("sort", ["updated_at"])[0] or "updated_at"),
            direction=str(params.get("dir", ["desc"])[0] or "desc"),
            page=page_number, page_size=page_size, complete=params.get("collection", [""])[0] == "complete",
        ))

    if path.startswith("/api/workflows/"):
        segments = [s for s in path[len("/api/workflows/") :].split("/") if s]
        if len(segments) == 2 and segments[1] == "application":
            payload = ui_data.application_payload(context.store, context.approval_service, segments[0], job_lookup=context.job_lookup)
            return _json_response(payload, 200 if payload.get("ok") else 404)
        if len(segments) == 2 and segments[1] == "proof":
            # W7 (A.2.3): read-only structured proof JSON for the drawer panel.
            payload = ui_data.proof_payload(context.store, segments[0], job_lookup=context.job_lookup)
            return _json_response(payload, 200 if payload.get("ok") else 404)
        if len(segments) == 2 and segments[1] == "render-spec":
            return _render_spec_payload(context.store, segments[0])
        if len(segments) == 2 and segments[1] == "pipeline":
            # W8 (G19): server-side pipeline payload — stages/attempts, invocation
            # summaries, policy flags, alignment gauge, tailoring verdict.
            payload = ui_data.pipeline_payload(context.store, segments[0], job_lookup=context.job_lookup)
            return _json_response(payload, 200 if payload.get("ok") else 404)
        if len(segments) == 2 and segments[1] == "review":
            payload = ui_data.job_detail(context.store, context.approval_service, segments[0], job_lookup=context.job_lookup)
            return _json_response(payload, 200 if payload.get("ok") else 404)
        if len(segments) == 2 and segments[1] == "resume-preview.pdf":
            # Operator preview: render (or reuse; recording is content-idempotent)
            # the review-only tailored PDF from the latest persisted draft and
            # stream it back, so the resume pane can open the local PDF even
            # before the worker finalizes the workflow.
            store = context.store
            if not store.latest_resume_draft(segments[0]):
                return _json_response({"ok": False, "error": "no tailored resume draft for this workflow"}, 404)
            from src.workflow.artifacts import generate_resume_pdf

            result = generate_resume_pdf(store, segments[0], review_only=True)
            if not result.get("ok"):
                return _json_response({"ok": False, "error": str(result.get("error") or "resume render failed")}, 409)
            pdf_path = Path(str(result.get("pdf_path") or ""))
            if not pdf_path.is_file():
                return _json_response({"ok": False, "error": "resume render produced no file"}, 500)
            return 200, "application/pdf", pdf_path.read_bytes()
        workflow_id = path[len("/api/workflows/") :].strip("/")
        payload = ui_data.job_detail(context.store, context.approval_service, workflow_id, job_lookup=context.job_lookup)
        return _json_response(payload, 200 if payload.get("ok") else 404)

    return _json_response({"ok": False, "error": "route not found"}, 404)


def route_post(path: str, body: dict[str, Any] | None = None, headers: Any = None) -> tuple[int, str, bytes]:
    headers = _request_headers(headers)
    body = body or {}
    if _CONTEXT is not None and isinstance(_CONTEXT.store, WorkflowStore) and _CONTEXT.store.is_restore_drill():
        return _json_response({"ok": False, "error": "Restore drill workflow state is read-only"}, 409)
    connected = _phase4_workflow_route(path, write=True)
    if connected:
        try:
            return _phase4_tracking_write(get_ui_workflow_context().store, connected[0], body)
        except ValueError as exc:
            return _json_response({"ok": False, "error": str(exc)}, 400)
    if path == "/api/recovery/expire-leases":
        context = get_ui_workflow_context()
        expired = context.store.expire_leases()
        payload = ui_data.recovery_inspection_payload(context.store, context.approval_service)
        payload.setdefault("ok", True)
        payload["action_result"] = {"ok": True, "action": "expire_leases", "expired": expired, "actor": str(body.get("actor") or "ui")}
        return _json_response(payload)
    if path == "/api/workflows/start":
        return _start_workflow(body)
    if path == "/api/discovery/jobs/import":
        return _discovery_import(body)
    if path == '/api/discovery/opportunity/decision':
        store = get_ui_workflow_context().store
        try:
            kind = str(body.get('kind') or '')
            reason = str(body.get('reason') or '')
            if kind == 'reverse':
                decision = store.reverse_opportunity_decision(str(body.get('decision_id') or ''), actor='local-owner', reason=reason)
            else:
                evidence = body.get('evidence')
                if not isinstance(evidence, list) or any(not isinstance(ref, str) for ref in evidence):
                    raise ValueError('evidence must be a list of reference strings')
                decision = store.decide_opportunity(kind, str(body.get('opportunity_id') or ''),
                    str(body.get('related_id') or ''), actor='local-owner', reason=reason, evidence=evidence)
            return _json_response({'ok': True, 'decision_id': decision})
        except ValueError as exc:
            return _json_response({'ok': False, 'error': str(exc)}, 409)
    if path == "/api/discovery/jobs/skip":
        return _discovery_skip(body)
    if path == "/api/discovery/run":
        return _discovery_run(body)
    if path == "/api/discovery/profiles":
        return _discovery_profile_upsert(body)
    if path == '/api/discovery/profiles/source':
        return _discovery_profile_source(body)
    if path == '/api/discovery/draft':
        from src.etl.discovery.scopes import write_draft
        try:
            profile=str(body.get('profile_id') or '')
            return _json_response({'ok':True,**write_draft(get_ui_workflow_context().store,profile,body.get('content',{}),body.get('revision'))})
        except ValueError as exc:return _json_response({'ok':False,'error':str(exc)},409)
    if path == "/api/settings/ats-mode":
        enabled = bool(body.get("enabled"))
        settings = ui_data.save_ui_settings({"ats_mode": enabled})
        return _json_response({"ok": True, "ats_mode": bool(settings.get("ats_mode"))})
    if path == "/api/discovery/settings":
        try:
            discovery_settings.save_discovery_settings(body,enforce_locks=True)
        except ValueError as exc:
            from src.workflow.settings_store import SettingsConflict
            return _json_response({"ok": False, "error": str(exc)}, 409 if isinstance(exc, SettingsConflict) else 400)
        return _json_response(discovery_settings.settings_payload())
    if path == "/api/autopilot/settings":
        try:
            autopilot.save_autopilot_settings(body)
        except ValueError as exc:
            from src.workflow.settings_store import SettingsConflict
            return _json_response({"ok": False, "error": str(exc)}, 409 if isinstance(exc, SettingsConflict) else 400)
        return _json_response(autopilot.autopilot_settings_payload())
    if path == "/api/autopilot/preview":
        return _autopilot_preview()
    if path == "/api/jobs/import-preview":return _file_intake("preview",body)
    if path == "/api/jobs/import-confirm":return _file_intake("confirm",body)
    if path == "/api/jobs/import-file":
        return _import_file(body)
    if path == "/api/resumes/upload":
        return _upload_resume(body)
    if path == "/api/approvals/resolve":
        return _resolve_approval(body)
    if path.startswith("/api/approvals/"):
        segments = [s for s in path[len("/api/approvals/") :].split("/") if s]
        if len(segments) == 2 and segments[1] == "resolve":
            return _resolve_approval({**body, "approval_id": segments[0]})
    if path == '/api/needs-input/snapshot':
        from src.workflow.question_sessions import capture
        context=get_ui_workflow_context()
        status,result=capture(context.store,body)
        return _json_response(result,status)
    if path == "/api/needs-input/answer-batch":
        return _answer_needs_input_batch(body)
    if path.startswith("/api/needs-input/"):
        segments = [s for s in path[len("/api/needs-input/") :].split("/") if s]
        if len(segments) == 2 and segments[1] == "answer":
            return _answer_needs_input(segments[0], body)
        if len(segments) == 2 and segments[1] == "draft":
            return _save_question_draft(segments[0], body)
        if len(segments) == 2 and segments[1] == "suggest":
            return _suggest_for_question(segments[0], body)
        if len(segments) == 2 and segments[1] == "dismiss-suggestion":
            return _dismiss_suggestion(segments[0], body)
    if path == "/api/answer-vault":
        return _answer_vault_payload()
    if path == '/api/answer-vault/edit':
        from src.workflow.vault_control import edit
        from src.workflow.application_questions import ApplicationQuestionError
        from src.agents.answer_vault import VaultError
        context=get_ui_workflow_context()
        try:
            status,result=edit(context.store,body)
        except (ValueError,ApplicationQuestionError,VaultError) as exc:
            return _json_response({'ok':False,'error':str(exc)},409)
        return _json_response(result,status)
    if path == "/api/answer-vault/seed":
        return _seed_vault(body)
    if path == '/api/answer-vault/reuse-policy':
        from src.agents.answer_vault import profile_scope_ids
        from src.workflow.application_questions import ApplicationQuestionService, ApplicationQuestionError
        from src.workflow.question_authority import AtomicStore

        context = get_ui_workflow_context()
        profile_id = str(body.get('profile_id') or '')
        try:
            with context.store.transaction() as conn:
                if profile_id and profile_scope_ids(conn, profile_id)[0] == profile_id:
                    raise ApplicationQuestionError('principal-bound answers require Passport or their source application')
                result = ApplicationQuestionService(AtomicStore(context.store, conn)).set_reuse_policy(
                    str(body.get('canonical_key') or ''), country_code=str(body.get('country_code') or ''),
                    mode=str(body.get('mode') or ''), sensitive_authorized=body.get('sensitive_authorized') is True,
                    profile_id=profile_id, purpose=str(body.get('purpose') or ''),
                    actor_id=str(body.get('actor') or 'user'))
            return _json_response({'ok':True,**result})
        except ApplicationQuestionError as exc:
            return _json_response({'ok':False,'error':str(exc)},409)
    if path.startswith("/api/application-plans/"):
        segments = [s for s in path[len("/api/application-plans/") :].split("/") if s]
        if len(segments) == 2 and segments[1] == "submit-approval":
            return _request_application_submit_approval(segments[0])
    if path == "/api/admin/templates/publish":
        return _publish_template(str(body.get("region") or ""), body.get("html"), headers)

    if path == "/api/admin/templates/preview":
        region = str(body.get("region") or "").strip().upper()
        if not _template_admin_authorized(headers):
            return _json_response({"ok": False, "error": "template admin authorization required"}, 403)
        return _preview_template_payload(region, body.get("html"))

    if path.startswith("/api/workflows/"):
        segments = [s for s in path[len("/api/workflows/") :].split("/") if s]
        if len(segments) == 2 and segments[1] in {"render-spec", "font"}:
            return _save_render_spec(segments[0], body)
        if len(segments) == 2 and segments[1] == "material-review":
            from src.workflow.approval_readiness import request_material_review

            context = get_ui_workflow_context()
            expected_digest = body.get("render_spec_digest")
            if expected_digest is not None and not isinstance(expected_digest, str):
                return _json_response({"ok": False, "error": "render_spec_digest must be a string"}, 400)
            try:
                request = request_material_review(context.store, context.approval_service, segments[0],
                                                  expected_render_spec_digest=expected_digest)
            except ValueError as exc:
                return _json_response({"ok": False, "error": str(exc)}, 409)
            row = context.approval_service.get_row(request.approval_id)
            return _json_response({"ok": True, "approval": ui_data.approval_projection(row, store=context.store)})
        if len(segments) == 2 and segments[1] == "apply-recovery":
            context = get_ui_workflow_context()
            from src.workflow.session_manager import SessionAuthority
            try:
                if body.get('action') == 'remove_attachment' and body.get('confirm') is not True:
                    raise ValueError('explicit recovery confirmation required')
                control = SessionAuthority(context.store).request_recovery(
                    segments[0], body.get('action'), generation=body.get('generation'),
                    operation_key=body.get('operation_key'), observation=body.get('observation'))
                return _json_response({'ok':True, 'recovery':control})
            except (ValueError, TypeError) as exc:
                return _json_response({'ok':False, 'error':str(exc)},409)
        if len(segments) == 2 and segments[1] == "apply-control":
            context = get_ui_workflow_context()
            from src.workflow.session_manager import SessionAuthority
            try:
                if isinstance(body.get('generation'),bool) or not isinstance(body.get('generation'),int):
                    raise ValueError('exact integer session generation required')
                control=SessionAuthority(context.store).request_control(segments[0],str(body.get('action') or ''),
                    generation=body['generation'],operation_key=str(body.get('operation_key') or ''))
                return _json_response({'ok':True,'control':control,'status':control['status']})
            except ValueError as exc:
                return _json_response({'ok':False,'error':str(exc)},409)
        if len(segments) == 2 and segments[1] == "run":
            return _run_workflow(segments[0])
        if len(segments) == 2 and segments[1] == "verify-application-destination":
            from src.workflow.application_destination import verify_manual_destination

            if body:
                return _json_response({"ok": False, "error": "Verification uses the saved job URL."}, 400)
            try:
                inspection = verify_manual_destination(get_ui_workflow_context().store, segments[0])
            except ValueError as exc:
                return _json_response({"ok": False, "error": str(exc)}, 409)
            return _json_response({"ok": True, "destination_inspection": inspection})
        if len(segments) == 2 and segments[1] == "go-apply":
            return _go_apply(segments[0], body)
        if len(segments) == 2 and segments[1] == "go-apply-resume":
            return _go_apply(segments[0], {**body, "resume": True})
        if len(segments) == 4 and segments[1] == "approvals" and segments[3] == "resolve":
            return _resolve_approval({**body, "approval_id": segments[2]}, workflow_id_hint=segments[0])
    return _json_response({"ok": False, "error": "route not found"}, 404)


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------


def discovery_health_payload(store) -> dict:
    """The durable schedule health, coverage and deduplicated digest.

    A store without the durable schedule tables (an older database) reports an
    honest empty payload instead of failing the read.
    """
    try:
        from src.workflow import discovery_health

        return {'schedule_health': discovery_health.schedule_health(store),
                'health_digest': discovery_health.health_digest(store)}
    except Exception:  # noqa: BLE001 - health is advisory and never breaks a read
        return {'schedule_health': {}, 'health_digest': {}}


def make_handler() -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def _send(self, result: tuple) -> None:
            if len(result) == 4:
                status, content_type, body, extra_headers = result
            else:
                status, content_type, body = result
                extra_headers = {}
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            response_path = urlparse(self.path).path
            connected_private = _phase4_workflow_route(response_path) is not None
            if connected_private or (response_path.startswith('/api/workflows/') and '/apply-recovery' in response_path):
                self.send_header("Cache-Control", "private, no-store")
            passport_path = passport_web.is_passport_path(response_path)
            private_path = connected_private or passport_path or response_path.startswith(('/api/needs-input','/api/answer-vault')) or (response_path.startswith('/api/workflows/') and response_path.endswith(('/apply-recovery','/apply-control','/material-review'))) or _is_private_render_spec_route(response_path)
            if passport_path:
                self.send_header("Cache-Control", "private, no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("X-Frame-Options", "DENY")
                if response_path in {"/passport", "/passport/"}:
                    self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'none'; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; img-src 'self' data:; script-src 'self'; style-src 'self'")
            if not private_path:
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (extra_headers or {}).items():
                self.send_header(name, value)
            download_names = {
                "/api/discovery/settings": "discovery-settings.json",
                "/api/workflows/export-csv": "applications.csv",
                "/api/resumes/export-csv": "base-resumes.csv",
                "/api/jobs/import-template": "jobs-import-template.csv",
                "/api/jobs/import-template.csv": "jobs-import-template.csv",
                "/api/jobs/import-template.xlsx": "jobs-import-template.xlsx",
            }
            filename = download_names.get(urlparse(self.path).path, "")
            if filename and (str(content_type).startswith("text/csv") or filename.endswith(".xlsx")):
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            if not (passport_path or connected_private) and str(content_type).startswith(("text/html", "text/css", "application/javascript", "text/javascript", "application/json")):
                # Always revalidate page/JS/CSS so a UI update is never served stale.
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _parse_multipart(self, raw: bytes) -> dict[str, Any]:
            """Parse a multipart/form-data request body explicitly.

            Replaces ``cgi.FieldStorage`` (removed in Python 3.13, audit C2) with a
            dependency-free parser that keeps the exact contract the endpoints rely
            on: each field maps to its decoded text value (blank values kept,
            first occurrence wins), and each file part maps to
            ``{"filename", "content_type", "content": bytes}`` with the client's
            filename passed through unmodified.
            """
            content_type = self.headers.get("Content-Type", "")
            ctype, params = _parse_header(content_type)
            boundary = str(params.get("boundary") or "").strip().strip('"')
            if ctype.lower() != "multipart/form-data" or not boundary:
                raise BadRequest("multipart/form-data with a boundary is required")

            delimiter = b"--" + boundary.encode("latin-1")
            body: dict[str, Any] = {}
            # Split on the boundary; the segments between parts are CRLF-framed.
            for segment in raw.split(delimiter)[1:]:
                if segment in (b"--", b"--\r\n") or not segment.strip(b"\r\n"):
                    continue  # closing delimiter or empty segment
                segment = segment[2:] if segment.startswith(b"\r\n") else segment.lstrip(b"\r\n")
                if not segment.endswith(b"\r\n"):
                    segment += b"\r\n"
                header_blob, separator, part_body = segment.partition(b"\r\n\r\n")
                if not separator:
                    continue  # malformed part: no header/body separation
                if part_body.endswith(b"\r\n"):
                    part_body = part_body[:-2]
                disposition_line = ""
                part_ctype = ""
                for header_line in header_blob.decode("utf-8", "replace").split("\r\n"):
                    header_name, _, header_value = header_line.partition(":")
                    header_name = header_name.strip().lower()
                    if header_name == "content-disposition":
                        disposition_line = header_value
                    elif header_name == "content-type":
                        part_ctype = header_value.strip()
                if not disposition_line:
                    continue  # a form-data part always carries Content-Disposition
                disposition, dispparams = _parse_header(disposition_line)
                if disposition != "form-data":
                    continue
                name = str(dispparams.get("name") or "")
                if not name or name in body:
                    continue  # unnamed part, or repeat of an earlier field (first wins)
                filename = dispparams.get("filename")
                if filename is None:
                    body[name] = part_body.decode("utf-8", "replace")
                else:
                    body[name] = {"filename": filename, "content_type": part_ctype, "content": part_body}
            return body

        def _error(self, exc: Exception) -> None:
            import logging

            # Log the full traceback server-side, but never leak paths/SQL
            # internals to the client.
            logging.getLogger("ui.server").exception("request failed: %s", exc)
            payload = json.dumps({"ok": False, "error": "internal error"}).encode("utf-8")
            try:
                self._send((500, "application/json; charset=utf-8", payload))
            except Exception:  # noqa: BLE001 - connection already gone
                pass

        def _client_error(self, status: int, message: str) -> None:
            payload = json.dumps({"ok": False, "error": message}).encode("utf-8")
            try:
                self._send((status, "application/json; charset=utf-8", payload))
            except Exception:  # noqa: BLE001 - connection already gone
                pass

        def _read_body(self) -> dict[str, Any]:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except (TypeError, ValueError):
                raise BadRequest("invalid Content-Length")
            if length > MAX_REQUEST_BODY_BYTES:
                raise RequestTooLarge(f"request body exceeds the {MAX_REQUEST_BODY_BYTES // (1024 * 1024)} MB limit")
            raw = self.rfile.read(length) if length else b""
            content_type = self.headers.get("Content-Type", "")
            if content_type.lower().startswith("multipart/form-data"):
                return self._parse_multipart(raw)
            try:
                body = json.loads(raw or b"{}")
            except json.JSONDecodeError:
                body = {}
            return body if isinstance(body, dict) else {}

        def _is_local_same_origin(self) -> bool:
            origin = self.headers.get("Origin", "")
            host = self.headers.get("Host", "")
            try:
                local_host = urlparse("http://" + host).hostname in {"127.0.0.1", "localhost", "::1"}
            except ValueError:
                return False
            return (
                self.client_address[0] in {"127.0.0.1", "::1"}
                and local_host
                and self.headers.get("Sec-Fetch-Site", "") != "cross-site"
                and (not origin or origin in {"http://" + host, "https://" + host})
            )

        def _allow_connected_api(self, path: str) -> bool:
            if (_phase4_workflow_route(path) is not None or _is_private_render_spec_route(path)) and not self._is_local_same_origin():
                self._client_error(403, "Private workflow APIs require the local same-origin session.")
                return False
            return True

        def do_GET(self) -> None:  # noqa: N802
            try:
                parsed = urlparse(self.path)
                if not self._allow_connected_api(parsed.path):
                    return
                if passport_web.is_passport_path(parsed.path):
                    self._send(passport_web.handle_get(parsed.path, parsed.query, get_ui_workflow_context(), self.headers))
                    return
                if parsed.path.startswith(('/api/needs-input','/api/answer-vault','/api/discovery/opportunity')) or (parsed.path.startswith('/api/workflows/') and '/apply-recovery/' in parsed.path):
                    if not self._is_local_same_origin():
                        self._client_error(403,'Private question and Vault reads require the local same-origin session.');return
                _HEADERS_CONTEXT.headers = self.headers
                self._send(route_get(parsed.path, parsed.query))
            except Exception as exc:  # noqa: BLE001 - never drop the connection silently
                self._error(exc)

        def do_OPTIONS(self) -> None:  # noqa: N802
            if not self._allow_connected_api(urlparse(self.path).path):
                return
            self._send((204, "text/plain; charset=utf-8", b""))

        def do_POST(self) -> None:  # noqa: N802
            try:
                intake_path=urlparse(self.path).path
                if not self._allow_connected_api(intake_path):
                    return
                body=self._read_body()
                if passport_web.is_passport_api(intake_path):
                    self._send(passport_web.handle_post(intake_path, body, get_ui_workflow_context(), self.headers))
                    return
                if intake_path.startswith(('/api/jobs/import-','/api/needs-input/','/api/answer-vault','/api/discovery/','/api/admin/templates/')) or intake_path in {'/api/workflows/start','/api/resumes/upload'} or (intake_path.startswith('/api/workflows/') and intake_path.endswith(('/apply-control','/apply-recovery','/material-review','/render-spec','/font'))):
                    if not self._is_local_same_origin():
                        self._client_error(403,'Intake writes require the trusted local same-origin session.');return
                _HEADERS_CONTEXT.headers = self.headers
                self._send(route_post(urlparse(self.path).path, body))
            except BadRequest as exc:
                self._client_error(400, str(exc))
            except RequestTooLarge as exc:
                self._client_error(413, str(exc))
            except Exception as exc:  # noqa: BLE001 - never drop the connection silently
                self._error(exc)

        def do_PATCH(self) -> None:  # noqa: N802
            try:
                path = urlparse(self.path).path
                if not self._allow_connected_api(path):
                    return
                self._send(route_patch(path, self._read_body()))
            except BadRequest as exc:
                self._client_error(400, str(exc))
            except RequestTooLarge as exc:
                self._client_error(413, str(exc))
            except Exception as exc:  # noqa: BLE001 - never drop the connection silently
                self._error(exc)

        def log_message(self, *args: Any) -> None:  # noqa: D401 - silence default logging
            return

    return Handler


class _UIHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    # Windows' SO_REUSEADDR lets a second server bind the SAME port as a running
    # one, so requests get split between the old (stale) and new process and the
    # UI looks randomly broken after a "restart". Disable it on Windows so a
    # second start fails loudly instead of silently sharing the port.
    allow_reuse_address = os.name != "nt"


def make_server(host: str = "127.0.0.1", port: int = 0, *, context: UIWorkflowContext | None = None) -> ThreadingHTTPServer:
    from src.db.backup import RESTORE_MARKER
    from src.paths import workflow_db_path

    active = context if context is not None else _CONTEXT
    db_path = getattr(active.store, "db_path", None) if active is not None else workflow_db_path()
    if db_path and str(db_path) != ":memory:" and (Path(db_path).resolve().parent / RESTORE_MARKER).exists():
        raise OSError("UI startup refused for an isolated restore drill")
    if context is not None:
        set_ui_workflow_context(context)
    return _UIHTTPServer((host, port), make_handler())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m workflow.ui_server", description="Serve the zero-Telegram UI (loopback).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    ns = parser.parse_args(argv)
    from src.paths import log_state_db_startup

    log_state_db_startup(print, "UI")
    try:
        server = make_server(ns.host, ns.port)
    except OSError as exc:
        print(f"[ui_server] cannot bind {ns.host}:{ns.port} -> {exc}")
        print("[ui_server] Another UI server is likely already running. Stop it (Ctrl+C) first, or start with a different --port.")
        return 1
    print(f"ui=http://{ns.host}:{server.server_address[1]}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:  # pragma: no cover - operator interrupt
        pass
    finally:
        server.server_close()
    return 0


__all__ = [
    "UI_ROOT",
    "UIWorkflowContext",
    "set_ui_workflow_context",
    "get_ui_workflow_context",
    "build_ui_workflow_context",
    "route_get",
    "route_post",
    "route_patch",
    "make_handler",
    "make_server",
    "main",
]
