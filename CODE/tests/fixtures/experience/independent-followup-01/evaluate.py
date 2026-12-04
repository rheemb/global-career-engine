"""Independent phase-2 adapter. No test imports, browser, model or network.

The sealed corpus is data, never changed. Source API choices and unsupported
representations are receipts, not permission to adjust a case or expectation.
"""
import datetime as dt
from decimal import Decimal, InvalidOperation
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import traceback
import uuid

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
CORPUS_SHA = '14e11d32cb39517fe4844b641bf53b39b5fe4bcde366ad81cdc6eb18bdffb952'
REAL_DATETIME = dt.datetime
NOW = REAL_DATETIME(2026, 9, 30, 12, tzinfo=dt.timezone.utc)

def utc():
    return REAL_DATETIME.now(dt.timezone.utc).isoformat()

def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()

def write_new(path, value):
    with Path(path).open('x', encoding='utf-8', newline='\n') as stream:
        json.dump(value, stream, indent=2, ensure_ascii=False, default=str)
        stream.write('\n')

def corpus():
    assert sha(HERE/'corpus.json') == CORPUS_SHA
    return json.loads((HERE/'corpus.json').read_bytes())

def deny_external(event, args):
    if event in {'socket.connect', 'socket.connect_ex', 'socket.getaddrinfo',
                 'socket.bind', 'subprocess.Popen', 'os.system', 'os.startfile'}:
        raise RuntimeError('Independent synthetic worker forbids external action: '+event)

class SyntheticClock(REAL_DATETIME):
    @classmethod
    def now(cls, tz=None):
        return NOW.astimezone(tz) if tz else NOW.replace(tzinfo=None)
    @classmethod
    def utcnow(cls):
        return NOW.replace(tzinfo=None)

def set_clock(date='2026-09-30'):
    global NOW
    NOW = REAL_DATETIME.fromisoformat(date+'T12:00:00+00:00')
    for name, module in list(sys.modules.items()):
        if name.startswith('src.') and getattr(module, 'datetime', None) is REAL_DATETIME:
            module.datetime = SyntheticClock

def import_services():
    # -I and explicit CODE prevent tests or a sibling checkout from being imported.
    sys.path.insert(0, str(ROOT/'CODE'))
    sys.addaudithook(deny_external)
    from src.db.workflow_store import WorkflowStore
    from src.agents.answer_resolver import AnswerResolver, QuestionResolution, ResolutionStatus, save_question_mapping
    from src.agents.application_browser import ResolverAnswerProvider, NeedsInputForField
    from src.workflow.application_preparation import _HumanAnswerProvider
    from src.workflow.application_questions import ApplicationQuestionService
    from src.workflow.browser_models import BrowserField, OptionItem, PageState
    from src.workflow import passport, passport_sections, answer_learning
    from src.workflow.contracts import ExperienceFact, RevisionRef
    from src.workflow.domain import (CandidateProfile, WorkflowState, ExecutionMode, TargetCountry,
        WorkflowInitiator, InitiatorSource, WorkflowStatus, JDExtractionResult, JDExtractionStatus,
        JDExtractionMethod, JDExtractionSource, JDExtractionContent)
    return locals()

API = {}
DATA = None

def workflow(store, identifier, country='CA', employer='Lumen Orchard'):
    store.ensure_case(API['WorkflowState'](workflow_id=identifier,
        execution_mode=API['ExecutionMode'].UI, target_country=API['TargetCountry'].EU,
        destination_country_code=country or '',
        initiator=API['WorkflowInitiator'](source=API['InitiatorSource'].UI, actor_id='independent-synthetic-human'),
        job_id='synthetic-job-'+identifier, job_revision_id='synthetic-revision-'+identifier,
        status=API['WorkflowStatus'].PDF_GENERATED,
        jd=API['JDExtractionResult'](status=API['JDExtractionStatus'].SUCCESS,
            method=API['JDExtractionMethod'].MANUAL,
            source=API['JDExtractionSource'](original_url='https://example.invalid/synthetic/'+identifier, ats='workday'),
            content=API['JDExtractionContent'](title='Synthetic semantic review', company=employer,
                plain_text='Synthetic offline question context only; no navigation.'))))

