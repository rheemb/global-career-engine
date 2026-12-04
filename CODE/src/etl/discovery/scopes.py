"""Scoped read/attempt relations around the existing canonical ledger and S3 intake.

Legacy workspace queries keep their meaning. These additive projections use
one read snapshot; no provider, workflow or browser operation is performed here.
"""
import hashlib
import json
import uuid
from datetime import datetime, timezone


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,default=str,separators=(',',':')).encode()).hexdigest()


def criteria_revision(profile):
    from src.workflow.search_profiles import normalize_search_profile

    norm = normalize_search_profile(profile or {})
    revision = {
        'profile_id': norm.get('profile_id'),
        'role_query': norm.get('role_query'),
        'title': norm.get('title'),
        'title_is_explicit': bool(str(profile.get('title') or '').strip()) if isinstance(profile, dict) else False,
        'title_alternatives': norm.get('title_alternatives'),
        'aliases': norm.get('aliases'),
        'curated_synonyms': norm.get('curated_synonyms'),
        'skills': norm.get('skills'),
        'seniority': norm.get('seniority'),
        'experience': norm.get('experience'),
        'sector': norm.get('sector'),
        'mode': norm.get('mode'),
        'country_code': norm.get('country_code'),
        'country_name': norm.get('country_name'),
        'country': norm.get('country'),
        'location_text': norm.get('location_text'),
        'remote_only': norm.get('remote_only'),
        'posted_within_hours': norm.get('posted_within_hours'),
        'sites': norm.get('sites'),
        'xray_sites': norm.get('xray_sites'),
        'salary_min': norm.get('salary_min'),
        'salary_max': norm.get('salary_max'),
        'salary_currency': norm.get('salary_currency'),
        'salary_type': norm.get('salary_type'),
        'employment_types': norm.get('employment_types'),
        'authorization': norm.get('authorization'),
        'exclusions': norm.get('exclusions'),
        'salary_hard_filter': norm.get('salary_hard_filter'),
        'country_hard_filter': norm.get('country_hard_filter'),
        'mode_hard_filter': norm.get('mode_hard_filter'),
        'enabled': bool(profile.get('enabled')) if isinstance(profile, dict) and profile.get('enabled') is not None else None,
    }
    return digest(revision)


SOURCE_FILTERS = {'all', 'careers', 'boards'}
# JobSpy board keys are job-board provenance. X-ray/search-provider names are
# not categories themselves, so their listing URL decides.
_BOARD_SOURCES = {'linkedin', 'indeed', 'glassdoor', 'google', 'ziprecruiter', 'bayt', 'naukri', 'bdjobs'}
_BOARD_HOSTS = ('linkedin.com', 'indeed.com', 'glassdoor.com', 'ziprecruiter.com', 'bayt.com',
                'naukri.com', 'bdjobs.com', 'monster.com', 'dice.com', 'google.com')
_CAREER_HOSTS = ('greenhouse.io', 'lever.co', 'ashbyhq.com', 'myworkdayjobs.com', 'smartrecruiters.com',
                 'icims.com', 'workable.com', 'bamboohr.com', 'jobvite.com', 'recruitee.com',
                 'teamtailor.com', 'successfactors.com', 'taleo.net')


def _host_matches(url, suffixes):
    from urllib.parse import urlparse
    host = (urlparse(str(url or '')).hostname or '').lower()
    return any(host == s or host.endswith('.' + s) for s in suffixes)


def source_categories(sources, listing_urls):
    """Careers/Boards provenance of one canonical job; empty set = unclassified."""
    found = set()
    for source in sources or []:
        if str(source).lower() in _BOARD_SOURCES:
            found.add('boards')
    for url in listing_urls or []:
        if _host_matches(url, _CAREER_HOSTS):
            found.add('careers')
        elif _host_matches(url, _BOARD_HOSTS):
            found.add('boards')
    return found


