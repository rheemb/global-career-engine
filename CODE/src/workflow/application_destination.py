"""Read-only verification of a bound application destination and Go Apply checks."""
from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
from datetime import datetime, timezone

from src.etl.discovery.resolution import DestinationResolver, PageObservation, validate_resolution
from src.etl.opportunity_identity import RequisitionIdentity, source_sighting, url_requisition
from src.workflow.domain import WorkflowStatus


_GREENHOUSE_POSTING = re.compile(r"https://job-boards\.greenhouse\.io/[a-z0-9_-]+/jobs/[0-9]+")


def _source_url(workflow):
    jd = getattr(workflow, "jd", None)
    return jd.source.original_url if jd else ""


def _job_revision(store, workflow, job_lookup=None):
    job_id = getattr(workflow, "job_id", "")
    revision_id = getattr(workflow, "job_revision_id", None)
    lookup = getattr(store, "get_job_revision", None)
    meta = lookup(job_id, revision_id) if revision_id and lookup else None
    if meta is None and job_lookup:
        candidate = job_lookup(job_id) or {}
        if candidate.get("job_revision_id") in (None, "", revision_id):
            meta = candidate
    return meta or {}


def destination_proof(store, workflow, *, job_lookup=None, override="", proof_row=None, lookup_artifact=True):
    """Use workflow-bound destination evidence and revalidate it on every launch."""
    meta = _job_revision(store, workflow, job_lookup)
    value = meta.get("destination_resolution")
    metadata = {}
    if value is None:
        if proof_row is None and lookup_artifact:
            proof_row = next((row for row in reversed(store.list_artifacts(getattr(workflow, "workflow_id", "")))
                              if row.get("kind") == "destination_proof"), None)
        if proof_row:
            metadata = json.loads(proof_row["metadata_json"])
            if (metadata.get("job_id"), metadata.get("job_revision_id")) != (
                getattr(workflow, "job_id", ""), getattr(workflow, "job_revision_id", None)
            ):
                raise ValueError("destination_job_revision_changed")
            value = metadata.get("destination_resolution")
    if value is None:
        raise ValueError("unverified_application_destination:no_destination_proof")
    identity = meta.get("destination_identity")
    proof = validate_resolution(value, target_url=override,
                                identity=RequisitionIdentity.model_validate(identity) if identity else None)
    if metadata.get("greenhouse_form_inspection") and proof_row["digest"] != proof.evidence_digest:
        raise ValueError("destination_proof_artifact_digest_mismatch")
    if _source_url(workflow) and _source_url(workflow) not in {
        proof.source_url, proof.posting_url, proof.apply_url, *(page.url for page in proof.evidence)
    }:
        raise ValueError("destination_jd_source_changed")
    return proof, metadata


def _manual_posting(meta, workflow):
    if not meta or meta.get("source") not in {"manual_url", "ui_manual_url"}:
        return ""
    url = _source_url(workflow)
    return url if _GREENHOUSE_POSTING.fullmatch(url) and url in {
        meta.get("original_url"), meta.get("url"), meta.get("apply_url")
    } else ""


def _normal(text):
    return " ".join(str(text or "").split()).casefold()


def _inspect_greenhouse(url):
    from src.etl.jd_extraction import browser_observation

    try:
        return browser_observation(url, greenhouse_form=True)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("posting_browser_timeout") from exc
    except OSError as exc:
        raise ValueError("posting_browser_unavailable") from exc


