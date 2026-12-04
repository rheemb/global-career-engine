"""S1 synthetic canaries: no real profile, model, portal or data."""
import json
from types import SimpleNamespace
from unittest.mock import patch
import pytest
from src.agents.answer_drafter import FreeTextDrafter
from src.agents import observability as obs
from src.workflow.domain import CandidateProfile, EmploymentEntry

CANARY = "PRIVATE_ZEBRA_90451"

def profile():
    return CandidateProfile(profile_id="candidate-b", full_name="Private Person", skills=["Python", "SQL"],
        employment=[EmploymentEntry(employer="Example", title="Engineer", summary="built reliable Python pipelines")],
        approved_application_answers={"salary_expectation":CANARY, "unknown_future_key":CANARY})

class Spy:
    def __init__(self): self.prompts=[]
    def invoke(self, prompt):
        self.prompts.append(str(prompt))
        return {"content":json.dumps({"answer":"I built reliable Python pipelines", "grounding":[],"confidence":0.9})}

@pytest.fixture(autouse=True)
def logs(tmp_path,monkeypatch):
    monkeypatch.setenv("GCE_LLM_LOG_DIR",str(tmp_path/"llm"))

@pytest.mark.parametrize("mode",["full","metadata","off"])
def test_private_answers_excluded_but_career_drafting_works(mode,monkeypatch):
    monkeypatch.setenv("GCE_LLM_PROMPT_LOGGING",mode)
    model=Spy(); drafter=FreeTextDrafter(llm=model,profile=profile())
    result=drafter.draft("Describe your experience",control="textarea")
    assert result.source=="llm_draft" and "pipelines" in result.answer
    assert model.prompts and "Python" in model.prompts[0]
    projection=str(model.prompts)+str(drafter._cache)+drafter._evidence_text()
    if obs.invocations_path().exists(): projection+=obs.invocations_path().read_text(encoding="utf8")
    assert CANARY not in projection
    assert "Private Person" not in str(model.prompts)
    assert profile().approved_application_answers["salary_expectation"]==CANARY

def test_default_and_invalid_logging_fail_to_metadata(monkeypatch):
    monkeypatch.delenv("GCE_LLM_PROMPT_LOGGING",raising=False)
    assert obs.logging_mode()=="metadata"
    monkeypatch.setenv("GCE_LLM_PROMPT_LOGGING","bad")
    assert obs.logging_mode()=="metadata"

@pytest.mark.parametrize("mode",["full","metadata","off"])
def test_errors_do_not_echo_untrusted_answer_text(mode,monkeypatch,capsys):
    monkeypatch.setenv("GCE_LLM_PROMPT_LOGGING",mode)
    seen=[]; token=obs.bind_invocation_sink(seen.append)
    def bad(_): raise ValueError(CANARY)
    try:
        out,inv=obs.run_chain(bad,{"salary_expectation":CANARY},stage="test",agent="test",fallback=lambda _:"human preserved")
    finally: obs.reset_invocation_sink(token)
    assert out=="human preserved"
    projection=inv.model_dump_json()+str([x.model_dump() for x in seen])+capsys.readouterr().out
    if obs.invocations_path().exists(): projection+=obs.invocations_path().read_text(encoding="utf8")
    assert CANARY not in projection

@pytest.mark.parametrize("event",[
    {"event":"validation_failed","issues":[CANARY]},
    {"event":"browser_error","message":CANARY,"code":"BAD_VALUE"},
    {"event":"field_action_completed","label":"Salary "+CANARY,"control":"textbox"},
    {"event":"question_recorded","question":"Confirm "+CANARY},
])
def test_tape_is_metadata_for_untrusted_portal_text(event):
    from src.workflow.apply_session import record_agent_event
    entries=[]
    store=SimpleNamespace(record_workflow_events=lambda wf,rows:entries.extend(rows) or 1)
    record_agent_event(store,"synthetic",event)
    assert entries and CANARY not in json.dumps(entries)

