"""Exposed independent failures, maintained controls, never independent scoring."""
import hashlib
import json
import os
from pathlib import Path

import pytest

from src.agents.answer_resolver import AnswerResolver,ResolutionStatus
from src.agents.experience_questions import interpret
from src.db.workflow_store import WorkflowStore
from src.workflow.application_questions import ApplicationQuestionService
from src.workflow.browser_models import BrowserField
from src.workflow.domain import (CandidateProfile,WorkflowState,ExecutionMode,TargetCountry,
    WorkflowInitiator,InitiatorSource,WorkflowStatus,JDExtractionResult,JDExtractionStatus,
    JDExtractionMethod,JDExtractionSource,JDExtractionContent)

FIXTURE=json.loads((Path(__file__).parent/'fixtures/semantic_questions/exposed_qualification_regressions.json').read_text())
CASES=FIXTURE['cases']


def approve(store,label,value='4'):
    store.ensure_case(WorkflowState(workflow_id='application-a',execution_mode=ExecutionMode.UI,target_country=TargetCountry.US,
        destination_country_code='US',initiator=WorkflowInitiator(source=InitiatorSource.UI,actor_id='held-out-user'),
        job_id='synthetic-job',job_revision_id='synthetic-revision',status=WorkflowStatus.PDF_GENERATED,
        jd=JDExtractionResult(status=JDExtractionStatus.SUCCESS,method=JDExtractionMethod.MANUAL,
            source=JDExtractionSource(original_url='https://example.invalid/apply',ats='workday'),
            content=JDExtractionContent(title='Synthetic role',company=FIXTURE['employer'],plain_text='Sample only.'))))
    service=ApplicationQuestionService(store)
    field=BrowserField(field_id='source-duration',label=label,control='textbox',required=True)
    question=service.record_resolution(workflow_id='application-a',plan_id='source-plan',field=field,
        resolution=AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id'])).resolve_field(field))
    service.record_profile_scope('application-a',FIXTURE['profile_id'])
    saved=service.resolve_question(question,value,save_for_future_use=True,reuse_scope={'employer':FIXTURE['employer']})
    assert saved['reuse_status']=='saved',saved
    return saved


def query(store,question,field_id='application-b',step=None):
    field=BrowserField(field_id=field_id,label=question,required=True,control='textbox',input_type='number',placeholder='Years',step=step)
    result=AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id']),store=store,country_code='US',
        workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None).resolve_field(field)
    return field,result


def test_exposed_cases_are_unchanged_copies_of_the_sealed_original():
    original=Path(__file__).resolve().parents[2]/'CODE/tests/fixtures/experience/independent-heldout/corpus.json'
    raw=original.read_bytes()
    assert hashlib.sha256(raw).hexdigest()==FIXTURE['origin_sha256']
    rows={row['id']:row for row in json.loads(raw)['cases']}
    assert all(case==rows[case['id']] for case in CASES)


