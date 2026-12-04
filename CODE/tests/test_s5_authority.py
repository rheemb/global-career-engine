from pathlib import Path
import pytest
from src.db.workflow_store import WorkflowStore
from src.workflow.approval_service import ApprovalService
from src.workflow.domain import ApprovalRequest,ApprovalContext,ApprovalType,ExecutionMode,TargetCountry
from src.workflow.ui_data import approval_projection

@pytest.mark.parametrize('kind,action,expected', [('RESUME','review_candidate_match','MATCH'),('RESUME','approve_tailored_resume','RESUME_PACKAGE'),('APPLICATION_SUBMIT','sha256:plan','FINAL_SUBMIT'),('RESUME','other','RESUME_OTHER'),('OUTREACH','send','OUTREACH')])
def test_gate_identity_is_type_and_action(kind,action,expected):
    assert approval_projection({'approval_type':kind,'requested_action':action})['gate_kind']==expected

def test_final_decision_without_current_plan_cannot_issue_grant(tmp_path):
    store=WorkflowStore(tmp_path/'state.sqlite');service=ApprovalService(store)
    req=service.create_request(ApprovalRequest(workflow_id='synthetic',approval_type=ApprovalType.APPLICATION_SUBMIT,execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,requested_action='sha256:missing',context=ApprovalContext(artifact_digest='sha256:missing',extra={'plan_id':'missing'})))
    result=service.resolve(req.approval_id,'APPROVE')
    assert result.status=='blocked'
    assert not result.grant_id and not store.list_commands()
    assert service.get(req.approval_id).status.value=='PENDING'

from src.workflow.approval_readiness import readiness,context,final_readiness
from src.workflow.application_plan_builder import ApplicationPlanBuilder
from src.workflow import artifacts
from s5_test_support import package_case,observed_plan
from s4_browser_support import add_question

def approved_plan(tmp_path,monkeypatch):
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch)
    assert service.resolve(req.approval_id,'APPROVE').status=='resolved'
    result=artifacts.generate_resume_pdf(store,wf.workflow_id)
    assert result['reused_approved_bytes']
    artifact=next(a for a in store.list_artifacts(wf.workflow_id) if a['kind']=='resume_pdf')
    plan=ApplicationPlanBuilder(store).build(wf,apply_url='https://example.invalid/apply',resume_artifact_id=artifact['artifact_id'],require_resume_binding=True)
    return store,wf,service,req,observed_plan(store,plan)

def final_request(store,service,plan):
    from src.workflow.application_control import request_submit_approval
    status,body=request_submit_approval(store,service,plan.plan_id)
    assert status==200,body
    return body['approval']['approval_id']

def test_package_ignores_future_portal_questions_and_promotes_exact_bytes(tmp_path,monkeypatch):
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch)
    add_question(store,wf.workflow_id,'future','textbox',[])
    assert readiness(store,service.get_row(req.approval_id))['ready']
    before=Path(req.context.extra['package']['ref']).read_bytes()
    assert service.resolve(req.approval_id,'APPROVE').status=='resolved'
    monkeypatch.setattr(artifacts,'render_pdf',lambda *args:pytest.fail('approved bytes must not be rendered again'))
    result=artifacts.generate_resume_pdf(store,wf.workflow_id)
    assert Path(result['pdf_path']).read_bytes()==before and result['reused_approved_bytes']
    art=next(a for a in store.list_artifacts(wf.workflow_id) if a['kind']=='resume_pdf')
    plan=ApplicationPlanBuilder(store).build(wf,apply_url='https://example.invalid/apply',resume_artifact_id=art['artifact_id'])
    assert final_readiness(store,plan)