def record_sighting(conn, job):
    profile=str(job.get('profile_id') or '')
    if not profile:
        return
    url=job['canonical_apply_url'];stamp=now()
    workspace=conn.execute('SELECT workspace_skip_reason FROM discovery_jobs WHERE canonical_apply_url=?',(url,)).fetchone()
    workspace_skip_reason=str(workspace['workspace_skip_reason'] or '').strip() if workspace else ''
    prior=conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',(profile,url)).fetchone()
    sources=sorted(set(json.loads(prior['sources_json']) if prior else [])|set(job.get('sources') or []))
    evidence=(job.get('meta') or {}).get('recency') or {}
    if prior and str(job.get('run_id') or '')==prior['run_id']:
        previous=json.loads(prior['evidence_json'])
        if previous.get('age_status')=='verified' and evidence.get('age_status')!='verified':evidence=previous
    revision=str(job.get('criteria_revision') or '')
    # The store boundary checks ALL callers, including direct upserts. A
    # supplied revision/verdict/flag alone cannot establish an assessment.
    captured=conn.execute('SELECT requests_json FROM discovery_search_runs WHERE run_id=?',
                          (str(job.get('run_id') or ''),)).fetchone()
    snapshots=json.loads(captured['requests_json']) if captured else []
    original=next((item for item in snapshots if str(item.get('profile_id') or '')==profile),None)
    original_profile=original.get('criteria',original) if original else None
    from src.workflow.search_profiles import evaluate_hard_filters

    def fail_closed():
        # No verifiable assessment: preserve an established match, otherwise
        # record the observation as skipped without claiming any revision.
        nonlocal job
        if prior:
            if job.get('run_id'):
                for source in job.get('sources') or ['unknown']:
                    for listing in job.get('listing_urls') or [url]:
                        conn.execute('INSERT OR IGNORE INTO discovery_sightings VALUES (?,?,?,?,?,?,?,?)',
                            (job['run_id'],profile,url,source,listing,'',json.dumps(evidence),stamp))
            return True
        job={**job,'scope_verdict':'skipped','skip_reason':'hard-filter: unknown: run criteria provenance unavailable'}
        return False

    def record_evaluation(evaluated,observed):
        nonlocal revision,evidence
        status,reason=evaluate_hard_filters(evaluated,observed)
        evaluation_id='fe_'+uuid.uuid4().hex
        conn.execute('''INSERT INTO discovery_filter_evaluations
            (evaluation_id,run_id,profile_id,canonical_apply_url,criteria_revision,status,reason,evidence_json,evaluated_at)
            VALUES (?,?,?,?,?,?,?,?,?)''',
            (evaluation_id,str(job.get('run_id') or ''),profile,url,revision,status,reason,json.dumps(observed,default=str),stamp))
        evidence={**evidence,'filter_evaluation':{'id':evaluation_id,'status':status,'reason':reason,'evidence':observed,'revision':revision}}
        return status,reason

    if original_profile is not None:
        # A durable original run request certifies which criteria the run
        # evaluated. The supplied revision must be that original revision, and
        # a caller-proffered profile must not differ from the snapshot.
        original_revision=criteria_revision(original_profile)
        if (not revision or revision!=original_revision or
                (original.get('criteria_revision') and original['criteria_revision']!=original_revision) or
                (job.get('evaluated_profile') is not None and criteria_revision(job['evaluated_profile'])!=original_revision)):
            revision=''
        if not revision:
            if fail_closed():return
        else:
            observed=dict((job.get('meta') or {}).get('hard_filter',{}).get('evidence') or {})
            if job.get('title'):
                observed.setdefault('title',job['title'])
            status,reason=record_evaluation(original_profile,observed)
            if status!='eligible':
                job={**job,'scope_verdict':'skipped','skip_reason':f'hard-filter: {status}: {reason}'}
    elif (conn.execute('SELECT 1 FROM discovery_profiles WHERE profile_id=?',(profile,)).fetchone()
          and job.get('evaluated_profile') is None):
        # URL-import/legacy ingestion shape: no durable run snapshot and no
        # caller-supplied profile. The honest authority is a fresh assessment
        # against the store's CURRENT saved profile, recorded append-only; any
        # supplied revision hash is ignored in favor of the store-read one.
        current=dict(conn.execute('SELECT * FROM discovery_profiles WHERE profile_id=?',(profile,)).fetchone())
        revision=criteria_revision(current)
        observed=dict((job.get('meta') or {}).get('hard_filter',{}).get('evidence') or {})
        if job.get('title'):
            observed.setdefault('title',job['title'])
        status,reason=record_evaluation(current,observed)
        if status!='eligible':
            # A skipped assessment must not claim the revision it rejected.
            job={**job,'scope_verdict':'skipped','skip_reason':f'hard-filter: {status}: {reason}'}
            revision=''
    else:
        # Caller-proffered criteria without a durable snapshot, or no saved
        # profile: provenance is unverifiable and fails closed.
        if fail_closed():return
    # A run retains its observation, but an older generation (or a run whose
    # criteria have since changed) cannot replace current profile eligibility.
    if job.get('run_id'):
        run_row=conn.execute('SELECT started_at FROM discovery_runs WHERE run_id=?',(job['run_id'],)).fetchone()
        if run_row:
            current=conn.execute('SELECT * FROM discovery_profiles WHERE profile_id=?',(profile,)).fetchone()
            latest=conn.execute('''SELECT r.started_at FROM discovery_search_runs s
                JOIN discovery_runs r ON r.run_id=s.run_id
                WHERE EXISTS (SELECT 1 FROM json_each(s.requests_json) p
                  WHERE json_extract(p.value,'$.profile_id')=?)
                ORDER BY r.started_at DESC,r.run_id DESC LIMIT 1''',(profile,)).fetchone()
            if revision and ((current and revision!=criteria_revision(dict(current))) or
                             (latest and run_row['started_at']<latest['started_at'])):
                for source in job.get('sources') or ['unknown']:
                    for listing in job.get('listing_urls') or [url]:
                        conn.execute('INSERT OR IGNORE INTO discovery_sightings VALUES (?,?,?,?,?,?,?,?)',
                            (job['run_id'],profile,url,source,listing,revision,json.dumps(evidence),stamp))
                return
    scope_verdict='skipped' if workspace_skip_reason else str(job.get('scope_verdict') or job.get('verdict') or 'new')
    skip_reason=f'workspace-skip: {workspace_skip_reason}' if workspace_skip_reason else str(job.get('skip_reason') or '')
    conn.execute('''INSERT INTO discovery_profile_matches
      (profile_id,canonical_apply_url,run_id,criteria_revision,verdict,skip_reason,sources_json,evidence_json,first_seen_at,last_seen_at)
      VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(profile_id,canonical_apply_url) DO UPDATE SET
      run_id=CASE WHEN excluded.run_id='' THEN run_id ELSE excluded.run_id END,
      criteria_revision=CASE WHEN excluded.criteria_revision='' THEN criteria_revision ELSE excluded.criteria_revision END,
      sources_json=excluded.sources_json,
      verdict=CASE WHEN skip_reason LIKE 'workspace-skip:%' THEN 'skipped'
               WHEN excluded.skip_reason LIKE 'workspace-skip:%' THEN 'skipped'
               WHEN excluded.skip_reason LIKE 'hard-filter:%' THEN 'skipped'
               WHEN skip_reason LIKE 'hard-filter:%' THEN excluded.verdict ELSE verdict END,
      skip_reason=CASE WHEN skip_reason LIKE 'workspace-skip:%' THEN skip_reason
                   WHEN excluded.skip_reason LIKE 'workspace-skip:%' THEN excluded.skip_reason
                   WHEN excluded.skip_reason LIKE 'hard-filter:%' OR skip_reason LIKE 'hard-filter:%'
                   THEN excluded.skip_reason ELSE skip_reason END,
      evidence_json=CASE WHEN excluded.evidence_json='{}' THEN evidence_json ELSE excluded.evidence_json END,
      last_seen_at=excluded.last_seen_at''',
      (profile,url,str(job.get('run_id') or ''),revision,scope_verdict,
       skip_reason,json.dumps(sources),json.dumps(evidence),stamp,stamp))
    if job.get('run_id'):
        for source in job.get('sources') or ['unknown']:
            for listing in job.get('listing_urls') or [url]:
                conn.execute('''INSERT OR IGNORE INTO discovery_sightings VALUES (?,?,?,?,?,?,?,?)''',
                             (job['run_id'],profile,url,source,listing,revision,json.dumps(evidence),stamp))


