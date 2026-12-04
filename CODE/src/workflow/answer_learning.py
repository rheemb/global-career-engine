"""Scoped learning storage used by the existing question/vault/model services.

Meaning cache entries contain no applicant answers. Learned facts always point
to a durable human answer. Native observations are candidates, never approvals.
No browser navigation, filling or model invocation belongs in this module.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

POLICY_VERSION = 'answer-learning/v1'
TEMPORAL_KEYS = frozenset({'visa_expiration_date'})
EMPLOYER_KEYS = frozenset({'salary_expectation', 'prior_employment', 'former_employee_legacy_company'})


def packed(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value: Any) -> str:
    return hashlib.sha256(packed(value).encode('utf-8')).hexdigest()


def ensure_learning_tables(store: Any) -> None:
    if getattr(store, '_answer_learning_ready', False) is True:
        return
    statements = (
        'CREATE TABLE IF NOT EXISTS workflow_answer_profiles ('
        'workflow_id TEXT PRIMARY KEY, profile_id TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS question_learning_evidence ('
        'question_id TEXT PRIMARY KEY, evidence_json TEXT NOT NULL, updated_at TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS answer_reuse_policies ('
        'canonical_key TEXT NOT NULL, profile_id TEXT NOT NULL, country_code TEXT NOT NULL, '
        'purpose TEXT NOT NULL, mode TEXT NOT NULL, sensitive_authorized INTEGER NOT NULL, '
        'actor_id TEXT NOT NULL, updated_at TEXT NOT NULL, '
        'PRIMARY KEY(canonical_key,profile_id,country_code,purpose))',
        'CREATE TABLE IF NOT EXISTS answer_vault_scoped ('
        'fact_id TEXT PRIMARY KEY, canonical_key TEXT NOT NULL, profile_id TEXT NOT NULL, '
        'country_code TEXT NOT NULL, scope_json TEXT NOT NULL, value_json TEXT NOT NULL, '
        'aliases_json TEXT NOT NULL, source_answer_id TEXT NOT NULL, expires_at TEXT NOT NULL, '
        'policy_version TEXT NOT NULL, active INTEGER NOT NULL, created_at TEXT NOT NULL)',
        'CREATE INDEX IF NOT EXISTS ix_answer_vault_scoped_lookup '
        'ON answer_vault_scoped(canonical_key,profile_id,active)',
        'CREATE TABLE IF NOT EXISTS question_meaning_cache ('
        'cache_key TEXT PRIMARY KEY, normalized_question TEXT NOT NULL, result_json TEXT NOT NULL, '
        'policy_version TEXT NOT NULL, created_at TEXT NOT NULL)',
        'CREATE TABLE IF NOT EXISTS native_answer_candidates ('
        'candidate_id TEXT PRIMARY KEY, question_id TEXT NOT NULL, workflow_id TEXT NOT NULL, '
        'value_json TEXT NOT NULL, evidence_json TEXT NOT NULL, authorship_confirmed INTEGER NOT NULL, '
        'actor_id TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL)',
    )
    with store.transaction() as conn:
        for statement in statements:
            conn.execute(statement)
    store._answer_learning_ready = True


def workflow_context(store: Any, workflow_id: str) -> dict[str, str]:
    from src.workflow.domain import application_country_code
    try:
        workflow = (store.load_graph_state(workflow_id) or {}).get('workflow')
    except Exception:
        workflow = None
    if workflow is None:
        return {'country_code': '', 'employer': '', 'source_url': ''}
    content = getattr(getattr(workflow, 'jd', None), 'content', None)
    return {'country_code': application_country_code(workflow),
            'employer': str(getattr(content, 'company', '') or '').strip().casefold(),
             'source_url': str(getattr(getattr(getattr(workflow,'jd',None),'source',None),'original_url','') or '').split('?',1)[0].split('#',1)[0]}


def workflow_profile_id(store: Any, workflow_id: str) -> str:
    ensure_learning_tables(store)
    with store._read() as conn:
        row=conn.execute('SELECT profile_id FROM workflow_answer_profiles WHERE workflow_id=?',(workflow_id,)).fetchone()
    return str(row['profile_id']) if row else ''


def semantic_scope(question: str, key: str, section: str = '') -> dict[str, str]:
    from src.agents.answer_resolver import normalize_question,semantic_question
    text = normalize_question(semantic_question(question))
    negative = bool(re.search(r"\b(?:not|no|never|without|zero|free of|free from|don t|doesn t|isn t|aren t|won t|can t|cannot)\b", text))
    scope = {'polarity': 'negative' if negative else 'positive', 'subject': 'applicant',
             'time': '', 'jurisdiction': '', 'purpose': ''}
    family = re.search(r'\b(immediate family|family|relatives|cousins?|parents?|siblings?|spouse|partner|children)\b', text)
    if family:
        scope['subject'] = ('applicant_or_' if re.search(r'\byou or\b', text) else '') + family.group(1).replace(' ', '_')
    if key == 'government_connections':
        scope['government_scope_version']='2'
        if re.search(r'\bclose personal relationship\b',text):
            scope['subject']=('immediate_family_or_close_personal_relationship'
                              if re.search(r'\bimmediate family\b',text) else 'close_personal_relationship')
        scope['relationship'] = ('official' if re.search(r'\bgovernment officials?\b',text)
            else 'employee' if re.search(r'\bemployees?|employed\b',text)
            else 'contractor' if re.search(r'\bcontractors?|services\b',text)
            else 'worker' if re.search(r'\bwork(?:ed)? for\b',text) else '')
        scope['time'] = ('ever' if re.search(r'\bever\b', text) else 'past' if re.search(
            r'\b(past|previously|formerly|have you|worked)\b', text) else 'current' if re.search(
            r'\b(current|currently|are you|do you|are any)\b', text) else '')
        if re.search(r'\bcurrently\b',text) and re.search(r'\b(previously|formerly|past)\b',text):
            scope['time']='current_or_past'
        if re.search(r'\b(?:non ?u ?s|non united states|foreign)\b',text):
            scope['jurisdiction']='foreign'
        elif re.search(r'united states|\busa\b', text) or re.search(r'\bU\.?S\.?\b', question):
            scope['jurisdiction'] = 'US'
        elif re.search(r'\b(?:germany|german)\b', text):
            scope['jurisdiction'] = 'DE'
        elif re.search(r'\bforeign\b', text):
            scope['jurisdiction'] = 'foreign'
        elif re.search(r'\bany government\b', text):
            scope['jurisdiction'] = 'any'
        if re.search(r'\b(?:us|u s|united states) federal government\b',text):scope['jurisdiction']='US_federal'
        years=re.findall(r'\bduring calendar ((?:19|20)\d{2})\b',text)
        if len(set(years))==1:scope['time']='calendar_year:'+years[0]
        elif years:scope['time']='ambiguous_calendar_year'
        if re.search(r'\bgovernment position\b',text):scope['relationship']='employee'
    if key == 'post_opt_sponsorship':
        scope['time'] = 'post_opt'
    if key in {'future_sponsorship', 'current_sponsorship'}:
        scope['time'] = 'current_or_future' if re.search(r'\bnow or in the future\b', text) else (
            'future' if key == 'future_sponsorship' else 'current')
    from src.agents.answer_resolver import CANONICAL_CATEGORIES
    if CANONICAL_CATEGORIES.get(key, ('', ''))[0] == 'consent':
        scope['purpose'] = normalize_question(section + ' ' + question)
    if key == 'terms_receipt_acknowledgment':
        scope['purpose'] = 'receipt_only'
    if key == 'salary_expectation':
        scope['purpose'] = text
    if key=='historical_note':scope.update(purpose=text,polarity='positive')
    from src.agents.experience_questions import EXPERIENCE_KEYS, interpret
    if key in EXPERIENCE_KEYS:
        meaning = interpret(question, type('ObservedSection', (), {'section':section})())
        scope['purpose'] = 'application'
        scope['experience'] = meaning.model_dump(mode='json')
    return scope


def government_question_supported(question: str) -> bool:
    """Connection disclosures, not willingness, qualifications or work permission."""
    from src.agents.answer_resolver import normalize_question,semantic_question
    text = normalize_question(semantic_question(question))
    text=re.sub(r'^during calendar (?:19|20)\d{2} ','',text)
    return bool(re.match(r'^(are|do|have|were|did|is)\b',text)
        and not re.search(r'\b(authorized|authorization|eligible|eligibility|willing|interested|experience|clearance|training|consent)\b',text)
        and re.search(r'\b(government officials?|employees?|employed|contractors?|work(?:ed)? for|government position)\b',text))


def live_expiry(value: str) -> bool:
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return stamp > datetime.now(timezone.utc)
    except (TypeError, ValueError):
        return False


def capture_evidence(store: Any, row: dict[str, Any], field: Any, resolution: Any = None) -> None:
    from src.workflow.domain import utc_now
    context = workflow_context(store, row['workflow_id'])
    # Exclude field.value: a model/profile resolution is not a human answer.
    evidence = {**context, 'question': row['question'], 'canonical_key': row['canonical_key'],
        'page_context': row.get('page_context', ''), 'page_path': row.get('page_path', ''),
        'field': {name: getattr(field, name, None) for name in
                   ('field_id','label','group_label','name','control','input_type','frame','section','placeholder','required','multiple')},
        'options_hash': row.get('options_hash', ''), 'options_complete': bool(row.get('options_complete')),
        'constraints': {name: getattr(field, name, None) for name in
                        ('min','max','step','max_length','pattern','date_order','currency','pay_period')
                         if getattr(field, name, None) is not None}, 'policy_version': POLICY_VERSION}
    evidence['field']['options'] = [{'label':str(option.label or ''),'value':str(option.value or ''),'disabled':bool(option.disabled)} for option in getattr(field,'options',[])]
    evidence['field'].update(evidence['constraints'])
    from src.agents.answer_resolver import normalize_question
    evidence['normalized_question'] = normalize_question(row['question'])
    evidence['meaning_scope'] = semantic_scope(row['question'],row['canonical_key'],getattr(field,'section','') or '')
    if resolution is not None and getattr(resolution,'fact_references',None):
        evidence['resolution_provenance'] = {'fact_references':[ref.model_dump(mode='json') for ref in resolution.fact_references],
            'source_reference':resolution.source_reference, 'experience_meaning':resolution.experience_meaning}
    else:
        with store._read() as conn:
            prior=conn.execute('SELECT evidence_json FROM question_learning_evidence WHERE question_id=?',(row['question_id'],)).fetchone()
        if prior:
            previous=json.loads(prior[0]).get('resolution_provenance')
            if previous:evidence['resolution_provenance']=previous
    with store.transaction() as conn:
        conn.execute('INSERT INTO question_learning_evidence VALUES (?,?,?) '
                     'ON CONFLICT(question_id) DO UPDATE SET evidence_json=excluded.evidence_json, updated_at=excluded.updated_at',
                     (row['question_id'], packed(evidence), utc_now()))


def evidence_for(store: Any, question_id: str) -> dict[str, Any]:
    ensure_learning_tables(store)
    with store.transaction() as conn:
        row = conn.execute('SELECT evidence_json FROM question_learning_evidence WHERE question_id=?', (question_id,)).fetchone()
    return json.loads(row['evidence_json']) if row else {}


def reuse_decision(store: Any, row: dict[str, Any], key: str, requested: bool | None,
                    profile_id: str = '') -> bool:
    profile_id=profile_id or workflow_profile_id(store,row['workflow_id'])
    context = workflow_context(store, row['workflow_id'])
    semantics = semantic_scope(row['question'], key,evidence_for(store,row['question_id']).get('field',{}).get('section') or '')
    policy = effective_reuse_policy(store,key,context['country_code'],profile_id,row['question'],
                                    evidence_for(store,row['question_id']).get('field',{}))
    if policy and policy['mode'] == 'never':
        return False
    if requested is not None:
        return requested
    if not policy or policy['mode'] != 'allow':
        return False
    from src.agents.answer_resolver import SENSITIVE_KEYS
    return key not in SENSITIVE_KEYS or bool(policy['sensitive_authorized'])


def reuse_policy_for(store: Any, key: str, country: str, profile_id: str = '', purpose: str = '') -> dict[str, Any] | None:
    ensure_learning_tables(store)
    from src.agents.answer_vault import profile_scope_ids
    with store.transaction() as conn:
        policy = conn.execute("SELECT mode,sensitive_authorized FROM answer_reuse_policies "
            "WHERE canonical_key=? AND profile_id IN (?,?) AND country_code=? AND purpose=? "
            "ORDER BY (profile_id=?) DESC LIMIT 1", (key,*profile_scope_ids(conn,profile_id),country,purpose,profile_id)).fetchone()
    return dict(policy) if policy else None


def question_reuse_policy(store: Any, row: dict[str, Any]) -> dict[str, Any]:
    from src.agents.answer_resolver import reusable_answer_policy
    result = reusable_answer_policy(row.get('canonical_key') or '')
    context = workflow_context(store,row['workflow_id'])
    section = evidence_for(store,row['question_id']).get('field',{}).get('section') or ''
    purpose = policy_purpose(row['question'],row.get('canonical_key') or '',evidence_for(store,row['question_id']).get('field',{}))
    policy = effective_reuse_policy(store,row.get('canonical_key') or '',context['country_code'],
                              workflow_profile_id(store,row['workflow_id']),row['question'],evidence_for(store,row['question_id']).get('field',{}))
    if policy:
        result = {**result,'remembered_mode':policy['mode'],'country_code':context['country_code'],'purpose':purpose}
        if policy['mode'] == 'never':
            result.update(allow_save=False,default_save=False,note='Reuse is disabled by your category policy.')
        elif policy['mode'] == 'allow' and (not result['sensitive'] or policy['sensitive_authorized']):
            result.update(default_save=True,note='Previously authorized reuse; the existing country/purpose/time scope still applies.')
    return result


def learn_answer(store: Any, row: dict[str, Any], human: dict[str, Any], *, key: str,
                 profile_id: str = '', reuse_scope: dict[str, Any] | None = None,
                 aliases: list[str] | None = None) -> str:
    from src.agents.answer_resolver import CANONICAL_CATEGORIES, _is_signature_text, _guard_text, _receipt_only_allowed
    from src.workflow.browser_models import BrowserField
    from src.workflow.domain import utc_now
    profile_id=profile_id or workflow_profile_id(store,row['workflow_id'])
    settings = dict(reuse_scope or {})
    from src.agents.experience_questions import EXPERIENCE_KEYS
    allowed = {'expires_at', 'employer', 'jurisdiction', 'subject', 'time', 'purpose'}
    if key in EXPERIENCE_KEYS:
        allowed |= {'profile_id','workflow_id','page_context'}
    if set(settings) - allowed:
        raise ValueError('unsupported reuse scope keys')
    if not key or key not in CANONICAL_CATEGORIES:
        return 'workflow_only'
    captured = evidence_for(store,row['question_id']).get('field',{})
    guard_field = BrowserField(field_id=row['browser_field_id'],label=captured.get('label') or row['question'],
        control=row['control'],group_label=captured.get('group_label'),section=captured.get('section'),
        name=captured.get('name'),placeholder=captured.get('placeholder'))
    receipt = key=='terms_receipt_acknowledgment' and _receipt_only_allowed(row['question'],guard_field)
    if _is_signature_text(_guard_text(guard_field,row['question'])) and not receipt:
        return 'workflow_only'
    if key in EXPERIENCE_KEYS:
        return _learn_experience(store,row,human,key,profile_id,settings,aliases)
    if key=='historical_note':
        from src.agents.answer_resolver import historical_note_question
        if not historical_note_question(row['question']):return 'workflow_only'
        if aliases:raise ValueError('historical note copying does not allow rewritten aliases')
    if key == 'government_connections' and not government_question_supported(row['question']):
        return 'workflow_only'
    context = workflow_context(store, row['workflow_id'])
    country = context['country_code']
    semantics = semantic_scope(row['question'], key, evidence_for(store, row['question_id']).get('field', {}).get('section') or '')
    for name in ('jurisdiction', 'subject', 'time', 'purpose'):
        if name in settings and str(settings[name]) != semantics[name]:
            raise ValueError('reuse scope does not match observed question meaning')
    if key == 'government_connections' and (not country or not semantics['jurisdiction'] or not semantics['time']):
        return 'scope_required'
    if semantics['polarity'] != 'positive':
        return 'scope_required'
    expires = str(settings.get('expires_at') or '')
    if (expires and not live_expiry(expires)) or (key in TEMPORAL_KEYS and not expires):
        return 'expiry_required'
    employer = context['employer'] if key in EMPLOYER_KEYS or settings.get('employer') else ''
    if 'employer' in settings and str(settings['employer']).strip().casefold() != employer:
        raise ValueError('reuse employer does not match source workflow')
    if key in EMPLOYER_KEYS and not employer:
        return 'scope_required'
    scope = {**semantics, 'employer': employer}
    if key == 'salary_expectation':
        scope.update(workflow_id=row['workflow_id'],page_context=row.get('page_context',''))
    if CANONICAL_CATEGORIES[key][0] == 'consent':
        # Existing application-bound consent policy is not broadened by learning.
        scope.update(workflow_id=row['workflow_id'], page_context=row.get('page_context', ''))
    value = json.loads(human['value_json'])
    if value in (None,'',[]):
        return 'workflow_only'
    if aliases is not None and (not isinstance(aliases, list) or any(not isinstance(a, str) or not a.strip() for a in aliases)):
        raise ValueError('approved aliases must be concrete strings')
    aliases = list(dict.fromkeys(aliases or []))
    if aliases and not isinstance(value,str):
        raise ValueError('option aliases require a scalar textual fact')
    boolean = {'yes':True,'true':True,'no':False,'false':False}
    if isinstance(value,str) and value.strip().casefold() in boolean:
        fact_boolean = boolean[value.strip().casefold()]
        if any(a.strip().casefold() in boolean and boolean[a.strip().casefold()] != fact_boolean for a in aliases):
            raise ValueError('an option alias cannot reverse the approved fact')
    # Preserve the existing Settings vault surface for simple facts, but never
    # flatten a contextual or expiring answer into a general legacy scalar.
    mirror = key != 'government_connections' and not employer and not expires and CANONICAL_CATEGORIES[key][0] != 'consent' and isinstance(value, str)
    if mirror:
        from src.agents.answer_vault import VaultAnswer, save_vault_answers
        save_vault_answers(store, [VaultAnswer(canonical_key=key, answer=value, profile_id=profile_id,
            country_code=country, source='user_response', source_note=f"question {row['question_id']}")])
    fact_id = 'lf_' + digest([key, profile_id, country, scope, human['answer_id'],sorted(aliases),expires])[:24]
    with store.transaction() as conn:
        conn.execute('UPDATE answer_vault_scoped SET active=0 WHERE canonical_key=? AND profile_id=? '
                     'AND country_code=? AND scope_json=?', (key, profile_id, country, packed(scope)))
        conn.execute('INSERT OR REPLACE INTO answer_vault_scoped VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (fact_id,key,profile_id,country,packed(scope),packed(value),packed(aliases),human['answer_id'],
             expires,POLICY_VERSION,1,utc_now()))
    return 'saved'


def learned_answer(store: Any, key: str, question: str, *, country_code: str, profile_id: str = '',
                   employer: str = '', workflow_id: str = '', page_context: str = '', section: str = '', field: Any = None) -> tuple[bool, dict[str, Any] | None]:
    """Return (family has scoped authority, current exact-scope fact or None)."""
    from src.agents.experience_questions import EXPERIENCE_KEYS
    if key in EXPERIENCE_KEYS:
        # Every experience intent is terminal here: an ineligible typed fact
        # must never reappear through a broader scalar/profile fallback.
        return True, qualified_experience_answer(store,key,question,country_code=country_code,profile_id=profile_id,
            employer=employer,workflow_id=workflow_id,page_context=page_context,section=section,field=field)
    ensure_learning_tables(store)
    from src.agents.answer_vault import profile_scope_ids
    with store.transaction() as conn:
        rows = conn.execute('SELECT f.*, a.value_json AS human_value_json, a.save_for_future AS reuse_approved, '
             'q.status AS human_question_status, q.canonical_key AS human_key, q.question AS human_question FROM answer_vault_scoped f '
            'LEFT JOIN human_application_answers a ON a.answer_id=f.source_answer_id '
            'LEFT JOIN application_questions q ON q.question_id=a.question_id '
            "WHERE f.canonical_key=? AND f.profile_id IN (?,?) AND f.active=1 "
            'ORDER BY (f.profile_id=?) DESC, f.created_at DESC', (key,*profile_scope_ids(conn,profile_id),profile_id)).fetchall()
    expected = semantic_scope(question, key, section)
    for raw in rows:
        row = dict(raw)
        if (not row['reuse_approved'] or row['human_question_status'] != 'resolved' or row['human_key'] != key
                or not row['human_value_json'] or json.loads(row['human_value_json']) != json.loads(row['value_json'])):
            continue
        if row['policy_version'] != POLICY_VERSION or row['country_code'] != country_code:
            continue
        if row['expires_at'] and not live_expiry(row['expires_at']):
            continue
        scope = json.loads(row['scope_json'])
        if key=='government_connections' and 'government_scope_version' not in scope:
            # Old scopes may have mistaken non-US for US or omitted a broader
            # relationship. Accept only a source question whose old scope is
            # still exactly correct under the current parser; never widen it.
            source_scope=semantic_scope(row['human_question'],key)
            if (not government_question_supported(row['human_question'])
                    or any(scope.get(k)!=v for k,v in source_scope.items() if k!='government_scope_version')):
                continue
            scope={**scope,'government_scope_version':'2'}
        if any(scope.get(k) != v for k,v in expected.items()):
            continue
        if scope.get('employer') and scope['employer'] != employer.strip().casefold():
            continue
        if scope.get('workflow_id') and (scope['workflow_id'] != workflow_id or scope.get('page_context') != page_context):
            continue
        return True, {**row, 'answer': json.loads(row['value_json']), 'aliases': json.loads(row['aliases_json'])}
    return bool(rows), None


def observed_experience_field(captured, row=None):
    from src.workflow.browser_models import BrowserField, OptionItem
    captured = dict(captured or {})
    allowed = {key:value for key,value in captured.items() if key in BrowserField.model_fields}
    allowed['field_id'] = allowed.get('field_id') or (row or {}).get('browser_field_id') or 'observed-experience'
    if row is not None:
        allowed['options'] = [OptionItem(label=value,value=value) for value in json.loads(row.get('options_json') or '[]')]
        allowed['options_complete'] = bool(row.get('options_complete',1))
    return BrowserField.model_validate(allowed)


def policy_purpose(question, key, captured=None):
    from src.agents.experience_questions import EXPERIENCE_KEYS, interpret
    if key not in EXPERIENCE_KEYS:
        return semantic_scope(question,key,str((captured or {}).get('section') or ''))['purpose']
    meaning = interpret(question,observed_experience_field(captured))
    descriptor=meaning.model_dump(mode='json')
    if not descriptor['qualifiers']:descriptor.pop('qualifiers')
    if descriptor['predicate'] is None:descriptor.pop('predicate')
    if descriptor['display']=='exact':descriptor.pop('display')
    return 'application/experience/'+digest(descriptor)


def effective_reuse_policy(store,key,country,profile_id,question,captured=None):
    from src.agents.experience_questions import EXPERIENCE_KEYS
    exact = reuse_policy_for(store,key,country,profile_id,policy_purpose(question,key,captured))
    if key in EXPERIENCE_KEYS:
        broad = reuse_policy_for(store,key,country,profile_id,'')
        if broad and broad['mode']=='never':return broad
    return exact


def _learned_experience_conditions(scope, country, profile_id):
    meaning=scope.get('experience',{})
    if not isinstance(meaning,dict) or not isinstance(meaning.get('qualifiers',{}),dict):
        raise ValueError('invalid experience qualification descriptor')
    qualifiers=_bound_experience_qualifiers(meaning.get('qualifiers',{}),scope.get('employer',''))
    return {'country': country, 'purpose': 'application', 'profile_id': profile_id,
            **({'experience_qualifiers':qualifiers} if qualifiers else {}),
            **{name: scope[name] for name in ('employer', 'workflow_id', 'page_context', 'jurisdiction')
               if scope.get(name)}}


def _bound_experience_qualifiers(qualifiers, employer):
    result=dict(qualifiers)
    if result.get('experience_employer')=='destination':
        if not employer:raise ValueError('experience employer is unknown')
        result['experience_employer']=employer.strip().casefold()
    return result


def _learn_experience(store,row,human,key,profile_id,settings,aliases):
    from src.agents.experience_questions import interpret, quantity, convert, text_number
    from src.workflow.contracts import ExperienceFact, RevisionRef
    from src.workflow.passport import answer_revision_ref
    from src.workflow.passport_sections import _known_country
    captured = evidence_for(store,row['question_id']).get('field',{})
    field = observed_experience_field(captured,row)
    confirmed = datetime.fromisoformat(human['created_at'].replace('Z','+00:00'))
    meaning = interpret(row['question'],field,reference_date=confirmed.date())
    if not meaning.supported or meaning.canonical_key!=key or meaning.predicate is not None or meaning.display!='exact':
        return 'experience_qualification_required'
    context = workflow_context(store,row['workflow_id'])
    if not profile_id or not _known_country(context['country_code']):
        return 'scope_required'
    parsed = quantity(json.loads(human['value_json']),meaning.unit)
    if parsed is None or convert(parsed[0],parsed[1],meaning.unit) is None:
        return 'experience_quantity_required'
    value, unit = parsed
    if Decimal(str(float(value)))!=value:
        return 'experience_quantity_precision_required'
    for alias in aliases or []:
        alias_quantity = quantity(alias,meaning.unit)
        if alias_quantity is None or convert(alias_quantity[0],alias_quantity[1],unit)!=value:
            raise ValueError('experience alias cannot change the approved quantity/unit')
    semantics = semantic_scope(row['question'],key,captured.get('section') or '')
    semantics['experience'] = meaning.model_dump(mode='json')
    for name in ('subject','jurisdiction','time','purpose'):
        if name in settings and str(settings[name])!=semantics[name]:
            raise ValueError('experience scope does not match the observed question')
    employer = context['employer'] if meaning.employer_bound or settings.get('employer') else ''
    if (meaning.employer_bound and not employer) or ('employer' in settings and str(settings['employer']).strip().casefold()!=employer):
        return 'scope_required'
    scope = {**semantics,'employer':employer}
    for name,expected in (('profile_id',profile_id),('workflow_id',row['workflow_id']),('page_context',row.get('page_context',''))):
        if name in settings:
            if settings[name]!=expected:raise ValueError('experience decision pin does not match its source')
            scope[name]=expected
    expires = str(settings.get('expires_at') or '')
    if expires:
        try:
            if datetime.fromisoformat(expires.replace('Z','+00:00')).tzinfo is None or not live_expiry(expires):return 'expiry_required'
        except ValueError:return 'expiry_required'
    aliases = list(dict.fromkeys(aliases or []))
    fact_id = 'lf_'+digest([key,profile_id,context['country_code'],scope,human['answer_id'],sorted(aliases),expires])[:24]
    as_of = datetime.fromisoformat(meaning.as_of).replace(tzinfo=timezone.utc) if meaning.as_of else confirmed if meaning.temporal_basis=='current' else None
    reference = answer_revision_ref(store,human['answer_id'])
    fact = ExperienceFact(fact=RevisionRef(record_id=fact_id,revision=1),subject=meaning.subject,
        experience_type=meaning.experience_type,quantity=float(value),unit=unit,as_of=as_of,last_confirmed_at=confirmed,
        conditions=_learned_experience_conditions(scope, context['country_code'], profile_id),
        source_refs=[human['answer_id']],approved_answer_refs=[reference],status='approved',
        allowed_uses=['application'],future_reuse_approved=True)
    scope['experience_contract'] = fact.model_dump(mode='json')
    with store.transaction() as conn:
        # Independent source decisions may conflict; only genuine source
        # correction/supersession may replace their authority. Do not pick latest.
        from src.workflow.passport import _answer_ref_blockers
        if _answer_ref_blockers(conn,fact.approved_answer_refs):
            raise ValueError('source human decision changed before reuse was saved')
        conn.execute('INSERT OR REPLACE INTO answer_vault_scoped VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (fact_id,key,profile_id,context['country_code'],packed(scope),human['value_json'],packed(aliases),human['answer_id'],expires,POLICY_VERSION,1,human['created_at']))
    return 'saved'


def _temporal_match(fact, meaning):
    if meaning.measurement=='historical_note':return fact.experience_type=='unknown' and fact.as_of is None and fact.unit==meaning.unit
    if not fact.last_confirmed_at and not fact.as_of:return False
    stamp = fact.as_of or fact.last_confirmed_at
    if meaning.temporal_basis=='as_of':return stamp.date().isoformat()==meaning.as_of
    if meaning.temporal_basis=='current':return stamp.date()==datetime.now(timezone.utc).date()
    return True  # Exact saved scalar as confirmed; never increment with elapsed time.


def _fact_context(fact,meaning,profile_id,country,employer,workflow_id,page_context):
    conditions = fact.conditions
    allowed = {'country','purpose','profile_id','employer','workflow_id','page_context','jurisdiction','duration_basis','experience_qualifiers'}
    if set(conditions)-allowed or conditions.get('country')!=country or not country or conditions.get('purpose')!='application' or conditions.get('profile_id')!=profile_id:
        return False
    if conditions.get('workflow_id') and conditions['workflow_id']!=workflow_id:return False
    if conditions.get('page_context') and conditions['page_context']!=page_context:return False
    if conditions.get('employer') and conditions['employer']!=employer.strip().casefold():return False
    if meaning.employer_bound and (not employer or conditions.get('employer')!=employer.strip().casefold()):return False
    if conditions.get('jurisdiction','')!=meaning.jurisdiction:return False
    qualifiers=conditions.get('experience_qualifiers',{})
    try:expected_qualifiers=_bound_experience_qualifiers(meaning.qualifiers,employer)
    except ValueError:return False
    if expected_qualifiers.get('overlap')=='count_once' and conditions.get('duration_basis')=='calendar_months_union':
        expected_qualifiers={key:value for key,value in expected_qualifiers.items() if key!='overlap'}
    if meaning.predicate and expected_qualifiers.get('continuity')=='uninterrupted' and qualifiers.get('measure')=='longest_spell':
        expected_qualifiers={**expected_qualifiers,'measure':'longest_spell'}
    if not isinstance(qualifiers,dict) or qualifiers!=expected_qualifiers:return False
    if 'application' not in fact.allowed_uses:return False
    if not conditions.get('workflow_id') and not fact.future_reuse_approved:return False
    return _temporal_match(fact,meaning)


def qualified_experience_answer(store,key,question,*,country_code,profile_id,employer='',workflow_id='',page_context='',section='',field=None,purpose='application'):
    from src.agents.experience_questions import interpret, quantity, convert, fact_quantity, text_number,display_conversion,quantity_identity
    from src.workflow.contracts import ExperienceFact
    from src.workflow.passport import _answer_ref_blockers, current_experience
    from src.workflow.question_authority import AtomicStore
    from src.workflow.passport_sections import _known_country
    meaning = interpret(question,field or observed_experience_field({'section':section}))
    if purpose not in {'application','job_application'} or not meaning.supported or meaning.canonical_key!=key or not _known_country(country_code) or not profile_id:return None
    candidates = []
    ensure_learning_tables(store)
    with store._read() as conn:
        rows = conn.execute('SELECT f.*,a.value_json AS human_value,a.save_for_future,a.created_at AS human_created,q.question AS source_question,q.status AS question_status,q.canonical_key AS source_key '
                            'FROM answer_vault_scoped f JOIN human_application_answers a ON a.answer_id=f.source_answer_id '
                            'JOIN application_questions q ON q.question_id=a.question_id WHERE f.profile_id=? AND f.canonical_key=? AND f.active=1', (profile_id,key)).fetchall()
        for raw in rows:
            row = dict(raw)
            if row['policy_version']!=POLICY_VERSION or row['country_code']!=country_code or not row['save_for_future'] or row['question_status']!='resolved' or row['source_key']!=key or json.loads(row['value_json'])!=json.loads(row['human_value']):continue
            if row['expires_at'] and not live_expiry(row['expires_at']):continue
            try:
                scope = json.loads(row['scope_json'])
                fact = ExperienceFact.model_validate(scope.get('experience_contract'))
                identity_scope={name:value for name,value in scope.items() if name!='experience_contract'}
                expected_id='lf_'+digest([key,profile_id,country_code,identity_scope,row['source_answer_id'],sorted(json.loads(row['aliases_json'])),row['expires_at']])[:24]
                if row['fact_id'] != expected_id or fact.conditions != _learned_experience_conditions(identity_scope, country_code, profile_id):
                    continue
                source_evidence = conn.execute('SELECT evidence_json FROM question_learning_evidence WHERE question_id=(SELECT question_id FROM human_application_answers WHERE answer_id=?)', (row['source_answer_id'],)).fetchone()
                captured = json.loads(source_evidence[0]).get('field',{}) if source_evidence else {}
                confirmed = datetime.fromisoformat(row['human_created'].replace('Z','+00:00'))
                source = interpret(row['source_question'],observed_experience_field(captured),reference_date=confirmed.date())
                if _bound_experience_qualifiers(source.qualifiers,scope.get('employer',''))!=fact.conditions.get('experience_qualifiers',{}):continue
                parsed = quantity(json.loads(row['human_value']),source.unit)
                expected_as_of = datetime.fromisoformat(source.as_of).date() if source.as_of else confirmed.date() if source.temporal_basis=='current' else None
                if (not source.supported or source.predicate is not None or source.display!='exact' or source.subject!=fact.subject or source.experience_type!=fact.experience_type or parsed is None
                        or parsed[0]!=Decimal(str(fact.quantity)) or parsed[1]!=fact.unit
                        or fact.fact.record_id!=row['fact_id'] or fact.fact.revision!=1 or fact.status!='approved'
                        or not fact.future_reuse_approved or fact.source_refs!=[row['source_answer_id']]
                        or fact.last_confirmed_at!=confirmed
                        or (fact.as_of.date() if fact.as_of else None)!=expected_as_of
                        or len(fact.approved_answer_refs)!=1 or fact.approved_answer_refs[0].record_id!=row['source_answer_id']
                        or _answer_ref_blockers(conn,fact.approved_answer_refs)):
                    continue
                if fact.subject!=meaning.subject or fact.experience_type!=meaning.experience_type or not _fact_context(fact,meaning,profile_id,country_code,employer,workflow_id,page_context):continue
                converted = display_conversion(fact.quantity,fact.unit,meaning)
                if converted is None:
                    # Comparable durations can conflict even if one cannot
                    # be expressed exactly in the requested unit.
                    if {fact.unit, meaning.unit} == {'years', 'months'}:
                        return None
                    continue
                candidates.append({'quantity':converted,'fact_id':row['fact_id'],'aliases':[],
                    'quantity_identity':quantity_identity(fact.quantity,fact.unit),
                    'reference':{'store':'answer_vault_scoped','record_id':row['fact_id'],'revision':1,'source_answer_id':row['source_answer_id'],'source_hash':_experience_row_hash(row)},
                    'temporal_basis':(fact.as_of or fact.last_confirmed_at).isoformat()})
            except (ValueError,TypeError,KeyError):continue
        # Passport facts are reusable only through the current GCE-005 contract
        # and an existing owner/profile/source binding, never an actor string.
        owner = conn.execute('SELECT principal FROM passport_profile_owners WHERE profile_id=?',(profile_id,)).fetchone()
        if owner:
            owned_ids=set()
            for receipt in conn.execute('SELECT evidence_ids_json FROM passport_import_receipts WHERE imported_by=?',(owner[0],)):
                owned_ids.update(json.loads(receipt[0]))
            owned_ids.update(row[0] for row in conn.execute("SELECT evidence_id FROM passport_section_decisions WHERE profile_id=? AND evidence_id<>''",(profile_id,)))
            for raw in conn.execute('SELECT f.* FROM passport_fact_revisions f WHERE f.revision=(SELECT MAX(revision) FROM passport_fact_revisions n WHERE n.evidence_id=f.evidence_id)').fetchall():
                if raw['evidence_id'] not in owned_ids or raw['kind'] not in {'VERIFIED_FACT','USER_PROVIDED_FACT','EXTRACTED_UNVERIFIED_FACT'}:continue
                try:
                    fact = ExperienceFact.model_validate_json(raw['experience_json'])
                    if fact.subject.strip().casefold()!=meaning.subject or fact.experience_type!=meaning.experience_type or not _fact_context(fact,meaning,profile_id,country_code,employer,workflow_id,page_context):continue
                    live = current_experience(AtomicStore(store,conn),raw['evidence_id'],permitted_use='application',conditions=fact.conditions,future_reuse=not bool(fact.conditions.get('workflow_id')))
                    parsed = fact_quantity(live) if live else None
                    value = display_conversion(parsed[0],parsed[1],meaning) if parsed else None
                    if value is None:
                        if parsed and {parsed[1], meaning.unit} == {'years', 'months'}:
                            return None
                        continue
                    candidates.append({'quantity':value,'fact_id':raw['evidence_id'],'aliases':[],
                        'quantity_identity':quantity_identity(parsed[0],parsed[1]),
                        'reference':{'store':'passport_fact_revisions','record_id':raw['evidence_id'],'revision':fact.fact.revision,'source_answer_id':'','source_hash':digest([raw['source_fingerprint'],raw['experience_json'],raw['expires_at'],raw['kind']])},
                        'temporal_basis':(fact.as_of or fact.last_confirmed_at).isoformat()})
                except (ValueError,TypeError,KeyError):continue
    if not candidates or len({candidate['quantity_identity'] for candidate in candidates})!=1:return None
    candidates.sort(key=lambda candidate:(candidate['reference']['store'],candidate['reference']['record_id']))
    from src.workflow.contracts import AnswerFactReference
    references = sorted([AnswerFactReference.model_validate(candidate['reference']).model_dump(mode='json') for candidate in candidates],key=lambda ref:(ref['store'],ref['record_id']))
    return {'answer':text_number(candidates[0]['quantity']),'quantity':candidates[0]['quantity'],
            'fact_id':candidates[0]['fact_id'],'aliases':[], 'fact_references':references,
            'experience_meaning':meaning.model_dump(mode='json'),'temporal_basis':candidates[0]['temporal_basis']}


def _experience_row_hash(row):
    return digest({name:row[name] for name in ('scope_json','expires_at','source_answer_id','value_json','policy_version','aliases_json')})


def experience_reuse_provenance(store, answer_id):
    from src.workflow.contracts import AnswerFactReference
    with store._read() as conn:
        rows = conn.execute('SELECT * FROM answer_vault_scoped WHERE source_answer_id=? AND active=1 ORDER BY fact_id',(answer_id,)).fetchall()
        return [AnswerFactReference(store='answer_vault_scoped',record_id=row['fact_id'],revision=1,
                 source_answer_id=answer_id,source_hash=_experience_row_hash(row)).model_dump(mode='json')
                for row in rows if 'experience_contract' in json.loads(row['scope_json'])]


def experience_resolution_provenance(store, workflow_id):
    """Read metadata from the existing evidence table, never a second cache."""
    ensure_learning_tables(store)
    with store._read() as conn:
        rows = conn.execute('SELECT e.question_id,e.evidence_json,EXISTS(SELECT 1 FROM human_application_answers h WHERE h.question_id=q.question_id) AS current_human FROM question_learning_evidence e '
                            'JOIN application_questions q ON q.question_id=e.question_id WHERE q.workflow_id=?',(workflow_id,)).fetchall()
        return {row['question_id']:(dict(source_decision=True) if row['current_human'] else json.loads(row['evidence_json']).get('resolution_provenance',{})) for row in rows}


def experience_reference_blockers(store, workflow_id):
    from src.agents.experience_questions import EXPERIENCE_KEYS, format_experience_answer
    context = workflow_context(store,workflow_id)
    profile_id = workflow_profile_id(store,workflow_id)
    blockers=[]
    with store._read() as conn:
        rows = conn.execute('SELECT q.*,e.evidence_json FROM application_questions q '
                            'LEFT JOIN question_learning_evidence e ON e.question_id=q.question_id '
                            "WHERE q.workflow_id=? AND q.status NOT IN ('superseded') AND q.answer_source<>'user_response' "
                            'AND NOT EXISTS(SELECT 1 FROM human_application_answers h WHERE h.question_id=q.question_id)',(workflow_id,)).fetchall()
    for raw in rows:
        row = dict(raw)
        if row['canonical_key'] not in EXPERIENCE_KEYS:
            continue
        evidence = json.loads(row['evidence_json'] or '{}')
        recorded = evidence.get('resolution_provenance', {})
        if not recorded.get('fact_references'):
            if row['status'] == 'resolved':
                blockers.append('Qualified experience source is missing; re-prepare ' + row['question_id'])
            continue
        field=observed_experience_field(evidence.get('field',{}),row)
        fact=qualified_experience_answer(store,row['canonical_key'],row['question'],country_code=context['country_code'],profile_id=profile_id,
            employer=context['employer'],workflow_id=workflow_id,page_context=row.get('page_context',''),field=field)
        value=format_experience_answer(fact['quantity'],fact['experience_meaning'],field) if fact else None
        if fact is None or fact['fact_references']!=recorded['fact_references'] or json.loads(row['answer_value_json'] or 'null')!=value:
            blockers.append('Qualified experience source changed, expired, conflicted or was revoked; re-prepare '+row['question_id'])
    return blockers
