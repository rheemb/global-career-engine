"""Durable opportunity associations in the shared WorkflowStore transaction."""
from __future__ import annotations

import json
import uuid

from src.db.store.base import utc_now
from src.etl.intake import canonicalize_url
from src.etl.opportunity_identity import RequisitionIdentity


def _new(conn, identity: RequisitionIdentity | None = None) -> str:
    opportunity_id = 'opp_' + uuid.uuid4().hex
    identity_key = (identity.employer_id, identity.issuer, identity.requisition_id) if identity else ('', '', '')
    conn.execute('INSERT INTO opportunities VALUES (?,?,?,?,?)', (opportunity_id, *identity_key, utc_now()))
    return opportunity_id


def _identity(row) -> tuple[str, str, str] | None:
    return (row['employer_id'], row['issuer'], row['requisition_id']) if row['employer_id'] else None


def _decision(conn, kind, first, second, *, actor, reason, evidence=(), reverses=None):
    decision_id = 'opd_' + uuid.uuid4().hex
    conn.execute('INSERT INTO opportunity_decisions VALUES (?,?,?,?,?,?,?,?,?)',
        (decision_id, kind, first, second, actor, reason, json.dumps(list(evidence)), reverses, utc_now()))
    return decision_id


def _active_decisions(conn, kind):
    return conn.execute('''
        SELECT d.* FROM opportunity_decisions d
        WHERE d.kind=? AND NOT EXISTS (SELECT 1 FROM opportunity_decisions r WHERE r.reverses_id=d.decision_id)
        ORDER BY d.rowid
    ''', (kind,)).fetchall()


def _source_keys(observation):
    normalized = canonicalize_url(observation.source_url) or observation.source_url
    keys = [('source_url', normalized)]
    if observation.provider_id:
        keys.append(('provider_id', observation.provider, observation.provider_id))
    return tuple(json.dumps(key, separators=(',', ':')) for key in keys)


def _conflicting_provider_id(conn, opportunity_id, observation):
    if not observation.provider_id:
        return False
    rows = conn.execute('SELECT source_key FROM opportunity_sources WHERE opportunity_id=?', (opportunity_id,))
    prefix = ['provider_id', observation.provider]
    known = {key[2] for key in (json.loads(row['source_key']) for row in rows) if key[:2] == prefix}
    return bool(known and observation.provider_id not in known)