def test_executor_digest_mismatch_retires_exact_material_approval(tmp_path, monkeypatch):
    from src.workflow.application_executor import ApplicationExecutor
    from src.workflow.resume_provenance import verify_resume_binding

    store, workflow, service, package, plan = approved_plan(tmp_path, monkeypatch)
    final = final_request(store, service, plan)
    assert service.resolve(final, "APPROVE").status == "resolved"
    artifact = next(row for row in store.list_artifacts(workflow.workflow_id) if row["artifact_id"] == plan.resume_artifact_id)
    path = Path(artifact["ref"])
    original = path.read_bytes()

    class Browser:
        def run(self, payload, *, submit):
            assert not submit
            assert Path(payload["resume_path"]) == path.resolve()
            path.write_bytes(original + b" replacement")
            return {"status": "blocked", "kind": "resume", "code": "upload_digest_mismatch",
                    "reason": "Resume bytes differ from the approved plan. Request a fresh material review.", "effects": []}

    outcome = ApplicationExecutor(store=store, approval_service=service, browser=Browser(), dry_run=True).execute(
        plan, approval_id=final,
    )
    assert outcome.status == "BLOCKED" and outcome.browser_called
    assert service.get(package.approval_id).status.value == "SUPERSEDED"
    assert service.get(final).status.value == "APPROVED"
    path.write_bytes(original)
    valid, reason = verify_resume_binding(store, workflow, artifact)
    assert not valid and "fresh material review" in reason


def test_executor_rejects_in_memory_plan_when_document_ref_changed(tmp_path, monkeypatch):
    from src.workflow.application_executor import ApplicationExecutor

    store, _, service, package, plan = approved_plan(tmp_path, monkeypatch)
    final = final_request(store, service, plan)
    assert service.resolve(final, "APPROVE").status == "resolved"
    changed = plan.uploaded_documents[0].model_copy(update={"ref": str(tmp_path / "unreviewed.pdf")})
    forged = plan.model_copy(update={"uploaded_documents": [changed]})
    outcome = ApplicationExecutor(store=store, approval_service=service).execute(forged, approval_id=final)
    assert outcome.status == "BLOCKED" and not outcome.browser_called
    assert "Plan digest differs" in outcome.reason
    assert service.get(package.approval_id).status.value == "APPROVED"


@pytest.mark.parametrize("boundary", ["ordinary_entry", "executor_recheck", "final_decision"])
def test_final_plan_byte_change_is_retired_at_operational_preflight(tmp_path, monkeypatch, boundary):
    from src.workflow.application_control import execute_approved_application
    from src.workflow.application_executor import ApplicationExecutor

    store, workflow, service, package, plan = approved_plan(tmp_path, monkeypatch)
    final = final_request(store, service, plan)
    path = Path(package.context.extra["package"]["ref"])
    original = path.read_bytes()
    if boundary == "final_decision":
        path.write_bytes(original + b" replacement")
        assert service.resolve(final, "APPROVE").status == "blocked"
    else:
        assert service.resolve(final, "APPROVE").status == "resolved"
        executor = ApplicationExecutor(store=store, approval_service=service)
        if boundary == "ordinary_entry":
            path.write_bytes(original + b" replacement")
            assert not execute_approved_application(store, service, service.get_row(final), executor=executor)["executed"]
        else:
            authorize = executor.authorize

            def swap_before_authorize(*args, **kwargs):
                path.write_bytes(original + b" replacement")
                return authorize(*args, **kwargs)

            monkeypatch.setattr(executor, "authorize", swap_before_authorize)
            result = executor.execute(plan, approval_id=final)
            assert result.status == "BLOCKED" and not result.browser_called
    assert service.get(package.approval_id).status.value == "SUPERSEDED"
    path.write_bytes(original)
    assert any("fresh material review" in blocker for blocker in final_readiness(store, plan))


def test_package_html_tampering_blocks_the_exact_approval(tmp_path, monkeypatch):
    store, _, _, service, request = package_case(tmp_path, monkeypatch, real_pdf=True)
    package = request.context.extra["package"]
    assert readiness(store, service.get_row(request.approval_id))["ready"]
    Path(package["html_ref"]).write_text("<p>Unreviewed material</p>", encoding="utf-8")
    result = readiness(store, service.get_row(request.approval_id))
    assert "Package HTML bytes changed." in result["blockers"]
    assert service.resolve(request.approval_id, "APPROVE").status == "blocked"