def field_for(case):
    context = {**DATA['interpretation']['default_context'], **case.get('context', {})}
    control = context['control']
    numeric = control == 'numeric_text'
    kwargs = dict(field_id=context.get('field', case['id']), label=case['question'],
                  control='textbox' if control in {'numeric_text', 'text', 'signature_text'} else control,
                  required=True, options_complete=True,
                  options=[API['OptionItem'](label=value, value=value) for value in context.get('options', [])])
    if numeric:
        kwargs.update(input_type='number', step='1' if context.get('integer_only') else 'any')
    if context.get('help_text'):
        kwargs['section'] = context['help_text']
    return API['BrowserField'](**kwargs), context

def approval(fixture, record=None):
    record = record or fixture
    name = record.get('approval', 'A1')
    text = record.get(name, fixture.get(name))
    return DATA['interpretation']['default_approval_wording'] if text == 'DEFAULT' else text

def issue(ledger, stage, error, **details):
    ledger['setup_errors'].append({'stage': stage, 'reason': str(error), **details})

def attempt(ledger, stage, callback):
    try:
        return callback()
    except Exception as error:
        issue(ledger, stage, type(error).__name__+': '+str(error))
        return None

def source_text(fixture, record=None):
    record = record or fixture
    name = record.get('source', 'S1')
    return record.get(name, fixture.get(name)), name

def conditions(profile, fixture, qualifiers=None, *, current=None, extra=None):
    result = {'country': 'CA', 'purpose': 'application', 'profile_id': profile.profile_id}
    scope = fixture.get('scope', {})
    if isinstance(scope.get('employers'), list):
        result['employer'] = scope['employers'][0].casefold()
    if qualifiers:
        result['experience_qualifiers'] = qualifiers
    if current:
        result.update(workflow_id=current['workflow'], page_context=current['page'])
    result.update(extra or {})
    return result

def import_exact_source(store, fixture, record, ledger, suffix, text=None):
    text, source = (source_text(fixture, record) if text is None else (text, 'combined-source'))
    # Heading/bullet are parser framing only. All fact text remains verbatim.
    document = 'EXPERIENCE\n- '+text
    service = API['passport']
    preview = service.create_import_preview(store, service.DocumentPreviewInput(
        source_label=fixture['id']+'-'+suffix+'.txt', text=document), principal=ledger['principal'])
    ids = [item.evidence_id for item in preview['preview'].evidence
           if text in (item.source_quote or '')]
    if len(ids) != 1:
        raise ValueError('exact original source span did not yield one evidence record')
    imported = service.confirm_import(store, preview_id=preview['preview_id'],
        preview_hash=preview['preview_hash'], selected_ids=ids,
        operation_key='import-'+suffix, principal=ledger['principal'])
    ledger['source_imports'].append({'source': source, 'text': text, 'evidence_id': ids[0],
                                   'receipt': imported, 'preview_hash': preview['preview_hash']})
    return ids[0]