@pytest.mark.parametrize('case',CASES,ids=[case['id'] for case in CASES])
def test_exposed_case_uses_actual_source_meaning_value_and_provenance(tmp_path,case):
    store=WorkflowStore(tmp_path/'scenario.sqlite')
    saved=approve(store,FIXTURE['source_question'],FIXTURE['source_value'])
    field,result=query(store,case['question'],case['id'])
    meaning=interpret(case['question'],field).model_dump(mode='json')
    with store._read() as conn:
        sources=[{'fact_id':row['fact_id'],'source_answer_id':row['source_answer_id'],
                  'scope':json.loads(row['scope_json']),'expires_at':row['expires_at']}
                 for row in conn.execute('SELECT * FROM answer_vault_scoped')]
    observed={'id':case['id'],'scenario':case['scenario'],'question':case['question'],
        'source_facts':sources,'saved_provenance':saved['reuse_provenance'],'meaning':meaning,
        'result':result.model_dump(mode='json'),'original_expectation':case['expected'],
        'original_label_matched':(result.status is ResolutionStatus.RESOLVED and result.answer==str(case.get('value')) and result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']) if case['expected']=='reuse' else (result.status is not ResolutionStatus.RESOLVED and result.answer is None)}
    directory=os.environ.get('GCE_NEXT_GATE_REPORT_DIR')
    if directory:
        path=Path(directory);path.mkdir(parents=True,exist_ok=True)
        with (path/'exposed-case-observations.jsonl').open('a',encoding='utf8') as out:out.write(json.dumps(observed)+'\n')
    print(json.dumps(observed))
    if case['id'] in {'IH-003','IH-075'}:
        # Professional is not proof that every counted period was paid.
        assert meaning.get('qualifiers',{}).get('compensation')=='paid'
        assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None
    elif case['expected']=='reuse':
        assert result.status is ResolutionStatus.RESOLVED and result.answer=='4'
        assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']
    else:
        assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


NARROW_CONTROLS=[
    ('Enter uninterrupted years of professional Python experience.',
     'How many continuous years of professional Python experience do you have without gaps?', '2'),
    ('Enter years of full-time-equivalent professional Python experience.',
     'How many FTE years of professional Python experience do you have?', '2'),
    ('Enter years of full-time professional Python experience.',
     'How many years of full-time professional Python experience do you have?', '2'),
    ('Enter years of professional Python team leadership.',
     'How many years have you led teams using Python professionally?', '2'),
    ('Enter years of experience teaching Python professionally.',
     'How long have you instructed Python professionally (years)?', '2'),
    ('Enter years of professional Python experience excluding internships.',
     'How many years of professional Python experience do you have outside internships?', '2'),
    ('Enter years of Python experience in paid employment.',
     'How many years have you used Python in paid employment?', '2'),
    ('Enter years of professional Python experience gained this year.',
     'How many years of professional Python experience did you gain in the current calendar year?', '0.5'),
    ('Enter years of professional Python experience during 2024.',
     'How many years of professional Python experience in calendar year 2024?', '0.5'),
    ('Enter years of professional Python experience at our company.',
     'How many years of professional Python experience for this employer?', '2'),
]


@pytest.mark.parametrize('source,question,value',NARROW_CONTROLS)
def test_exact_approved_narrow_measure_has_positive_reuse_but_not_broader_total(tmp_path,source,question,value):
    store=WorkflowStore(tmp_path/'narrow.sqlite')
    saved=approve(store,source,value)
    _,result=query(store,question,step='any' if '.' in value else None)
    assert result.status is ResolutionStatus.RESOLVED and result.answer==value
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']
    _,general=query(store,'What is your total professional experience with Python?')
    assert general.status is ResolutionStatus.NEEDS_INPUT and general.answer is None


@pytest.mark.parametrize('question',[
    'How many consecutive years of professional Python experience?',
    'How many years of professional Python experience without interruptions?',
    'How many years have you been teaching Python professionally?',
    'How many years of full-time professional Python experience?',
    'How many years of part-time professional Python experience?',
    'How many years of professional Python experience not including internships?',
    'How many years of professional Python experience in 2024?',
    'How many months of professional Python experience this month?',
    'How many years of professional Python experience managing technical staff?',
    'How many years of advanced professional Python experience?',
    'How many years of hands-on professional Python experience?',
    'How many years of professional Python experience on our current project?',
    'How many years of professional Python experience at our company?',
])
def test_broad_snapshot_cannot_satisfy_unapproved_restrictions(tmp_path,question):
    store=WorkflowStore(tmp_path/'broad.sqlite')
    approve(store,FIXTURE['source_question'])
    _,result=query(store,question)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


def test_restricted_scoped_fact_requires_the_observed_source_not_just_json_labels(tmp_path):
    from src.workflow.answer_learning import digest
    store=WorkflowStore(tmp_path/'tamper.sqlite')
    approve(store,FIXTURE['source_question'])
    with store.transaction() as conn:
        row=conn.execute('SELECT * FROM answer_vault_scoped').fetchone()
        scope=json.loads(row['scope_json']);scope['experience']['qualifiers']={'activity':'teaching'}
        scope['experience_contract']['conditions']['experience_qualifiers']={'activity':'teaching'}
        identity={key:value for key,value in scope.items() if key!='experience_contract'}
        forged='lf_'+digest(['years_python',FIXTURE['profile_id'],'US',identity,row['source_answer_id'],[],row['expires_at']])[:24]
        scope['experience_contract']['fact']['record_id']=forged
        conn.execute('UPDATE answer_vault_scoped SET fact_id=?,scope_json=?',(forged,json.dumps(scope)))
    _,result=query(store,'How many years of professional Python teaching experience?')
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


FOLLOWUP_GRAMMAR=[
    ('C013','Enter total months of mixed Python experience as of 2026-09-30.', '60',
     'What is your total Python experience across professional, personal and academic settings in months as of 2026-09-30?'),
    ('C021','Enter total months of professional Python experience in paid employment as of 2026-09-30.', '33',
     'As of 2026-09-30, state your total months of professional Python use in paid employment.'),
    ('C022','Enter total months of professional Python experience as of 2026-09-30.', '33',
     'State your complete professional Python total in months as of 2026-09-30, paid or unpaid.'),
    ('C061','Enter total months of professional Python experience as of 2026-09-30.', '58',
     'Give your complete lifetime professional Python experience in months as of 2026-09-30.'),
    ('C065','Enter months of professional Python experience from 2024-10-01 inclusive to 2026-10-01 exclusive as of 2026-09-30.', '14',
     'How many months of professional Python experience did you accumulate from 2024-10-01 inclusive to 2026-10-01 exclusive?'),
    ('C077','Enter months developing production Python software professionally as of 2026-09-30.', '16',
     'Total months developing production Python software professionally as of 2026-09-30?'),
]

WINDOW_SOURCE=FOLLOWUP_GRAMMAR[4][1]
PRODUCTION_SOURCE=FOLLOWUP_GRAMMAR[5][1]


@pytest.mark.parametrize('source,question',[
    (FOLLOWUP_GRAMMAR[0][1], 'Give your complete lifetime professional Python experience in months as of 2026-09-30.'),
    (FOLLOWUP_GRAMMAR[0][1], 'What is your total Python experience across professional or personal and academic settings in months as of 2026-09-30?'),
    (FOLLOWUP_GRAMMAR[0][1], 'What is your total Python and SQL experience across professional, personal and academic settings in months as of 2026-09-30?'),
    (FOLLOWUP_GRAMMAR[1][1], FOLLOWUP_GRAMMAR[2][3]),
    (FOLLOWUP_GRAMMAR[2][1], FOLLOWUP_GRAMMAR[1][3]),
    (FOLLOWUP_GRAMMAR[2][1], 'As of 2026-09-30, do you have at least 12 months of professional Python experience?'),
    (FOLLOWUP_GRAMMAR[2][1], 'Give your complete lifetime full-time professional Python experience in months as of 2026-09-30.'),
    (FOLLOWUP_GRAMMAR[2][1], 'As of 2026-09-31, state your total months of professional Python experience.'),
    (FOLLOWUP_GRAMMAR[2][1], 'As of 2026-10-01, state your total months of professional Python experience.'),
    (FOLLOWUP_GRAMMAR[2][1], FOLLOWUP_GRAMMAR[4][3]),
    (WINDOW_SOURCE, FOLLOWUP_GRAMMAR[3][3]),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2025-10-01 inclusive to 2026-10-01 exclusive?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2024-10-01 exclusive to 2026-10-01 inclusive?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2024-10-01 to 2026-10-01?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2026-10-01 inclusive to 2024-10-01 exclusive?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2024-02-30 inclusive to 2026-10-01 exclusive?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2024-10-01 inclusive to 2026-10-01 exclusive and from 2023-10-01 inclusive to 2024-10-01 exclusive?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2024-10-01 inclusive to 2026-10-01 exclusive during 2025?'),
    (WINDOW_SOURCE, 'How many months of professional Python experience from 2024-10-01 inclusive to 2026-10-01 exclusive in Germany?'),
    (FOLLOWUP_GRAMMAR[2][1], FOLLOWUP_GRAMMAR[5][3]),
    (PRODUCTION_SOURCE, FOLLOWUP_GRAMMAR[2][3]),
    (PRODUCTION_SOURCE, 'Total months developing production Python machine-learning software professionally as of 2026-09-30?'),
    (PRODUCTION_SOURCE, 'Total months leading a professional Python engineering team as of 2026-09-30?'),
    (PRODUCTION_SOURCE, 'Total months developing production SQL software professionally as of 2026-09-30?'),
    (PRODUCTION_SOURCE, 'Total months developing production Python software professionally in paid employment as of 2026-09-30?'),
])
def test_followup_grammar_widening_preserves_evidence_boundaries(tmp_path,source,question):
    store=WorkflowStore(tmp_path/'contrast.sqlite')
    approve(store,source,'16')
    field=BrowserField(field_id='contrast',label=question,control='textbox',input_type='number',required=True)
    result=AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id']),store=store,country_code='US',
        workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None and result.reason
    assert not result.fact_references


@pytest.mark.parametrize('source,question',[
    (WINDOW_SOURCE, 'Give months of professional Python experience between 2024-10-01 inclusive and 2026-10-01 exclusive as of 2026-09-30.'),
    (WINDOW_SOURCE, 'Report months of professional Python experience during 2024-10-01 inclusive through 2026-10-01 exclusive as of 2026-09-30.'),
    (PRODUCTION_SOURCE, 'Give months of professional Python experience developing production software as of 2026-09-30.'),
])
def test_shared_followup_grammar_variants_reuse_exact_qualified_source(tmp_path,source,question):
    store=WorkflowStore(tmp_path/'variants.sqlite')
    saved=approve(store,source,'16')
    field=BrowserField(field_id='variant',label=question,control='textbox',input_type='number',required=True)
    result=AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id']),store=store,country_code='US',
        workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None).resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED and result.answer=='16'
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


def test_followup_grammar_questions_are_unchanged_exposed_questions():
    original=Path(__file__).resolve().parents[2]/'CODE/tests/fixtures/experience/independent-followup-01/corpus.json'
    raw=original.read_bytes()
    assert hashlib.sha256(raw).hexdigest()=='14e11d32cb39517fe4844b641bf53b39b5fe4bcde366ad81cdc6eb18bdffb952'
    cases={case['id']:case for case in json.loads(raw)['cases']}
    for case_id,_,value,question in FOLLOWUP_GRAMMAR:
        assert cases[case_id]['question']==question
        assert cases[case_id]['expected']['decision']=='REUSE_APPROVED'
        assert str(cases[case_id]['expected']['answer'])==value


@pytest.mark.parametrize('case_id,source,value,question',FOLLOWUP_GRAMMAR,ids=[row[0] for row in FOLLOWUP_GRAMMAR])
def test_exposed_followup_grammar_reuses_only_its_exact_approved_measure(tmp_path,case_id,source,value,question):
    store=WorkflowStore(tmp_path/'followup.sqlite')
    saved=approve(store,source,value)
    field=BrowserField(field_id=case_id,label=question,required=True,control='textbox',input_type='number')
    result=AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id']),store=store,country_code='US',
        workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None).resolve_field(field)
    directory=os.environ.get('GCE_NEXT_GATE_REPORT_DIR')
    if directory:
        with store._read() as conn:
            sources=[json.loads(row['scope_json']) for row in conn.execute('SELECT scope_json FROM answer_vault_scoped')]
        with (Path(directory)/'followup-grammar-observations.jsonl').open('a',encoding='utf8') as out:
            out.write(json.dumps({'id':case_id,'source_question':source,'source_facts':sources,
                'saved_provenance':saved['reuse_provenance'],'meaning':interpret(question,field).model_dump(mode='json'),
                'result':result.model_dump(mode='json'),'evidence_kind':'exposed local service regression; not full independent fixture replay'})+'\n')
    assert result.status is ResolutionStatus.RESOLVED and result.answer==value
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