def test_new_fabricated_claim_blocks_previously_rendered_package(tmp_path, monkeypatch):
    from src.workflow.domain import ClaimReport

    store, workflow, _, service, request = package_case(tmp_path, monkeypatch)
    report = ClaimReport(resume_version_id=workflow.resume_versions[0].version_id, safety_blocks_count=1)
    store.save_checkpoint(workflow.workflow_id, workflow.workflow_id, {"workflow": workflow, "claim_report": report})
    assert service.resolve(request.approval_id, "APPROVE").status == "blocked"
    assert not artifacts.generate_resume_pdf(store, workflow.workflow_id, review_only=True)["ok"]


def test_pending_package_with_pdf_digest_but_without_qa_cannot_be_approved(tmp_path, monkeypatch):
    import json
    from src.workflow.approval_readiness import request_material_review

    store, workflow, _, service, request = package_case(tmp_path, monkeypatch)
    package = dict(request.context.extra["package"])
    package.pop("material_qa")
    with store.transaction() as conn:
        conn.execute("UPDATE approvals SET context_json=? WHERE approval_id=?",
                     (json.dumps({"extra": {"package": package}}), request.approval_id))
    outcome = service.resolve(request.approval_id, "APPROVE")
    assert outcome.status == "blocked"
    assert "fresh material review" in outcome.message and not outcome.grant_id
    new_request = request_material_review(store, service, workflow.workflow_id)
    assert new_request.approval_id != request.approval_id
    assert new_request.context.extra["package"]["material_qa"]["fact_scope_digest"]
    assert service.get(new_request.approval_id).status.value == "PENDING"

@pytest.mark.parametrize('change',['pdf','base','profile','draft'])
def test_changed_package_dependency_blocks_only_package(tmp_path,monkeypatch,change):
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch)
    match=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='review_candidate_match',context=ApprovalContext(artifact_digest='sha256:match')))
    package=req.context.extra['package']
    if change=='pdf':Path(package['ref']).write_bytes(b'changed')
    elif change=='base':Path(package['base_ref']).write_bytes(b'changed')
    elif change=='profile':
        wf=wf.model_copy(update={'candidate_profile_version':99});store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf})
    else:
        with store.transaction() as conn:conn.execute("UPDATE resume_drafts SET digest='changed',payload_json=? WHERE draft_id=?",('{}'.format('{}'),draft.draft_id))
    assert service.resolve(req.approval_id,'APPROVE').status=='blocked'
    if change in {'pdf','base','draft'}:assert service.resolve(match.approval_id,'APPROVE').status=='resolved'
    assert not any(g.action=='submit_application' for g in service.active_grants(wf.workflow_id))

@pytest.mark.parametrize('change',['missing','saved_unverified','question','expired','pdf','new_plan'])
def test_final_readiness_rejects_changed_or_unverified_dependencies(tmp_path,monkeypatch,change):
    from src.workflow.application_questions import ApplicationQuestionService
    from datetime import datetime,timezone,timedelta
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    approval=final_request(store,service,plan)
    if change in {'missing','saved_unverified','question'}:
        q=add_question(store,wf.workflow_id,'late','select',['Yes','No'])
        if change=='saved_unverified':ApplicationQuestionService(store).resolve_question(q,'Yes',workflow_id=wf.workflow_id,save_for_future_use=False)
        if change=='question':
            with store.transaction() as conn:conn.execute("UPDATE application_questions SET options_json=? WHERE question_id=?",('["Other"]',q))
    elif change=='expired':
        from src.workflow.application_plan_builder import canonical_plan_payload,plan_digest_for_payload
        obs={**plan.browser_context['final_observation'],'observed_at':(datetime.now(timezone.utc)-timedelta(hours=1)).isoformat()}
        bad=plan.model_copy(update={'browser_context':{'final_observation':obs}})
        ApplicationPlanBuilder(store).persist(bad)
    elif change=='pdf':Path(pkg.context.extra['package']['ref']).write_bytes(b'changed')
    elif change=='new_plan':ApplicationPlanBuilder(store).build(wf,apply_url=plan.apply_url,resume_artifact_id=plan.resume_artifact_id)
    result=service.resolve(approval,'APPROVE')
    assert result.status in {'blocked','conflict'} and not result.grant_id
    assert service.get(pkg.approval_id).status.value == ('SUPERSEDED' if change == 'pdf' else 'APPROVED')

