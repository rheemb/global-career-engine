"""Principal-bound editors over existing profile/evidence/Vault authority.

Ownership and exact-decision metadata do not duplicate the truth stores. Profile
versions and evidence are append-only; legacy ownerless profiles are not remotely
claimable. This module performs no semantic answer retrieval or browser action.
"""
from datetime import datetime, timedelta, timezone
import json
import re
import uuid

from src.etl.content_boundary import SourceRole, as_data, label_untrusted
from src.workflow.domain import (CandidateProfile, CandidateEvidence, EvidenceMetric,
                                 EvidenceVerificationStatus, utc_now)
from src.workflow.question_authority import digest, AtomicStore

SECTIONS = {
    'identity': ('full_name', 'headline', 'emails', 'phones', 'locations'),
    'employment': ('employment',), 'education': ('education',),
    'skills_projects_metrics': ('skills', 'certifications', 'projects'),
    'preferences': ('preferences',), 'stories': ('stories',),
    'eligibility': (), 'reusable_answers': (),
}
SENSITIVE = {'identity', 'eligibility', 'reusable_answers', 'preferences'}
ELIGIBILITY_KEYS = {'current_work_authorization', 'work_authorization_status', 'visa_expiration_date',
                    'sponsorship_type', 'current_sponsorship', 'future_sponsorship', 'post_opt_sponsorship'}


def _known_country(value):
    if not isinstance(value, str) or value == 'EU' or not re.fullmatch('[A-Z]{2}', value):
        return False
    from src.etl.vendor.jobspy.model import Country
    return any(str(country.value[1]).split(':')[-1].upper() == value for country in Country)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def _owned(conn, principal, profile_id):
    if not principal or not conn.execute('SELECT 1 FROM passport_profile_owners WHERE profile_id=? AND principal=?',
                                       (profile_id, principal)).fetchone():
        raise ValueError('profile not found')
    row = conn.execute('SELECT * FROM candidate_profiles WHERE profile_id=? ORDER BY profile_version DESC LIMIT 1', (profile_id,)).fetchone()
    if row is None:
        raise ValueError('profile not found')
    return CandidateProfile.model_validate_json(row['payload_json'])


def _persist(conn, profile):
    conn.execute('INSERT INTO candidate_profiles VALUES (?,?,?,?,?,?)',
                 (profile.profile_id, profile.profile_version, profile.evidence_version,
                  profile.full_name, profile.model_dump_json(), utc_now()))


def create_profile(store, *, principal, operation_key, typed_token):
    from src.workflow.answer_learning import ensure_learning_tables
    ensure_learning_tables(store)
    if typed_token != 'CREATE' or not principal or not isinstance(operation_key, str) or not 1 <= len(operation_key) <= 100:
        raise ValueError('explicit CREATE and bounded operation key required')
    with store.transaction() as conn:
        prior = conn.execute('SELECT profile_id FROM passport_profile_owners WHERE principal=? AND operation_key=?',
                             (principal, operation_key)).fetchone()
        if prior:
            return _owned(conn, principal, prior['profile_id'])
        profile = CandidateProfile(profile_id='passport-profile-'+uuid.uuid4().hex)
        _persist(conn, profile)
        conn.execute('INSERT INTO passport_profile_owners VALUES (?,?,?,?)',
                     (profile.profile_id, principal, operation_key, utc_now()))
        return profile


def provision_profile_owner(store, *, principal, profile_id, expected_version):
    """Trusted deployment provisioning only; deliberately no HTTP claim route.

    Legacy ownership cannot be inferred from a supplied profile ID, a document
    or a workflow. A real deployment must supply its verified identity mapping.
    """
    from src.workflow.answer_learning import ensure_learning_tables
    ensure_learning_tables(store)
    if not principal or type(expected_version) is not int:
        raise ValueError('verified provisioning principal required')
    with store.transaction() as conn:
        row = conn.execute('SELECT MAX(profile_version) FROM candidate_profiles WHERE profile_id=?', (profile_id,)).fetchone()
        if row[0] != expected_version:
            raise ValueError('profile changed or unavailable')
        existing = conn.execute('SELECT principal FROM passport_profile_owners WHERE profile_id=?', (profile_id,)).fetchone()
        if existing and existing[0] != principal:
            raise ValueError('profile already belongs to another principal')
        conn.execute('INSERT OR IGNORE INTO passport_profile_owners VALUES (?,?,?,?)',
                     (profile_id, principal, 'provision:'+profile_id, utc_now()))