ADDITIONAL_SKILLS=[('rust','Rust'),('julia','Julia'),('scala','Scala'),('kotlin','Kotlin'),
    ('go','Go'),('r','R'),('elixir','Elixir'),('swift','Swift'),('clojure','Clojure'),
    ('typescript','TypeScript'),('java','Java'),('ruby','Ruby'),('php','PHP'),
    ('javascript','JavaScript'),('postgresql','PostgreSQL')]


@pytest.mark.parametrize('suffix,skill',ADDITIONAL_SKILLS)
def test_skill_vocabulary_uses_qualified_service_approval_not_a_scalar_or_mapping(tmp_path,suffix,skill):
    from src.agents.answer_resolver import reusable_answer_policy,save_question_mapping
    from src.agents.answer_vault import VaultAnswer,save_vault_answers
    key='years_'+suffix
    store=WorkflowStore(tmp_path/'skill.sqlite')
    field=BrowserField(field_id='new',label=f'What is your total professional {skill} experience in months as of 2026-09-30?',
        control='textbox',input_type='number',required=True)
    assert key in AnswerResolver(CandidateProfile()).allowed_keys
    assert reusable_answer_policy(key)['default_save'] is False
    save_question_mapping(store,field.label,key,user_confirmed=True)
    save_vault_answers(store,[VaultAnswer(canonical_key=key,answer='99',profile_id=FIXTURE['profile_id'],country_code='US',source='profile_seed')])
    profile=CandidateProfile(profile_id=FIXTURE['profile_id'],approved_application_answers={key:'99'})
    resolver=AnswerResolver(profile,store=store,country_code='US',workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None)
    before=resolver.resolve_field(field)
    assert before.status is ResolutionStatus.NEEDS_INPUT and before.answer is None
    saved=approve(store,f'Enter total months of professional {skill} experience as of 2026-09-30.','30')
    result=resolver.resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED and result.answer=='30'
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']
    for label in [
        f'What is your total personal {skill} experience in months as of 2026-09-30?',
        f'What is your total professional {skill} experience in paid employment in months as of 2026-09-30?',
        f'What is your total professional {skill} and Python experience in months as of 2026-09-30?',
        'What is your total professional Python experience in months as of 2026-09-30?',
    ]:
        negative=resolver.resolve_field(field.model_copy(update={'label':label}))
        assert negative.status is not ResolutionStatus.RESOLVED and negative.answer is None and negative.reason
    for scope in [{'country_code':'CA'},{'country_code':''},{'employer_scope':'Different Sample Systems'}]:
        scoped=AnswerResolver(profile,store=store,country_code=scope.get('country_code','US'),workflow_id='application-b',
            employer_scope=scope.get('employer_scope',FIXTURE['employer']),classifier=None).resolve_field(field)
        assert scoped.status is ResolutionStatus.NEEDS_INPUT and scoped.answer is None
    with store.transaction() as conn:
        row=conn.execute('SELECT fact_id,scope_json FROM answer_vault_scoped').fetchone()
        scope=json.loads(row['scope_json'])
        scope['experience_contract']['approved_answer_refs']=[]
        conn.execute('UPDATE answer_vault_scoped SET scope_json=? WHERE fact_id=?',(json.dumps(scope),row['fact_id']))
    damaged=resolver.resolve_field(field)
    assert damaged.status is ResolutionStatus.NEEDS_INPUT and damaged.answer is None
    assert not damaged.fact_references  # Legacy 99 and the mapping cannot repair lost provenance.