def test_atomic_resolution_and_executor_claim_have_one_effect(tmp_path,monkeypatch):
    import concurrent.futures
    from src.workflow.application_executor import ApplicationExecutor
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    approval=final_request(store,service,plan)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:out=list(pool.map(lambda _:service.resolve(approval,'APPROVE'),range(2)))
    assert sorted(o.status for o in out)==['duplicate','resolved']
    class Browser:
        calls=0
        def run(self,plan,submit=False):self.calls+=1;assert not submit;return {'status':'dry_run','effects':['read']}
    browser=Browser();exe=ApplicationExecutor(store=store,approval_service=service,browser=browser,dry_run=True)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:exe.execute(plan,submit=True,approval_id=approval),range(2)))
    assert browser.calls==1 and sum(r.status=='DRY_RUN' for r in results)==1
    app=__import__('src.workflow.ui_data',fromlist=['application_payload']).application_payload(store,service,wf.workflow_id)
    assert not app['outcomes']['verified_external'] and app['outcomes']['history'][0]['status']=='DRY_RUN'
    assert not app['submissions']

def test_executor_cannot_borrow_another_approval_grant(tmp_path,monkeypatch):
    from src.workflow.application_executor import ApplicationExecutor
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    approval=final_request(store,service,plan);assert service.resolve(approval,'APPROVE').status=='resolved'
    assert not ApplicationExecutor(store=store,approval_service=service).authorize(plan,approval_id=pkg.approval_id).allowed
    service.revoke_grants(approval)
    # Even an explicitly application-scoped compatibility grant on a different ID cannot substitute.
    service.issue_grant(pkg.approval_id,action='apply',artifact_digest=plan.plan_digest,target=plan.plan_id)
    assert not ApplicationExecutor(store=store,approval_service=service).authorize(plan,approval_id=approval).allowed

def test_pdf_binding_survives_fresh_process(tmp_path,monkeypatch):
    import subprocess,sys,os,json
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    script="""import sys,json
from src.db.workflow_store import WorkflowStore
from src.workflow.resume_provenance import verify_resume_binding
from src.workflow.application_plan_builder import ApplicationPlanBuilder
s=WorkflowStore(sys.argv[1]);wf=s.load_graph_state('wf-phase1')['workflow'];p=ApplicationPlanBuilder(s).latest_plan(wf.workflow_id)
a=next(a for a in s.list_artifacts(wf.workflow_id) if a['artifact_id']==p.resume_artifact_id)
assert verify_resume_binding(s,wf,a)==(True,'')
from src.agents.application_browser import ResolverAnswerProvider
from src.workflow.application_preparation import _HumanAnswerProvider
from src.workflow.browser_models import BrowserField,PageState
provider=_HumanAnswerProvider(ResolverAnswerProvider(None,resume_path=a['ref'],resume_digest=a['digest']),s,wf.workflow_id)
assert provider(BrowserField(field_id='file',label='',control='file_upload'),PageState(url='https://example.invalid/apply'))==a['ref']
print(json.dumps({'digest':a['digest'],'artifact_id':a['artifact_id'],'ref':a['ref']}))"""
    result=subprocess.run([sys.executable,'-c',script,str(tmp_path/'binding.sqlite')],capture_output=True,text=True,env=os.environ.copy())
    assert result.returncode==0,result.stderr
    recovered=json.loads(result.stdout.strip().splitlines()[-1]);assert recovered['digest']==plan.resume_digest and recovered['artifact_id']==plan.resume_artifact_id