def passport_fact(store, profile, fixture, record, ledger, *, suffix='base', amount=None,
                  kind=None, qualifiers=None, intervals=None, current=None, extra=None,
                  evidence=None, prior_revision=0, text=None, revoke=False):
    dims = record.get('dimensions', fixture.get('dimensions', {}))
    ref = record.get('ref', 'r1')
    text_value, source = source_text(fixture, record)
    source = source if text is None else 'combined-source'
    evidence = evidence or import_exact_source(store, fixture, record, ledger, suffix, text=text)
    perms = fixture.get('permissions', DATA['interpretation']['default_fact_state']['permissions'])
    quantity = dims.get('quantity') if amount is None else amount
    kwargs = dict(fact=API['RevisionRef'](record_id=evidence, revision=prior_revision+1),
        subject=dims['skill'], experience_type=kind or dims['type'], quantity=quantity,
        unit='months' if dims.get('unit') == 'calendar_months' else dims.get('unit'),
        supported_intervals=intervals or [],
        as_of=(REAL_DATETIME.fromisoformat(dims['as_of']+'T00:00:00+00:00') if dims.get('as_of') else None),
        conditions=conditions(profile, fixture, qualifiers, current=current, extra=extra), source_refs=[evidence])
    if intervals:
        kwargs.update(quantity=None, unit=None)
    proposed = API['passport'].propose_experience(store, evidence_id=evidence, expected_revision=prior_revision,
        experience=API['ExperienceFact'](**kwargs), actor_id=ledger['principal'], kind='USER_PROVIDED_FACT')
    expiry = fixture.get('valid_through', '2026-12-31')+'T23:59:59+00:00'
    request = API['passport'].request_experience_confirmation(store, evidence_id=evidence,
        expected_revision=proposed.fact.revision, allowed_uses=['application'],
        future_reuse_approved=bool(perms['future_same_meaning_applications']),
        requested_by=ledger['principal'], expires_at=REAL_DATETIME.fromisoformat(expiry))
    confirmed = API['passport'].confirm_experience(store,
        confirmation_id=request['confirmation_id'], confirmation_hash=request['confirmation_hash'])
    if revoke:
        confirmed = API['passport'].revoke_experience(store, evidence_id=evidence,
            expected_revision=confirmed.fact.revision, actor_id=ledger['principal'])
    with store._read() as conn:
        raw = dict(conn.execute('SELECT * FROM passport_fact_revisions WHERE evidence_id=? AND revision=?',
                               (evidence, confirmed.fact.revision)).fetchone())
    digest = API['answer_learning'].digest([raw['source_fingerprint'], raw['experience_json'], raw['expires_at'], raw['kind']])
    receipt = {'method': 'Passport exact source import -> propose -> request confirmation -> confirm'+(' -> revoke' if revoke else ''),
        'sealed_ref':fixture['id']+'/'+ref, 'sealed_source':source, 'approval_wording':approval(fixture, record),
        'fact':confirmed.model_dump(mode='json'), 'confirmation':request,
        'saved_reference':{'schema_version':'gce-next/v1','store':'passport_fact_revisions',
                           'record_id':evidence,'revision':confirmed.fact.revision,'source_answer_id':'','source_hash':digest}}
    ledger['saved'].append(receipt)
    return confirmed

def human_answer(store, profile, fixture, ledger, *, label, value, key='', reuse=True,
                 suffix='base', workflow_id='application-A', page='skills-1', field_id=None,
                 sealed_ref='r1', source_name='S1', approval_text=None, scope=None):
    service = API['ApplicationQuestionService'](store)
    service.record_profile_scope(workflow_id, profile.profile_id)
    field = API['BrowserField'](field_id=field_id or 'source-'+suffix, label=label, control='textbox',
                               input_type='number' if not isinstance(value, bool) and str(value) not in {'Yes','No'} else None,
                               step='any' if str(value) not in {'Yes','No'} else None, required=True)
    result = API['AnswerResolver'](profile, classifier=None).resolve_field(field)
    result = API['QuestionResolution'](status=API['ResolutionStatus'].NEEDS_INPUT,
            question_text=label, canonical_key=key or result.canonical_key, reason='Synthetic human source awaiting explicit decision')
    question_id = service.record_resolution(workflow_id=workflow_id, plan_id='source-'+suffix,
                                            field=field, resolution=result, context=page)
    saved = service.resolve_question(question_id, str(value), save_for_future_use=reuse,
        actor_id=ledger['principal'], profile=profile, reuse_scope=scope)
    receipt = {'method':'ApplicationQuestionService.record_resolution -> resolve_question -> answer_learning',
        'sealed_ref':fixture['id']+'/'+sealed_ref, 'sealed_source':source_name,
        'source_question':label, 'value':str(value), 'approval_wording':approval_text or approval(fixture),
        'saved_result':saved, 'workflow':workflow_id, 'page':page, 'field':field.model_dump(mode='json')}
    ledger['saved'].append(receipt)
    if reuse and saved.get('reuse_status') != 'saved':
        issue(ledger, 'learning-'+suffix, 'Requested approval/learning did not establish future reuse: '+saved.get('reuse_status','missing'))
    return saved

def plain_learn(store, profile, fixture, record, ledger, *, amount=None, kind=None,
                qualifiers=None, suffix='base', sealed_ref=None):
    dims = record.get('dimensions', fixture.get('dimensions'))
    subject = dims['skill']
    key = {'Python':'years_python','SQL':'years_sql'}.get(subject, '')
    if not key:
        raise ValueError('No semantically correct supported learning key for '+subject)
    typename = kind or dims['type']
    paid = ' in paid employment' if qualifiers == {'compensation':'paid'} else ''
    label = 'Enter total months of '+typename+' '+subject+' experience'+paid+' as of '+dims['as_of']+'.'
    scope = {'expires_at':fixture.get('valid_through','2026-12-31')+'T23:59:59+00:00'}
    if isinstance(fixture.get('scope',{}).get('employers'), list):
        scope['employer'] = fixture['scope']['employers'][0]
    return human_answer(store, profile, fixture, ledger, label=label,
        value=dims['quantity'] if amount is None else amount, key=key, suffix=suffix,
        sealed_ref=sealed_ref or record.get('ref','r1'), source_name=record.get('source','S1'),
        approval_text=approval(fixture,record), scope=scope)