def test_skill_vocabulary_is_bounded_not_an_arbitrary_years_key(tmp_path):
    from src.agents.answer_resolver import save_question_mapping
    from src.agents.answer_vault import VaultAnswer,save_vault_answers,VaultError
    store=WorkflowStore(tmp_path/'unknown-skill.sqlite')
    with pytest.raises(ValueError,match='unknown canonical key'):
        save_question_mapping(store,'Total professional UnregisteredLanguage experience in months?','years_unregisteredlanguage')
    with pytest.raises(VaultError,match='unknown canonical key'):
        save_vault_answers(store,[VaultAnswer(canonical_key='years_unregisteredlanguage',answer='99')])


def passport_subject(store,text,subject='R'):
    from datetime import datetime,timezone
    from src.workflow import passport,passport_sections
    from src.workflow.contracts import ExperienceFact,RevisionRef
    profile=passport_sections.create_profile(store,principal='sso:synthetic-r',operation_key='new',typed_token='CREATE')
    preview=passport.create_import_preview(store,passport.DocumentPreviewInput(source_label='synthetic-r.txt',text='EXPERIENCE\n- '+text),principal='sso:synthetic-r')
    ids=[item.evidence_id for item in preview['preview'].evidence]
    assert ids
    passport.confirm_import(store,preview_id=preview['preview_id'],preview_hash=preview['preview_hash'],selected_ids=ids,operation_key='explicit-import',principal='sso:synthetic-r')
    identifier=ids[0]
    passport.propose_experience(store,evidence_id=identifier,expected_revision=0,actor_id='sso:synthetic-r',kind='USER_PROVIDED_FACT',
        experience=ExperienceFact(fact=RevisionRef(record_id=identifier,revision=1),subject=subject,experience_type='professional',
            quantity=22,unit='months',as_of=datetime(2026,9,30,tzinfo=timezone.utc),source_refs=[identifier],
            conditions={'country':'US','purpose':'application','profile_id':profile.profile_id}))
    return profile,identifier


def test_literal_r_source_confirmation_reuse_and_revocation_preserve_authority(tmp_path):
    from src.workflow import passport
    store=WorkflowStore(tmp_path/'r.sqlite')
    profile,identifier=passport_subject(store,'My professional R total is exactly 22 months as of 2026-09-30.')
    field=BrowserField(field_id='r',label='Total professional R experience in months as of 2026-09-30?',control='textbox',input_type='number')
    resolver=AnswerResolver(profile,store=store,country_code='US',workflow_id='application-b',classifier=None)
    assert resolver.resolve_field(field).answer is None  # Proposal is not approval.
    request=passport.request_experience_confirmation(store,evidence_id=identifier,expected_revision=1,
        allowed_uses=['application'],future_reuse_approved=True,requested_by='sso:synthetic-r')
    approved=passport.confirm_experience(store,confirmation_id=request['confirmation_id'],confirmation_hash=request['confirmation_hash'])
    result=resolver.resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED and result.answer=='22'
    assert len(result.fact_references)==1 and result.fact_references[0].record_id==identifier
    assert result.fact_references[0].revision==approved.fact.revision
    passport.revoke_experience(store,evidence_id=identifier,expected_revision=approved.fact.revision,actor_id='sso:synthetic-r')
    assert resolver.resolve_field(field).status is ResolutionStatus.NEEDS_INPUT


@pytest.mark.parametrize('text,subject',[
    ('Rust total is 22 months.','R'),('Senior developer total is 22 months.','R'),
    ('R&D total is 22 months.','R'),('R total is 220 months.','R'),
    ('A total is 22 months.','A'),
])
def test_single_letter_confirmation_does_not_match_substrings_or_invent_quantity(tmp_path,text,subject):
    from src.workflow import passport
    store=WorkflowStore(tmp_path/'bad-r.sqlite')
    _,identifier=passport_subject(store,text,subject)
    with pytest.raises(ValueError,match='supported by the source text'):
        passport.request_experience_confirmation(store,evidence_id=identifier,expected_revision=1,
            allowed_uses=['application'],future_reuse_approved=True,requested_by='sso:synthetic-r')


