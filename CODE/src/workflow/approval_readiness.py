"""Shared S5 gate identity/readiness. Reads never grant authority or actuate a portal."""
from __future__ import annotations
import hashlib,json
from datetime import datetime,timezone
from pathlib import Path
from typing import Any
from src.workflow.question_authority import revision,digest

FINAL_OBSERVATION_MAX_SECONDS=900
MATERIAL_REVIEW_REQUIRED = "Current material QA and exact-byte approval are required. Request a fresh material review."
#: The accepted material approval is no longer the current authority (it was
#: superseded, its revision changed, or its bytes changed). Actuation stops
#: with this explicit reason instead of promoting stale bytes.
MATERIAL_AUTHORITY_CHANGED = "The approved material review is no longer current. Request a fresh material review."
#: A font/template-revision change is a new render specification. Old reviewed
#: bytes cannot authorize it even when the tailored fact payload is unchanged.
RENDER_SPEC_CHANGED = "The selected résumé font or template revision changed. Request a fresh material review."

def gate_kind(row):
    kind=str(row.get('approval_type') or '');action=str(row.get('requested_action') or '')
    if kind=='RESUME':return {'review_candidate_match':'MATCH','approve_tailored_resume':'RESUME_PACKAGE'}.get(action,'RESUME_OTHER')
    return 'FINAL_SUBMIT' if kind=='APPLICATION_SUBMIT' else kind or 'UNKNOWN'

def context(row):
    try:return json.loads(row.get('context_json') or '{}')
    except (ValueError,TypeError):return {}

def file_digest(path):
    with Path(path).open('rb') as stream:return 'sha256:'+hashlib.file_digest(stream,'sha256').hexdigest()

def package_has_current_qa(package) -> bool:
    if not isinstance(package, dict):
        return False
    qa = package.get("material_qa")
    return (
        isinstance(qa, dict) and qa.get("schema") == 1 and qa.get("text_match") is True
        and qa.get("width_checked") is True and type(qa.get("pages")) is int and qa["pages"] > 0
        and bool(package.get("ref") and package.get("html_ref") and package.get("review_artifact_id"))
        and bool(qa.get("pdf_digest") and qa["pdf_digest"] == package.get("pdf_digest"))
        and bool(qa.get("html_digest") and qa["html_digest"] == package.get("html_digest"))
        and isinstance(qa.get("fact_scope_digest"), str) and bool(qa["fact_scope_digest"])
    )

def material_review_artifact(store, workflow_id, package):
    if not package_has_current_qa(package):
        return None
    for artifact in store.list_artifacts(workflow_id):
        if (artifact.get("artifact_id"), artifact.get("kind"), artifact.get("ref"), artifact.get("digest")) != (
            package["review_artifact_id"], "resume_review_pdf", package["ref"], package["pdf_digest"],
        ):
            continue
        metadata = json.loads(artifact.get("metadata_json") or "{}")
        if (metadata.get("material_qa"), metadata.get("html_artifact"), metadata.get("html_digest"),
            metadata.get("base_resume"), metadata.get("base_resume_digest")) == (
            package["material_qa"], package["html_ref"], package["html_digest"],
            package.get("base_ref"), package.get("base_digest"),
        ):
            return artifact
    return None

def questions_snapshot(store,wf):
    from src.workflow.application_questions import ApplicationQuestionService
    service=ApplicationQuestionService(store)
    from src.workflow.answer_learning import experience_resolution_provenance
    provenance=experience_resolution_provenance(store,wf)
    return {q['question_id']:(digest({'question':revision(q),'experience_refs':provenance[q['question_id']]['fact_references']})
                             if provenance.get(q['question_id'],{}).get('fact_references') else revision(q))
            for q in service.list_questions(wf) if q.get('status')!='superseded'}

def resume_evidence_ids(draft):
    ids = {eid for section in draft.sections for bullet in section.bullets for eid in bullet.evidence_ids}
    ids.update(eid for claim in draft.claims for eid in getattr(claim, 'evidence_ids', ()) or ())
    return ids