def _editable(data):
    result = json.loads(_json(data))
    for key in ('employment', 'education'):
        for item in result.get(key, []):
            item.pop('provenance', None)
    return result


def _section_data(conn, profile, section, evidence_id=''):
    data = profile.model_dump(mode='json')
    result = {key: data[key] for key in SECTIONS[section]}
    if section == 'skills_projects_metrics':
        evidence = conn.execute('SELECT payload_json FROM candidate_evidence WHERE evidence_id=?', (evidence_id,)).fetchone()
        result['metrics'] = CandidateEvidence.model_validate_json(evidence[0]).model_dump(mode='json')['metrics'] if evidence else []
    if section in {'eligibility', 'reusable_answers'}:
        rows = conn.execute("SELECT v.* FROM answer_vault v WHERE profile_id=? AND NOT EXISTS "
                            "(SELECT 1 FROM answer_vault_scoped s WHERE s.profile_id=v.profile_id AND s.canonical_key=v.canonical_key AND s.country_code=v.country_code AND s.active=1) "
                            "ORDER BY canonical_key,country_code", (profile.profile_id,)).fetchall()
        result['answers'] = [{key: row[key] for key in ('canonical_key', 'country_code', 'answer')}
                             for row in rows if bool(row['user_approved']) and
                             ((row['canonical_key'] in ELIGIBILITY_KEYS) == (section == 'eligibility'))]
    return result


def _normalise(profile, section, values, evidence_ids):
    if section not in SECTIONS or not isinstance(values, dict):
        raise ValueError('known section and object values required')
    allowed = set(SECTIONS[section]) | ({'metrics'} if section == 'skills_projects_metrics' else set()) | ({'answers'} if not SECTIONS[section] else set())
    if set(values) != allowed:
        raise ValueError('supply exactly the section fields; authority metadata is not editable')
    updated = profile.model_dump(mode='json')
    for key in SECTIONS[section]:
        updated[key] = values[key]
    # Provenance is minted by confirmation, never accepted from document/model/UI.
    for key in ('employment', 'education', 'projects', 'stories'):
        if key not in values:
            continue
        if not isinstance(updated[key], list) or len(updated[key]) > 100:
            raise ValueError('bounded record list required')
        old_ids = {item.get('record_id') for item in profile.model_dump(mode='json')[key]}
        seen = set()
        for item in updated[key]:
            if not isinstance(item, dict) or 'provenance' in item:
                raise ValueError('record provenance is server-owned')
            identifier = item.get('record_id')
            if identifier and identifier not in old_ids:
                raise ValueError('existing record ID does not belong to this profile')
            item['record_id'] = identifier or key+'-'+uuid.uuid4().hex
            if item['record_id'] in seen:
                raise ValueError('duplicate record ID')
            seen.add(item['record_id'])
            if 'evidence_ids' in item and not set(item['evidence_ids']) <= set(evidence_ids):
                raise ValueError('record references unowned evidence')
    parsed = CandidateProfile.model_validate(updated)
    result = {key: parsed.model_dump(mode='json')[key] for key in SECTIONS[section]}
    # Strip the empty provenance defaults from edit proposals.
    for key in ('employment', 'education'):
        for item in result.get(key, []):
            item.pop('provenance', None)
    if section == 'skills_projects_metrics':
        result['metrics'] = [EvidenceMetric.model_validate(item).model_dump(mode='json') for item in values['metrics']]
    if not SECTIONS[section]:
        from src.agents.answer_resolver import reusable_answer_policy, CANONICAL_CATEGORIES, DEMOGRAPHIC_KEYS
        answers = values.get('answers')
        if not isinstance(answers, list) or len(answers) > 100:
            raise ValueError('bounded answers required')
        seen = set()
        for item in answers:
            if not isinstance(item, dict) or set(item) != {'canonical_key', 'country_code', 'answer'}:
                raise ValueError('answer key, exact country and textual value required')
            key = item['canonical_key']
            if key not in CANONICAL_CATEGORIES or key in DEMOGRAPHIC_KEYS or not reusable_answer_policy(key)['allow_save'] or CANONICAL_CATEGORIES[key][0] == 'consent':
                raise ValueError('this answer requires its source application decision surface')
            if (key in ELIGIBILITY_KEYS) != (section == 'eligibility'):
                raise ValueError('answer belongs to the other section')
            if not isinstance(item['answer'], str) or not item['answer'].strip() or not _known_country(item['country_code']):
                raise ValueError('concrete answer and known exact country required')
            identity = (key, item['country_code'])
            if identity in seen:
                raise ValueError('duplicate answer identity')
            seen.add(identity)
        result['answers'] = sorted(answers,key=lambda item:(item['canonical_key'],item['country_code']))
    return result


