"""Production parser previews and durable, source-only partial import receipts."""
from __future__ import annotations
import hashlib,json,uuid
from datetime import datetime,timedelta,timezone
from pathlib import Path
from src.etl import file_importer,intake
from src.workflow.intake_coordinator import (normalize_source,destination,digest,IntakeValidation,IntakeConflict)
from src.workflow.intake_profiles import binding_for
PARSER_VERSION='polars-intake/s3-v2'
OPTION_KEYS=('default_country','destination_country_code','template_region','target_country','base_profile_id','profile_id','target_domain','base_version')


def criteria(body):
    return {k:body[k] for k in OPTION_KEYS if body.get(k) not in (None,'')}


def parse(data,filename,options,store):
    original=file_importer.read_table(data,filename)
    normalized=file_importer.normalize_columns(original)
    rows=[];seen=set()
    for index,(raw,values) in enumerate(zip(original.iter_rows(named=True),normalized.iter_rows(named=True)),start=1):
        import math
        raw={k:(v.isoformat() if hasattr(v,'isoformat') else None if isinstance(v,float) and not math.isfinite(v) else v if v is None or isinstance(v,(str,int,float,bool)) else str(v)) for k,v in raw.items()}
        entry={'row_number':index,'raw':raw,'status':'valid','error_code':'','message':''}
        try:
            job=file_importer._row_to_job(values,source='ui_file_import')
            if job is None:raise IntakeValidation('required_fields','Company and Job Title are required.')
            options_row={**options}
            for key in ('destination_country_code','template_region','target_country','base_profile_id','profile_id','target_domain','base_version'):
                if values.get(key):options_row[key]=values[key]
            # An explicit row country owns its mapping; defaults never replace it.
            if values.get('country'):
                options_row.pop('destination_country_code',None);options_row.pop('default_country',None);options_row['country']=values['country']
            scope=destination(options_row,job)
            job.update(country=scope['country'],destination_country_code=scope['country'],target_country=scope['region'],raw_source=raw)
            if values.get('job_description') is not None:job['job_description']=str(values['job_description'])
            job['original_url']=str(values.get('url') or job.get('url') or '')
            entry['job']=dict(job)
            binding=binding_for(options_row,scope['country'])
            if binding:job.update(base_profile_id=binding['profile_id'],base_version=binding['version'],profile_binding=binding)
            job=normalize_source(job,source='ui_file_import');identity=intake.job_identity(job)
            job['canonical_job_id']=file_importer.canonical_job_id(job)
            existing=store.get_job(identity)
            entry.update(job=job,profile_binding=binding,duplicate_in_file=identity in seen,existing_job_id=existing['job_id'] if existing else '',identity=identity)
            if identity in seen or existing:entry['status']='duplicate'
            if existing:
                old=json.loads(existing['payload_json'])
                if old.get('destination_country_code') and scope['country'] and old['destination_country_code']!=scope['country']:raise IntakeConflict('destination_conflict','Existing source country differs; it will not be overwritten.')
                if old.get('profile_binding') and binding and old['profile_binding']!=binding:raise IntakeConflict('profile_conflict','Existing source profile differs; it will not be overwritten.')
            seen.add(identity)
        except (ValueError,TypeError) as exc:
            entry.update(status='failed',error_code=getattr(exc,'code','invalid_row'),message=str(exc))
        rows.append(entry)
    return rows


def preview(store,body,*,owner='local'):
    file=body.get('file') or {};data=file.get('content');filename=Path(str(file.get('filename') or 'jobs.csv')).name
    if not isinstance(data,bytes) or not data:raise IntakeValidation('file_required','Choose a file to preview.')
    if len(data)>10*1024*1024:raise IntakeValidation('file_too_large','The import limit is 10 MB.')
    options=criteria(body)
    try:rows=parse(data,filename,options,store)
    except Exception as exc:raise IntakeValidation('parse_failed',f'Could not read file: {exc}') from exc
    token='preview_'+uuid.uuid4().hex;now=datetime.now(timezone.utc);expires=(now+timedelta(minutes=15)).isoformat();file_hash=hashlib.sha256(data).hexdigest()
    with store.transaction() as conn:
        conn.execute('INSERT INTO import_previews(token,owner,filename,file_hash,file_bytes,criteria_json,parser_version,created_at,expires_at,rows_json) VALUES(?,?,?,?,?,?,?,?,?,?)',(token,owner,filename,file_hash,data,json.dumps(options),PARSER_VERSION,now.isoformat(),expires,json.dumps(rows,ensure_ascii=False)))
    return {'ok':True,'preview_token':token,'filename':filename,'file_hash':file_hash,'options':options,'expires_at':expires,'parser_version':PARSER_VERSION,'rows':rows,'total':len(rows),'valid':sum(r['status']!='failed' for r in rows),'invalid':sum(r['status']=='failed' for r in rows),'duplicates':sum(r['status']=='duplicate' for r in rows),'next_action':'confirm_source_import','starts_workflow':False}