def passport_blockers(store,draft):
    """Current Passport fact authority for evidence actually cited by the draft."""
    if not draft:return []
    from src.agents.resume_tailoring import ResumeDraft
    from src.workflow.passport import fact_authority_blockers
    try:parsed=draft if isinstance(draft,ResumeDraft) else ResumeDraft.model_validate(draft)
    except (ValueError,TypeError):return []
    return fact_authority_blockers(store, resume_evidence_ids(parsed), permitted_use='resume',
                                   country=parsed.country, workflow_id=parsed.workflow_id)

def final_observation(store,wf,preparation):
    """Called only after the normal browser verifier has checked the final page."""
    from src.workflow.domain import utc_now
    return {'observed_at':utc_now(),'review_verified':bool(getattr(preparation,'review_verified',False)),
            'fingerprint':str(getattr(preparation,'final_fingerprint','') or ''),
            'questions':questions_snapshot(store,wf),'checks':'normal_browser_final_review/v1'}

def final_readiness(store,plan, *, retire_changed=False):
    from src.workflow.application_plan_builder import ApplicationPlanBuilder,canonical_plan_payload,plan_digest_for_payload
    blockers=[]
    if plan is None:return ['Current application plan is unavailable.']
    from src.agents.ats_flow.icims import ICIMS_HANDOFF, is_icims_plan
    if is_icims_plan(plan):
        return [ICIMS_HANDOFF]
    from src.agents.ats_flow.lever import LEVER_HANDOFF, is_lever_plan
    if is_lever_plan(plan):
        return [LEVER_HANDOFF]
    from src.agents.ats_flow.ashby import ASHBY_HANDOFF, is_ashby_plan
    if is_ashby_plan(plan):
        return [ASHBY_HANDOFF]
    latest=ApplicationPlanBuilder(store).latest_plan(plan.workflow_id)
    if latest is None or latest.plan_id!=plan.plan_id or latest.plan_digest!=plan.plan_digest:blockers.append('Plan is stale; review the latest plan.')
    if plan.plan_digest!=plan_digest_for_payload(canonical_plan_payload(plan)):blockers.append('Plan digest differs from its current payload.')
    if plan.unresolved_questions:blockers.append('Required application answers are missing.')
    if questions_snapshot(store,plan.workflow_id)!=(plan.browser_context.get('final_observation') or {}).get('questions'):blockers.append('Questions or saved answers changed after portal verification; prepare again.')
    obs=plan.browser_context.get('final_observation') or {}
    if not obs.get('review_verified') or not obs.get('fingerprint') or obs.get('checks')!='normal_browser_final_review/v1':blockers.append('Fresh portal Review, validation, history and attachment verification is required; saved answers are not portal proof.')
    blockers.extend(passport_blockers(store,store.latest_resume_draft(plan.workflow_id) or {}))
    from src.workflow.answer_learning import experience_reference_blockers
    blockers.extend(experience_reference_blockers(store,plan.workflow_id))
    try:
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(obs['observed_at'].replace('Z','+00:00'))).total_seconds()
        if not 0<=age<=FINAL_OBSERVATION_MAX_SECONDS:blockers.append('Portal verification has expired; prepare again.')
    except (KeyError,ValueError,TypeError):blockers.append('Portal verification time is unavailable.')
    workflow=(store.load_graph_state(plan.workflow_id) or {}).get('workflow')
    if workflow is None:blockers.append('Workflow identity is unavailable.')
    else:
        from src.workflow.passport_sections import profile_blockers
        blockers.extend(profile_blockers(store,workflow))
        if workflow.candidate_profile_version!=plan.answer_revision or workflow.job_revision_id!=plan.job_revision_id:blockers.append('Profile or job revision changed.')
        from src.workflow.resume_provenance import verify_resume_binding
        artifacts=store.list_artifacts(plan.workflow_id)
        artifact=next((a for a in artifacts if a.get('artifact_id')==plan.resume_artifact_id),None)
        valid,reason=verify_resume_binding(store,workflow,artifact,retire_changed=retire_changed)
        if not valid:blockers.append(reason)
        elif artifact.get('digest')!=plan.resume_digest:blockers.append('Plan PDF digest changed.')
        for doc in plan.uploaded_documents:
            item=doc if isinstance(doc,dict) else doc.model_dump()
            if not artifact or item.get('artifact_id')!=plan.resume_artifact_id or item.get('digest')!=plan.resume_digest or item.get('ref')!=artifact.get('ref'):
                blockers.append('Upload reference differs from the approved PDF.')
    with store._read() as conn:
        uncertain=conn.execute("SELECT status FROM application_submissions WHERE workflow_id=? AND status IN ('submitted','confirmed','reconciling') LIMIT 1",(plan.workflow_id,)).fetchone()
    if uncertain:blockers.append('A submission exists or is uncertain; reconcile instead of retrying.')
    return list(dict.fromkeys(blockers))