def _heads(conn, profile_id):
    heads = {}
    for row in conn.execute("SELECT * FROM passport_section_decisions WHERE profile_id=? AND status IN ('confirmed','revoked') ORDER BY result_version DESC", (profile_id,)):
        if row['section'] in SECTIONS:
            heads.setdefault(row['section'], dict(row))
    return heads


def _historical_values(conn, evidence_id):
    row = conn.execute('SELECT payload_json FROM candidate_evidence WHERE evidence_id=?', (evidence_id,)).fetchone()
    return json.loads(CandidateEvidence.model_validate_json(row[0]).source_quote) if row else {}


def _scoped_section_rows(conn, profile_id, section):
    return [dict(row) for row in conn.execute('SELECT * FROM answer_vault_scoped WHERE profile_id=? AND active=1 ORDER BY fact_id', (profile_id,))
            if (row['canonical_key'] in ELIGIBILITY_KEYS) == (section == 'eligibility')]


def _refuse_source_answer_overlap(conn, profile_id, section, answers):
    active = {(row['canonical_key'], row['country_code'])
              for row in _scoped_section_rows(conn, profile_id, section)}
    if any((answer['canonical_key'], answer['country_code']) in active for answer in answers):
        raise ValueError('source-bound answer requires its exact source-correction preview')


def browse(store, *, principal, profile_id=None):
    from src.workflow.answer_learning import ensure_learning_tables
    ensure_learning_tables(store)
    with store._read() as conn:
        identifiers = [row[0] for row in conn.execute('SELECT profile_id FROM passport_profile_owners WHERE principal=? ORDER BY created_at', (principal,))]
        if profile_id is None:
            return {'profiles': [{'profile_id': identifier, 'version': _owned(conn, principal, identifier).profile_version} for identifier in identifiers]}
        profile = _owned(conn, principal, profile_id)
        heads = _heads(conn, profile_id)
        sections = []
        for section in SECTIONS:
            head = heads.get(section)
            proposal = json.loads(head['proposal_json']) if head else {}
            values = _section_data(conn, profile, section, head['evidence_id'] if head else '')
            details = {item['record_id']:item.get('provenance', {}) for key in ('employment','education') for item in values.get(key, [])}
            if section in {'eligibility','reusable_answers'}:
                details = [{'canonical_key':row['canonical_key'], 'country_code':row['country_code'],
                            'source':row['source'], 'source_note':row['source_note'],
                            'user_approved':bool(row['user_approved']), 'safe_for_auto_use':bool(row['safe_for_auto_use']),
                            'updated_at':row['updated_at']}
                           for row in conn.execute('SELECT * FROM answer_vault WHERE profile_id=?', (profile_id,))
                           if (row['canonical_key'] in ELIGIBILITY_KEYS) == (section == 'eligibility')]
            status = head['status'] if head else 'unknown'
            source = conn.execute('SELECT * FROM candidate_evidence WHERE evidence_id=?', (head['evidence_id'],)).fetchone() if head else None
            if status == 'confirmed' and digest(_editable(values)) != digest(proposal['values']):
                status = 'unverified_change'
            sections.append({'section': section, 'sensitive': section in SENSITIVE,
                             'values': values, 'edit_values': _editable(values),
                             'source_details': details,
                             'status': status,
                             'kind': 'USER_PREFERENCE' if section == 'preferences' else 'USER_PROVIDED_FACT',
                             'source': head['evidence_id'] if head else None,
                             'source_verification': source['verification_status'] if source else 'UNKNOWN',
                             'source_hash': source['source_hash'] if source else '',
                             'recorded_by': head['principal'] if head else None,
                             'source_refs': proposal.get('source_refs', []),
                             'scope': proposal.get('scope', {}), 'allowed_uses': proposal.get('allowed_uses', []),
                             'future_reuse_approved': proposal.get('future_reuse_approved', False),
                             'confirmed_at': head['confirmed_at'] if head else None,
                             'history': [{'version': row['result_version'], 'status': row['status'], 'source': row['evidence_id'],
                                          'confirmed_at': row['confirmed_at'], 'decision_id': row['decision_id'],
                                          'values': _historical_values(conn, row['evidence_id'])}
                                         for row in conn.execute("SELECT * FROM passport_section_decisions WHERE profile_id=? AND section=? AND status IN ('confirmed','revoked') ORDER BY result_version", (profile_id, section))]})
        from src.workflow import vault_control
        from src.agents.answer_resolver import CANONICAL_CATEGORIES, DEMOGRAPHIC_KEYS, reusable_answer_policy
        return {'profile_id': profile_id, 'version': profile.profile_version, 'sections': sections,
                'answer_keys': [key for key in CANONICAL_CATEGORIES if key not in DEMOGRAPHIC_KEYS and reusable_answer_policy(key)['allow_save'] and CANONICAL_CATEGORIES[key][0] != 'consent'],
                'eligibility_keys': sorted(ELIGIBILITY_KEYS),
                'scoped_answers': [row for row in vault_control.browse(AtomicStore(store, conn),profile_id=profile_id)['rows'] if row.get('fact_id') and row['profile_id'] == profile_id],
                'legacy_ownerless_profiles': 'unavailable: no remotely claimable ownership binding'}