def test_worker_does_not_promote_cross_workflow_answers(tmp_path,monkeypatch,idle_preparation_manager):
    from src.db.workflow_store import WorkflowStore
    from test_answer_learning import setup_question,field
    from test_w18_save_reusable import _workflow
    from src.workflow import worker
    from src.agents.answer_resolver import AnswerResolver,ResolutionStatus
    store,service,qid=setup_question(tmp_path,key="salary_expectation",observed=field("Salary expectation?",(CANARY,"Other")))
    service.record_profile_scope("origin","candidate-a")
    service.resolve_question(qid,CANARY,save_for_future_use=True)
    _workflow(store,"target")
    workflow=store.load_graph_state("target")["workflow"].model_copy(update={"destination_country_code":"DE"})
    monkeypatch.setenv("GCE_APPLICATION_PREPARATION","1")
    monkeypatch.setenv("GCE_GMAIL_OTP_ENABLED","0")
    with patch.object(worker,"_preparation_enabled",return_value=True), patch.object(worker,"_portal_credentials_from_env",return_value={}), patch("src.workflow.artifacts.resolve_base_resume",return_value=tmp_path/"synthetic.docx"), patch("src.ingestion.candidate_evidence.profile_and_evidence_from_resume",return_value=(profile().model_copy(update={"approved_application_answers":{}}),None)):
        preparation=worker._application_preparation_from_env(store)
        assert preparation is not None
        idle_preparation_manager(preparation)
        loaded=preparation.profile_provider(workflow)
    assert CANARY not in str(loaded.approved_application_answers)
    r=AnswerResolver(loaded,store=store,country_code="DE").resolve_field(field("Salary expectation?",(CANARY,"Other")))
    assert r.status is not ResolutionStatus.RESOLVED
    assert CANARY not in FreeTextDrafter(llm=None,profile=loaded)._evidence_text()
    assert json.loads(service._human_answer(qid)["value_json"])==CANARY

@pytest.mark.parametrize("event",[
    {"event":"takeover_required","reason":CANARY},
    {"event":"page_opened","url":"https://example.invalid/"+CANARY},
    {"event":"page_changed","clicked":CANARY},
    {"event":CANARY},
])
def test_other_tape_fields_have_no_implicit_privacy_authority(event):
    from src.workflow.apply_session import record_agent_event
    entries=[]
    store=SimpleNamespace(record_workflow_events=lambda wf,rows:entries.extend(rows) or 1)
    record_agent_event(store,"synthetic",event)
    assert entries and CANARY not in json.dumps(entries)

def test_direct_session_errors_and_dedupe_do_not_store_private_values():
    from src.workflow.apply_session import record_session_event,record_state,SESSION_FAILED
    entries=[]
    store=SimpleNamespace(record_workflow_events=lambda wf,rows:entries.extend(rows) or 1)
    record_session_event(store,"synthetic","tenant router skipped: "+CANARY,dedupe_part=CANARY)
    record_state(store,"synthetic",SESSION_FAILED,note=CANARY)
    assert len(entries)==2 and CANARY not in json.dumps(entries)
    assert entries[-1]["message"]==SESSION_FAILED

def test_private_values_copied_into_career_or_jd_are_projected_and_schema_is_clean(monkeypatch):
    from src.agents import llm
    model=Spy(); seen=[]
    original=llm.invoke_structured
    def spy(model,prompt,schema,**kwargs):
        seen.append((prompt,schema.model_json_schema()))
        return original(model,prompt,schema,**kwargs)
    person=profile();person.employment[0].summary+=" "+CANARY
    drafter=FreeTextDrafter(llm=model,profile=person,jd_text="Team uses Python "+CANARY)
    with patch.object(llm,"invoke_structured",side_effect=spy):
        result=drafter.draft("Describe pipelines "+CANARY)
    assert result.source=="llm_draft" and seen
    assert CANARY not in str(seen)+str(drafter._cache)
    # Context values must not contaminate another application/profile.
    assert llm.invoke_model(SimpleNamespace(invoke=lambda p:p),"ordinary text")=="ordinary text"

def test_absent_career_evidence_abstains_without_call():
    model=Spy()
    result=FreeTextDrafter(llm=model,profile=CandidateProfile(approved_application_answers={"unknown":CANARY})).draft("Describe experience")
    assert not result.answer and not model.prompts