def readiness(store,row, *, retire_changed=False):
    kind=gate_kind(row);blockers=[];ctx=context(row);extra=ctx.get('extra') or {}
    if kind=='FINAL_SUBMIT' or kind=='APPLICATION' and extra.get('plan_id'):
        from src.workflow.application_plan_builder import ApplicationPlanBuilder
        plan=ApplicationPlanBuilder(store).get_plan(str(extra.get('plan_id') or ''))
        if plan is None and not extra.get('plan_id'):
            candidate=ApplicationPlanBuilder(store).latest_plan(str(row.get('workflow_id') or ''))
            if candidate and candidate.plan_digest==row.get('artifact_digest')==row.get('requested_action'):plan=candidate
        blockers=final_readiness(store,plan,retire_changed=retire_changed)
        expected_action=plan.plan_digest if plan and kind=='FINAL_SUBMIT' else plan.apply_url if plan else ''
        if plan and (row.get('artifact_digest')!=plan.plan_digest or row.get('workflow_id')!=plan.workflow_id or str(row.get('requested_action'))!=expected_action or int(row.get('request_revision') or 1)!=plan.plan_version):blockers.append('Approval identity/revision/digest differs from this plan.')
    elif kind=='MATCH':
        wf=(store.load_graph_state(str(row.get('workflow_id') or '')) or {}).get('workflow')
        if wf is not None:
            from src.workflow.passport_sections import profile_blockers
            blockers.extend(profile_blockers(store,wf))
        pinned=extra.get('match_identity')
        if wf is not None and pinned and pinned!=match_identity(wf):blockers.append('Match/profile/job evidence changed; review the current match.')
    elif kind=='RESUME_PACKAGE':
        state=store.load_graph_state(str(row.get('workflow_id') or '')) or {}
        wf=state.get('workflow')
        if wf is not None:
            from src.workflow.passport_sections import profile_blockers
            blockers.extend(profile_blockers(store,wf))
            if getattr(state.get('claim_report'), 'blocks_approval', False):
                blockers.append('Fabricated-content safety blocks must be resolved before material approval.')
            package=extra.get('package') or {}
            draft=store.latest_resume_draft(wf.workflow_id) or {}
            if not package_has_current_qa(package):
                blockers.append(MATERIAL_REVIEW_REQUIRED)
                if isinstance(package, dict) and package.get("error"):
                    blockers.append(str(package["error"]))
            else:
                from src.agents.resume_tailoring import ResumeDraft,draft_digest
                from src.workflow.material_fact_scope import check_material_facts
                try:
                    parsed=ResumeDraft.model_validate(draft)
                    actual=draft_digest(parsed.sections,parsed.claims,country=parsed.country,template_version=parsed.template_version)
                    from src.workflow.resume_provenance import matching_tailored_versions
                    versions = matching_tailored_versions(wf, actual)
                    if len(versions)!=1 or parsed.profile_version!=wf.candidate_profile_version or parsed.workflow_id!=wf.workflow_id or parsed.job_revision_id!=wf.job_revision_id:blockers.append('Unique current tailored version and profile provenance are required.')
                    if actual!=draft.get('digest') or row.get('artifact_digest')!=actual:blockers.append('Package tailored digest is inconsistent.')
                except (ValueError,TypeError):blockers.append('Tailored package data is invalid.')
                try:
                    if check_material_facts(store, draft) != package["material_qa"]["fact_scope_digest"]:
                        blockers.append("Material fact evidence changed. Request a fresh material review.")
                except (ValueError, TypeError) as exc:
                    blockers.append(str(exc))
                current_identity = package_identity(wf, draft)
                old = _coalesced_package_identity(package.get('identity'))
                if old != current_identity:
                    material_keys = set(current_identity) - {'render_spec', 'render_spec_digest'}
                    if (all(old.get(key) == current_identity[key] for key in material_keys)
                            and (old.get('render_spec') != current_identity['render_spec']
                                 or old.get('render_spec_digest') != current_identity['render_spec_digest'])):
                        blockers.append(RENDER_SPEC_CHANGED)
                    else:
                        blockers.append('Tailored version/profile/base/source changed; review a new package.')
                try:
                    if material_review_artifact(store, wf.workflow_id, package) is None:
                        blockers.append("Material QA differs from the recorded review artifact. Request a fresh material review.")
                    if file_digest(package['ref'])!=package['pdf_digest']:blockers.append('Package PDF bytes changed.')
                    if file_digest(package['base_ref'])!=package['base_digest']:blockers.append('Package base-resume bytes changed.')
                    if package.get('html_ref') and file_digest(package['html_ref'])!=package.get('html_digest'):
                        blockers.append('Package HTML bytes changed.')
                except (KeyError,OSError,ValueError,TypeError):blockers.append('Package PDF, HTML or base source is unavailable.')
    if row.get('expires_at'):
        try:
            if datetime.fromisoformat(row['expires_at'].replace('Z','+00:00'))<=datetime.now(timezone.utc):blockers.append('Approval request has expired.')
        except (ValueError,TypeError):blockers.append('Approval expiry is invalid.')
    if int(row.get('legacy') or 0):blockers.append('Imported legacy approvals cannot authorize new actions.')
    return {'gate_kind':kind,'ready':not blockers,'blockers':list(dict.fromkeys(blockers))}