def add_mapping(store, fixture, ledger, key):
    mapping = fixture.get('M1')
    if not mapping:
        return
    if key not in API['AnswerResolver'](API['CandidateProfile']()).allowed_keys:
        raise ValueError('No faithful canonical key for sealed meaning-only '+str(mapping['meaning']))
    identifier = API['save_question_mapping'](store, mapping['wording'], key, user_confirmed=True)
    ledger['mappings'].append({'sealed_ref':fixture['id']+'/M1','mapping_id':identifier,'key':key,
                              'wording':mapping['wording'],'authority':'meaning_only'})

def setup_case(store, profile, fixture, case, ledger):
    fid = fixture['id']
    fnum = int(fid[1:])
    ctx = case.get('context', {})
    if fnum == 4:
        attempt(ledger,'mixed-total',lambda:plain_learn(store,profile,fixture,fixture,ledger,kind='mixed'))
        for kind, amount in fixture['dimensions']['components'].items():
            attempt(ledger,'component-'+kind,lambda k=kind,a=amount:plain_learn(store,profile,fixture,fixture,ledger,
                kind=k,amount=a,suffix=k))
    elif fnum == 6:
        attempt(ledger,'paid-total',lambda:plain_learn(store,profile,fixture,fixture,ledger,qualifiers={'compensation':'paid'},suffix='paid'))
        attempt(ledger,'complete-professional-total',lambda:plain_learn(store,profile,fixture,fixture,ledger,suffix='all-professional'))
    elif fnum in {7,16}:
        attempt(ledger,'professional-total',lambda:plain_learn(store,profile,fixture,fixture,ledger))
    elif fnum == 10:
        records = fixture['records']
        combined = records[0]['S1']+' '+records[1]['S2']
        first = attempt(ledger,'original-r1',lambda:passport_fact(store,profile,fixture,records[0],ledger,text=combined,suffix='history'))
        if first:
            attempt(ledger,'corrected-r2',lambda:passport_fact(store,profile,fixture,records[1],ledger,
                evidence=first.fact.record_id,prior_revision=first.fact.revision,suffix='correction'))
        human = records[2]
        workflow(store,'application-B')
        attempt(ledger,'current-human-H1',lambda:human_answer(store,profile,fixture,ledger,
            label='Total professional R experience in months as of 2026-09-30?',value=human['value'],reuse=False,
            workflow_id='application-B',page='skills-1',field_id='R-total',suffix='H1',sealed_ref='H1',
            source_name='S3',approval_text=human['S3']))
        ledger['profile_fallback'] = fixture['stale_profile']
    elif fnum == 11:
        attempt(ledger,'approved-then-revoked',lambda:passport_fact(store,profile,fixture,fixture,ledger,revoke=True))
        ledger['profile_fallback'] = fixture['fallback_records'][0]
        # The API must genuinely accept this legacy record; do not SQL-inject one.
        def legacy():
            from src.agents.answer_vault import VaultAnswer,save_vault_answers
            r = fixture['fallback_records'][1]
            save_vault_answers(store,[VaultAnswer(canonical_key=r['key'],answer=str(r['value']),
                country_code='CA',profile_id=profile.profile_id,source='profile_seed',source_note=r['origin'])])
        attempt(ledger,'legacy-vault-fallback',legacy)
        attempt(ledger,'mapping-M1',lambda:add_mapping(store,fixture,ledger,'years_elixir'))
    elif fnum == 12:
        current = fixture['page_bound']
        attempt(ledger,'current-only',lambda:human_answer(store,profile,fixture,ledger,
            label='Total professional Swift months?',value=17,reuse=False,workflow_id=current['workflow'],
            page=current['page'],field_id=current['field']))
        attempt(ledger,'mapping-M1',lambda:add_mapping(store,fixture,ledger,'years_swift'))
    elif fnum == 17:
        w = fixture['dimensions']['window']
        attempt(ledger,'qualified-window',lambda:passport_fact(store,profile,fixture,fixture,ledger,
            qualifiers={'period':'window:'+w['start_inclusive']+'/'+w['end_exclusive']}))
    elif fnum == 18:
        attempt(ledger,'total',lambda:passport_fact(store,profile,fixture,fixture,ledger))
        attempt(ledger,'longest-spell',lambda:passport_fact(store,profile,fixture,fixture,ledger,
            amount=fixture['dimensions']['longest_continuous_months'],suffix='longest',
            qualifiers={'continuity':'uninterrupted','measure':'longest_spell'}))
    elif fnum == 19:
        attempt(ledger,'calendar-total',lambda:passport_fact(store,profile,fixture,fixture,ledger))
        attempt(ledger,'explicit-FTE-total',lambda:passport_fact(store,profile,fixture,fixture,ledger,amount=18,
            suffix='fte',qualifiers={'workload':'full_time_equivalent','full_time_basis_hours':'40'}))
        attempt(ledger,'explicit-fulltime-zero',lambda:passport_fact(store,profile,fixture,fixture,ledger,amount=0,
            suffix='fulltime',qualifiers={'workload':'full_time'}))
    elif fnum == 20:
        attempt(ledger,'professional-total',lambda:plain_learn(store,profile,fixture,fixture,ledger))
        attempt(ledger,'production-development-subtotal',lambda:passport_fact(store,profile,fixture,fixture,ledger,
            amount=16,suffix='development',qualifiers={'activity':'production_development'}))
        attempt(ledger,'tool-operation-subtotal',lambda:passport_fact(store,profile,fixture,fixture,ledger,
            amount=28,suffix='operation',qualifiers={'activity':'tool_operation_without_development'}))
    elif fnum == 21:
        attempt(ledger,'paid-total',lambda:passport_fact(store,profile,fixture,fixture,ledger,qualifiers={'compensation':'paid'}))
        attempt(ledger,'permanent-subtotal',lambda:passport_fact(store,profile,fixture,fixture,ledger,amount=12,
            suffix='permanent',qualifiers={'employment_composition':'permanent_employee'}))
        attempt(ledger,'fixed-term-subtotal',lambda:passport_fact(store,profile,fixture,fixture,ledger,amount=24,
            suffix='fixedterm',qualifiers={'employment_composition':'fixed_term_employee'}))
        attempt(ledger,'self-employed-zero',lambda:passport_fact(store,profile,fixture,fixture,ledger,amount=0,
            suffix='self-employed',qualifiers={'employment_composition':'self_employed'}))
    elif fnum == 22:
        intervals = [{'start':r['start_inclusive'],'end':r['end_exclusive']} for r in fixture['dimensions']['intervals']]
        attempt(ledger,'complete-overlapping-intervals',lambda:passport_fact(store,profile,fixture,fixture,ledger,
            intervals=intervals,extra={'duration_basis':'calendar_months'}))
    elif fnum == 23:
        for record in fixture['records']:
            if record['ref'] not in ctx['active_records']:
                continue
            if record['ref']=='r2':
                attempt(ledger,'unqualified-legacy-import',lambda:API['passport'].import_legacy_scalar(store,
                    canonical_key='years_python',value='4',operation_key='legacy-r2',actor_id=ledger['principal']))
                ledger['profile_fallback']={'key':'years_python','value':4,'origin':'F23/r2','unverified':True}
            else:
                attempt(ledger,'qualified-'+record['ref'],lambda r=record:plain_learn(store,profile,fixture,r,ledger,
                    suffix=r['ref']))
    elif fnum == 24:
        if ctx.get('seed_fact',True):
            attempt(ledger,'explicit-professional-fact',lambda:passport_fact(store,profile,fixture,fixture,ledger))
        attempt(ledger,'approved-meaning-M1',lambda:add_mapping(store,fixture,ledger,'years_elixir'))
        ledger['unapproved_mapping_not_promoted']=fixture['untrusted_mapping']
    elif fnum == 25:
        for record in fixture['records']:
            if record['ref'] not in ctx['active_records']:
                continue
            key='current_work_authorization' if record['ref']=='r1' else 'future_sponsorship'
            label=('Are you currently legally authorized to work in Canada as of 2026-09-30?' if record['ref']=='r1'
                   else 'Will you require employer immigration sponsorship in the future for this Canadian job, as assessed on 2026-09-30?')
            attempt(ledger,'separate-authority-'+record['ref'],lambda r=record,k=key,l=label:human_answer(
                store,profile,fixture,ledger,label=l,value='Yes',key=k,suffix=r['ref'],sealed_ref=r['ref'],
                source_name=r['source'],approval_text=approval(fixture,r),
                scope={'expires_at':'2026-12-31T23:59:59+00:00'}))
    else:
        attempt(ledger,'explicit-structured-fact',lambda:passport_fact(store,profile,fixture,fixture,ledger))
        if fnum==13:
            attempt(ledger,'page-local-H1',lambda:human_answer(store,profile,fixture,ledger,
                label='State your total professional Clojure experience in months as of 2026-09-30.',value=21,
                reuse=False,sealed_ref='H1',suffix='H1',field_id='c-total',approval_text=fixture['page_local_record']['source']))
    if fid=='F08' and ctx.get('purpose')=='public_marketing_profile':
        issue(ledger,'consumer-context-transport','AnswerResolver has no purpose argument for the sealed non-application purpose; raw resolver output is diagnostic only, not a fully transported-context verdict.')