def receipt(store,batch_id,*,owner='local'):
    with store._read() as conn:
        batch=conn.execute('SELECT * FROM import_receipts WHERE batch_id=? AND owner=?',(batch_id,owner)).fetchone()
        if not batch:raise IntakeValidation('batch_missing','Import receipt is unavailable.')
        attempts=[dict(r) for r in conn.execute('SELECT * FROM import_row_attempts WHERE batch_id=? ORDER BY row_number,attempt_number',(batch_id,)).fetchall()]
    latest={}
    for attempt in attempts:
        attempt['raw']=json.loads(attempt.pop('raw_json'));attempt['normalized']=json.loads(attempt.pop('normalized_json'));attempt.update(json.loads(attempt.pop('result_json')));latest[attempt['row_number']]=attempt
    rows=list(latest.values());summary={key:sum(r['status']==key for r in rows) for key in ('created','reused','failed')}
    # Existing aggregate fields count the clean unique rows sent to native intake.
    # The additive summary above counts every source-file row, including failures.
    original={r['row_number']:r for r in json.loads(batch['rows_json'])}
    totals={key:0 for key in ('created','updated','unchanged','duplicates','invalid')}
    for row in rows:
        effect=row.get('intake_effect')
        if effect is None:
            effect={} if row['status']=='failed' or original[row['row_number']].get('duplicate_in_file') else {'created':int(row['status']=='created'),'unchanged':int(row['status']=='reused')}
        for key in totals:totals[key]+=int(effect.get(key,0))
    return {'ok':True,'batch_id':batch_id,'import_batch':batch_id,'filename':batch['filename'],'status':batch['status'],'rows':rows,'attempts':attempts,'total':len(json.loads(batch['rows_json'])),'summary':summary,'starts_workflow':False,'next_action':'inspect_source_jobs','intake':totals}


def _after_row_commit(batch_id,row_number):
    """Fault-injection boundary for isolated interruption/replay tests."""