def parse_scope(store, params=None):
    params=params or {}
    get=lambda name: str((params.get(name) or [''])[0]).strip()
    profile=get('profile_id');run=get('run_id');kind=get('scope') or ('run' if run else 'profile' if profile else 'workspace')
    if kind not in {'workspace','profile','run'}:
        raise ValueError('scope must be workspace, profile or run')
    if kind=='workspace' and (profile or run):
        raise ValueError('workspace scope cannot carry profile_id or run_id')
    if kind=='profile' and (not profile or run):
        raise ValueError('profile scope requires profile_id and no run_id')
    if kind=='run' and not run:
        raise ValueError('run scope requires run_id')
    saved=store.get_discovery_profile(profile) if profile else None
    if profile and saved is None:
        raise ValueError('discovery profile not found')
    if run and store.get_discovery_run(run) is None:
        raise ValueError('discovery run not found')
    return {'kind':kind,'profile_id':profile or None,'run_id':run or None,
            'criteria_revision':criteria_revision(saved) if saved else None}


def _attempts(conn, scope):
    clauses=[];args=[]
    for key in ['profile_id','run_id']:
        if scope.get(key):clauses.append(key+'=?');args.append(scope[key])
    sql='SELECT * FROM discovery_import_attempts'+(' WHERE '+' AND '.join(clauses) if clauses else '')+' ORDER BY created_at DESC,attempt_id DESC'
    rows=[dict(r) for r in conn.execute(sql,args).fetchall()]
    for row in rows:
        row['result']=json.loads(row.pop('result_json'))
        if row['status']=='queued' and row['result'].get('command_id'):
            command=conn.execute('SELECT status,error FROM workflow_commands WHERE command_id=?',(row['result']['command_id'],)).fetchone()
            if command and command['status']=='done':
                row['status']='reused' if row['reused'] else 'created'
                row['created_workflow']=int(not row['reused'])
            elif command and command['status'] in {'failed','dead'}:
                row['status']='failed';row['error']=command['error']
    return rows