def propose(store, *, principal, profile_id, section, expected_version, values, scope,
            allowed_uses, future_reuse_approved, source_refs, action='change',
            trusted_workday_import=False):
    if section not in SECTIONS or type(expected_version) is not int or action not in {'change', 'revoke'}:
        raise ValueError('known section, version and action required')
    if (type(future_reuse_approved) is not bool or not isinstance(allowed_uses, list)
            or any(not isinstance(value, str) for value in allowed_uses)
            or len(set(allowed_uses)) != len(allowed_uses) or not set(allowed_uses) <= {'resume', 'application'}):
        raise ValueError('explicit distinct uses and future-reuse decision required')
    if (not isinstance(scope, dict) or len(_json(scope)) > 4096 or not isinstance(source_refs, list)
            or len(source_refs) > 32 or any(not isinstance(value,str) or not value for value in source_refs)):
        raise ValueError('bounded scope and source IDs required')
    if not trusted_workday_import and {'workday_answers', 'workday_source_fallback'} & scope.keys():
        raise ValueError('Workday owner-import provenance is server-owned')
    if allowed_uses and (not _known_country(scope.get('country')) or not isinstance(scope.get('purpose'), str) or not scope['purpose'].strip()):
        raise ValueError('use scope requires known exact country and purpose')
    text = as_data(label_untrusted(SourceRole.CANDIDATE_DOCUMENT, _json(values)))
    values = json.loads(text)
    with store.transaction() as conn:
        profile = _owned(conn, principal, profile_id)
        if profile.profile_version != expected_version:
            raise ValueError('profile changed; review current version')
        from src.workflow.passport import import_principals

        owned_ids = set()
        for row in conn.execute('SELECT evidence_ids_json FROM passport_import_receipts WHERE imported_by=?', (principal,)):
            owned_ids.update(identifier for identifier in json.loads(row[0])
                             if import_principals(conn, identifier) == {principal})
        owned_ids.update(row[0] for row in conn.execute("SELECT evidence_id FROM passport_section_decisions WHERE profile_id=? AND evidence_id<>''", (profile_id,)))
        for key in ('employment', 'projects', 'stories'):
            for item in getattr(profile, key):
                owned_ids.update(getattr(item, 'evidence_ids', []))
        if not set(source_refs) <= owned_ids:
            raise ValueError('source does not belong to reviewer')
        if action == 'change':
            values = _normalise(profile, section, values, owned_ids)
            if section in {'eligibility', 'reusable_answers'}:
                _refuse_source_answer_overlap(conn, profile_id, section, values['answers'])
            source_refs = sorted(set(source_refs) | {identifier for key in ('employment','projects','stories')
                                                    for item in values.get(key, []) for identifier in item.get('evidence_ids', [])})
            if allowed_uses and any(item['country_code'] != scope['country'] for item in values.get('answers', [])):
                raise ValueError('answer country must match the exact decision scope')
        else:
            values = {}
            allowed_uses, future_reuse_approved, scope = [], False, {}
        proposal = {'values': values, 'scope': scope, 'allowed_uses': allowed_uses,
                    'future_reuse_approved': future_reuse_approved, 'source_refs': source_refs, 'action': action}
        head = _heads(conn,profile_id).get(section)
        proposal['before_values'] = _editable(_section_data(conn,profile,section,head['evidence_id'] if head else ''))
        proposal['section_base_digest'] = digest(proposal['before_values'])
        scoped_rows = _scoped_section_rows(conn,profile_id,section) if action == 'revoke' and section in {'eligibility','reusable_answers'} else []
        proposal['source_facts_to_revoke'] = scoped_rows
        proposal['source_fingerprints'] = {}
        for identifier in source_refs:
            source = conn.execute('SELECT * FROM candidate_evidence WHERE evidence_id=?', (identifier,)).fetchone()
            if source is None:
                raise ValueError('source evidence unavailable')
            proposal['source_fingerprints'][identifier] = digest(dict(source))
        identifier = 'section-'+uuid.uuid4().hex
        binding = digest({'id': identifier, 'principal': principal, 'profile': profile_id,
                          'base': profile.model_dump(mode='json'), 'section': section, 'proposal': proposal})
        expires = (datetime.now(timezone.utc)+timedelta(minutes=15)).isoformat()
        conn.execute('INSERT INTO passport_section_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (identifier, profile_id, principal, section, expected_version, digest(profile.model_dump(mode='json')),
                      _json(proposal), binding, 'pending', utc_now(), expires, None, None, ''))
        return {'decision_id': identifier, 'decision_hash': binding, 'profile_id': profile_id,
                'section': section, 'version': expected_version, 'proposal': proposal,
                'typed_token': ('REVOKE' if action == 'revoke' else 'CONFIRM')+' '+str(expected_version)}