@pytest.mark.parametrize('status,action,confirmation,expected',[('dry_run','apply_application','', 'DRY_RUN'),('confirmed','submit_application','receipt-1','VERIFIED'),('reconciling','submit_application','','RECONCILING'),('confirmed','apply_application','fake','UNVERIFIED')])
def test_outcome_projection_never_manufactures_external_certainty(status,action,confirmation,expected):
    from src.workflow.ui_data import outcome_projection
    from types import SimpleNamespace
    data=outcome_projection(SimpleNamespace(status='APPLIED',application_result=SimpleNamespace(status='FAILED')),[{'status':status,'action':action,'confirmation_ref':confirmation,'receipt_id':'internal','plan_id':'p'}],[])
    assert data['manual_tracking']=='APPLIED'
    if expected=='VERIFIED':assert data['manual_label']=='Manually tracked Applied — see independent verified receipt evidence'
    else:assert data['manual_label']=='Manually tracked Applied — no verified receipt'
    assert data['history'][0]['status']==expected and data['verified_external']==(expected=='VERIFIED')


def test_proof_and_pipeline_expose_only_exact_workflow_evidence(tmp_path,monkeypatch):
    from src.workflow.ui_data import proof_payload,pipeline_payload
    store,wf,draft,service,request=package_case(tmp_path,monkeypatch)
    proof=proof_payload(store,wf.workflow_id);pipeline=pipeline_payload(store,wf.workflow_id)
    assert proof['workflow_id']==pipeline['workflow_id']==wf.workflow_id
    assert set(proof['evidence'])==set(pipeline['evidence'])=={'s5-career-evidence'}
    assert proof['evidence']['s5-career-evidence']['source_quote']=='Built synthetic Python services'


def test_web_telegram_control_and_executor_share_final_authority(tmp_path,monkeypatch):
    from test_telegram_callbacks import FakeTransport,callback_update,CHAT_ID,USER_ID
    from src.notifications.telegram_commands import TelegramBot
    from src.workflow.application_control import execute_approved_application
    from src.workflow.application_executor import ApplicationExecutor
    from src.workflow import ui_server as ui
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    plan=plan.model_copy(update={'execution_mode':'AUTONOMOUS'});ApplicationPlanBuilder(store).persist(plan)
    approval=final_request(store,service,plan)
    add_question(store,wf.workflow_id,'new-required','textbox',[])
    from src.notifications.telegram_ingest import TelegramInbox
    transport=FakeTransport();bot=TelegramBot(transport,store=store,approval_service=service,inbox=TelegramInbox(store),
        allowed_chat_id=CHAT_ID,allowed_user_ids=(USER_ID,),allowed_workflow_ids=(wf.workflow_id,))
    bot.send_approval(service.get(approval))
    callback=callback_update(901,approval,'approve')['callback_query']
    callback['message']['message_id']=transport.sent[-1]['message_id']
    result=bot.handle_callback_query(callback)
    assert result.status=='blocked'
    assert all(g.action!='submit_application' for g in service.active_grants(wf.workflow_id))
    assert any('Blocked' in text for _,text in transport.answered)
    ui.set_ui_workflow_context(ui.build_ui_workflow_context(store=store,approval_service=service))
    try:
        assert ui.route_post('/api/approvals/'+approval+'/resolve',{'action':'APPROVE','request_revision':plan.plan_version})[0]==409
        code,_,body=ui.route_post('/api/approvals/'+approval+'/resolve',{'action':'APPROVE','workflow_id':'foreign'})
        assert code==409 and 'different workflow' in __import__('json').loads(body)['error']
    finally:ui.set_ui_workflow_context(None)
    assert not execute_approved_application(store,service,service.get_row(approval))['executed']
    assert not ApplicationExecutor(store=store,approval_service=service).authorize(plan,approval_id=approval).allowed
    assert service.get(approval).status.value=='PENDING'