def assign_discovery(conn, job, resolution):
    """Resolve a sighting's owner. Caller commits the row and its history together."""
    preferred_key = str(job['canonical_apply_url'])
    obs = resolution.observation
    keys = _source_keys(obs)
    placeholders = ','.join('?' for _ in keys)
    linked = conn.execute(f'''
        SELECT DISTINCT o.* FROM opportunity_sources s JOIN opportunities o USING(opportunity_id)
        WHERE s.source_key IN ({placeholders})
    ''', keys).fetchall()
    owner_rows = {row['opportunity_id']: row for row in linked}
    # A navigation locator is never a positive identity key. An exact legacy
    # source record can be continued only with its preserved source URL.
    legacy = conn.execute('''
        SELECT o.* FROM discovery_jobs j JOIN opportunity_discovery d ON d.ledger_key=j.canonical_apply_url
        JOIN opportunities o ON o.opportunity_id=d.opportunity_id
        WHERE o.employer_id=''
          AND NOT EXISTS (SELECT 1 FROM opportunity_sources s WHERE s.opportunity_id=o.opportunity_id)
          AND EXISTS (SELECT 1 FROM json_each(j.listing_urls) urls WHERE urls.value=?)
    ''', (obs.source_url,)).fetchall()
    owner_rows.update((row['opportunity_id'], row) for row in legacy)
    proof = resolution.identity if resolution.posting_verified else None
    identity_key = (proof.employer_id, proof.issuer, proof.requisition_id) if proof else None
    exact = conn.execute('''
        SELECT opportunity_id FROM opportunities WHERE employer_id=? AND issuer=? AND requisition_id=?
    ''', identity_key).fetchone() if identity_key else None
    if exact:
        owner = exact['opportunity_id']
        if len(owner_rows) == 1 and owner not in owner_rows:
            candidate, row = next(iter(owner_rows.items()))
            group = active_merge_group(conn, owner)
            related = active_merge_group(conn, candidate)
            if not _identity(row) and len(related) == 1 and not _conflicting_provider_id(conn, candidate, obs):
                try:
                    _check_decision_boundary(conn, group, related)
                except ValueError:
                    pass  # An explicit decision remains effective.
                else:
                    _decision(conn, 'merge', owner, candidate, actor='identity-service',
                        reason='independent proof for the same original source and requisition',
                        evidence=(obs.observation_id, resolution.evidence_digest))
    else:
        eligible = []
        for candidate, row in owner_rows.items():
            if identity_key is None and len(owner_rows) > 1 and _identity(row):
                continue
            group = active_merge_group(conn, candidate)
            established = {_identity(conn.execute('SELECT * FROM opportunities WHERE opportunity_id=?', (member,)).fetchone())
                           for member in group} - {None}
            if identity_key and established and established != {identity_key}:
                continue
            if _conflicting_provider_id(conn, candidate, obs):
                continue
            eligible.append(candidate)
        if len(eligible) > 1:
            # Once ambiguity has a provisional owner, retries reuse that
            # quarantine instead of accumulating rows for the same source.
            provisionals = [candidate for candidate in eligible if not _identity(owner_rows[candidate])
                            and candidate not in {row['opportunity_id'] for row in legacy}]
            if len(provisionals) == 1:
                eligible = provisionals
        owner = eligible[0] if len(eligible) == 1 else _new(conn, proof)
        if identity_key and len(eligible) == 1:
            conn.execute('UPDATE opportunities SET employer_id=?, issuer=?, requisition_id=? WHERE opportunity_id=?',
                (*identity_key, owner))
    for key in keys:
        conn.execute('INSERT OR IGNORE INTO opportunity_sources VALUES (?,?)', (key, owner))
    navigation_candidates = {key for key in (preferred_key, resolution.apply_url, resolution.posting_url) if key}
    review_candidates = set(owner_rows)
    company, title = (str(job.get(key) or '').strip() for key in ('company', 'title'))
    if not proof and company and title:
        similar = conn.execute('''
            SELECT d.opportunity_id FROM discovery_jobs j
            JOIN opportunity_discovery d ON d.ledger_key=j.canonical_apply_url
            JOIN opportunities o ON o.opportunity_id=d.opportunity_id
            WHERE o.employer_id='' AND lower(trim(j.company))=lower(?) AND lower(trim(j.title))=lower(?)
        ''', (company, title))
        review_candidates.update(row['opportunity_id'] for row in similar)
    direct_targets = {value for value in (obs.job_url_direct, resolution.posting_url, resolution.apply_url) if value}
    if company and title and direct_targets:
        matching = conn.execute('''
            SELECT d.opportunity_id, s.evidence_json
            FROM discovery_jobs j
            JOIN opportunity_discovery d ON d.ledger_key=j.canonical_apply_url
            JOIN opportunities o ON o.opportunity_id=d.opportunity_id
            JOIN discovery_sightings s ON s.canonical_apply_url=j.canonical_apply_url
            WHERE d.opportunity_id!=? AND (?=0 OR o.employer_id='')
              AND lower(trim(j.company))=lower(?) AND lower(trim(j.title))=lower(?)
              AND s.run_id LIKE 'destination:%'
        ''', (owner, int(bool(proof)), company, title))
        for row in matching:
            previous = json.loads(row['evidence_json'])
            previous_targets = ((previous.get('observation') or {}).get('job_url_direct'),
                                previous.get('posting_url'), previous.get('apply_url'))
            if direct_targets.intersection(previous_targets):
                review_candidates.add(row['opportunity_id'])
    for key in navigation_candidates:
        match = conn.execute('SELECT opportunity_id FROM opportunity_discovery WHERE ledger_key=?', (key,)).fetchone()
        if match:
            review_candidates.add(match['opportunity_id'])
    for candidate in review_candidates - {owner}:
        existing = conn.execute('''
            SELECT 1 FROM opportunity_decisions
            WHERE kind IN ('review','distinct','repost') AND
                ((opportunity_id=? AND related_id=?) OR (opportunity_id=? AND related_id=?))
        ''', (owner, candidate, candidate, owner)).fetchone()
        if not existing:
            _decision(conn, 'review', owner, candidate, actor='identity-service',
                reason='related listings require identity review',
                evidence=(obs.observation_id,))
    previous = conn.execute('SELECT ledger_key FROM opportunity_discovery WHERE opportunity_id=? ORDER BY ledger_key LIMIT 1', (owner,)).fetchone()
    if previous:
        return owner, previous['ledger_key']
    if conn.execute('SELECT 1 FROM discovery_jobs WHERE canonical_apply_url=?', (preferred_key,)).fetchone():
        preferred_key = 'opportunity:' + owner
    return owner, preferred_key


def bind_job(conn, job_id, opportunity_id=None):
    prior = conn.execute('SELECT opportunity_id FROM opportunity_jobs WHERE job_id=?', (job_id,)).fetchone()
    if prior:
        return prior['opportunity_id']
    owner = opportunity_id or _new(conn)
    conn.execute('INSERT INTO opportunity_jobs VALUES (?,?)', (job_id, owner))
    return owner


def active_merge_group(conn, opportunity_id):
    group = {opportunity_id}
    pairs = [(row['opportunity_id'], row['related_id']) for row in _active_decisions(conn, 'merge')]
    while True:
        connected = group | {item for pair in pairs if group.intersection(pair) for item in pair}
        if connected == group:
            return group
        group = connected


def opportunity_job_ids(conn, opportunity_id):
    group = active_merge_group(conn, opportunity_id)
    placeholders = ','.join('?' for _ in group)
    return [row['job_id'] for row in conn.execute(
        f'SELECT job_id FROM opportunity_jobs WHERE opportunity_id IN ({placeholders})', sorted(group))]