def test_parser_diagnostics_do_not_retain_rejected_private_input():
    from pydantic import BaseModel
    from src.agents.llm import parse_structured, LLMOutputError
    class Required(BaseModel):
        count: int
    with pytest.raises(LLMOutputError) as caught:
        parse_structured({"content":json.dumps({"count":CANARY})},Required)
    assert CANARY not in str(vars(caught.value))+str(caught.value)


def test_private_schema_is_rejected_without_mutating_options_or_calling_model():
    from pydantic import BaseModel,Field
    from src.agents.answer_privacy import career_scope
    from src.agents.llm import invoke_structured,LLMSchemaError
    class Contract(BaseModel):
        answer: str=Field(description=CANARY)
    model=Spy()
    with career_scope(profile()), pytest.raises(LLMSchemaError):
        invoke_structured(model,"safe career prompt",Contract)
    assert not model.prompts and CANARY in str(Contract.model_json_schema())


def test_contact_values_copied_into_evidence_are_private():
    person=profile().model_copy(update={"phones":["PHONE_CANARY_99017"],"emails":["safe@example.invalid"],"locations":["HOME_CANARY_99118"]})
    drafter=FreeTextDrafter(llm=Spy(),profile=person,jd_text="PHONE_CANARY_99017 HOME_CANARY_99118")
    assert "PHONE_CANARY" not in drafter._evidence_text()
    assert "HOME_CANARY" not in drafter._evidence_text()


@pytest.mark.parametrize("question",["First name", "Are you currently a government official?", "Electronic signature"])
def test_private_application_decisions_do_not_use_career_drafting(question):
    model=Spy()
    result=FreeTextDrafter(llm=model,profile=profile()).draft(question)
    assert not result.answer and not model.prompts


def test_fresh_worker_factory_scoped_replay_and_drafting(tmp_path):
    import os,subprocess,sys
    from test_answer_learning import setup_question
    store,service,qid=setup_question(tmp_path)
    service.record_profile_scope("origin","synthetic")
    service.resolve_question(qid,"Board A",save_for_future_use=True,approved_aliases=["Board A Careers"])
    code = r"""
import sys
from pathlib import Path
from unittest.mock import patch
from src.workflow import worker
from src.db.workflow_store import WorkflowStore
from src.workflow.domain import CandidateProfile,EmploymentEntry
from src.agents.answer_resolver import AnswerResolver,ResolutionStatus
from src.workflow.browser_models import BrowserField,OptionItem
import json
CANARY='PRIVATE_ZEBRA_90451'
class Spy:
    def __init__(self): self.prompts=[]
    def invoke(self,prompt):
        self.prompts.append(str(prompt))
        return {'content':json.dumps({'answer':'I built reliable Python pipelines','grounding':[],'confidence':0.9})}
from src.agents.answer_drafter import FreeTextDrafter
store=WorkflowStore(sys.argv[1])
workflow=store.load_graph_state('origin')['workflow']
profile=CandidateProfile(profile_id='synthetic',skills=['Python'],employment=[EmploymentEntry(employer='Example',title='Engineer',summary='built reliable Python pipelines')],approved_application_answers={'salary_expectation':CANARY})
with patch.object(worker,'_preparation_enabled',return_value=True), patch.object(worker,'_portal_credentials_from_env',return_value={}), patch('src.workflow.artifacts.resolve_base_resume',return_value=Path('synthetic.docx')), patch('src.ingestion.candidate_evidence.profile_and_evidence_from_resume',return_value=(profile,None)):
    service=worker._application_preparation_from_env(store)
    loaded=service.profile_provider(workflow)
q=BrowserField(field_id='fresh',label='Where did you hear about us?',control='select',options=[OptionItem(label=x,value=x) for x in ['Board A Careers','Other']])
assert AnswerResolver(loaded,store=store,country_code='US').resolve_field(q).answer=='Board A Careers'
for country,person in [('DE','synthetic'),('EU','synthetic'),('','synthetic'),('US','different')]:
    r=AnswerResolver(loaded.model_copy(update={'profile_id':person}),store=store,country_code=country).resolve_field(q)
    assert r.status is not ResolutionStatus.RESOLVED,(country,person,r)
model=Spy(); drafter=FreeTextDrafter(llm=model,profile=loaded)
assert drafter.draft('Describe your experience').source=='llm_draft'
assert CANARY not in str(model.prompts)+str(drafter._cache)
print('fresh worker factory, scoped aliases, country/profile isolation and career draft passed')
"""
    from pathlib import Path
    root=Path(__file__).resolve().parents[1]
    child_env={**os.environ,"PYTHONPATH":os.pathsep.join([str(root),str(root/"src")]),
               "GCE_SKIP_DOTENV":"1","GCE_GMAIL_OTP_ENABLED":"0","GCE_INCLUDE_DISCLOSURES":"0"}
    run=subprocess.run([sys.executable,"-c",code,str(store.db_path)],env=child_env,capture_output=True,text=True)
    assert run.returncode==0,run.stdout+run.stderr