@pytest.mark.parametrize('raw,expected',[({'status':'confirmed','confirmation_ref':'synthetic-receipt','effects':['submit']},'VERIFIED'),({'status':'uncertain','effects':['submit']},'RECONCILING'),({'status':'failed','effects':[]},'FAILED')])
def test_final_executor_outcomes_keep_certainty_and_retry_boundaries(tmp_path,monkeypatch,raw,expected):
    from src.workflow.application_executor import ApplicationExecutor
    from src.workflow.domain import CandidateProfile
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    approval=final_request(store,service,plan);assert service.resolve(approval,'APPROVE').status=='resolved'
    class Browser:
        calls=0
        def run(self,plan,submit=False):self.calls+=1;assert submit;return raw
    browser=Browser();executor=ApplicationExecutor(store=store,approval_service=service,browser=browser,profile=CandidateProfile(profile_id=wf.selected_profile_id),dry_run=False,live_enabled=True)
    first=executor.execute(plan,submit=True,approval_id=approval)
    assert first.status==expected,first
    second=executor.execute(plan,submit=True,approval_id=approval)
    if expected=='FAILED':assert second.status=='FAILED' and second.browser_called and browser.calls==2
    else:assert not second.browser_called and browser.calls==1
    if expected=='RECONCILING':
        newer=ApplicationPlanBuilder(store).build(wf,apply_url=plan.apply_url,resume_artifact_id=plan.resume_artifact_id)
        assert any('uncertain' in b for b in final_readiness(store,newer))


from src.db.workflow_store import WorkflowStore
from src.workflow.domain import WorkflowState,WorkflowInitiator,InitiatorSource,ExecutionMode,TargetCountry,ApprovalType,ApprovalRequest,ApprovalContext,CandidateProfile
from src.workflow.approval_service import ApprovalService
from src.workflow.application_executor import ApplicationExecutor,build_application_plan

def test_legacy_application_live_submit_cannot_bypass_final_readiness(tmp_path):
 s=WorkflowStore(tmp_path/'state.sqlite');service=ApprovalService(s)
 wf=WorkflowState(workflow_id='legacy-s5',job_id='job',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,initiator=WorkflowInitiator(source=InitiatorSource.UI))
 s.ensure_case(wf);s.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf})
 profile=CandidateProfile(profile_id='synthetic')
 plan=build_application_plan(wf,apply_url='https://jobs.example.com/apply',resume_digest='sha256:unverified',profile=profile)
 req=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.APPLICATION,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action=plan.apply_url,context=ApprovalContext(artifact_digest=plan.resume_digest)))
 service.resolve(req.approval_id,'APPROVE')
 class Browser:
  calls=0
  def run(self,plan,submit=False):self.calls+=1;return {'status':'confirmed','confirmation_ref':'synthetic-only','effects':['submit']}
 browser=Browser();result=ApplicationExecutor(store=s,approval_service=service,profile=profile,browser=browser,dry_run=False,live_enabled=True).execute(plan,submit=True)
 assert result.status=='BLOCKED' and browser.calls==0