def projection(store, scope, *, tab='new', q='', page=1, page_size=50, imported=None, source=None):
    if tab not in {'new','all','skipped','imported'}:
        raise ValueError('tab must be new, all, skipped or imported')
    with store._read() as conn:
        if not conn.in_transaction:
            conn.execute('BEGIN')
        if source is None:
            saved=conn.execute('SELECT source_filter FROM discovery_profiles WHERE profile_id=?',(scope.get('profile_id') or '',)).fetchone() if scope.get('profile_id') else None
            source=saved['source_filter'] if saved else 'all'
        if source not in SOURCE_FILTERS:
            raise ValueError('source must be all, careers or boards')
        attempts=_attempts(conn,scope)
        success=[a for a in attempts if a['status'] in {'imported','created','reused'} and a['workflow_id']]
        successful_urls={a['canonical_apply_url'] for a in success}
        history=_attempts(conn,{**scope,'run_id':None}) if scope.get('run_id') else attempts
        known_imports={a['canonical_apply_url'] for a in history if a['status'] in {'imported','created','reused'} and a['workflow_id']}
        rows=[dict(r) for r in conn.execute('''
            SELECT j.*,d.opportunity_id FROM discovery_jobs j
            LEFT JOIN opportunity_discovery d ON d.ledger_key=j.canonical_apply_url
            ORDER BY last_seen_at DESC,canonical_apply_url
        ''').fetchall()]
        matches={}
        if scope.get('profile_id'):
            matches={r['canonical_apply_url']:dict(r) for r in conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=?',(scope['profile_id'],)).fetchall()}
            rows=[r for r in rows if r['canonical_apply_url'] in matches]
        if scope.get('run_id'):
            args=[scope['run_id']];where='run_id=?'
            if scope.get('profile_id'):where+=' AND profile_id=?';args.append(scope['profile_id'])
            sight=[dict(r) for r in conn.execute('SELECT * FROM discovery_sightings WHERE '+where,args).fetchall()]
            urls={r['canonical_apply_url'] for r in sight}
            rows=[r for r in rows if r['canonical_apply_url'] in urls]
        from src.db.store.opportunity_domain import pending_review
        for row in rows:
            row['identity_review'] = pending_review(conn, row['opportunity_id']) if row['opportunity_id'] else []
            match=matches.get(row['canonical_apply_url'])
            row['sources']=json.loads(match['sources_json'] if match else row['sources'])
            row['listing_urls']=json.loads(row['listing_urls'])
            row['meta']=json.loads(row.pop('meta_json') or '{}')
            if match:
                if scope.get('run_id') and str(match['run_id'] or '') != str(scope['run_id']):
                    row.update(
                        verdict='skipped',
                        skip_reason='eligibility for this run is no longer current; evaluate the listing in the latest saved-search run',
                        criteria_revision=match['criteria_revision'],
                    )
                else:
                    row.update(verdict=match['verdict'],skip_reason=match['skip_reason'],criteria_revision=match['criteria_revision'])
                row['meta']['recency']=json.loads(match['evidence_json'])
            if scope.get('run_id'):
                observations=[s for s in sight if s['canonical_apply_url']==row['canonical_apply_url']]
                row['sources']=sorted({s['source'] for s in observations})
                evidence=[json.loads(s['evidence_json']) for s in observations]
                row['meta']['recency']=next((e for e in evidence if e.get('age_status')=='verified'),evidence[0] if evidence else {})
            row['criteria_stale']=bool(scope.get('criteria_revision') and row.get('criteria_revision')!=scope['criteria_revision'])
            row['imported_in_scope']=row['canonical_apply_url'] in successful_urls
            row['has_successful_import']=row['canonical_apply_url'] in known_imports
            row['age_verified']=row['meta'].get('recency',{}).get('age_status')=='verified' and (not row['criteria_stale'] or bool(scope.get('run_id')))
        unclassified=sum(not source_categories(r['sources'],r['listing_urls']) for r in rows)
        if source!='all':
            rows=[r for r in rows if source in source_categories(r['sources'],r['listing_urls'])]
        counts={'new':sum(r['verdict']!='skipped' and not r['has_successful_import'] for r in rows),
                'all':sum(r['verdict']!='skipped' for r in rows),'skipped':sum(r['verdict']=='skipped' for r in rows),
                'merged':sum(len(r['sources'])>1 for r in rows),
                'imported':len({a['workflow_id'] for a in success}),
                'created':len({a['workflow_id'] for a in success if a['created_workflow']}),
                'reuse_attempts':sum(bool(a['reused']) for a in success),
                'pending_attempts':sum(a['status'] in {'queued','extracting'} for a in attempts),
                'failed_attempts':sum(a['status']=='failed' for a in attempts),'attempts':len(attempts),
                'age_verified':sum(r['age_verified'] for r in rows),'age_unverified':sum(not r['age_verified'] for r in rows),
                'unclassified':unclassified}
        def include(r):
            return ((tab=='all' and r['verdict']!='skipped') or (tab=='new' and r['verdict']!='skipped' and not r['has_successful_import']) or
                    (tab=='skipped' and r['verdict']=='skipped') or (tab=='imported' and r['imported_in_scope'])) and (imported is None or r['imported_in_scope']==imported)
        needle=q.strip().casefold()
        filtered=[r for r in rows if include(r) and (not needle or needle in ' '.join(str(r.get(k) or '') for k in ['title','company','location']).casefold())]
        offset=(page-1)*page_size;visible=filtered[offset:offset+page_size]
        latest=[];seen=set()
        for attempt in success:
            if attempt['workflow_id'] not in seen:latest.append(attempt);seen.add(attempt['workflow_id'])
        return {'scope':scope,'source':source,'scoped_counts':counts,'rows':visible,'total':len(filtered),'page':page,'page_size':page_size,
                'visible_range':{'from':offset+1 if visible else 0,'to':offset+len(visible)},
                'imports':latest[:3],'import_attempts':attempts}


def begin_import(store, job, body):
    key=str(body.get('import_request_id') or '') or None
    job_ref = dict(job or {}) if hasattr(job, 'keys') else {}
    if not job_ref and isinstance(job, (list, tuple)):
        job_ref = {'canonical_apply_url': job[0] if job else ''}
    canonical_url = str(job_ref.get('canonical_apply_url') or (job.get('canonical_apply_url') if hasattr(job, 'get') else '') or '').strip()
    with store.transaction() as conn:
        row = conn.execute(
            'SELECT profile_id, run_id, verdict, skip_reason FROM discovery_jobs WHERE canonical_apply_url=?',
            (canonical_url,),
        ).fetchone()
        if row is not None:
            job_ref.setdefault('profile_id', row['profile_id'])
            job_ref.setdefault('run_id', row['run_id'])
            job_ref.setdefault('verdict', row['verdict'])
            job_ref.setdefault('skip_reason', row['skip_reason'])
    if not canonical_url and job_ref.get('canonical_apply_url'):
        canonical_url = str(job_ref['canonical_apply_url'])
    job_url = canonical_url
    profile=str(body.get('discovery_profile_id') or job_ref.get('profile_id') or '')
    run=str(body.get('discovery_run_id') or '')
    binding=digest({'url':job_url,'profile_id':profile,'run_id':run,'body':body})
    with store.transaction() as conn:
        prior=conn.execute('SELECT * FROM discovery_import_attempts WHERE operation_key=?',(key,)).fetchone() if key else None
        if prior:
            if prior['request_digest']!=binding:raise ValueError('import_request_id is bound to different criteria')
            return dict(prior),False
        workspace=conn.execute(
            'SELECT workspace_skip_reason FROM discovery_jobs WHERE canonical_apply_url=?',
            (job_url,),
        ).fetchone()
        workspace_skip_reason=str(workspace['workspace_skip_reason'] or '').strip() if workspace else ''
        if workspace_skip_reason:
            raise ValueError(f'listing is skipped in the workspace: {workspace_skip_reason}')
        profile_match=None
        if profile:
            saved=conn.execute('SELECT * FROM discovery_profiles WHERE profile_id=?',(profile,)).fetchone()
            if not saved:
                raise ValueError('saved search no longer exists')
            profile_match=conn.execute('SELECT * FROM discovery_profile_matches WHERE profile_id=? AND canonical_apply_url=?',(profile,job_url)).fetchone()
            if not profile_match:raise ValueError('listing is not a member of the requested saved search')
            current_revision=criteria_revision(dict(saved))
            if not profile_match['criteria_revision'] or profile_match['criteria_revision']!=current_revision:
                raise ValueError('saved search criteria changed since this listing was evaluated; run the saved search again before import')
            if profile_match['verdict']=='skipped':
                reason=str(profile_match['skip_reason'] or 'This listing is not eligible for import in the selected search.')
                raise ValueError(f'listing is skipped in the requested saved search: {reason}')
            # The match must be bound to a recorded eligible evaluation of this
            # exact occurrence; a supplied or borrowed hash is not proof. The
            # evaluation row (append-only, store-written) is the provenance.
            evaluation_id=json.loads(profile_match['evidence_json']).get('filter_evaluation',{}).get('id','')
            if (not evaluation_id or
                    not conn.execute('''SELECT 1 FROM discovery_filter_evaluations WHERE evaluation_id=?
                        AND run_id=? AND profile_id=? AND canonical_apply_url=? AND criteria_revision=?
                        AND status='eligible' LIMIT 1''',
                        (evaluation_id,str(profile_match['run_id'] or ''),profile,job_url,current_revision)).fetchone()):
                raise ValueError('saved search evaluation provenance unavailable; run the saved search again before import')
        else:
            scoped_match=conn.execute(
                'SELECT 1 FROM discovery_profile_matches WHERE canonical_apply_url=? LIMIT 1',
                (job_url,),
            ).fetchone()
            if scoped_match:
                raise ValueError('saved-search profile is required for this listing')
            if str(job_ref.get('verdict') or job.get('verdict') if hasattr(job,'get') else '')=='skipped':
                raise ValueError('listing is skipped and cannot be imported')
        if run:
            if profile and str(profile_match['run_id'] or '') != run:
                raise ValueError('listing eligibility was evaluated in a different saved-search run')
            run_sighting=conn.execute('SELECT 1 FROM discovery_sightings WHERE run_id=? AND profile_id=? AND canonical_apply_url=?',(run,profile,job_url)).fetchone()
            if not run_sighting:raise ValueError('listing is not a member of the requested run')
        if not run and profile and profile_match and profile_match['run_id']:
            observed=conn.execute('SELECT 1 FROM discovery_sightings WHERE run_id=? AND profile_id=? AND canonical_apply_url=?',(profile_match['run_id'],profile,job_url)).fetchone()
            if observed:run=profile_match['run_id']
        attempt='di_'+uuid.uuid4().hex
        stamp=now()
        conn.execute('''INSERT INTO discovery_import_attempts
          (attempt_id,operation_key,request_digest,canonical_apply_url,profile_id,run_id,status,created_at,updated_at)
          VALUES (?,?,?,?,?,?,'extracting',?,?)''',(attempt,key,binding,job_url,profile,run,stamp,stamp))
        return dict(conn.execute('SELECT * FROM discovery_import_attempts WHERE attempt_id=?',(attempt,)).fetchone()),True


def claim_run(store, profiles, trigger, mode, chain, anchor, request_key=None, *, scheduled_owner=""):
    from src.workflow.discovery_occurrences import SCHEDULE_REQUEST_PREFIX, require_occurrence_owner
    scheduled = bool(request_key and request_key.startswith(SCHEDULE_REQUEST_PREFIX))
    if scheduled and trigger != "cron":
        raise ValueError("request_id is reserved for scheduled discovery")
    binding=digest({'profiles':profiles,'mode':mode,'chain':chain})
    with store.transaction() as conn:
        if scheduled:
            require_occurrence_owner(conn, request_key, scheduled_owner)
        prior=conn.execute('SELECT * FROM discovery_search_runs WHERE request_key=?',(request_key,)).fetchone() if request_key else None
        if prior:
            if prior['request_digest']!=binding:raise ValueError('request_id is bound to different saved criteria/settings')
            return dict(prior),False
        run_id='run_'+uuid.uuid4().hex[:12];stamp=now()
        conn.execute('INSERT INTO discovery_runs (run_id,trigger,mode,providers_json,started_at) VALUES (?,?,?,?,?)',(run_id,trigger,mode,json.dumps(chain),stamp))
        conn.execute('INSERT INTO discovery_search_runs (run_id,request_key,request_digest,status,as_of,requests_json,updated_at) VALUES (?,?,?,\'running\',?,?,?)',
                     (run_id,request_key,binding,anchor,json.dumps(profiles,default=str),stamp))
        return {'run_id':run_id},True


def checkpoint_run(store, run_id, kind, evidence):
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT result_json FROM discovery_search_runs WHERE run_id=? AND status='running'",
            (run_id,),
        ).fetchone()
        if row is None:
            return
        progress = json.loads(row["result_json"] or "{}")
        progress.setdefault(kind, []).append(evidence)
        conn.execute(
            "UPDATE discovery_search_runs SET result_json=?, updated_at=? WHERE run_id=?",
            (json.dumps(progress, default=str), now(), run_id),
        )


