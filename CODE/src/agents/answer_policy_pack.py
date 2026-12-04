"""Country policy packs for application answers (streamlining Phase 1).

A pack says which question families are bound to one jurisdiction. Profile-wide
facts for those families (vault rows with no country, and approved profile
values) answer only the pack's own country. Country-specific vault rows keep
their normal country scope and are unaffected.

Only the reviewed US pack is active. Other countries have no pack and therefore
no invented facts: a jurisdiction-bound family asked for an unreviewed country
gets no profile-wide answer. Phase 2 adds a pack by registering it in
``_PACKS`` and listing its keys; keys must exist in ``CANONICAL_CATEGORIES``.
"""

from __future__ import annotations

import re
import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class CountryPolicyPack:
    country_code: str
    scoped_keys: frozenset[str]
    status: str = "reviewed"


US_POLICY_PACK = CountryPolicyPack(
    country_code="US",
    scoped_keys=frozenset({
        "current_work_authorization",
        "current_sponsorship",
        "future_sponsorship",
        "post_opt_sponsorship",
        "sponsorship_type",
        "work_authorization_status",
        "visa_expiration_date",
    }),
)

_PACKS: dict[str, CountryPolicyPack] = {US_POLICY_PACK.country_code: US_POLICY_PACK}
_SCOPED_KEYS: frozenset[str] = frozenset().union(*(pack.scoped_keys for pack in _PACKS.values()))


def _clean_country(value: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())[:4]


def fact_applies(canonical_key: str, country_code: str) -> bool:
    """May a profile-wide fact for this key answer an application in this country?"""
    if str(canonical_key or "").strip().lower() not in _SCOPED_KEYS:
        return True
    country = _clean_country(country_code)
    if not country:
        return False  # unknown destination cannot establish jurisdiction
    return any(country == pack.country_code and str(canonical_key).strip().lower() in pack.scoped_keys
               for pack in _PACKS.values())


def validate_policy_packs() -> list[str]:
    """Return problems: pack keys that are not canonical categories (lazy import avoids a cycle)."""
    from src.agents.answer_resolver import CANONICAL_CATEGORIES

    problems: list[str] = []
    for pack in _PACKS.values():
        for key in sorted(pack.scoped_keys - set(CANONICAL_CATEGORIES)):
            problems.append(f"{pack.country_code}: unknown canonical key {key}")
    return problems


def government_scope_requires_exact(question: str) -> bool:
    """Broad legacy/prefix memory cannot prove government disclosure scope."""
    return bool(re.search(r'\b(?:government|civil servant|public official|state[ -]owned)\b',
                           str(question or ''), re.IGNORECASE))


@dataclass(frozen=True)
class RuntimeAnswerPolicy:
    configured: bool = False
    formatter_enabled: bool = False
    question_aliases: tuple[tuple[str,str], ...] = ()


def load_runtime_policy(country_code: str) -> RuntimeAnswerPolicy:
    """Load reviewed country-policy metadata, never applicant fact snapshots.

    Missing private catalogs retain the deterministic clean-checkout behavior.
    An explicitly configured missing/malformed catalog is a configuration error.
    """
    if _clean_country(country_code)!='US':
        return RuntimeAnswerPolicy()
    from src.paths import CONFIG_DIR
    configured=os.environ.get('GCE_ANSWER_POLICY_CATALOG','').strip()
    path=Path(configured).expanduser() if configured else CONFIG_DIR/'applicant_answers.us.yaml'
    if not path.is_file():
        if configured:
            raise ValueError('configured answer-policy catalog is unavailable')
        return RuntimeAnswerPolicy()
    import yaml
    try:
        document=yaml.safe_load(path.read_text(encoding='utf8'))
    except (OSError,UnicodeError,yaml.YAMLError):
        raise ValueError('answer-policy catalog could not be parsed') from None
    if (not isinstance(document,dict) or type(document.get('version')) is not int
            or document['version']!=1 or document.get('country_code')!='US'
            or document.get('catalog_may_override_live_sources',False) is not False):
        raise ValueError('invalid answer-policy version, country or authority boundary')
    runtime=document.get('runtime_policy',{})
    if not isinstance(runtime,dict) or set(runtime)-{'formatter_enabled','question_aliases'}:
        raise ValueError('invalid answer-policy runtime metadata')
    enabled=runtime.get('formatter_enabled',False)
    aliases=runtime.get('question_aliases',{})
    if type(enabled) is not bool or not isinstance(aliases,dict):
        raise ValueError('invalid formatter switch or question aliases')
    from src.agents.answer_resolver import CANONICAL_CATEGORIES,SENSITIVE_KEYS,canonical_key_for_question,normalize_question,_is_signature_text
    from src.agents.llm_resolve import is_sensitive_label
    normalized={}
    for key,labels in aliases.items():
        if key not in CANONICAL_CATEGORIES or key in SENSITIVE_KEYS or not isinstance(labels,list):
            raise ValueError('catalog aliases require a known non-sensitive category')
        for label in labels:
            if not isinstance(label,str) or not label.strip() or len(label)>1500:
                raise ValueError('invalid catalog question alias')
            text=normalize_question(label)
            known,_,source=canonical_key_for_question(label)
            if (is_sensitive_label(label) or _is_signature_text(text)
                    or source in {'purpose_consent','sensitive_scope','ambiguous'}
                    or known and known!=key or text in normalized and normalized[text]!=key):
                raise ValueError('catalog alias conflicts with protected or existing meaning')
            normalized[text]=key
    return RuntimeAnswerPolicy(bool(runtime),enabled,tuple(sorted(normalized.items())))


def choice_resolver_enabled(country_code: str) -> bool:
    """Explicit environment choice wins; otherwise use the reviewed country policy."""
    value=os.environ.get('GCE_CHOICE_RESOLVER')
    if value is not None:
        return value.strip().lower() in {'1','true','yes','on'}
    return load_runtime_policy(country_code).formatter_enabled