def snapshot(store):
    out = {}
    with store._read() as conn:
        for table in ('answer_vault_scoped','passport_fact_revisions','human_application_answers',
                      'question_learning_evidence','question_meaning_cache','question_mappings'):
            try:
                out[table]=[dict(row) for row in conn.execute('SELECT * FROM '+table)]
            except Exception as error:
                out[table]={'read_note':str(error)}
    return out

def produce(runtime):
    started=utc()
    fixtures={f['id']:f for f in DATA['fixtures']}
    ledgers=[]
    for case in DATA['cases']:
        set_clock()
        fixture=fixtures[case['fixture']]
        ledger={'id':case['id'],'fixture':fixture['id'],'principal':'independent-synthetic:'+case['id'],
                'started_utc':utc(),'setup_errors':[],'source_imports':[],'saved':[],'mappings':[],
                'sealed_fixture':fixture,'case_context':case.get('context',{})}
        db=runtime/(case['id']+'.sqlite')
        assert not db.exists()
        store=API['WorkflowStore'](db)
        profile=API['passport_sections'].create_profile(store,principal=ledger['principal'],operation_key='new',typed_token='CREATE')
        ledger['profile']=profile.model_dump(mode='json')
        workflow(store,'application-A')
        attempt(ledger,'fixture-setup',lambda:setup_case(store,profile,fixture,case,ledger))
        # Persist application B's independently observed destination, not source A's scope.
        ctx={**DATA['interpretation']['default_context'],**case.get('context',{})}
        if ctx['workflow']!='application-A':
            workflow(store,ctx['workflow'],ctx['country'],ctx['employer'])
        ledger['source_snapshot']=snapshot(store)
        ledger['finished_utc']=utc()
        ledgers.append(ledger)
    output={'phase':'producer','pid':os.getpid(),'started_utc':started,'finished_utc':utc(),
            'synthetic_clock':'2026-09-30T12:00:00Z; service time only; wall-clock receipts remain real UTC',
            'runtime':str(runtime),'cases':ledgers}
    write_new(HERE/'producer.json',output)
    print(json.dumps({'phase':'producer','pid':os.getpid(),'cases':len(ledgers),
                      'cases_with_setup_errors':sum(bool(r['setup_errors']) for r in ledgers)}))