def finish_run(store, result):
    providers=result['per_provider'];errors=sum(p.get('failed_calls',int(bool(p.get('error')))) for p in providers.values())
    skipped=sum(p.get('blocked_calls',int(isinstance(p.get('skipped'),str))) for p in providers.values())
    completed=sum(p.get('successful_calls',int(not p.get('error') and not isinstance(p.get('skipped'),str))) for p in providers.values())
    partial=any(p.get('partial_error') for p in providers.values())
    state='partial' if completed and (errors or skipped or partial) else 'failed' if errors else 'blocked' if not completed else 'completed' if result['found'] else 'empty'
    result={**result,'status':state}
    scoped=projection(store,{'kind':'run','profile_id':None,'run_id':result['run_id'],'criteria_revision':None},tab='all',page_size=1)
    result['sighting_counts']={key:result[key] for key in ['age_verified','age_unverified','stale_filtered']}
    result['scoped_counts']=scoped['scoped_counts']
    result['age_verified']=scoped['scoped_counts']['age_verified']
    result['age_unverified']=scoped['scoped_counts']['age_unverified']
    with store.transaction() as conn:
        row = conn.execute("SELECT result_json FROM discovery_search_runs WHERE run_id=?", (result["run_id"],)).fetchone()
        progress = json.loads(row["result_json"] or "{}") if row else {}
        result = {**progress, **result}
        conn.execute('UPDATE discovery_search_runs SET status=?,result_json=?,updated_at=? WHERE run_id=?',(state,json.dumps(result,default=str),now(),result['run_id']))
    return result