def confirm(store,body,*,owner='local'):
    token=str(body.get('preview_token') or '');options=criteria(body);key=str(body.get('operation_key') or token)
    with store.transaction() as conn:
        prev=conn.execute('SELECT * FROM import_previews WHERE token=? AND owner=?',(token,owner)).fetchone()
        if not prev:raise IntakeValidation('preview_missing','Preview this file again before confirming.')
        if body.get('file_hash')!=prev['file_hash'] or options!=json.loads(prev['criteria_json']):raise IntakeConflict('stale_preview','File or defaults changed. Generate a fresh preview.')
        request_hash=digest({'token':token,'file_hash':prev['file_hash'],'options':options})
        batch=conn.execute('SELECT * FROM import_receipts WHERE owner=? AND (operation_key=? OR token=?)',(owner,key,token)).fetchone()
        if batch and batch['request_hash']!=request_hash:raise IntakeConflict('operation_conflict','This operation key belongs to a different preview.')
        if not batch:
            if prev['parser_version']!=PARSER_VERSION or datetime.fromisoformat(prev['expires_at'])<=datetime.now(timezone.utc):raise IntakeConflict('preview_expired','The preview expired. Preview the current file and defaults again.')
            batch_id='batch_'+uuid.uuid4().hex;now=intake.utc_now()
            conn.execute("INSERT INTO import_receipts(batch_id,token,owner,operation_key,request_hash,filename,file_hash,file_bytes,criteria_json,rows_json,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,'pending',?,?)",(batch_id,token,owner,key,request_hash,prev['filename'],prev['file_hash'],prev['file_bytes'],prev['criteria_json'],prev['rows_json'],now,now))
        else:batch_id=batch['batch_id']
    if prev['parser_version']!=PARSER_VERSION:
        if batch and batch['status'] in {'complete','partial'} and not body.get('retry_failed'):return receipt(store,batch_id,owner=owner)
        raise IntakeConflict('parser_changed','The parser version changed; preview again before committing pending rows.')
    # Same production parser on confirmation; successful rows are never recommitted.
    rows=parse(prev['file_bytes'],prev['filename'],options,store)
    preview_rows=json.loads(prev['rows_json'])
    for row in rows:
        number=row['row_number']
        with store.transaction() as conn:
            old=conn.execute('SELECT * FROM import_row_attempts WHERE batch_id=? AND row_number=? ORDER BY attempt_number DESC LIMIT 1',(batch_id,number)).fetchone()
            if old and (old['status']!='failed' or not body.get('retry_failed')):continue
            result={};status='failed';error=row.get('error_code','');message=row.get('message','');normalized=row.get('job',{})
            conn.execute('SAVEPOINT import_row')
            try:
                if row['status']=='failed':raise IntakeValidation(error,message)
                pinned=preview_rows[number-1].get('profile_binding') or {}
                if pinned!=row.get('profile_binding',{}):raise IntakeConflict('stale_profile','Registered profile mapping changed; preview again.')
                # Revalidate bytes even on retry; never select another version.
                if pinned:
                    from src.workflow.intake_profiles import resolve_pin
                    if not resolve_pin(pinned):raise IntakeConflict('stale_profile','Pinned base bytes are unavailable or changed; preview again.')
                imported=None if row.get('duplicate_in_file') else store.ingest_jobs_atomic([normalized],source='ui_file_import',import_batch=batch_id,connection=conn)
                identity=intake.job_identity(normalized)
                stored=store.find_intake_job(conn, identity)
                if row.get('duplicate_in_file') and stored is not None:
                    store.record_intake_sighting(conn, stored['job_id'], 'ui_file_import', normalized)
                status='created' if imported and imported.created else 'reused';result={'job_id':stored['job_id'],'job_revision_id':f"{stored['job_id']}:{stored['current_revision']}",'next_action':'inspect_source_job'}
                result['intake_effect']={key:int(getattr(imported,key,0) or 0) for key in ('created','updated','unchanged','duplicates','invalid')} if imported else {}
                error='';message='Source imported. Start preparation separately.'
                conn.execute('RELEASE import_row')
            except Exception as exc:
                conn.execute('ROLLBACK TO import_row');conn.execute('RELEASE import_row')
                error=getattr(exc,'code','import_failed');message=str(exc)
            attempt=(old['attempt_number']+1) if old else 1
            conn.execute('INSERT INTO import_row_attempts(attempt_id,batch_id,row_number,attempt_number,status,raw_json,normalized_json,result_json,error_code,message,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',('attempt_'+uuid.uuid4().hex,batch_id,number,attempt,status,json.dumps(row['raw'],ensure_ascii=False),json.dumps(normalized,ensure_ascii=False),json.dumps(result),error,message,intake.utc_now()))
        _after_row_commit(batch_id,number)
    with store.transaction() as conn:
        latest=conn.execute('SELECT status FROM import_row_attempts a WHERE batch_id=? AND attempt_number=(SELECT MAX(b.attempt_number) FROM import_row_attempts b WHERE b.batch_id=a.batch_id AND b.row_number=a.row_number)',(batch_id,)).fetchall()
        status='partial' if any(r['status']=='failed' for r in latest) else 'complete'
        conn.execute('UPDATE import_receipts SET status=?,updated_at=? WHERE batch_id=?',(status,intake.utc_now(),batch_id))
    result=receipt(store,batch_id,owner=owner)
    result['parsed']={'total':len(rows),'valid':sum(r['status']!='failed' and not r.get('duplicate_in_file') for r in rows),'duplicates_in_file':sum(bool(r.get('duplicate_in_file')) for r in rows),'invalid':sum(r['status']=='failed' for r in rows)}
    return result