def confirm(store, *, principal, decision_id, decision_hash, typed_token):
    from src.agents.answer_vault import VaultAnswer, save_vault_answers
    with store.transaction() as conn:
        row = conn.execute('SELECT * FROM passport_section_decisions WHERE decision_id=? AND principal=?', (decision_id, principal)).fetchone()
        if not row or row['decision_hash'] != decision_hash:
            raise ValueError('decision not found')
        proposal = json.loads(row['proposal_json'])
        token = ('REVOKE' if proposal['action'] == 'revoke' else 'CONFIRM')+' '+str(row['base_version'])
        if typed_token != token:
            raise ValueError('type the exact confirmation token')
        if row['status'] != 'pending':
            return {'profile_id': row['profile_id'], 'version': row['result_version'], 'duplicate': True}
        profile = _owned(conn, principal, row['profile_id'])
        if datetime.fromisoformat(row['expires_at']) <= datetime.now(timezone.utc) or row['base_digest'] != digest(profile.model_dump(mode='json')):
            raise ValueError('decision expired or profile changed; review again')
        rebound = digest({'id': decision_id, 'principal': principal, 'profile': profile.profile_id,
                          'base': profile.model_dump(mode='json'), 'section': row['section'], 'proposal': proposal})
        if rebound != decision_hash:
            raise ValueError('decision content changed; review again')
        for identifier, fingerprint in proposal.get('source_fingerprints', {}).items():
            current = conn.execute('SELECT * FROM candidate_evidence WHERE evidence_id=?', (identifier,)).fetchone()
            if current is None or digest(dict(current)) != fingerprint:
                raise ValueError('source evidence changed; review again')
        section = row['section']
        if section.startswith('scoped_answer:'):
            from src.workflow import vault_control
            atomic = AtomicStore(store, conn)
            selected = next((item for item in vault_control.browse(atomic,profile_id=profile.profile_id)['rows'] if item['identity'] == proposal['identity'] and item['profile_id'] == profile.profile_id), None)
            if selected is None:
                raise ValueError('answer not found')
            code, outcome = vault_control.edit(atomic, {'identity': proposal['identity'],
                'row_revision': proposal['row_revision'], 'value': proposal['value'], 'approve_reuse': True}, actor_id=principal, profile_id=profile.profile_id)
            if code != 200:
                raise ValueError(outcome['error'])
            updated = profile.model_copy(update={'profile_version': profile.profile_version+1, 'updated_at': utc_now()})
            _persist(conn, updated)
            conn.execute("UPDATE passport_section_decisions SET status='confirmed',confirmed_at=?,result_version=? WHERE decision_id=?", (utc_now(), updated.profile_version, decision_id))
            _invalidate_dependents(conn, profile.profile_id)
            return {'profile_id': profile.profile_id, 'version': updated.profile_version, 'source_workflow_corrected': True, 'portal_verified': False}
        head = _heads(conn,profile.profile_id).get(section)
        current_section = _editable(_section_data(conn,profile,section,head['evidence_id'] if head else ''))
        if digest(current_section) != proposal['section_base_digest']:
            raise ValueError('section source store changed; review current values')
        if section in {'eligibility', 'reusable_answers'}:
            if proposal['action'] == 'revoke':
                if digest(_scoped_section_rows(conn, profile.profile_id, section)) != digest(proposal['source_facts_to_revoke']):
                    raise ValueError('source answers changed after revocation preview; review again')
            else:
                _refuse_source_answer_overlap(conn, profile.profile_id, section, proposal['values']['answers'])
        # Detach from the stored proposal: provenance snapshots below must not
        # mutate the values they describe, or nested records grow recursively.
        values = json.loads(_json(proposal['values']))
        revoked = proposal['action'] == 'revoke'
        evidence_id = ''
        updated = profile.model_dump(mode='json')
        if revoked:
            defaults = CandidateProfile(profile_id=profile.profile_id).model_dump(mode='json')
            values = {key: defaults[key] for key in SECTIONS[section]}
        else:
            evidence_id = 'passport-section-evidence-'+uuid.uuid4().hex
            supports_claims = section not in {'preferences', 'eligibility', 'reusable_answers'}
            evidence = CandidateEvidence(evidence_id=evidence_id, source_document='reviewer-attestation',
                source_quote=_json(values), source_span=section, source_hash=digest(values), fact_type=section,
                verification_status=EvidenceVerificationStatus.VERIFIED if supports_claims else EvidenceVerificationStatus.UNVERIFIED,
                approved_by=principal if supports_claims else '',
                metrics=[EvidenceMetric.model_validate(item) for item in values.get('metrics', [])],
                approved_skills=values.get('skills', []))
            conn.execute('INSERT INTO candidate_evidence VALUES (?,?,?,?,?,?,?,?)',
                         (evidence.evidence_id, evidence.source_document, evidence.source_hash, evidence.verification_status.value, '', evidence.approved_by,
                          evidence.model_dump_json(), utc_now()))
        for key in SECTIONS[section]:
            updated[key] = json.loads(_json(values[key]))
        if evidence_id:
            snapshot = {'source_ref': evidence_id, 'source_digest': digest(values),
                        'source_quote': _json(values),
                        'user_approved': 'application' in proposal['allowed_uses']}
            for key in ('employment', 'education'):
                if key in values:
                    for entry in updated[key]:
                        entry['provenance'] = {field: dict(snapshot) for field in entry
                                               if field not in {'record_id', 'provenance', 'evidence_ids'}}
        if section in {'eligibility', 'reusable_answers'}:
            existing = conn.execute('SELECT * FROM answer_vault WHERE profile_id=?', (profile.profile_id,)).fetchall()
            for old in existing:
                if (old['canonical_key'] in ELIGIBILITY_KEYS) == (section == 'eligibility'):
                    scoped = conn.execute('SELECT 1 FROM answer_vault_scoped WHERE profile_id=? AND canonical_key=? AND country_code=? AND active=1',
                                          (profile.profile_id,old['canonical_key'],old['country_code'])).fetchone()
                    if scoped and not revoked:
                        continue
                    conn.execute('INSERT INTO answer_vault_edit_history VALUES (?,?,?,?,?,?)',
                                 ('vaultedit_'+uuid.uuid4().hex, _json({key:old[key] for key in ('canonical_key','profile_id','country_code')}),
                                  _json(dict(old)), digest({'section_decision':decision_id}), principal, utc_now()))
                    conn.execute('UPDATE answer_vault SET user_approved=0,safe_for_auto_use=0,updated_at=? WHERE canonical_key=? AND profile_id=? AND country_code=?',
                                 (utc_now(), old['canonical_key'], profile.profile_id, old['country_code']))
            for old in conn.execute('SELECT * FROM answer_vault_scoped WHERE profile_id=? AND active=1', (profile.profile_id,)).fetchall():
                if revoked and (old['canonical_key'] in ELIGIBILITY_KEYS) == (section == 'eligibility'):
                    conn.execute('INSERT INTO answer_vault_edit_history VALUES (?,?,?,?,?,?)',
                                 ('vaultedit_'+uuid.uuid4().hex, _json({'fact_id': old['fact_id']}),
                                  _json(dict(old)), digest({'revoked_by_section': decision_id}), principal, utc_now()))
                    conn.execute('UPDATE answer_vault_scoped SET active=0 WHERE fact_id=?', (old['fact_id'],))
            if not revoked:
                save_vault_answers(AtomicStore(store, conn), [VaultAnswer(**item, profile_id=profile.profile_id,
                    source='user_response', source_note='passport decision '+decision_id, user_approved=True,
                    safe_for_auto_use=False) for item in values['answers']])
        updated.update(profile_version=profile.profile_version+1, updated_at=utc_now())
        _persist(conn, CandidateProfile.model_validate(updated))
        conn.execute('UPDATE passport_section_decisions SET status=?,confirmed_at=?,result_version=?,evidence_id=? WHERE decision_id=?',
                     ('revoked' if revoked else 'confirmed', utc_now(), updated['profile_version'], evidence_id, decision_id))
        _invalidate_dependents(conn, profile.profile_id)
        return {'profile_id': profile.profile_id, 'version': updated['profile_version'], 'status': 'revoked' if revoked else 'confirmed',
                'portal_verified': False, 'automatic_answer_reuse_enabled': False}