def latest_request(store, scope, *, successful_only=False):
    with store._read() as conn:
        rows=conn.execute('SELECT * FROM discovery_search_runs ORDER BY updated_at DESC,run_id DESC').fetchall()
    for raw in rows:
        row=dict(raw);profiles=json.loads(row.pop('requests_json'))
        if successful_only and row['status'] not in {'completed','empty','partial'}:continue
        if scope.get('run_id') and row['run_id']!=scope['run_id']:continue
        profile=next((p for p in profiles if str(p.get('profile_id'))==scope.get('profile_id')),None)
        if scope.get('profile_id') and profile is None:continue
        row.pop('result_json',None)
        snapshot_revision = profile.get('criteria_revision') if profile else None
        if profile and not snapshot_revision:
            snapshot_revision = criteria_revision(profile.get('criteria', profile))
        return {**row,'requests':profiles,'criteria_stale':bool(profile and snapshot_revision!=scope.get('criteria_revision'))}
    return None


def legacy_total(store, *, tab, q='', imported=None):
    clauses=["verdict='new'" if tab=='new' else "verdict='skipped'" if tab=='skipped' else "verdict!='skipped'"];args=[]
    if imported is not None:clauses.append("COALESCE(imported_workflow_id,'')"+("!=''" if imported else "=''"))
    if q.strip():
        clauses.append('(title LIKE ? OR company LIKE ? OR location LIKE ?)');args.extend(['%'+q.strip()+'%']*3)
    with store._read() as conn:return conn.execute('SELECT COUNT(*) FROM discovery_jobs WHERE '+' AND '.join(clauses),args).fetchone()[0]