def test_concurrent_live_final_claim_cannot_overwrite_verified_outcome(tmp_path,monkeypatch):
    import concurrent.futures,threading
    from src.workflow.application_executor import ApplicationExecutor
    from src.workflow.domain import CandidateProfile
    from src.workflow import approval_readiness as gates
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    approval=final_request(store,service,plan);assert service.resolve(approval,'APPROVE').status=='resolved'
    barrier=threading.Barrier(2);local=threading.local();confirmed=threading.Event();lock=threading.Lock();markers=[]
    original=gates.readiness
    def synchronized(store,row, *, retire_changed=False):
        value=original(store,row,retire_changed=retire_changed)
        if row.get('approval_type')=='APPLICATION_SUBMIT':
            local.reads=getattr(local,'reads',0)+1
            if local.reads==3:barrier.wait(timeout=10)
        return value
    monkeypatch.setattr(gates,'readiness',synchronized)
    class Browser:
        calls=0
        def run(self,plan,submit=False):self.calls+=1;return {'status':'confirmed','confirmation_ref':'synthetic-only','effects':['submit']}
    browser=Browser();exe=ApplicationExecutor(store=store,approval_service=service,browser=browser,profile=CandidateProfile(profile_id=wf.selected_profile_id),dry_run=False,live_enabled=True)
    record=exe._record_submission
    def controlled(plan,*,status,receipt_id):
        if status=='reconciling':
            with lock:markers.append(1);n=len(markers)
            if n==2:assert confirmed.wait(timeout=10)
        record(plan,status=status,receipt_id=receipt_id)
        if status=='confirmed':confirmed.set()
    monkeypatch.setattr(exe,'_record_submission',controlled)
    with concurrent.futures.ThreadPoolExecutor(2) as pool:results=list(pool.map(lambda _:exe.execute(plan,submit=True,approval_id=approval),range(2)))
    assert browser.calls==1
    with store.transaction() as conn:assert conn.execute('SELECT status FROM application_submissions WHERE plan_id=?',(plan.plan_id,)).fetchone()[0]=='confirmed'


def test_worker_selection_prefers_exact_final_gate_over_newer_read_grant(tmp_path,monkeypatch):
    from src.workflow.application_executor import ApplicationExecutor
    store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
    final=final_request(store,service,plan);assert service.resolve(final,'APPROVE').status=='resolved'
    read=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.APPLICATION,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action=plan.apply_url,context=ApprovalContext(artifact_digest=plan.resume_digest)))
    assert service.resolve(read.approval_id,'APPROVE').status=='resolved'
    decision=ApplicationExecutor(store=store,approval_service=service).authorize(plan)
    assert decision.allowed and decision.approval_id==final


def test_identical_preview_bytes_keep_distinct_profile_and_base_provenance(tmp_path,monkeypatch):
    store,wf,draft,service,req=package_case(tmp_path,monkeypatch)
    # Model the ordinary pending-S5 state with no active legacy package approval.
    with store.transaction() as conn:conn.execute("UPDATE approvals SET status='SUPERSEDED' WHERE approval_id='approval-phase1'")
    packages=[]
    for n in [2,3]:
        base=tmp_path/('base-profile-'+str(n)+'.txt');base.write_bytes(b'identical source bytes')
        monkeypatch.setattr(artifacts,'resolve_base_resume',lambda *args,path=base:path)
        wf=wf.model_copy(update={'candidate_profile_version':n,'resume_versions':[wf.resume_versions[0].model_copy(update={'version_id':'version-'+str(n)})]})
        store.save_checkpoint(wf.workflow_id,wf.workflow_id,{'workflow':wf})
        current=draft.model_copy(update={'profile_version':n})
        with store.transaction() as conn:conn.execute('UPDATE resume_drafts SET payload_json=?,profile_version=? WHERE draft_id=?',(current.model_dump_json(),n,draft.draft_id))
        request=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='approve_tailored_resume',context=ApprovalContext(artifact_digest=draft.digest)))
        package=request.context.extra['package'];assert package['base_ref']==str(base)
        packages.append(package)
    assert packages[0]['pdf_digest']==packages[1]['pdf_digest']
    assert packages[0]['ref']!=packages[1]['ref']
    assert Path(packages[0]['ref']).read_bytes()==Path(packages[1]['ref']).read_bytes()


def test_new_package_supersedes_same_gate_legacy_null_request_key(tmp_path,monkeypatch):
    store,wf,draft,service,request=package_case(tmp_path,monkeypatch)
    assert service.get_row('approval-phase1')['status']=='SUPERSEDED'


def test_package_revision_has_independent_identity_even_for_same_pdf(tmp_path,monkeypatch):
    store,wf,draft,service,old=package_case(tmp_path,monkeypatch)
    new=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='approve_tailored_resume',request_revision=2,context=ApprovalContext(artifact_digest=draft.digest)))
    assert new.approval_id!=old.approval_id and new.request_revision==2
    assert service.get_row(old.approval_id)['status']=='SUPERSEDED'
    assert service.resolve(old.approval_id,'APPROVE',request_revision=1).status=='conflict'