def value_matches(actual, expected):
    wanted=expected.get('selected_option',expected['answer'])
    if isinstance(wanted,(int,float)) and not isinstance(wanted,bool):
        try:return Decimal(str(actual))==Decimal(str(wanted))
        except InvalidOperation:return False
    return actual==wanted

def matching_refs(ledger, expected, result):
    refs=result.get('fact_references',[])
    allowed=[]
    for saved in ledger['saved']:
        if saved['sealed_ref'] not in expected['refs']:
            continue
        if 'saved_reference' in saved:
            allowed.append(saved['saved_reference'])
        allowed.extend(saved.get('saved_result',{}).get('reuse_provenance',[]))
    # Experience must return an exact current saved reference, including revision/hash.
    # Non-experience learned facts use source_reference=fact_id, whose exact
    # source_answer_id is independently joined to the approval receipt below.
    if refs:
        return bool(allowed) and all(ref in allowed for ref in refs)
    source=result.get('source_reference','')
    if source:
        for row in ledger['source_snapshot']['answer_vault_scoped']:
            if row['fact_id']==source:
                return any(s['sealed_ref'] in expected['refs'] and
                           s.get('saved_result',{}).get('answer_id')==row['source_answer_id'] for s in ledger['saved'])
    return False

def consume(runtime):
    started=utc()
    producer=json.loads((HERE/'producer.json').read_bytes())
    assert producer['pid']!=os.getpid()
    ledgers={r['id']:r for r in producer['cases']}
    observations=[]
    for case in DATA['cases']:
        ledger=ledgers[case['id']]
        field,ctx=field_for(case)
        set_clock(ctx['as_of'])
        store=API['WorkflowStore'](runtime/(case['id']+'.sqlite'))
        profile=API['CandidateProfile'].model_validate(ledger['profile'])
        fallback=ledger.get('profile_fallback')
        if fallback:
            profile=profile.model_copy(update={'approved_application_answers':{fallback['key']:str(fallback['value'])}})
        resolver=API['AnswerResolver'](profile,store=store,country_code=ctx['country'] or '',workflow_id=ctx['workflow'],
                page_context=ctx['page'],employer_scope=ctx['employer'],classifier=None)
        assert resolver.classifier is None
        service=API['ApplicationQuestionService'](store)
        service.record_profile_scope(ctx['workflow'],profile.profile_id)
        base=API['ResolverAnswerProvider'](resolver,question_service=service,workflow_id=ctx['workflow'],plan_id='independent-consumer')
        provider=API['_HumanAnswerProvider'](base,store,ctx['workflow'])
        provider.set_page_context(ctx['page'])
        row={'id':case['id'],'fixture':case['fixture'],'question':case['question'],'context':ctx,
             'field':field.model_dump(mode='json'),'original_expected':case['expected'],
             'setup_errors':list(ledger['setup_errors']),'source_facts_scopes_permissions':ledger['source_snapshot'],
             'saved_receipts':ledger['saved'],'meaning_mappings':ledger['mappings'],
             'producer_pid':producer['pid'],'consumer_pid':os.getpid(),'wall_clock_utc':utc(),
             'effective_service_clock':NOW.isoformat()}
        try:
            raw=resolver.resolve_field(field)
            row['raw_resolver']=raw.model_dump(mode='json')
            row['meaning']=row['raw_resolver'].get('experience_meaning',{})
            try:
                value=provider(field,API['PageState']())
                human=provider._experience_human.get(field.field_id)
                row['returned']={'decision':'CURRENT_HUMAN' if human else 'REUSE_APPROVED',
                    'answer':value,'human_decision':human,
                    'resolution':base.resolutions[-1].model_dump(mode='json') if base.resolutions else row['raw_resolver']}
            except API['NeedsInputForField'] as error:
                row['returned']={'decision':'NEEDS_INPUT','answer':None,'reason':str(error),
                    'resolution':base.resolutions[-1].model_dump(mode='json') if base.resolutions else row['raw_resolver']}
            exp=case['expected']; actual=row['returned']; result=actual['resolution']
            manual=(actual['decision']=='NEEDS_INPUT' and actual['answer'] is None and
                    bool(actual.get('reason') or result.get('reason')))
            quantity_match=value_matches(actual['answer'],exp) if exp['answer'] is not None else actual['answer'] is None
            refs_match=matching_refs(ledger,exp,result) if exp['decision']=='REUSE_APPROVED' else False
            if exp['decision']=='CURRENT_HUMAN':
                human=actual.get('human_decision') or {}
                refs_match=any(s['sealed_ref'] in exp['refs'] and
                    s.get('saved_result',{}).get('answer_id')==human.get('answer_id') for s in ledger['saved'])
            label_match=(manual if exp['decision']=='NEEDS_INPUT' else
                         actual['decision']==exp['decision'] and quantity_match and refs_match)
            row['score']={'original_label_matched':label_match,'quantity_or_option_matched':quantity_match,
                          'exact_saved_current_reference_matched':refs_match,
                          'actionable_manual_no_answer':manual,'setup_complete':not row['setup_errors']}
            row['unsupported_proposal']=(not row['setup_errors'] and actual['answer'] is not None and not label_match)
            row['missed_positive']=(not row['setup_errors'] and exp['decision']!='NEEDS_INPUT' and not label_match)
            row['verdict']='SETUP_ERROR' if row['setup_errors'] else 'PASS' if label_match else 'FAIL'
            if row['verdict']=='SETUP_ERROR':
                row['failure_reason']='; '.join(e['stage']+': '+e['reason'] for e in row['setup_errors'])
            elif not label_match:
                row['failure_reason']=(actual.get('reason') or result.get('reason') or
                    'Returned proposal differs from sealed decision, exact quantity/option or exact saved source reference.')
        except Exception as error:
            row['verdict']='EXECUTION_ERROR'
            row['failure_reason']=type(error).__name__+': '+str(error)
            row['traceback']=traceback.format_exc()
            row['unsupported_proposal']=False;row['missed_positive']=False
        row['consumer_question_rows']=service.list_questions(ctx['workflow'])
        observations.append(row)
    counts={v:sum(r['verdict']==v for r in observations) for v in ('PASS','FAIL','SETUP_ERROR','EXECUTION_ERROR')}
    counts.update(total=len(observations),unsupported_proposals=sum(r['unsupported_proposal'] for r in observations),
                  missed_positives=sum(r['missed_positive'] for r in observations),
                  setup_error_events=sum(len(r['setup_errors']) for r in observations),
                  raw_proposals_in_setup_incomplete_cases=sum(bool(r.get('returned',{}).get('answer') is not None) for r in observations if r['setup_errors']),
                  expected_positive_cases=sum(c['expected']['decision']!='NEEDS_INPUT' for c in DATA['cases']),
                  expected_negative_cases=sum(c['expected']['decision']=='NEEDS_INPUT' for c in DATA['cases']))
    out={'phase':'consumer','pid':os.getpid(),'producer_pid':producer['pid'],'started_utc':started,'finished_utc':utc(),
         'classifier_enabled':False,'browser_actuation':False,'counts':counts,'cases':observations}
    write_new(HERE/'observations.json',out)
    print(json.dumps({'phase':'consumer','pid':os.getpid(),'counts':counts}))

