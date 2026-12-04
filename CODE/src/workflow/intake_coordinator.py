"""Shared source/case resolution. No model, browser or final-submission actions."""
from __future__ import annotations
import hashlib,json,uuid
from typing import Any
from src.etl import intake
from src.workflow.domain import (WorkflowState,WorkflowInitiator,ExecutionMode,TargetCountry,InitiatorSource,JDExtractionResult,JDExtractionStatus,JDExtractionMethod,JDExtractionSource,JDExtractionContent)

class IntakeConflict(ValueError):
    status=409
    def __init__(self,code,message,**details):
        super().__init__(message);self.code=code;self.details=details

class IntakeValidation(IntakeConflict):
    status=400

def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,default=str,separators=(',',':')).encode()).hexdigest()

def country_code(value: Any) -> str:
    raw=str(value or '').strip()
    if not raw or raw.upper()=='EU':return ''
    from src.workflow.domain import _canonical_destination
    from src.ingestion.contracts import canonical_country_code
    canonical=_canonical_destination(raw)
    try:canonical=canonical_country_code(canonical)
    except ValueError:raise IntakeValidation('invalid_destination','Choose a specific destination country; it cannot default to US.')
    if canonical=='EU':return ''
    if len(canonical)!=2:raise IntakeValidation('invalid_destination','Choose a two-letter destination country.')
    return canonical

def destination(options: dict, record: dict | None=None, *, for_start=False, legacy_default=False) -> dict:
    record=record or {}
    for values in (options,record):
        for field in ('destination_country_code','country','default_country','template_region','target_country'):
            value=values.get(field)
            if value is not None and not isinstance(value,str):raise IntakeValidation('invalid_destination','Country and template region must be text country/region codes.')
    raw_region=str(options.get('template_region') or options.get('target_country') or record.get('template_region') or record.get('target_country') or '').strip().upper()
    explicit=options.get('destination_country_code') or options.get('country') or options.get('default_country')
    raw=explicit or (raw_region if raw_region not in {'US','EU',''} else '') or record.get('destination_country_code') or record.get('country') or ''
    from src.workflow.domain import _canonical_destination
    if str(_canonical_destination(str(raw or '').strip())).upper()=='EU':
        if raw_region and raw_region!='EU':raise IntakeConflict('destination_region_conflict','EU is a region, not a US destination country.')
        raw_region='EU'
    code=country_code(raw)
    from src.workflow.domain import target_country_for_destination
    mapped=target_country_for_destination(code)
    region=raw_region if raw_region in {'US','EU'} else (mapped.value if mapped else '')
    if not code and raw_region=='US':code='US';region='US'
    if not code and not raw_region and legacy_default and not raw:
        code='US';region='US'  # Explicit legacy omitted-country policy; modern UI supplies a destination.
    if mapped and region and mapped.value!=region:raise IntakeConflict('destination_region_conflict','Destination and template region are incompatible.')
    if for_start and (not code or not region) and not (legacy_default and region=='EU' and not code):raise IntakeValidation('destination_required','Choose a destination country and an explicit compatible template region.')
    return {'country':code,'region':region}

def normalize_source(record: dict, *, source: str) -> dict:
    record=dict(record);raw=dict(record.get('raw_source') or record)
    for field in ('country', 'destination_country_code'):
        if str(record.get(field) or '').strip().casefold() == 'unknown':
            record[field] = ''
    original=str(record.get('original_url') or record.get('url') or record.get('apply_url') or '')
    resolved=str(record.get('resolved_url') or record.get('url') or record.get('apply_url') or original)
    canonical=intake.canonicalize_url(resolved)
    ctx=destination(record)
    record.update(original_url=original,resolved_url=resolved,canonical_url=canonical,raw_source=raw)
    if canonical:record.update(url=canonical,apply_url=canonical)
    if ctx['country']:record.update(country=ctx['country'],destination_country_code=ctx['country'])
    elif str(record.get('country') or '').upper()=='EU':record['country']='';record['target_country']='EU'
    if ctx['region']:record['target_country']=ctx['region']
    record.setdefault('source',source)
    return record

def lookup_job(store,job_id):
    with store._read() as conn:row=conn.execute('SELECT * FROM jobs WHERE job_id=?',(job_id,)).fetchone()
    if row is None:raise IntakeValidation('job_not_found','The source job is unavailable; refresh the list before starting.')
    return {**json.loads(row['payload_json']),'job_id':row['job_id'],'job_revision_id':f"{row['job_id']}:{row['current_revision']}"}

def source_jd(job: dict) -> JDExtractionResult | None:
    text=str(job.get('job_description') or '')
    if not text.strip():return None
    source_url=str(job.get('original_url') or job.get('url') or '')
    if any(host in source_url for host in ('manual.local','import.local')):
        from src.workflow.artifacts import ARTIFACT_ROOT
        ARTIFACT_ROOT.mkdir(parents=True,exist_ok=True)
        name='source-jd-'+hashlib.sha256(text.encode()).hexdigest()+'.md'
        path=ARTIFACT_ROOT/name
        if not path.exists():path.write_text(text,encoding='utf8')
        source_url='/api/artifacts/'+name
    return JDExtractionResult(status=JDExtractionStatus.SUCCESS,method=JDExtractionMethod.MANUAL if 'manual' in str(job.get('source') or '') else JDExtractionMethod.HTML,source=JDExtractionSource(original_url=source_url,resolved_url=str(job.get('resolved_url') or job.get('url') or '')),content=JDExtractionContent(company=str(job.get('company') or ''),title=str(job.get('title') or ''),location=str(job.get('location') or ''),plain_text=text))