def propose_answer_correction(store, *, principal, profile_id, expected_version, identity, row_revision, value):
    from src.workflow import vault_control
    as_data(label_untrusted(SourceRole.QUESTION, _json(value)))
    with store.transaction() as conn:
        profile = _owned(conn, principal, profile_id)
        if type(expected_version) is not int or profile.profile_version != expected_version:
            raise ValueError('profile changed; review again')
        selected = next((item for item in vault_control.browse(AtomicStore(store,conn),profile_id=profile_id)['rows']
                         if item['identity'] == identity and item['profile_id'] == profile_id and item.get('fact_id')), None)
        if selected is None or selected['row_revision'] != row_revision:
            raise ValueError('answer not found or changed')
        proposal = {'identity': identity, 'row_revision': row_revision, 'value': value, 'scope': selected['scope'], 'action': 'correct_answer'}
        identifier = 'section-'+uuid.uuid4().hex
        section = 'scoped_answer:'+selected['fact_id']
        binding = digest({'id': identifier, 'principal': principal, 'profile': profile_id,
                          'base': profile.model_dump(mode='json'), 'section': section, 'proposal': proposal})
        conn.execute('INSERT INTO passport_section_decisions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (identifier, profile_id, principal, section, expected_version, digest(profile.model_dump(mode='json')),
                      _json(proposal), binding, 'pending', utc_now(), (datetime.now(timezone.utc)+timedelta(minutes=15)).isoformat(), None, None, ''))
        return {'decision_id': identifier, 'decision_hash': binding, 'version': expected_version,
                'proposal': proposal, 'typed_token': 'CONFIRM '+str(expected_version)}