def pending_review(conn, opportunity_id):
    group = active_merge_group(conn, opportunity_id)
    review = _active_decisions(conn, 'review')
    resolved = {frozenset((row['opportunity_id'], row['related_id']))
                for kind in ('merge', 'distinct', 'repost') for row in _active_decisions(conn, kind)}
    return [dict(row) for row in review
            if group.intersection((row['opportunity_id'], row['related_id']))
            and not {row['opportunity_id'], row['related_id']}.issubset(group)
            and frozenset((row['opportunity_id'], row['related_id'])) not in resolved]


def _check_decision_boundary(conn, group, related):
    if group.intersection(related):
        raise ValueError('opportunities already share a merge group')
    for kind in ('merge', 'repost', 'distinct'):
        for previous in _active_decisions(conn, kind):
            pair = {previous['opportunity_id'], previous['related_id']}
            if pair.intersection(group) and pair.intersection(related):
                raise ValueError('reverse the prior opportunity decision first')


def link_discovery_job(conn, job_id, opportunity_id, resolution):
    """Associate an exact saved job after its case binding is checked."""
    old = bind_job(conn, job_id, opportunity_id)
    group = active_merge_group(conn, opportunity_id)
    if old in group:
        return
    old_group = active_merge_group(conn, old)
    _check_decision_boundary(conn, group, old_group)
    for member in old_group:
        row = conn.execute('SELECT * FROM opportunities WHERE opportunity_id=?', (member,)).fetchone()
        key = _identity(row)
        if key and key != (resolution.identity.employer_id, resolution.identity.issuer, resolution.identity.requisition_id):
            raise ValueError('intake job is associated with a different proven requisition')
    _decision(conn, 'merge', opportunity_id, old, actor='identity-service',
              reason='verified discovery import bound to this intake record',
              evidence=(resolution.evidence_digest,))


class OpportunityDomain:
    def get_opportunity(self, opportunity_id):
        with self._read() as conn:
            conn.execute('BEGIN')
            row = conn.execute('SELECT * FROM opportunities WHERE opportunity_id=?', (opportunity_id,)).fetchone()
            if row is None:
                return None
            group = active_merge_group(conn, opportunity_id)
            ledgers, jobs = [], []
            for member in sorted(group):
                ledgers.extend(r['ledger_key'] for r in conn.execute('SELECT ledger_key FROM opportunity_discovery WHERE opportunity_id=?', (member,)))
                jobs.extend(r['job_id'] for r in conn.execute('SELECT job_id FROM opportunity_jobs WHERE opportunity_id=?', (member,)))
            decisions = [dict(d) for d in conn.execute(
                'SELECT * FROM opportunity_decisions WHERE opportunity_id=? OR related_id=? ORDER BY rowid',
                (opportunity_id, opportunity_id))]
            return {**dict(row), 'members': sorted(group), 'ledger_keys': sorted(ledgers),
                    'job_ids': sorted(jobs), 'decisions': decisions, 'review': pending_review(conn, opportunity_id)}

    def decide_opportunity(self, kind, opportunity_id, related_id, *, actor, reason, evidence):
        """Record an explicit local merge, repost or distinct decision."""
        if kind not in {'merge', 'repost', 'distinct'} or opportunity_id == related_id:
            raise ValueError('invalid opportunity decision')
        if (not actor.strip() or not reason.strip() or isinstance(evidence, (str, bytes)) or not evidence
                or any(not isinstance(ref, str) or not ref.strip() for ref in evidence)):
            raise ValueError('actor, reason and evidence references are required')
        with self.transaction() as conn:
            group = active_merge_group(conn, opportunity_id)
            related = active_merge_group(conn, related_id)
            rows = [conn.execute('SELECT * FROM opportunities WHERE opportunity_id=?', (item,)).fetchone()
                    for item in group | related]
            if any(row is None for row in rows):
                raise ValueError('unknown opportunity')
            _check_decision_boundary(conn, group, related)
            identities = {_identity(row) for row in rows} - {None}
            if kind == 'merge' and len({(key[0], key[2]) for key in identities}) > 1:
                raise ValueError('different proven employers or requisitions cannot be merged')
            if kind == 'repost' and (len(identities) != 2 or len({i[0] for i in identities}) != 1):
                raise ValueError('repost requires two distinct proven requisitions of the same employer')
            return _decision(conn, kind, opportunity_id, related_id, actor=actor, reason=reason, evidence=evidence)

    def reverse_opportunity_decision(self, decision_id, *, actor, reason):
        if not actor.strip() or not reason.strip():
            raise ValueError('actor and reason are required')
        with self.transaction() as conn:
            decision = conn.execute("SELECT * FROM opportunity_decisions WHERE decision_id=? AND kind IN ('merge','repost','distinct')",
                                    (decision_id,)).fetchone()
            if decision is None or conn.execute('SELECT 1 FROM opportunity_decisions WHERE reverses_id=?', (decision_id,)).fetchone():
                raise ValueError('decision is unavailable or already reversed')
            return _decision(conn, 'reverse', decision['opportunity_id'], decision['related_id'],
                             actor=actor, reason=reason, reverses=decision_id)