def _command(conn,store,workflow,kind,payload,key):
    existing=conn.execute('SELECT * FROM workflow_commands WHERE dedupe_key=?',(key,)).fetchone()
    if existing:return dict(existing)
    cid='cmd_'+uuid.uuid4().hex;now=intake.utc_now()
    conn.execute("INSERT INTO workflow_commands(command_id,command_type,workflow_id,dedupe_key,payload_json,status,attempts,max_attempts,lease_owner,lease_expires_at,available_at,result_json,error,created_at,updated_at,completed_at) VALUES(?,?,?,?,?,'pending',0,5,'','','','{}','',?,?,'')",(cid,kind,workflow.workflow_id,key,json.dumps(payload,ensure_ascii=False),now,now))
    return {'command_id':cid,'workflow_id':workflow.workflow_id,'command_type':kind,'payload_json':json.dumps(payload),'status':'pending'}

def reserve_case(store,job: dict,options: dict,*,mode='inline',execution_mode=ExecutionMode.UI,initiator=None,owner='local',command_type='START_WORKFLOW',command_payload=None,connection=None):
    from src.db.store.base import decode_graph_state
    scope=destination(options,job,for_start=True,legacy_default=options.get('intake_contract')!='s3')
    source_country=country_code(job.get('destination_country_code') or job.get('country'))
    source_region=str(job.get('template_region') or job.get('target_country') or ('EU' if str(job.get('country') or '').upper()=='EU' else '')).upper()
    if source_country and source_country!=scope['country']:
        raise IntakeConflict('source_destination_conflict','The existing source has a different destination country; its facts were preserved.',job_id=job['job_id'],source_country=source_country)
    if source_region in {'US','EU'} and source_region!=scope['region']:
        raise IntakeConflict('source_region_conflict','The existing source has a different template region; resolve that conflict before starting.',job_id=job['job_id'],source_region=source_region)
    from src.workflow.intake_profiles import binding_for
    profile_options=dict(options)
    original_binding=job.get('profile_binding') or {}
    if original_binding and not (profile_options.get('base_profile_id') or profile_options.get('profile_id')):
        profile_options['base_profile_id']=original_binding['profile_id']
    binding=binding_for(profile_options,scope['country'],required=options.get('intake_contract')=='s3')
    if original_binding and binding!=original_binding:
        raise IntakeConflict('source_profile_conflict','The source already has a different pinned profile. Its original binding was preserved.')
    supplied_profile=str(options.get('base_profile_id') or options.get('profile_id') or binding.get('profile_id') or '')
    request={k:v for k,v in options.items() if not k.startswith('_')};request.update(job_id=job['job_id'])
    hash_=str(options.get('_request_hash') or digest(request));key=str(options.get('operation_key') or 'start:'+hash_);now=intake.utc_now()
    from contextlib import nullcontext
    with (store.transaction() if connection is None else nullcontext(connection)) as conn:
        operation=conn.execute('SELECT * FROM intake_operations WHERE owner=? AND operation_key=?',(owner,key)).fetchone()
        if operation and operation['request_hash']!=hash_:raise IntakeConflict('operation_conflict','This operation key already belongs to different intake contents/options.')
        existing=conn.execute('SELECT * FROM intake_case_bindings WHERE job_id=?',(job['job_id'],)).fetchone()
        link = conn.execute('SELECT opportunity_id FROM opportunity_jobs WHERE job_id=?', (job['job_id'],)).fetchone()
        job_ids = [job['job_id']]
        if link:
            from src.db.store.opportunity_domain import opportunity_job_ids, pending_review
            job_ids = opportunity_job_ids(conn, link['opportunity_id'])
            if len(job_ids) > 1 and pending_review(conn, link['opportunity_id']):
                raise IntakeConflict('opportunity_identity_review', 'Resolve the opportunity identity conflict before starting.')
        placeholders = ','.join('?' for _ in job_ids)
        cases = conn.execute(
            f'SELECT c.*,r.state_json FROM application_cases c LEFT JOIN workflow_runs r ON r.workflow_id=c.workflow_id WHERE c.job_id IN ({placeholders})',
            job_ids).fetchall()
        requested = str(options.get('application_case_id') or '')
        if operation:
            case = next((c for c in cases if c['workflow_id'] == operation['workflow_id']), None)
            if operation['job_id'] != job['job_id'] or case is None or (requested and case['application_case_id'] != requested):
                raise IntakeConflict('operation_case_changed',
                                     'The prior request belongs to a case outside the current opportunity.')
        elif requested:
            case = next((c for c in cases if c['application_case_id'] == requested), None)
            if case is None:
                raise IntakeConflict('case_unavailable', 'The requested case does not belong to this opportunity.')
        elif len({case['job_id'] for case in cases}) > 1 or (len(cases) > 1 and not existing):
            raise IntakeConflict('ambiguous_cases','Several existing cases match this opportunity. Select an exact case.',
                                 case_ids=[c['application_case_id'] for c in cases])
        elif existing:
            case = next((c for c in cases if c['workflow_id'] == existing['workflow_id']), None)
            if case is None:
                raise IntakeConflict('case_unavailable', 'Existing case binding is unavailable; no replacement was started.')
        else:
            case = cases[0] if cases else None
        reused=case is not None
        if case:
            wf=(decode_graph_state(case['state_json']) or {}).get('workflow') if case['state_json'] else None
            if wf is None:raise IntakeConflict('case_unavailable','The existing workflow state is unavailable; nothing was started.')
            old_country=str(wf.destination_country_code or ('US' if wf.target_country==TargetCountry.US else ''))
            old_profile=str(wf.selected_profile_id or '')
            if scope['country']!=old_country or scope['region']!=wf.target_country.value:raise IntakeConflict('destination_conflict','Existing workflow destination is different or unresolved; its facts were preserved.',workflow_id=wf.workflow_id)
            if supplied_profile and supplied_profile!=old_profile:raise IntakeConflict('profile_conflict','An existing workflow cannot be silently assigned a different profile.',workflow_id=wf.workflow_id)
            if binding and getattr(wf,'intake_profile_binding',{}) and binding!=wf.intake_profile_binding:raise IntakeConflict('base_version_conflict','Existing workflow is pinned to another immutable base version.',workflow_id=wf.workflow_id)
        else:
            wf=WorkflowState(workflow_id='wf_'+uuid.uuid4().hex,job_id=job['job_id'],job_revision_id=job['job_revision_id'],execution_mode=execution_mode,target_country=TargetCountry(scope['region']),destination_country_code=scope['country'],initiator=initiator or WorkflowInitiator(source=InitiatorSource.UI,actor_id='ui'),jd=source_jd(job))
            wf.application_case_id='case_'+wf.workflow_id
            if binding:
                wf.selected_profile_id=binding['profile_id'];wf.selected_profile_domain=binding['domain'];wf.profile_selection_source='intake';wf.intake_profile_binding=binding
            store._ensure_case_in(conn,wf)
        if existing is None and wf.job_id == job['job_id']:
            conn.execute('INSERT INTO intake_case_bindings(job_id,application_case_id,workflow_id,destination_country_code,region,profile_json,start_mode,start_state,created_at) VALUES(?,?,?,?,?,?,?,?,?)',(job['job_id'],wf.application_case_id or case['application_case_id'],wf.workflow_id,scope['country'],scope['region'],json.dumps(getattr(wf,'intake_profile_binding',{})),mode,'existing' if reused else ('queued' if mode=='queued' else 'in_progress'),now))
        command_id=str(existing['start_command_id'] or '') if existing and existing['workflow_id']==wf.workflow_id else ''
        if mode=='queued' and not reused:
            payload=command_payload or {'workflow':json.loads(wf.model_dump_json())}
            if command_type=='START_URL_WORKFLOW':
                payload={**payload,'workflow':json.loads(wf.model_dump_json()),'intake_reserved':True,'workflow_id':wf.workflow_id,'intake_profile_binding':wf.intake_profile_binding}
            command=_command(conn,store,wf,command_type,payload,'intake:start:'+wf.workflow_id);command_id=command['command_id'];conn.execute("UPDATE intake_case_bindings SET start_command_id=?,start_state='queued' WHERE job_id=?",(command_id,job['job_id']))
        result={'ok':True,'workflow_id':wf.workflow_id,'application_case_id':wf.application_case_id or (case['application_case_id'] if case else ''),'job_id':wf.job_id,'job_revision_id':wf.job_revision_id,'reused':reused,'command_id':command_id,'destination_country_code':wf.destination_country_code,'target_country':wf.target_country.value,'profile_binding':getattr(wf,'intake_profile_binding',{}),'execution_mode':wf.execution_mode.value,'next_action':'open_existing' if reused else ('wait_for_worker' if mode=='queued' else 'open_workflow'),'status':'reused' if reused else ('queued' if mode=='queued' else 'starting')}
        operation_id=operation['operation_id'] if operation else 'op_'+uuid.uuid4().hex;result['operation_id']=operation_id
        if not operation:conn.execute('INSERT INTO intake_operations(operation_id,owner,operation_key,request_hash,action,job_id,workflow_id,status,result_json,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',(operation_id,owner,key,hash_,'start',job['job_id'],wf.workflow_id,result['status'],json.dumps(result),now,now))
        return wf,result,not reused

def complete_inline(store,result,*,error=''):
    with store.transaction() as conn:
        conn.execute('UPDATE intake_operations SET status=?,error=?,updated_at=? WHERE operation_id=?',('failed' if error else 'completed',error,intake.utc_now(),result['operation_id']))
        conn.execute('UPDATE intake_case_bindings SET start_state=? WHERE job_id=?',('failed' if error else 'completed',result['job_id']))