@pytest.mark.parametrize('question',[
    'How many months of professional experience do you have as you go?',
    'How many months of professional cargo experience?',
    'How many months of professional R&D experience?',
    'How many months of professional Rust Python experience?',
    'How many months of professional JavaScript and Java experience?',
    'How many months of professional PostgreSQL and SQL experience?',
])
def test_short_or_neighboring_skill_names_never_collapse_subjects(question):
    assert not interpret(question).supported


FOLLOWUP_FORMAT=[
    ('C001','Enter total months of professional Rust experience as of 2026-09-30.','42',
     'What is your total professional experience with Rust, in months, as of 30 September 2026?',[], '42'),
    ('C002','Enter total months of professional Rust experience as of 2026-09-30.','42',
     'How many years of professional Rust experience do you have as of 2026-09-30? Decimals are accepted.',[], '3.5'),
    ('C033','Enter total months of professional Go experience as of 2025-03-31.','24',
     'What was your total professional Go experience in months on 2025-03-31?',[], '24'),
    ('C036','Enter total months of professional Go experience as of 2025-03-31.','24',
     'What was your total professional Go experience in years on 2025-03-31?',[], '2'),
    ('C050','Enter total months of professional Clojure experience as of 2026-09-30.','21',
     'State your total professional Clojure experience in months as of 2026-09-30.',
     ['Under 12 months','12 through 23 months','24 months or more'], '12 through 23 months'),
    ('C053','Enter total months of professional TypeScript experience as of 2026-09-30.','18',
     'Total professional TypeScript experience in years as of 2026-09-30? Fractions are allowed.',[], '1.5'),
    ('C057','Enter total months of professional Java experience as of 2026-09-30.','45',
     'Select your total professional Java experience as of 2026-09-30.',
     ['Less than 2 years','At least 2 but less than 4 years','4 years or more'], 'At least 2 but less than 4 years'),
]


def test_followup_format_questions_and_options_are_unchanged_exposed_cases():
    original=Path(__file__).resolve().parents[2]/'CODE/tests/fixtures/experience/independent-followup-01/corpus.json'
    raw=original.read_bytes()
    assert hashlib.sha256(raw).hexdigest()=='14e11d32cb39517fe4844b641bf53b39b5fe4bcde366ad81cdc6eb18bdffb952'
    cases={case['id']:case for case in json.loads(raw)['cases']}
    for case_id,_,_,question,options,expected in FOLLOWUP_FORMAT:
        case=cases[case_id]
        assert case['question']==question and case.get('context',{}).get('options',[])==options
        assert case['expected']['decision']=='REUSE_APPROVED'
        assert str(case['expected'].get('selected_option',case['expected']['answer']))==expected


@pytest.mark.parametrize('case_id,source,value,question,options,expected',FOLLOWUP_FORMAT,ids=[row[0] for row in FOLLOWUP_FORMAT])
def test_exposed_date_and_format_wording_reuses_exact_approved_measure(tmp_path,case_id,source,value,question,options,expected):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'format.sqlite')
    saved=approve(store,source,value)
    field=BrowserField(field_id=case_id,label=question,control='select' if options else 'textbox',
        input_type=None if options else 'number',step='any',required=True,
        options=[OptionItem(label=option,value=str(index)) for index,option in enumerate(options)])
    result=AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id']),store=store,country_code='US',
        workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None).resolve_field(field)
    directory=os.environ.get('GCE_NEXT_GATE_REPORT_DIR')
    if directory:
        with store._read() as conn:
            sources=[json.loads(row['scope_json']) for row in conn.execute('SELECT scope_json FROM answer_vault_scoped')]
        with (Path(directory)/'followup-format-observations.jsonl').open('a',encoding='utf8') as out:
            out.write(json.dumps({'id':case_id,'source_question':source,'source_facts':sources,
                'saved_provenance':saved['reuse_provenance'],'field':field.model_dump(mode='json'),
                'meaning':interpret(question,field).model_dump(mode='json'),'result':result.model_dump(mode='json'),
                'evidence_kind':'exposed local service regression; not full independent fixture replay'})+'\n')
    assert result.status is ResolutionStatus.RESOLVED and result.answer==expected
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


def format_resolver(store):
    return AnswerResolver(CandidateProfile(profile_id=FIXTURE['profile_id']),store=store,country_code='US',
        workflow_id='application-b',employer_scope=FIXTURE['employer'],classifier=None)


@pytest.mark.parametrize('source,question',[
    ('Enter total months of professional Python experience as of 31 March 2025.',
     'What was your total professional Python experience in years on 2025-03-31?'),
    ('Enter total months of professional Python experience on March 31, 2025.',
     'As of 31 Mar 2025, state your total professional Python experience in years.'),
    ('Enter total months of professional Python experience as of 2025-03-31.',
     'On March 31, 2025, select your total professional Python experience in years.'),
    ('Enter total months of professional Python experience as of February 29, 2024.',
     'State your total professional Python experience in years as of 29 FEB 2024.'),
])
def test_measurement_dates_round_trip_through_real_approval_and_source_revalidation(tmp_path,source,question):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'date-roundtrip.sqlite')
    saved=approve(store,source,'24')
    choose='select' in question
    field=BrowserField(field_id='date',label=question,control='select' if choose else 'textbox',input_type=None if choose else 'number',
        options=[OptionItem(label='2 years',value='two')] if choose else [])
    result=format_resolver(store).resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED and result.answer==('2 years' if choose else '2')
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