def _invalidate_dependents(conn, profile_id):
    linked = {row[0] for row in conn.execute('SELECT workflow_id FROM workflow_answer_profiles WHERE profile_id=?', (profile_id,))}
    for row in conn.execute('SELECT workflow_id,state_json FROM workflow_runs'):
        state = json.loads(row['state_json']).get('workflow') or {}
        if state.get('selected_profile_id') != profile_id and row['workflow_id'] not in linked:
            continue
        conn.execute("UPDATE approvals SET status='SUPERSEDED',updated_at=? WHERE workflow_id=? AND status IN ('PENDING','HELD','APPROVED')", (utc_now(), row['workflow_id']))
        conn.execute("UPDATE execution_grants SET revoked_at=?,revoked_reason='Passport profile changed' WHERE workflow_id=? AND used_at='' AND revoked_at=''", (utc_now(), row['workflow_id']))


def _canonical_id(conn, workflow):
    """Resolve existing profile/workflow IDs, never content or semantic similarity."""
    candidates = {getattr(workflow, 'selected_profile_id', '')}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='workflow_answer_profiles'").fetchone():
        row = conn.execute('SELECT profile_id FROM workflow_answer_profiles WHERE workflow_id=?', (getattr(workflow,'workflow_id',''),)).fetchone()
        if row:
            candidates.add(row[0])
    owned = [identifier for identifier in candidates if identifier and conn.execute('SELECT 1 FROM passport_profile_owners WHERE profile_id=?', (identifier,)).fetchone()]
    if len(owned) > 1:
        raise ValueError('conflicting principal-bound profile references; review binding')
    return owned[0] if owned else None


def profile_blockers(store, workflow):
    with store._read() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='passport_profile_owners'").fetchone():
            return []
        try:
            identifier = _canonical_id(conn, workflow)
        except ValueError as exc:
            return [str(exc)]
        if not identifier:
            return []
        latest = conn.execute('SELECT MAX(profile_version) FROM candidate_profiles WHERE profile_id=?', (identifier,)).fetchone()[0]
        return ['Passport profile revision changed; prepare and review again.'] if latest != workflow.candidate_profile_version else []