@pytest.mark.parametrize("key",["first_name","full_name","approved_application_answers"])
def test_structured_identity_and_unknown_answer_bags_are_private_without_context(key):
    from src.agents.llm import invoke_model
    model=SimpleNamespace(invoke=lambda prompt:prompt)
    result=invoke_model(model,{key:{"unknown_policy":CANARY},"career":{"skills":["Python"]}})
    assert CANARY not in str(result)
    assert result["career"]["skills"]==["Python"]


@pytest.mark.parametrize("key,question",[("how_heard","How did you hear about us?"),("remote_willingness","Would you work remotely?")])
def test_non_sensitive_application_categories_are_not_relabelled_private(key,question):
    result=FreeTextDrafter(llm=None,profile=profile()).draft(question,canonical_key=key)
    assert not result.sensitive


@pytest.mark.parametrize("mode",["full","metadata","off"])
@pytest.mark.parametrize("boundary",["model","chain","tracked","fallback_failure"])
def test_raised_model_errors_and_tracebacks_withhold_private_text(mode,boundary,monkeypatch,capsys):
    import traceback
    from pydantic import BaseModel
    from src.agents.llm import invoke_model,LLMOutputError
    monkeypatch.setenv("GCE_LLM_PROMPT_LOGGING",mode)
    def bad(_): raise ValueError(CANARY)
    class Contract(BaseModel):
        answer: str
    with pytest.raises(LLMOutputError) as caught:
        if boundary=="model": invoke_model(SimpleNamespace(invoke=bad),"safe prompt")
        elif boundary=="chain": obs.run_chain(bad,"safe prompt",stage="test",agent="test")
        elif boundary=="fallback_failure": obs.run_chain(bad,"safe prompt",stage="test",agent="test",fallback=bad)
        else: obs.invoke_structured_tracked(SimpleNamespace(invoke=bad),"safe prompt",Contract,stage="test",agent="test")
    projection="".join(traceback.format_exception(caught.value))+str(vars(caught.value))+capsys.readouterr().out
    if obs.invocations_path().exists(): projection+=obs.invocations_path().read_text(encoding="utf8")
    assert CANARY not in projection


def test_deterministic_fallback_preserves_private_human_value_without_logging_it(monkeypatch):
    monkeypatch.setenv("GCE_LLM_PROMPT_LOGGING","full")
    def bad(_): raise ValueError(CANARY)
    value,inv=obs.run_chain(bad,{"salary_expectation":CANARY},stage="test",agent="test",fallback=lambda original:original["salary_expectation"])
    assert value==CANARY
    assert CANARY not in inv.model_dump_json()+obs.invocations_path().read_text(encoding="utf8")



def test_readiness_tape_preserves_typed_plan_version_but_not_extra_text():
    from src.workflow.apply_session import record_session_event
    entries=[]
    store=SimpleNamespace(record_workflow_events=lambda wf,rows:entries.extend(rows) or 1)
    message="review readiness: Review independently verified; plan v2 ready for final review; submit not actuated"
    record_session_event(store,"synthetic",message)
    record_session_event(store,"synthetic",message+" "+CANARY)
    assert entries[0]["message"]==message
    assert CANARY not in json.dumps(entries)



@pytest.mark.parametrize("career",[{}, {"headline":CANARY}])
def test_job_description_alone_is_not_candidate_evidence(career):
    model=Spy()
    person=CandidateProfile(full_name="Private Person",approved_application_answers={"salary_expectation":CANARY},**career)
    result=FreeTextDrafter(llm=model,profile=person,jd_text="built reliable Python pipelines").draft("Describe experience")
    assert not result.answer and not model.prompts