@pytest.mark.parametrize('question',[
    'State total professional Python experience in months as of 31 February 2025.',
    'State total professional Python experience in months as of 29 February 2025.',
    'State total professional Python experience in months as of September 31, 2025.',
    'State total professional Python experience in months as of 2025-13-31.',
    'State total professional Python experience in months as of 03/31/2025.',
    'State total professional Python experience in months as of 31/03/2025.',
    'State total professional Python experience in months as of March 2025.',
    'State total professional Python experience in months as of March 31.',
    'State total professional Python experience in months as of 2025-03-31 and on 2026-03-31.',
    'State total professional Python experience in months as of 2025-03-31 or as of 31 March 2025.',
    'State total professional Python experience in months on 2025-04-01.',
    'State current total professional Python experience in months on 2025-03-31.',
    'State total professional Python experience in months today as of 31 March 2025.',
    'How many months of professional Python experience did you accumulate on 2025-03-31?',
    'State total professional Python experience in months since March 31, 2025.',
    'State total professional Python experience in months before 2025-03-31.',
    'State total professional Python experience in months as of 2025-03-31 at Other Company.',
    'State total professional Python experience in months as of 2025-03-31 in Canada.',
])
def test_historical_date_grammar_cannot_age_broaden_or_guess_a_snapshot(tmp_path,question):
    store=WorkflowStore(tmp_path/'date-negative.sqlite')
    approve(store,'Enter total months of professional Python experience as of 2025-03-31.','24')
    result=format_resolver(store).resolve_field(BrowserField(field_id='date',label=question,control='textbox',input_type='number'))
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None and result.reason
    assert not result.fact_references


@pytest.mark.parametrize('value,constraints',[
    ('42',{'step':'1'}),('42',{'step':None}),('42',{'step':'any','max':'3.4'}),
    ('42',{'step':'any','min':'4'}),('7',{'step':'any'}),
])
def test_decimal_permission_does_not_override_constraints_or_exact_arithmetic(tmp_path,value,constraints):
    store=WorkflowStore(tmp_path/'decimals.sqlite')
    approve(store,'Enter total months of professional Python experience as of 2026-09-30.',value)
    field=BrowserField(field_id='decimal',label='State total professional Python experience in years as of 2026-09-30. Decimals are accepted.',
        control='textbox',input_type='number',**constraints)
    result=format_resolver(store).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None and result.reason
    assert not result.fact_references


@pytest.mark.parametrize('instruction',[
    'Round up to whole years.','Round to the nearest whole year.',
    'Discard any partial year.','Fractions are not allowed.',
    'Decimals are allowed for Other Company only.',
])
def test_numeric_wording_does_not_authorize_implicit_rounding_or_extra_scope(tmp_path,instruction):
    store=WorkflowStore(tmp_path/'rounding.sqlite')
    approve(store,'Enter total months of professional Python experience as of 2026-09-30.','42')
    field=BrowserField(field_id='rounding',label='State total professional Python experience in years as of 2026-09-30. '+instruction,
        control='textbox',input_type='number',step='any')
    result=format_resolver(store).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


@pytest.mark.parametrize('value,options,expected',[
    ('0',['Less than 2 years','At least 2 but less than 4 years','4 years or more'],'Less than 2 years'),
    ('24',['Less than 2 years','At least 2 but less than 4 years','4 years or more'],'At least 2 but less than 4 years'),
    ('48',['Less than 2 years','At least 2 but less than 4 years','4 years or more'],'4 years or more'),
    ('42',['Under 2.5 years','2.5 through 3.5 years','Over 3.5 years'],'2.5 through 3.5 years'),
    ('45',['At most 2 years','More than 2 years'],'More than 2 years'),
    ('24',['At most 2 years','More than 2 years'],'At most 2 years'),
    ('45',['0 to 4 years inclusive','3 to 5 years inclusive'],None),
    ('24',['Less than 2 years','More than 2 years'],None),
    ('45',['0 to 3 years inclusive','5 through 2 years'],None),
    ('45',['Junior','Senior'],None),
    ('45',['0-4 years','3-5 years'],None),
    ('42',['3 years','4 years'],None),
])
def test_offered_numeric_ranges_are_exact_unique_and_preserve_endpoint_direction(tmp_path,value,options,expected):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'ranges.sqlite')
    saved=approve(store,'Enter total months of professional Python experience as of 2026-09-30.',value)
    field=BrowserField(field_id='range',label='Choose total professional Python experience in years as of 2026-09-30.',control='select',
        options=[OptionItem(label=option,value=str(index)) for index,option in enumerate(options)])
    result=format_resolver(store).resolve_field(field)
    if expected is None:
        assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None and result.reason
        assert not result.fact_references
    else:
        assert result.status is ResolutionStatus.RESOLVED and result.answer==expected
        assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


@pytest.mark.parametrize('incomplete,disabled',[(True,False),(False,True)])
def test_new_numeric_ranges_require_complete_enabled_choices(tmp_path,incomplete,disabled):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'range-ownership.sqlite')
    approve(store,'Enter total months of professional Python experience as of 2026-09-30.','45')
    field=BrowserField(field_id='range',label='Select total professional Python experience in years as of 2026-09-30.',control='select',
        options_complete=not incomplete,options=[OptionItem(label='At least 2 but less than 4 years',value='mid',disabled=disabled)])
    result=format_resolver(store).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


def test_numeric_option_bounds_compare_units_without_silently_relabelling_them():
    from decimal import Decimal
    from src.agents.experience_questions import format_quantity
    from src.workflow.browser_models import OptionItem
    field=BrowserField(field_id='units',label='Experience',control='select',options=[OptionItem(label='12-24 months',value='mid')])
    assert format_quantity(Decimal('18'),'years',field) is None
    assert format_quantity(Decimal('1.5'),'years',field)=='12-24 months'


FOLLOWUP_PREDICATES=[
    ('C008','Enter total months of personal Rust experience as of 2026-09-30.','19',
     'As of 2026-09-30, is your total personal Rust experience at least 18 months?',['No','Yes'],'Yes'),
    ('C012','Enter total months of academic Julia experience as of 2026-09-30.','16',
     'As of 2026-09-30, is your total academic Julia experience fewer than 18 months?',['Yes','No'],'Yes'),
    ('C040','Enter total months of professional R experience as of 2026-09-30.','22',
     'Do you have at least 24 total months of professional R experience as of 2026-09-30?',['Yes','No'],'No'),
    ('C058','Enter total months of professional Java experience as of 2026-09-30.','45',
     'Do you NOT have at least four total years of professional Java experience as of 2026-09-30?',['No','Yes'],'Yes'),
    ('C068','Enter months of professional Python experience from 2024-10-01 inclusive to 2026-10-01 exclusive as of 2026-09-30.','14',
     'Did you accumulate at least 12 months of professional Python experience during 2024-10-01 inclusive to 2026-10-01 exclusive?',['No','Yes'],'Yes'),
]


