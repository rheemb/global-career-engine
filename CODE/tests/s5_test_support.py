"""Synthetic S5 provenance/verification fixtures, no external calls."""
import hashlib,json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from src.workflow.domain import ResumeVersion,ResumeKind,utc_now
from src.agents.resume_tailoring import ResumeDraft,DraftSection,DraftBullet,draft_digest
from src.workflow.approval_readiness import final_observation
from src.workflow.application_plan_builder import ApplicationPlanBuilder,canonical_plan_payload,plan_digest_for_payload

def bind_legacy_fixture(store,workflow,path):
    """Build a fully reviewed synthetic fixture for unrelated plan tests."""
    from src.workflow.approval_readiness import file_digest, package_identity
    from src.workflow.material_fact_scope import check_material_facts
    from src.workflow.resume_provenance import resume_binding

    path = Path(path)
    draft=ResumeDraft(draft_id='fixture-'+workflow.workflow_id,workflow_id=workflow.workflow_id,job_revision_id=workflow.job_revision_id,profile_version=workflow.candidate_profile_version,sections=[DraftSection(name='Experience',bullets=[DraftBullet(text='Built synthetic Python services')])])
    draft=draft.model_copy(update={'digest':draft_digest(draft.sections,draft.claims,country=draft.country,template_version=draft.template_version)})
    workflow.selected_profile_id='profile-'+workflow.workflow_id
    workflow.resume_versions=[ResumeVersion(version_id='tailored-'+workflow.workflow_id,workflow_id=workflow.workflow_id,job_revision_id=workflow.job_revision_id,kind=ResumeKind.TAILORED,digest=draft.digest)]
    store.save_checkpoint(workflow.workflow_id,workflow.workflow_id,{**(store.load_graph_state(workflow.workflow_id) or {}),'workflow':workflow})
    html = path.with_suffix(".fixture.html")
    html.write_text("<p>Built synthetic Python services</p>", encoding="utf-8")
    qa = {**fixture_qa(), "pdf_digest": file_digest(path), "html_digest": file_digest(html),
          "fact_scope_digest": check_material_facts(store, draft)}
    metadata = {"material_qa": qa, "html_artifact": str(html), "html_digest": qa["html_digest"],
                "base_resume": str(html), "base_resume_digest": qa["html_digest"]}
    review = store.record_artifact(workflow.workflow_id, "resume_review_pdf", ref=str(path), digest=qa["pdf_digest"], metadata=metadata)
    package = {"identity": package_identity(workflow, draft.model_dump()), "material_qa": qa,
               "ref": str(path), "pdf_digest": qa["pdf_digest"], "html_ref": str(html),
               "html_digest": qa["html_digest"], "base_ref": str(html), "base_digest": qa["html_digest"],
               "review_artifact_id": review}
    approval_id = 'fixture-package-'+workflow.workflow_id
    with store.transaction() as conn:
        conn.execute('INSERT OR REPLACE INTO resume_drafts (draft_id,workflow_id,job_revision_id,digest,payload_json,created_at) VALUES (?,?,?,?,?,?)',(draft.draft_id,workflow.workflow_id,workflow.job_revision_id,draft.digest,draft.model_dump_json(),utc_now()))
        conn.execute("INSERT OR IGNORE INTO approvals (approval_id,workflow_id,approval_type,status,requested_action,artifact_digest,created_at,updated_at,resolved_at,context_json) VALUES (?,?,?,?,?,?,?,?,?,?)",(approval_id,workflow.workflow_id,'RESUME','APPROVED','approve_tailored_resume',draft.digest,utc_now(),utc_now(),utc_now(),json.dumps({"extra":{"package":package}})))
    return store.record_artifact(workflow.workflow_id,'resume_pdf',digest=qa["pdf_digest"],ref=str(path),
                                 metadata={**metadata, 'resume_binding':resume_binding(store,workflow,draft.model_dump())})


def fixture_qa():
    return {"schema": 1, "pages": 1, "text_match": True, "width_checked": True}


def render_fixture(html, path, content=b"%PDF-1.4 synthetic S5 bytes"):
    Path(path).write_bytes(content)
    return fixture_qa()

def observed_plan(store,plan):
    # Explicit deterministic browser-verifier fixture. Tests lacking this must block.
    obs=final_observation(store,plan.workflow_id,SimpleNamespace(review_verified=True,final_fingerprint='synthetic-owned-review'))
    plan=plan.model_copy(update={'browser_context':{**plan.browser_context,'final_observation':obs}})
    plan=plan.model_copy(update={'plan_digest':plan_digest_for_payload(canonical_plan_payload(plan))})
    ApplicationPlanBuilder(store).persist(plan)
    return plan

def package_case(tmp_path,monkeypatch,real_pdf=False):
    from test_step8_preparation import _approved_resume_case
    from src.workflow import artifacts
    from src.workflow.approval_service import ApprovalService
    from src.workflow.domain import ApprovalRequest,ApprovalContext,ApprovalType
    store,wf,draft=_approved_resume_case(tmp_path)
    from src.workflow.domain import JDExtractionResult,JDExtractionSource,JDExtractionContent,JDExtractionStatus,JDExtractionMethod,JDAnalysis,JDRequirement,RequirementKind,CandidateMatch,RequirementMatch,MatchStatus
    wf.jd=JDExtractionResult(status=JDExtractionStatus.SUCCESS,method=JDExtractionMethod.MANUAL,source=JDExtractionSource(original_url='https://example.invalid/s5/role'),content=JDExtractionContent(company='Synthetic S5 Company',title='Python engineer',plain_text='Build Python services'))
    wf.jd_analysis=JDAnalysis(job_revision_id=wf.job_revision_id,requirements=[JDRequirement(requirement_id='s5-req',text='Build Python services',kind=RequirementKind.REQUIRED)])
    wf.candidate_match=CandidateMatch(job_revision_id=wf.job_revision_id,entries=[RequirementMatch(requirement_id='s5-req',status=MatchStatus.STRONG,evidence_ids=['s5-career-evidence'],matched_terms=['Python'])])
    store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf})
    with store.transaction() as conn:
        for eid,quote in [('s5-career-evidence','Built synthetic Python services'),('foreign-evidence','Unrelated workflow fact')]:
            conn.execute('INSERT INTO candidate_evidence (evidence_id,payload_json,created_at) VALUES (?,?,?)',(eid,json.dumps({'source_document':'synthetic-base','source_span':'Experience line 1','source_quote':quote,'approved_skills':['Python']}),utc_now()))
    base=tmp_path/'synthetic-base.txt';base.write_text('Built Python services',encoding='utf8')
    monkeypatch.setattr(artifacts,'ARTIFACT_ROOT',tmp_path/'artifacts')
    monkeypatch.setattr(artifacts,'resolve_base_resume',lambda *args:base)
    monkeypatch.setattr(artifacts,'_base_text',lambda *args:base.read_text())
    monkeypatch.setattr(artifacts,'_original_bullets',lambda *args:['Built Python services'])
    monkeypatch.setattr(artifacts,'_tracked_layout',lambda *args:{})
    monkeypatch.setattr(artifacts,'_build_template_resume_html',lambda *args:'<html><body><main class="resume"><h1>Synthetic S5 resume</h1><p>Built a verified pipeline</p></main></body></html>')
    if not real_pdf:monkeypatch.setattr(artifacts,'render_pdf',render_fixture)
    service=ApprovalService(store)
    request=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='approve_tailored_resume',context=ApprovalContext(artifact_digest=draft.digest)))
    return store,wf,draft,service,request