def read_draft(store, profile_id):
    with store._read() as conn:row=conn.execute('SELECT * FROM discovery_profile_drafts WHERE profile_id=?',(profile_id,)).fetchone()
    return {'profile_id':profile_id,'content':json.loads(row['content_json']) if row else {},'revision':row['updated_at'] if row else ''}


def write_draft(store, profile_id, content, revision=None):
    if profile_id!='__selection__' and store.get_discovery_profile(profile_id) is None:raise ValueError('Saved search not found')
    if not isinstance(content,dict) or len(json.dumps(content))>16384:raise ValueError('Draft must be an object smaller than16KB')
    with store.transaction() as conn:
        current=conn.execute('SELECT updated_at FROM discovery_profile_drafts WHERE profile_id=?',(profile_id,)).fetchone()
        if revision is not None and revision!=(current['updated_at'] if current else ''):raise ValueError('Draft changed in another session; refresh before saving')
        stamp=now()
        conn.execute('INSERT INTO discovery_profile_drafts VALUES (?,?,?) ON CONFLICT(profile_id) DO UPDATE SET content_json=excluded.content_json,updated_at=excluded.updated_at',(profile_id,json.dumps(content),stamp))
    return {'profile_id':profile_id,'content':content,'revision':stamp}


def finish_import(store, attempt, status, payload):
    state='failed' if status>=400 or not payload.get('ok') else 'queued' if payload.get('status')=='queued' else 'reused' if payload.get('reused') else 'created'
    with store.transaction() as conn:
        conn.execute('''UPDATE discovery_import_attempts SET status=?,workflow_id=?,job_id=?,case_id=?,created_workflow=?,
          reused=?,result_json=?,error=?,updated_at=? WHERE attempt_id=?''',
          (state,payload.get('workflow_id',''),payload.get('job_id',''),payload.get('application_case_id',''),
           int(state=='created'),int(bool(payload.get('reused'))),json.dumps({'http_status':status,**payload},default=str),
           str(payload.get('error') or ''),now(),attempt['attempt_id']))
    return {**payload,'discovery_attempt_id':attempt['attempt_id'],'import_state':state}