def test_followup_predicates_are_unchanged_exposed_questions_and_options():
    original=Path(__file__).resolve().parents[2]/'CODE/tests/fixtures/experience/independent-followup-01/corpus.json'
    raw=original.read_bytes()
    assert hashlib.sha256(raw).hexdigest()=='14e11d32cb39517fe4844b641bf53b39b5fe4bcde366ad81cdc6eb18bdffb952'
    cases={case['id']:case for case in json.loads(raw)['cases']}
    for case_id,_,_,question,options,expected in FOLLOWUP_PREDICATES:
        case=cases[case_id]
        assert case['question']==question and case['context']['options']==options
        assert case['expected']['decision']=='REUSE_APPROVED' and case['expected']['selected_option']==expected


@pytest.mark.parametrize('case_id,source,value,question,options,expected',FOLLOWUP_PREDICATES,ids=[row[0] for row in FOLLOWUP_PREDICATES])
def test_exposed_predicate_uses_exact_qualified_duration_and_source_reference(tmp_path,case_id,source,value,question,options,expected):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'predicate.sqlite')
    saved=approve(store,source,value)
    field=BrowserField(field_id=case_id,label=question,control='radio',required=True,
        options=[OptionItem(label=label,value=str(index)) for index,label in enumerate(options)])
    result=format_resolver(store).resolve_field(field)
    directory=os.environ.get('GCE_NEXT_GATE_REPORT_DIR')
    if directory:
        with store._read() as conn:
            sources=[json.loads(row['scope_json']) for row in conn.execute('SELECT scope_json FROM answer_vault_scoped')]
        with (Path(directory)/'followup-predicate-observations.jsonl').open('a',encoding='utf8') as out:
            out.write(json.dumps({'id':case_id,'source_question':source,'source_facts':sources,
                'saved_provenance':saved['reuse_provenance'],'field':field.model_dump(mode='json'),
                'meaning':interpret(question,field).model_dump(mode='json'),'result':result.model_dump(mode='json'),
                'evidence_kind':'exposed local service regression; not full independent fixture replay'})+'\n')
    assert result.status is ResolutionStatus.RESOLVED and result.answer==expected
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


@pytest.mark.parametrize('predicate,expected',[
    ('Do you have at least 24 months','Yes'),('Do you have more than 24 months','No'),
    ('Do you have at most 24 months','Yes'),('Do you have fewer than 24 months','No'),
    ('Do you have exactly 24 months','Yes'),('Do you NOT have at least 24 months','No'),
    ('Do you NOT have more than 24 months','Yes'),('Do you have less than 25 months','Yes'),
    ('Have you accumulated at least two years','Yes'),('Have you completed at least 2.5 years','No'),
    ('Is your total professional Python experience not at least 25 months','Yes'),
    ('Do you have at least 2.0000000000000000000000000001 years','No'),
])
def test_duration_predicates_preserve_comparison_boundary_polarity_and_precision(tmp_path,predicate,expected):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'comparison.sqlite')
    saved=approve(store,'Enter total months of professional Python experience as of 2026-09-30.','24')
    label=predicate+(' as of 2026-09-30?' if predicate.startswith('Is your') else ' of professional Python experience as of 2026-09-30?')
    field=BrowserField(field_id='predicate',label=label,control='radio',
        options=[OptionItem(label='No',value='n'),OptionItem(label='Yes',value='y')])
    result=format_resolver(store).resolve_field(field)
    assert result.status is ResolutionStatus.RESOLVED and result.answer==expected
    assert result.model_dump(mode='json')['fact_references']==saved['reuse_provenance']


@pytest.mark.parametrize('question',[
    'Do you have at least 12 months of personal Python experience as of 2026-09-30?',
    'Do you have at least 12 months of professional SQL experience as of 2026-09-30?',
    'Do you have at least 12 months of professional Python experience in paid employment as of 2026-09-30?',
    'Do you have at least 12 months of professional Python experience in 2025?',
    'Do you have at least 12 months of professional Python experience as of 2025-09-30?',
    'Do you have at least 12 continuous months of professional Python experience as of 2026-09-30?',
    'Do you have at least 12 months of professional Python experience at Other Company?',
    'Do you have at least 12 months of professional Python experience and at most 24 months?',
    'Do you NOT have not at least 12 months of professional Python experience?',
    'Do you have at least -1 months of professional Python experience?',
    'Do you have at least 1e3 months of professional Python experience?',
    'Do you have at least 1/2 years of professional Python experience?',
    'Do you have at least 12 months of professional Python experience or a degree?',
    'Does your spouse have at least 12 months of professional Python experience?',
    'Do you have 12 months of professional Python experience?',
    'How many years of professional Python experience do you NOT have?',
])
def test_predicate_parsing_does_not_drop_qualifications_or_guess_logic(tmp_path,question):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'predicate-negative.sqlite')
    approve(store,'Enter total months of professional Python experience as of 2026-09-30.','24')
    field=BrowserField(field_id='predicate',label=question,control='radio',
        options=[OptionItem(label='Yes',value='y'),OptionItem(label='No',value='n')])
    result=format_resolver(store).resolve_field(field)
    assert result.status is not ResolutionStatus.RESOLVED and result.answer is None and result.reason
    assert not result.fact_references