def _coalesced_package_identity(identity):
    from src.workflow.resume_provenance import unique_resume_versions

    if not isinstance(identity, dict):
        return {}
    versions = identity.get('versions')
    if isinstance(versions, list) and all(isinstance(version, dict) for version in versions):
        return {**identity, 'versions': unique_resume_versions(versions)}
    return identity


def package_identity(wf,draft):
    from src.workflow.artifacts import render_spec_digest, render_spec_from_draft

    spec = render_spec_from_draft(draft)
    return _coalesced_package_identity({'workflow_id':wf.workflow_id,'job_revision_id':wf.job_revision_id,'draft_id':draft.get('draft_id'),
            'tailored_digest':draft.get('digest'),'profile_id':wf.selected_profile_id,'profile_version':wf.candidate_profile_version,
            'evidence_version':wf.candidate_evidence_version,'base':getattr(wf,'intake_profile_binding',{}),
            'versions':[v.model_dump(mode='json') for v in wf.resume_versions],
            'render_spec':spec,'render_spec_digest':render_spec_digest(spec)})

def match_identity(wf):
    return {'job_revision_id':wf.job_revision_id,'profile_id':wf.selected_profile_id,'profile_version':wf.candidate_profile_version,'match':wf.candidate_match.model_dump(mode='json') if wf.candidate_match else None}

def request_material_review(store, approval_service, workflow_id, *, expected_render_spec_digest=None):
    """Open a fresh human review of the existing draft without approving it."""
    from src.workflow.domain import ApprovalContext, ApprovalRequest, ApprovalType

    workflow = (store.load_graph_state(workflow_id) or {}).get("workflow")
    draft = store.latest_resume_draft(workflow_id) if workflow is not None else None
    if not draft or not draft.get("digest"):
        raise ValueError("A current tailored draft is required for material review.")
    identity = package_identity(workflow, draft)
    changed = "Résumé or typography changed while requesting review. Refresh and request a new review."
    if expected_render_spec_digest is not None and identity["render_spec_digest"] != expected_render_spec_digest:
        raise ValueError(changed)
    rows = [
        row for row in approval_service.list_approvals(workflow_id=workflow_id)
        if gate_kind(row) == "RESUME_PACKAGE"
    ]
    for row in rows:
        if row["status"] in {"PENDING", "HELD"} and readiness(store, row)["ready"]:
            return approval_service.get(row["approval_id"])
    rev = max((int(row.get("request_revision") or 1) for row in rows), default=0) + 1
    request = prepare_package_request(store, ApprovalRequest(
        workflow_id=workflow_id, job_id=workflow.job_id, approval_type=ApprovalType.RESUME,
        execution_mode=workflow.execution_mode, target_country=workflow.target_country,
        requested_action="approve_tailored_resume", request_revision=rev,
        context=ApprovalContext(artifact_digest=draft["digest"]),
    ), workflow)
    package = request.context.extra.get("package") or {}
    if not package_has_current_qa(package):
        raise ValueError(package.get("error") or MATERIAL_REVIEW_REQUIRED)
    current = (store.load_graph_state(workflow_id) or {}).get("workflow")
    latest = store.latest_resume_draft(workflow_id) if current is not None else None
    if not latest or package.get("identity") != identity or package_identity(current, latest) != identity:
        raise ValueError(changed)
    return approval_service.create_request(request)

