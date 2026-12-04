"""Translate owner-sourced facts into Passport section proposals.

This is a bounded local/synthetic service seam. It never confirms a decision,
grants verification, enables automatic answer reuse, drives a browser, or
submits an application. Every proposal is bound to one reviewed principal and
to the exact hash of the supplied facts document. The caller reviews the
proposal and supplies the exact typed CONFIRM token to the existing
``passport_sections.confirm`` service through :func:`confirm_owner_section`.
"""
from __future__ import annotations

import json

from src.agents.answer_resolver import (
    CANONICAL_CATEGORIES,
    DEMOGRAPHIC_KEYS,
    reusable_answer_policy,
)
from src.etl.content_boundary import SourceRole, as_data, label_untrusted
from src.workflow import passport_sections
from src.workflow.question_authority import digest

# Only answers the owner actually sourced may be translated into reusable or
# eligibility facts. Inference-only answers (for example an agent inference
# about an unlisted affiliation) have no canonical owner fact and are refused
# instead of being laundered into a durable fact.
WORKDAY_OWNER_ANSWER_KEYS = frozenset({
    'address', 'city', 'state', 'postal_code', 'country', 'how_heard',
    'current_work_authorization', 'future_sponsorship', 'post_opt_sponsorship',
    'non_compete_obligations',
})

OWNER_ANSWER_KEYS = WORKDAY_OWNER_ANSWER_KEYS | frozenset({
    'prior_employment',
    'restrictive_agreements',
    'government_connections',
    'former_employee_legacy_company',
    'relocation',
    'salary_expectation',
    'work_authorization_status',
})


def facts_digest(facts: dict) -> str:
    """Identity of the exact owner facts document being proposed."""
    return digest(facts)


def _validate_facts(facts):
    if not isinstance(facts, dict) or not facts:
        raise ValueError('a bounded owner facts document is required')
    if not set(facts) <= set(passport_sections.SECTIONS):
        raise ValueError('owner facts contain an unknown section')
    for section, values in facts.items():
        if not isinstance(values, dict) or not values:
            raise ValueError('each owner section requires object values')
        # Untrusted input is labelled data before any translation. It is not
        # returned unchanged into a tool or an authority decision.
        as_data(label_untrusted(SourceRole.CANDIDATE_DOCUMENT, json.dumps(values, ensure_ascii=False, sort_keys=True)))


def check_owner_answers(values: dict) -> None:
    """Refuse unsourced, demographic, consent and unknown answer keys."""
    answers = values.get('answers')
    if not isinstance(answers, list):
        raise ValueError('owner answers require an answers list')
    for item in answers:
        if not isinstance(item, dict):
            raise ValueError('owner answers require objects')
        key = item.get('canonical_key')
        if key in DEMOGRAPHIC_KEYS:
            raise ValueError('demographic answers are application-specific, not reusable owner facts')
        if key not in CANONICAL_CATEGORIES:
            raise ValueError('unknown canonical answer key')
        category = CANONICAL_CATEGORIES[key][0]
        if category == 'consent':
            raise ValueError('this answer requires its own application decision surface')
        if key not in OWNER_ANSWER_KEYS:
            raise ValueError('answer is not an owner-sourced reusable fact')
        if not reusable_answer_policy(key)['allow_save']:
            raise ValueError('this answer requires its own application decision surface')


