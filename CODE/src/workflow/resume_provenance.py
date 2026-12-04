"""Explicit tailored-version/approval/PDF binding; read-only validation."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any


#: The durable approval row that authorizes a tailored resume upload. A row
#: only authorizes while it is still ``APPROVED``: a revision that was
#: superseded between two reads is therefore never accepted.
APPROVED_PACKAGE_STATUS = "APPROVED"
CHANGED_PACKAGE_BYTES = {"Package PDF bytes changed.", "Package HTML bytes changed.",
                         "Package base-resume bytes changed."}


def retire_changed_material(store: Any, workflow_id: str, binding: dict[str, Any]) -> None:
    """Retire the exact approval after an observed byte change, preserving its decision."""
    from src.workflow.domain import utc_now
    from src.workflow.question_authority import AtomicStore

    approval_id = binding.get("approval_id")
    revision = binding.get("approval_revision")
    stamp = utc_now()
    with store.transaction() as conn:
        updated = conn.execute(
            """UPDATE approvals SET status='SUPERSEDED', superseded_at=?, updated_at=?
               WHERE approval_id=? AND request_revision=? AND workflow_id=?
                 AND approval_type='RESUME' AND requested_action='approve_tailored_resume'
                 AND status='APPROVED'""",
            (stamp, stamp, approval_id, revision, workflow_id),
        )
        if updated.rowcount:
            conn.execute(
                "UPDATE execution_grants SET revoked_at=?, revoked_reason='approved material bytes changed' "
                "WHERE approval_id=? AND revoked_at=''",
                (stamp, approval_id),
            )
            AtomicStore(store, conn).record_workflow_events(workflow_id, [{
                "event_type": "RESUME_MATERIAL_BYTES_CHANGED", "approval_id": approval_id,
                "approval_revision": revision,
            }])


def approved_approval_row(
    store: Any,
    workflow_id: str,
    digest: str,
    *,
    approval_id: str = "",
) -> dict[str, Any] | None:
    """One authoritative read of the current approved package approval.

    With ``approval_id`` the read is restricted to that exact approval; without
    it the current approved approval for the tailored digest is selected. The
    read never returns a row that is not ``APPROVED``, so a row superseded
    between this read and a later one is rejected by the later read.
    """
    with store._read() as conn:
        if approval_id:
            row = conn.execute(
                "SELECT * FROM approvals WHERE approval_id = ? AND status = ?",
                (approval_id, APPROVED_PACKAGE_STATUS),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM approvals WHERE workflow_id = ? AND approval_type = 'RESUME' AND status = ? "
                "AND requested_action = 'approve_tailored_resume' AND artifact_digest = ? "
                "ORDER BY resolved_at DESC, approval_id DESC LIMIT 1",
                (workflow_id, APPROVED_PACKAGE_STATUS, digest),
            ).fetchone()
    return dict(row) if row is not None else None


def unique_resume_versions(versions):
    """Coalesce replayed references while retaining conflicting provenance."""
    seen = set()
    unique = []
    for version in versions:
        record = version if isinstance(version, dict) else version.model_dump(mode="json")
        key = json.dumps({k: v for k, v in record.items() if k != "created_at"}, sort_keys=True)
        if key not in seen:
            seen.add(key)
            unique.append(version)
    return unique


def matching_tailored_versions(workflow: Any, digest: str):
    versions = unique_resume_versions(workflow.resume_versions)
    matches = [version for version in versions if version.digest == digest
               and version.kind.value == 'TAILORED' and version.workflow_id == workflow.workflow_id
               and version.job_revision_id == workflow.job_revision_id]
    if len(matches) == 1 and sum(version.version_id == matches[0].version_id for version in versions) == 1:
        return matches
    return []


def resume_binding(store: Any, workflow: Any, draft: dict[str, Any]) -> dict[str, Any]:
    from src.agents.resume_tailoring import ResumeDraft, draft_digest

    try:
        parsed = ResumeDraft.model_validate(draft)
        if not workflow.selected_profile_id:
            return {'status': 'unbound', 'reason': 'selected profile identity is required'}
        actual = draft_digest(parsed.sections, parsed.claims, country=parsed.country,
                              template_version=parsed.template_version)
        if (parsed.workflow_id != workflow.workflow_id or parsed.digest != actual
                or parsed.job_revision_id != workflow.job_revision_id):
            return {'status': 'unbound', 'reason': 'draft identity or digest does not match workflow'}
        versions = matching_tailored_versions(workflow, actual)
        if len(versions) != 1:
            return {'status': 'unbound', 'reason': 'unique matching tailored version is required'}
        approval = approved_approval_row(store, workflow.workflow_id, actual)
        if approval is None:
            # A row that exists but is no longer APPROVED was retired by a
            # newer revision: the material authority changed, it did not
            # simply never exist.
            from src.workflow.approval_readiness import MATERIAL_AUTHORITY_CHANGED
            with store._read() as conn:
                retired = conn.execute(
                    "SELECT 1 FROM approvals WHERE workflow_id = ? AND approval_type = 'RESUME' "
                    "AND requested_action = 'approve_tailored_resume' AND artifact_digest = ? LIMIT 1",
                    (workflow.workflow_id, actual),
                ).fetchone()
            if retired is not None:
                return {'status': 'unbound', 'reason': MATERIAL_AUTHORITY_CHANGED}
            return {'status': 'unbound', 'reason': 'matching tailored-resume approval is required'}
        from src.workflow.approval_readiness import MATERIAL_REVIEW_REQUIRED, context, package_has_current_qa
        if not package_has_current_qa(context(approval).get('extra', {}).get('package')):
            return {'status': 'unbound', 'reason': MATERIAL_REVIEW_REQUIRED}
        if parsed.profile_version != workflow.candidate_profile_version:
            return {'status': 'unbound', 'reason': 'draft profile version differs from workflow'}
        if workflow.candidate_evidence_version and parsed.evidence_version != workflow.candidate_evidence_version:
            return {'status': 'unbound', 'reason': 'draft evidence version differs from workflow'}
        from src.workflow.artifacts import render_spec_digest, render_spec_from_draft

        spec = render_spec_from_draft(draft)
        return {'status': 'bound', 'workflow_id': workflow.workflow_id,
                'job_revision_id': workflow.job_revision_id, 'resume_version_id': versions[0].version_id,
                'tailored_digest': actual, 'draft_id': parsed.draft_id,
                'profile_id': workflow.selected_profile_id, 'profile_version': parsed.profile_version,
                'evidence_version': parsed.evidence_version, 'approval_id': approval['approval_id'],
                'approval_revision': int(approval.get('request_revision') or 1),
                'render_spec': spec, 'render_spec_digest': render_spec_digest(spec)}
    except (ValueError, TypeError, AttributeError, KeyError, sqlite3.Error):
        return {'status': 'unbound', 'reason': 'complete draft/version/approval evidence is unavailable'}


def verify_resume_binding(
    store: Any, workflow: Any, artifact: dict[str, Any] | None, *, retire_changed: bool = False,
) -> tuple[bool, str]:
    if not artifact or artifact.get('kind') != 'resume_pdf' or artifact.get('workflow_id') != workflow.workflow_id:
        return False, 'same-workflow resume PDF is required'
    try:
        metadata = json.loads(artifact.get('metadata_json') or '{}')
        pinned = metadata.get('resume_binding') or {}
        current = resume_binding(store, workflow, store.latest_resume_draft(workflow.workflow_id) or {})
        if current.get('status') != 'bound':
            return False, str(current.get('reason') or 'A fresh material review is required.')
        if pinned != current:
            return False, 'Resume PDF is not pinned to the current approved tailored version. Request fresh review.'
        # Re-verify the exact approval that was bound. A row that was
        # superseded between the binding read and this read is not APPROVED
        # any more and must not authorize preparation.
        row = approved_approval_row(store, workflow.workflow_id, current['tailored_digest'],
                                    approval_id=current['approval_id'])
        if row is None:
            return False, 'The approved material review is no longer current. Request a fresh material review.'
        if int(row.get('request_revision') or 1) != int(current.get('approval_revision') or 1):
            return False, 'The approved material revision changed. Request a fresh material review.'
        path = Path(artifact.get('ref') or '')
        if not path.is_file():
            return False, 'pinned resume PDF file is missing'
        with path.open('rb') as stream:
            digest = 'sha256:' + hashlib.file_digest(stream, 'sha256').hexdigest()
        if digest != artifact.get('digest'):
            if retire_changed:
                retire_changed_material(store, workflow.workflow_id, current)
            return False, 'Pinned resume PDF bytes differ from the artifact manifest. Request a fresh material review.'
        from src.workflow.approval_readiness import MATERIAL_REVIEW_REQUIRED, context, package_has_current_qa, readiness
        package = (context(row).get('extra') or {}).get('package')
        if not package_has_current_qa(package):
            return False, MATERIAL_REVIEW_REQUIRED
        check = readiness(store, dict(row))
        if not check['ready']:
            if retire_changed and CHANGED_PACKAGE_BYTES.intersection(check["blockers"]):
                retire_changed_material(store, workflow.workflow_id, current)
            return False, '; '.join(check['blockers'])
        if package.get('pdf_digest') != digest or package.get('ref') != artifact.get('ref'):
            return False, 'PDF differs from the exact package-approved bytes. Request a fresh material review.'
        return True, ''
    except (ValueError, TypeError, AttributeError, OSError, sqlite3.Error):
        return False, 'resume PDF provenance could not be verified'