def prepare_package_request(store,request,workflow=None):
    """Capture generated review bytes before a real package decision; old domain-only callers remain compatible."""
    workflow=workflow or (store.load_graph_state(request.workflow_id) or {}).get('workflow')
    if request.approval_type.value=='RESUME' and request.requested_action=='review_candidate_match' and workflow is not None:
        if request.context.extra.get('match_identity'):return request
        identity=match_identity(workflow)
        return request.model_copy(update={'approval_id':'appr_match_'+digest({'workflow':workflow.workflow_id,'identity':identity,'digest':request.context.artifact_digest,'revision':request.request_revision})[:24],'context':request.context.model_copy(update={'extra':{**request.context.extra,'match_identity':identity}})})
    if request.approval_type.value!='RESUME' or request.requested_action!='approve_tailored_resume':return request
    supplied = request.context.extra.get("package")
    if package_has_current_qa(supplied) or isinstance(supplied, dict) and supplied.get("error"):
        return request
    draft=store.latest_resume_draft(request.workflow_id) or {}
    if workflow is None or not draft:return request
    identity=package_identity(workflow,draft)
    # Replaying the same gate uses the exact immutable review file already shown.
    with store._read() as conn:
        rows=conn.execute("SELECT * FROM approvals WHERE workflow_id=? AND approval_type='RESUME' AND requested_action='approve_tailored_resume' ORDER BY created_at DESC",(request.workflow_id,)).fetchall()
    package=None
    for row in rows:
        old=(context(dict(row)).get('extra') or {}).get('package') or {}
        try:
            if (_coalesced_package_identity(old.get('identity'))==identity and int(row['request_revision'] or 1)==request.request_revision
                and row['artifact_digest']==request.context.artifact_digest and package_has_current_qa(old)
                and readiness(store, dict(row))["ready"]):
                package=old
                break
        except (KeyError,OSError):pass
    if package is None:
        from src.workflow.artifacts import generate_resume_pdf
        result=generate_resume_pdf(store,request.workflow_id,review_only=True,workflow_override=workflow,review_identity={'requested_action':request.requested_action,'request_revision':request.request_revision,'requested_digest':request.context.artifact_digest})
        if result.get('ok'):
            package={'identity':identity,'pdf_digest':result['digest'],'ref':result['pdf_path'],'preview_url':result['pdf_url']}
            source=next((a for a in store.list_artifacts(request.workflow_id) if a.get('ref')==result['pdf_path']),None)
            metadata=json.loads(source.get('metadata_json') or '{}') if source else {}
            package.update(base_ref=metadata.get('base_resume',''),base_digest=metadata.get('base_resume_digest',''))
            if metadata.get('material_qa'):
                package.update(html_ref=metadata['html_artifact'],html_digest=metadata['html_digest'],
                               material_qa=metadata['material_qa'], review_artifact_id=source['artifact_id'])
        else:package={'identity':identity,'error':result.get('error'),'ref':'','pdf_digest':''}
    extra={**request.context.extra,'package':package}
    ctx=request.context.model_copy(update={'extra':extra})
    # Stable per immutable semantic+PDF binding; changed bytes cannot reuse an old ID.
    return request.model_copy(update={'approval_id':'appr_pkg_'+digest({'package':package,'digest':request.context.artifact_digest,'revision':request.request_revision})[:24],'context':ctx})