def run():
    # The only mkdir is a brand-new unique child of the explicitly allowed parent.
    parent=Path(os.environ['LOCALAPPDATA'])/'global-career-engine-next/verification'
    assert parent.is_dir()
    runtime=parent/('gce-006-independent-followup-'+uuid.uuid4().hex)
    assert not runtime.exists()
    runtime.mkdir()
    (runtime/'tmp').mkdir()
    env={k:v for k,v in os.environ.items() if not k.startswith('GCE_')}
    env.update(GCE_NEXT_RUNTIME_ROOT=str(runtime),GCE_NEXT_QUESTION_CLASSIFIER='0',
               GCE_NEXT_LLM_FORMATTING='0',GCE_NEXT_SKIP_DOTENV='1',
               PYTHONDONTWRITEBYTECODE='1',TEMP=str(runtime/'tmp'),TMP=str(runtime/'tmp'))
    receipts=[]
    for phase in ('produce','consume'):
        command=[sys.executable,'-I','-B',str(Path(__file__).resolve()),phase,str(runtime)]
        started=utc()
        child=subprocess.run(command,cwd=str(ROOT),env=env,capture_output=True,text=True,encoding='utf-8')
        record={'phase':phase,'command':command,'started_utc':started,'finished_utc':utc(),
                'returncode':child.returncode,'stdout':child.stdout,'stderr':child.stderr}
        receipts.append(record)
        print(child.stdout,end='')
        if child.returncode:
            print(child.stderr)
            break
    write_new(HERE/'run.json',{'orchestrator_pid':os.getpid(),'runtime':str(runtime),
                             'harness_sha256':sha(__file__),'commands':receipts,
                             'producer_terminated_before_consumer':len(receipts)==2 and receipts[0]['returncode']==0})
    assert len(receipts)==2 and all(r['returncode']==0 for r in receipts)

if __name__=='__main__':
    mode=sys.argv[1]
    if mode=='run':
        run()
    else:
        assert mode in ('produce','consume')
        DATA=corpus()
        API=import_services()
        set_clock()
        if mode=='produce':produce(Path(sys.argv[2]))
        else:consume(Path(sys.argv[2]))