def verify_manual_destination(store, workflow_id, *, inspect=_inspect_greenhouse):
    """Observe a public form by GET and bind the proof without changing the draft."""
    workflow = (store.load_graph_state(workflow_id) or {}).get("workflow")
    if workflow is None:
        raise ValueError("workflow_not_found")
    meta = _job_revision(store, workflow)
    url = _manual_posting(meta, workflow)
    if not url:
        raise ValueError("manual_greenhouse_posting_not_bound_to_workflow_revision")
    if meta.get("destination_resolution") is not None:
        raise ValueError("workflow_already_has_job_revision_destination_evidence")
    observed = inspect(url)
    if error := observed.get("error"):
        reason = str(error).splitlines()[0]
        if not re.fullmatch(r"[A-Za-z0-9_:-]{1,100}", reason):
            reason = "posting_browser_navigation_failed"
        raise ValueError(reason)
    if observed.get("statusCode") != 200:
        raise ValueError("posting_http_" + str(observed.get("statusCode") or "unavailable"))
    final_url, form_url = observed.get("finalUrl"), observed.get("action")
    if final_url != url:
        raise ValueError("posting_tenant_or_requisition_changed")
    if not form_url:
        raise ValueError("application_form_not_observed")
    if form_url != url:
        raise ValueError("application_form_tenant_or_requisition_changed")
    heading = _normal(observed.get("heading"))
    title = _normal(observed.get("title"))
    company = _normal(meta.get("company"))
    if not heading or not company or title != f"job application for {heading} at {company}":
        raise ValueError("posting_employer_identity_not_observed")
    if _normal(meta.get("title")) not in {heading, title}:
        raise ValueError("posting_role_does_not_match_saved_job_revision")
    body = str(observed.get("body") or "").strip()
    if len(body) < 200:
        raise ValueError("posting_description_not_observed")
    fields = [
        {"label": field["label"], "type": field["type"], "required": field["required"]}
        for field in observed.get("fields", [])
        if isinstance(field, dict) and isinstance(field.get("label"), str)
        and 0 < len(field["label"]) <= 1200 and isinstance(field.get("type"), str)
        and isinstance(field.get("required"), bool)
    ]
    if (not any(_normal(field["label"]) == "email" for field in fields)
            or not any(field["type"] == "file" for field in fields)):
        raise ValueError("application_form_controls_not_observed")

    issuer, requisition = url_requisition(form_url)
    bound_identity = meta.get("destination_identity")
    identity = RequisitionIdentity.model_validate(bound_identity) if bound_identity else RequisitionIdentity(
        employer_id=issuer, issuer=issuer, requisition_id=requisition,
    )
    if (identity.issuer, identity.requisition_id) != (issuer, requisition):
        raise ValueError("destination_identity_changed")
    jd_ref = "sha256:" + hashlib.sha256(body.encode()).hexdigest()
    inspected_digest = hashlib.sha256(json.dumps({
        "url": url, "action": form_url, "title": title, "jd_ref": jd_ref, "fields": fields,
    }, sort_keys=True).encode()).hexdigest()
    now = datetime.now(timezone.utc)
    page = PageObservation(
        url=url, observed_at=now, reference="greenhouse-form:" + inspected_digest,
        content_sha256=inspected_digest, identity=identity, jd_refs=(jd_ref,),
        kind="application", method="rendered",
    )
    source = source_sighting(provider="manual_url", source_url=url, jd_refs=(jd_ref,), observed_at=now)
    result = DestinationResolver(fetcher=lambda _: page).resolve(source, expected_identity=identity)
    if not result.application_verified:
        raise ValueError(result.reason_code)

    from src.db.workflow_store import decode_graph_state

    with store.transaction() as conn:
        row = conn.execute("SELECT state_json FROM workflow_runs WHERE workflow_id = ?", (workflow_id,)).fetchone()
        current = (decode_graph_state(row["state_json"]) if row else {}).get("workflow")
        if current is None or (current.job_id, current.job_revision_id, _source_url(current)) != (
            workflow.job_id, workflow.job_revision_id, url
        ):
            raise ValueError("destination_job_revision_changed_during_inspection")
        store.record_artifact(
            workflow_id, "destination_proof", digest=result.evidence_digest,
            ref=page.reference, metadata={
                "job_id": current.job_id, "job_revision_id": current.job_revision_id,
                "destination_resolution": result.model_dump(mode="json"),
                "greenhouse_form_inspection": fields,
            }, connection=conn,
        )
    return {"status": result.state.value, "url": result.apply_url, "expires_at": result.expires_at.isoformat(),
            "digest": result.evidence_digest, "questions": fields}


def application_start_gate(store, state, *, job_lookup=None, resume=False, min_alignment=None,
                           proof_row=None, lookup_artifact=True, include_inspection=False):
    from src.workflow.graph import DEFAULT_MIN_JD_ALIGNMENT

    workflow = state["workflow"]
    proof_error, proof_digest, inspection = "", "", {}
    try:
        proof, metadata = destination_proof(store, workflow, job_lookup=job_lookup,
                                            proof_row=proof_row, lookup_artifact=lookup_artifact)
        proof_digest = proof.evidence_digest
        if include_inspection and metadata.get("greenhouse_form_inspection"):
            inspection = {"url": proof.apply_url, "expires_at": proof.expires_at.isoformat(),
                          "questions": metadata["greenhouse_form_inspection"]}
    except ValueError as exc:
        reason = str(exc)
        proof_error = reason if re.fullmatch(r"[a-z_]+(?::[a-z_]+)?", reason) else "invalid_destination_proof"

    blockers = []
    if proof_error:
        label = "Destination proof expired or future-dated" if proof_error == "destination_proof_expired_or_future" else "Destination URL unverified"
        blockers.append("Application blocked: " + label)
    report = state.get("alignment_report")
    score = report.get("aggregate_score") if isinstance(report, dict) else getattr(report, "aggregate_score", None)
    floor = 100 * (DEFAULT_MIN_JD_ALIGNMENT if min_alignment is None else min_alignment)
    report_revision = report.get("job_revision_id") if isinstance(report, dict) else getattr(report, "job_revision_id", None)
    if report_revision and report_revision != workflow.job_revision_id:
        blockers.append("Application blocked: JD alignment belongs to a different job revision")
    elif not isinstance(score, (int, float)) or isinstance(score, bool) or not math.isfinite(score):
        blockers.append("Application blocked: JD alignment unavailable")
    elif score < floor:
        blockers.append(f"Application blocked: JD alignment below threshold ({score:g}%)")
    allowed_states = {WorkflowStatus.PDF_GENERATED}
    if resume:
        allowed_states.update({WorkflowStatus.NEEDS_INPUT})
    ready = workflow.status in allowed_states
    if not ready:
        blockers.append("Application blocked: Approved résumé PDF is required")
    return {
        "go_apply_available": not blockers,
        "application_blockers": blockers,
        "destination_error": proof_error,
        "destination_proof_digest": proof_digest,
        "destination_verification_available": bool(include_inspection and _manual_posting(
            _job_revision(store, workflow), workflow
        )),
        "destination_inspection": inspection,
    }