def _within_workflow_scope(proposal, workflow_id):
    pinned = proposal['scope'].get('workflow_id')
    if pinned:
        return pinned == workflow_id
    return proposal['future_reuse_approved']


def evidence_blockers(store, evidence_ids, *, permitted_use, country=None, workflow_id=None):
    blockers = []
    with store._read() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='passport_section_decisions'").fetchone():
            return []
        bound_profile = None
        checked_binding = False
        for identifier in set(evidence_ids):
            row = conn.execute('SELECT * FROM passport_section_decisions WHERE evidence_id=?', (identifier,)).fetchone()
            if not row:
                continue
            if not checked_binding:
                checked_binding = True
                workflow = (AtomicStore(store, conn).load_graph_state(workflow_id) or {}).get('workflow') if workflow_id else None
                if workflow is not None:
                    try:
                        bound_profile = _canonical_id(conn, workflow)
                    except ValueError:
                        pass  # Conflicting bindings cannot authorize section evidence.
            head = _heads(conn, row['profile_id']).get(row['section'])
            proposal = json.loads(row['proposal_json'])
            evidence = conn.execute('SELECT payload_json FROM candidate_evidence WHERE evidence_id=?', (identifier,)).fetchone()
            item = CandidateEvidence.model_validate_json(evidence[0]) if evidence else None
            if (bound_profile != row['profile_id']
                    or not head or head['decision_id'] != row['decision_id'] or head['status'] != 'confirmed'
                    or permitted_use not in proposal['allowed_uses'] or item is None
                    or not _known_country(country) or proposal['scope'].get('country') != country
                    or proposal['scope'].get('purpose') not in {'application', 'resume'}
                    or not _within_workflow_scope(proposal, workflow_id)
                    or item.verification_status is not EvidenceVerificationStatus.VERIFIED
                    or item.approved_by != row['principal'] or item.source_hash != digest(proposal['values'])):
                blockers.append('Passport section evidence changed, revoked or not permitted: '+identifier)
    return blockers


def profile_for_workflow(store, workflow, *, permitted_use='application', workday_target_url=''):
    """Direct selected-ID projection, not semantic retrieval or cross-job reuse."""
    with store._read() as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='passport_profile_owners'").fetchone():
            return None
        identifier = _canonical_id(conn, workflow)
        if not identifier:
            return None  # Existing legacy path is unchanged, never claimed.
        owner = conn.execute('SELECT principal FROM passport_profile_owners WHERE profile_id=?', (identifier,)).fetchone()
        current = _owned(conn, owner[0], identifier)
        empty = CandidateProfile(profile_id=identifier, profile_version=current.profile_version, allow_operator_defaults=False)
        if getattr(workflow, 'candidate_profile_version', 0) != current.profile_version:
            return empty  # No fallback to extracted/default facts after correction.
        result = empty.model_dump(mode='json')
        country = getattr(workflow, 'destination_country_code', '')
        payload = current.model_dump(mode='json')
        from src.workflow.workday_duplicate import workday_posting_identity
        workday_application = permitted_use == 'application' and bool(workday_posting_identity(workday_target_url))
        for section, head in _heads(conn, identifier).items():
            proposal = json.loads(head['proposal_json'])
            if (head['status'] == 'confirmed' and permitted_use in proposal['allowed_uses']
                    and country and proposal['scope'].get('country') == country
                    and proposal['scope'].get('purpose') == 'application'
                    and _within_workflow_scope(proposal, getattr(workflow, 'workflow_id', ''))
                    and digest(_editable(_section_data(conn,current,section,head['evidence_id']))) == digest(proposal['values'])):
                for key in SECTIONS[section]:
                    result[key] = payload[key]
                scope = proposal['scope']
                if (workday_application and section in {'eligibility', 'reusable_answers'}
                        and scope.get('owner_facts') is True and scope.get('workday_answers') is True):
                    from src.workflow.passport_owner_facts import WORKDAY_OWNER_ANSWER_KEYS
                    result['approved_application_answers']['workday_owner_target'] = workday_target_url
                    result['approved_application_answers'].update({
                        row['canonical_key']: row['answer']
                        for row in proposal['values']['answers']
                        if row['canonical_key'] in WORKDAY_OWNER_ANSWER_KEYS
                    })
                    if section == 'reusable_answers' and scope.get('workday_source_fallback') is True:
                        result['approved_application_answers']['workday_source_fallback'] = (
                            result['approved_application_answers'].get('how_heard', ''))
        return CandidateProfile.model_validate(result)