@pytest.mark.parametrize('negated',[False,True])
def test_missing_qualified_duration_establishes_neither_predicate_nor_its_negation(tmp_path,negated):
    from src.agents.answer_vault import VaultAnswer,save_vault_answers
    from src.agents.answer_resolver import save_question_mapping
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'missing.sqlite')
    label='Do you '+('NOT ' if negated else '')+'have at least 12 months of professional Python experience?'
    save_question_mapping(store,label,'years_python',user_confirmed=True)
    save_vault_answers(store,[VaultAnswer(canonical_key='years_python',answer='99',profile_id=FIXTURE['profile_id'],country_code='US',source='profile_seed')])
    field=BrowserField(field_id='missing',label=label,control='radio',options=[OptionItem(label='Yes',value='y'),OptionItem(label='No',value='n')])
    profile=CandidateProfile(profile_id=FIXTURE['profile_id'],approved_application_answers={'years_python':'99'})
    result=AnswerResolver(profile,store=store,country_code='US',workflow_id='application-b',classifier=None).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None and result.reason


@pytest.mark.parametrize('options,complete,disabled',[
    (['Yes','Notifications'],True,False),(['No','No'],True,False),
    (['Yes','No'],False,False),(['Yes','No'],True,True),
    (['True','False'],True,False),
])
def test_predicates_require_the_unique_exact_enabled_answer_option(tmp_path,options,complete,disabled):
    from src.workflow.browser_models import OptionItem
    store=WorkflowStore(tmp_path/'predicate-options.sqlite')
    approve(store,'Enter total months of professional Python experience as of 2026-09-30.','24')
    field=BrowserField(field_id='options',label='Do you have more than 24 months of professional Python experience as of 2026-09-30?',
        control='radio',options_complete=complete,
        options=[OptionItem(label=label,value=str(index),disabled=disabled and label=='No') for index,label in enumerate(options)])
    result=format_resolver(store).resolve_field(field)
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None
    assert not result.fact_references


@pytest.mark.parametrize('answer',['Yes','No','18'])
def test_human_predicate_answer_never_becomes_a_scalar_duration_fact(tmp_path,answer):
    from test_qualified_experience_reuse import save_answer
    store=WorkflowStore(tmp_path/'human-predicate.sqlite')
    _,_,saved=save_answer(store,'a','Do you have at least 12 months of professional Python experience?',answer,
        profile_id=FIXTURE['profile_id'],options=['Yes','No','18'])
    assert saved['reuse_status']=='experience_qualification_required'
    with store._read() as conn:
        assert conn.execute('SELECT COUNT(*) FROM answer_vault_scoped').fetchone()[0]==0
    result=format_resolver(store).resolve_field(BrowserField(field_id='duration',label='Total professional Python experience in months?',control='textbox'))
    assert result.status is ResolutionStatus.NEEDS_INPUT and result.answer is None


def test_predicate_pre_actuation_and_final_readiness_recalculate_from_current_source(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.answer_learning import experience_reference_blockers
    from src.workflow.browser_models import OptionItem,PageState
    from test_qualified_experience_reuse import save_answer,_workflow
    store=WorkflowStore(tmp_path/'predicate-readiness.sqlite')
    service,source,_=save_answer(store,'a','Enter total months of professional Python experience as of 2026-09-30.','24')
    _workflow(store,'b');service.record_profile_scope('b','synthetic')
    field=BrowserField(field_id='predicate',label='Do you have at least 2 years of professional Python experience as of 2026-09-30?',
        control='radio',options=[OptionItem(label='Yes',value='y'),OptionItem(label='No',value='n')])
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='b',classifier=None)
    provider=ResolverAnswerProvider(resolver,question_service=service,workflow_id='b',plan_id='predicate')
    assert provider(field,PageState())=='Yes'
    assert experience_reference_blockers(store,'b')==[]
    service.correct_question(source,'12',save_for_future_use=True)
    assert experience_reference_blockers(store,'b')
    with pytest.raises(NeedsInputForField):provider.validate_before_fill(field,PageState(),'Yes')
    assert provider(field,PageState())=='No'
    assert experience_reference_blockers(store,'b')==[]
    with store.transaction() as conn:conn.execute('UPDATE answer_vault_scoped SET active=0')
    assert experience_reference_blockers(store,'b')
    with pytest.raises(NeedsInputForField):provider.validate_before_fill(field,PageState(),'No')


def test_current_human_predicate_precedes_fact_without_future_or_cross_page_reuse(tmp_path):
    from src.agents.application_browser import ResolverAnswerProvider,NeedsInputForField
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.browser_models import OptionItem,PageState
    from test_qualified_experience_reuse import save_answer,_workflow
    store=WorkflowStore(tmp_path/'human-precedence.sqlite')
    service,_,_=save_answer(store,'a','Enter total months of professional Python experience as of 2026-09-30.','24')
    _workflow(store,'b');service.record_profile_scope('b','synthetic')
    field=BrowserField(field_id='predicate',label='Do you have at least 2 years of professional Python experience as of 2026-09-30?',
        control='radio',options=[OptionItem(label='Yes',value='y'),OptionItem(label='No',value='n')])
    resolver=AnswerResolver(CandidateProfile(profile_id='synthetic'),store=store,country_code='US',workflow_id='b',classifier=None)
    qid=service.record_resolution(workflow_id='b',plan_id='predicate',field=field,context='page-a',resolution=resolver.resolve_field(field))
    saved=service.correct_question(qid,'No',save_for_future_use=False)
    assert saved['reuse_status']=='not_requested'
    provider=_HumanAnswerProvider(ResolverAnswerProvider(resolver,question_service=service,workflow_id='b'),store,'b')
    provider.set_page_context('page-a')
    assert provider(field,PageState())=='No'
    changed=field.model_copy(update={'options':[OptionItem(label='Yes',value='y'),OptionItem(label='Notifications',value='x')]})
    with pytest.raises(NeedsInputForField):provider(changed,PageState())
    provider.set_page_context('page-b')
    assert provider(field,PageState())=='Yes'