def workday_owner_facts(facts: dict, *, address: dict, questionnaire: dict, country: str) -> dict:
    """Stage independently sourced contact and eligibility values for owner review."""
    _validate_facts(facts)
    if country != 'US' or address.get('country') not in {'USA', 'US', 'United States', 'United States of America'}:
        raise ValueError('the supplied Workday contact and eligibility evidence must be US-scoped')
    addresses = {}
    for key, source in {'address': 'address_line_1', 'city': 'city', 'state': 'state',
                        'postal_code': 'postal_code', 'country': 'country'}.items():
        value = address.get(source)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f'owner Workday address evidence is missing {source}')
        addresses[key] = value.strip()
    forms = questionnaire.get('answers') or {}
    sponsorship = forms.get('requires_visa_or_immigration_sponsorship') or {}
    opt = sponsorship.get('opt_stem_opt_exception') or {}
    general = str(sponsorship.get('value') or '').removesuffix(' (general)')
    if general not in {'Yes', 'No'} or opt.get('value') not in {'Yes', 'No'} or not opt.get('question_pattern'):
        raise ValueError('owner Workday evidence requires both sponsorship variants')
    non_compete = (forms.get('non_compete_or_non_solicitation') or {}).get('value')
    if non_compete not in {'Yes', 'No'}:
        raise ValueError('owner Workday evidence requires the restrictive-agreement answer')

    def updated(section, updates):
        rows = facts.get(section, {}).get('answers', [])
        return {'answers': [row for row in rows if (row['country_code'], row['canonical_key'])
                            not in {(country, key) for key in updates}] +
                [{'canonical_key': key, 'country_code': country, 'answer': value}
                 for key, value in updates.items()]}

    source = questionnaire.get('how_did_you_hear_source_fallback') or {}
    preferred = str(source.get('preferred') or '').split(' — ', 1)[0]
    expected = [row['answer'] for row in facts.get('reusable_answers', {}).get('answers', [])
                if row['canonical_key'] == 'how_heard' and row['country_code'] == country]
    if (not preferred or expected != [preferred] or not isinstance(source.get('fallback_1'), str)
            or 'last top-level' not in source['fallback_1'] or not isinstance(source.get('fallback_2'), str)
            or 'any available option inside it' not in source['fallback_2']):
        raise ValueError('owner Workday evidence does not establish the preferred source and fallback')
    return {**facts,
            'eligibility': updated('eligibility', {'future_sponsorship': general, 'post_opt_sponsorship': opt['value']}),
            'reusable_answers': updated('reusable_answers', {**addresses, 'non_compete_obligations': non_compete})}


def owner_sections(facts: dict) -> list[str]:
    """Sections present in a valid owner facts document, in stable order."""
    _validate_facts(facts)
    return [section for section in passport_sections.SECTIONS if section in facts]


def create_owner_profile(store, *, principal, operation_key):
    """Create (or idempotently return) one principal-owned Passport profile."""
    return passport_sections.create_profile(
        store, principal=principal, operation_key=operation_key, typed_token='CREATE')


def propose_owner_section(store, *, principal, profile_id, section, facts,
                          expected_version, source_label, country='US',
                          allowed_uses=('application',), future_reuse_approved=False, workday_answers=False):
    """Stage one owner section for human review; do not confirm it."""
    _validate_facts(facts)
    if section not in facts:
        raise ValueError('section is not present in the owner facts document')
    if not isinstance(source_label, str) or not source_label.strip() or len(source_label) > 128:
        raise ValueError('a bounded source label is required')
    values = facts[section]
    if section in {'eligibility', 'reusable_answers'}:
        check_owner_answers(values)
    scope = {
        'country': country,
        'purpose': 'application',
        'source_label': source_label,
        'source_hash': facts_digest(facts),
        'owner_facts': True,
    }
    if workday_answers and section in {'eligibility', 'reusable_answers'}:
        scope['workday_answers'] = True
        scope['workday_source_fallback'] = section == 'reusable_answers'
    return passport_sections.propose(
        store, principal=principal, profile_id=profile_id, section=section,
        expected_version=expected_version, values=values, scope=scope,
        allowed_uses=list(allowed_uses),
        future_reuse_approved=bool(future_reuse_approved), source_refs=[],
        trusted_workday_import=workday_answers)


def confirm_owner_section(store, *, principal, decision_id, decision_hash, typed_token,
                          facts=None):
    """Confirm only an owner-facts decision, still requiring the caller's token.

    No confirmation token is generated or stored here. If ``facts`` is
    supplied, its hash must match the reviewed document exactly.
    """
    with store._read() as conn:
        row = conn.execute(
            'SELECT proposal_json FROM passport_section_decisions '
            'WHERE decision_id=? AND principal=?', (decision_id, principal)).fetchone()
        if row is None:
            raise ValueError('owner decision not found')
        proposal = json.loads(row['proposal_json'])
        scope = proposal.get('scope') or {}
        if not (scope.get('owner_facts') and scope.get('source_label') and scope.get('source_hash')):
            raise ValueError('decision is not an owner-facts proposal')
        if facts is not None and scope['source_hash'] != facts_digest(facts):
            raise ValueError('owner facts changed after review; review again')
    return passport_sections.confirm(
        store, principal=principal, decision_id=decision_id,
        decision_hash=decision_hash, typed_token=typed_token)


__all__ = [
    'OWNER_ANSWER_KEYS', 'digest', 'facts_digest', 'check_owner_answers',
    'owner_sections', 'create_owner_profile', 'propose_owner_section',
    'confirm_owner_section',
]