from pathlib import Path
from s5_test_support import package_case
from src.workflow import artifacts
from src.workflow.domain import ApprovalRequest,ApprovalContext,ApprovalType
from src.workflow.resume_provenance import verify_resume_binding

def test_reapproval_preserves_old_manifest_and_binds_new_approval(tmp_path,monkeypatch):
 store,wf,draft,service,old=package_case(tmp_path,monkeypatch)
 assert service.resolve(old.approval_id,'APPROVE').status=='resolved'
 first=artifacts.generate_resume_pdf(store,wf.workflow_id);original=Path(first['pdf_path']).read_bytes()
 previous=next(a for a in store.list_artifacts(wf.workflow_id) if a['kind']=='resume_pdf')
 new=service.create_request(ApprovalRequest(workflow_id=wf.workflow_id,job_id=wf.job_id,approval_type=ApprovalType.RESUME,execution_mode=wf.execution_mode,target_country=wf.target_country,requested_action='approve_tailored_resume',request_revision=2,context=ApprovalContext(artifact_digest=draft.digest)))
 assert service.resolve(new.approval_id,'APPROVE').status=='resolved'
 second=artifacts.generate_resume_pdf(store,wf.workflow_id)
 current=next(a for a in reversed(store.list_artifacts(wf.workflow_id)) if a['kind']=='resume_pdf')
 assert verify_resume_binding(store,wf,current)==(True,'')
 assert current['artifact_id']!=previous['artifact_id']
 assert Path(first['pdf_path']).read_bytes()==original


from src.workflow.application_executor import ApplicationExecutor
from src.workflow.domain import CandidateProfile

def test_dry_run_claim_is_not_an_external_submission_claim(tmp_path,monkeypatch):
 store,wf,service,pkg,plan=approved_plan(tmp_path,monkeypatch)
 aid=final_request(store,service,plan);assert service.resolve(aid,'APPROVE').status=='resolved'
 class Browser:
  calls=[]
  def run(self,plan,submit=False):self.calls.append(submit);return {'status':'confirmed' if submit else 'dry_run','confirmation_ref':'synthetic-only','effects':['submit'] if submit else ['read']}
 browser=Browser();profile=CandidateProfile(profile_id=wf.selected_profile_id)
 assert ApplicationExecutor(store=store,approval_service=service,browser=browser,profile=profile,dry_run=True).execute(plan,submit=True,approval_id=aid).status=='DRY_RUN'
 assert any(g.approval_id==aid and not g.used_at for g in service.active_grants(wf.workflow_id))
 result=ApplicationExecutor(store=store,approval_service=service,browser=browser,profile=profile,dry_run=False,live_enabled=True).execute(plan,submit=True,approval_id=aid)
 assert result.status=='VERIFIED',result
 assert browser.calls==[False,True]

 duplicate=ApplicationExecutor(store=store,approval_service=service,browser=browser,profile=profile,dry_run=False,live_enabled=True).execute(plan,submit=True,approval_id=aid)
 assert not duplicate.browser_called and browser.calls==[False,True]
 assert all(g.approval_id!=aid for g in service.active_grants(wf.workflow_id))


from types import SimpleNamespace
from src.workflow.ui_data import outcome_projection

def test_manual_tracking_does_not_deny_existing_verified_receipt():
 receipt={'action':'submit_application','status':'confirmed','confirmation_ref':'synthetic-receipt','receipt_id':'r','plan_id':'p'}
 original=dict(receipt)
 data=outcome_projection(SimpleNamespace(status='APPLIED',application_result=SimpleNamespace(status='VERIFIED')),[receipt],[])
 assert data['manual_tracking']=='APPLIED' and data['verified_external']
 assert 'no verified receipt' not in data['manual_label'].lower()
 assert receipt==original
