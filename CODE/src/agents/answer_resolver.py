"""Semantic application-question resolution (Phase 3).

The resolver maps employer wording to a bounded canonical key, then retrieves a
candidate-approved value from the existing profile answer source. It never uses
LLM output as an answer value; optional semantic classification can only return
one of the known keys with confidence.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import Enum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from src.workflow.browser_models import BrowserField, OptionItem, PageState
from src.workflow.domain import CandidateProfile, utc_now
from src.agents.answer_policy_pack import fact_applies
from src.workflow.contracts import AnswerFactReference
from src.agents.experience_questions import EXPERIENCE_KEYS


class ResolutionStatus(str, Enum):
    RESOLVED = "RESOLVED"
    NEEDS_INPUT = "NEEDS_INPUT"
    AMBIGUOUS = "AMBIGUOUS"
    BLOCKED = "BLOCKED"


class AnswerMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_key: str
    source: str = "candidate_profile"
    source_reference: str = ""
    user_approved: bool = True
    safe_for_auto_use: bool = True
    confidence: float = 1.0
    category: str = ""
    sensitivity: str = ""
    sensitive: bool = False
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)


class QuestionResolution(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: ResolutionStatus
    question_text: str
    canonical_key: str = ""
    confidence: float = 0.0
    answer: Any = None
    source: str = ""
    source_reference: str = ""
    fact_references: list[AnswerFactReference] = Field(default_factory=list)
    experience_meaning: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""
    sensitive: bool = False
    required: bool = True
    options: list[str] = Field(default_factory=list)
    # G2: approved value that failed THIS page's current option set. Persisted
    # only in the authorized local DB; never emitted into model prompts/tape.
    expected_answer: Any = None
    expected_source: str = ""
    mismatch: bool = False
    issue_kind: str = ""
    validation_message: str = ""
    options_complete: bool = True
    ats: str = ""
    page_path: str = ""


class SemanticClassifier(Protocol):
    def classify(self, question_text: str, *, allowed_keys: list[str]) -> tuple[str, float]:
        ...


CANONICAL_CATEGORIES: dict[str, tuple[str, str]] = {
    "full_name": ("personal", ""),
    "first_name": ("personal", ""),
    "last_name": ("personal", ""),
    "preferred_name": ("personal", ""),
    "email": ("personal", ""),
    "phone": ("personal", ""),
    "phone_extension": ("personal", ""),
    "phone_device_type": ("personal", ""),
    "sms_opt_in": ("consent", "sensitive"),
    "terms_receipt_acknowledgment": ("acknowledgment", "sensitive"),
    "city": ("personal", ""),
    "state": ("personal", ""),
    "country": ("personal", ""),
    "postal_code": ("personal", ""),
    "address": ("personal", "sensitive"),
    "linkedin_url": ("personal", ""),
    "portfolio_url": ("personal", ""),
    "github_url": ("personal", ""),
    "current_work_authorization": ("work_authorization", "high_impact"),
    "future_sponsorship": ("work_authorization", "high_impact"),
    "current_sponsorship": ("work_authorization", "high_impact"),
    "post_opt_sponsorship": ("work_authorization", "high_impact"),
    "work_authorization_status": ("work_authorization", "high_impact"),
    "visa_expiration_date": ("work_authorization", "high_impact"),
    "relocation": ("job_preferences", "high_impact"),
    "remote_willingness": ("job_preferences", ""),
    "travel_willingness": ("job_preferences", "high_impact"),
    "salary_expectation": ("job_preferences", "high_impact"),
    **{key: ("experience", "") for key in EXPERIENCE_KEYS},
    "historical_note": ("application", ""),
    "sponsorship_type": ("work_authorization", "high_impact"),
    "how_heard": ("application", ""),
    "former_employee_legacy_company": ("work_history", ""),
    # Operator standing instruction (2026-10-17): "ever worked here" wording
    # is ALWAYS answered No, for any tenant. Own key so the answer never
    # collides with tenant-specific former-employee mappings.
    "prior_employment": ("work_history", ""),
    # Live Pax8 (2026-10-17, R-102283): "Country Phone Code*" matched both
    # the country and phone aliases and collapsed to ambiguous. It is its
    # own category (like phone_extension): the dialing-code picker, never
    # the country dropdown nor the phone number.
    "country_phone_code": ("personal", ""),
    "race_ethnicity": ("demographic", "sensitive"),
    "gender": ("demographic", "sensitive"),
    "veteran_status": ("demographic", "sensitive"),
    "disability_status": ("demographic", "sensitive"),
    "sexual_orientation": ("demographic", "sensitive"),
    "restrictive_agreements": ("legal_disclosure", "high_impact"),
    "non_compete_obligations": ("legal_disclosure", "high_impact"),
    "government_connections": ("legal_disclosure", "high_impact"),
}

SENSITIVE_KEYS = {key for key, (_, sensitivity) in CANONICAL_CATEGORIES.items() if sensitivity}
DEMOGRAPHIC_KEYS = {"race_ethnicity", "gender", "veteran_status", "disability_status", "sexual_orientation"}


def reusable_answer_policy(canonical_key: str) -> dict[str, Any]:
    """W18 ('answered once, forever'): the single reuse policy for human answers.

    One function decides whether a just-answered question may become a durable,
    reusable vault answer and whether that save is the default. Both control
    planes (web UI payload and the question service's server-side clamp) read
    this policy — no duplicated key lists in the client.

    - Demographic keys: explicitly opt-in only; never default checked or seeded.
    - Other sensitive keys (sponsorship / work authorization): owner opt-in
      only — the checkbox stays unchecked; an explicit save is honoured.
    - Mapped non-sensitive keys: default save — one click answers *and*
      remembers.
    - Unmapped questions (empty key): nothing to reuse yet, no default.
    """
    key = str(canonical_key or "").strip().lower()
    if key=='historical_note':
        return {'allow_save':True,'default_save':False,'sensitive':False,'note':'Exact historical note copying requires separate explicit reuse permission.'}
    from src.agents.experience_questions import EXPERIENCE_KEYS
    if key in EXPERIENCE_KEYS:
        return {'allow_save':True,'default_save':False,'sensitive':False,
                'note':'Qualified experience reuse needs a separate permission and compatible type, units and scope.'}
    if key in DEMOGRAPHIC_KEYS:
        return {
            "allow_save": True,
            "default_save": False,
            "sensitive": True,
            "note": "Demographic answer — save for future jobs only if you explicitly choose to reuse this exact response. Different choices will be asked again.",
        }
    if key in SENSITIVE_KEYS:
        return {
            "allow_save": True,
            "default_save": False,
            "sensitive": True,
            "note": "Sensitive answer — tick Save as reusable only if you want it reused.",
        }
    if not key:
        return {
            "allow_save": True,
            "default_save": False,
            "sensitive": False,
            "note": "No canonical key mapped yet — this answer cannot be reused automatically.",
        }
    return {"allow_save": True, "default_save": True, "sensitive": False, "note": ""}

ALIASES: dict[str, tuple[str, ...]] = {
    "address": (r"\baddress\s+line\s*1\b", r"^street\s+address(?:\s+line\s*1)?(?:\s+required)?$", r"^home\s+address(?:\s+required)?$"),
    "first_name": (r"\bfirst\s+name\b", r"\bgiven\s+name\b"),
    "last_name": (r"\blast\s+name\b", r"\bfamily\s+name\b", r"\bsurname\b"),
    "preferred_name": (r"\bpreferred\s+name\b",),
    "email": (r"\be-?mail\b", r"\bemail\s+address\b"),
    "phone": (r"\bphone\b", r"\bmobile\b", r"\btelephone\b"),
    "city": (r"\bcity\b",),
    "state": (r"\bstate\b", r"\bprovince\b"),
    "country": (r"\bcountry\b",),
    "postal_code": (r"\bzip\b", r"\bpostal\s+code\b", r"\bpostcode\b"),
    "linkedin_url": (r"\blinkedin\b",),
    "portfolio_url": (r"\bportfolio\b", r"\bwebsite\b"),
    "github_url": (r"\bgithub\b",),
    "current_work_authorization": (r"authorized\s+to\s+work", r"legally\s+authorized", r"work\s+authorization", r"(eligib\w+|allowed|permitted)\s+to\s+work"),
    "future_sponsorship": (
        r"now\s+or\s+in\s+the\s+future.*sponsor",
        r"future.*sponsor",
        r"need\s+sponsorship",
        r"sponsorship\s+required",
        r"sponsorship\s+may\s+be",
        r"visa\s+sponsor",
        r"immigration\s+(support|assistance)",
        r"require.*sponsor",
    ),
    "current_sponsorship": (r"currently.*sponsor", r"now.*sponsor"),
    "sponsorship_type": (r"type\s+of\s+sponsor", r"what\s+.*sponsor", r"visa\s+type"),
    "relocation": (r"relocat",),
    "remote_willingness": (r"remote", r"hybrid"),
    "travel_willingness": (r"travel",),
    "salary_expectation": (r"salary", r"compensation", r"minimum\s+.*(pay|accept)", r"desired\s+base"),
    "years_python": (r"years.*python", r"python.*years"),
    "years_sql": (r"years.*sql", r"sql.*years"),
    "years_data_analysis": (r"years.*data\s+analys", r"data\s+analys.*years"),
    "years_data_engineering": (r"years.*data\s+engineer", r"data\s+engineer.*years"),
    "race_ethnicity": (r"race", r"ethnicity"),
    "gender": (r"gender",),
    # TRI/Lever live (2026-10-11): the LGBTQ community-membership radio has
    # no "gender" word, but the broad "/gender/" alias had earlier claimed
    # it through the canonical mapping save — it must carry its OWN alias
    # with higher specificity so the deterministic classifier does not
    # collapse it into the gender category (whose approved answer is "Male
    # " — never an offered option on a Yes/No radio).
    "sexual_orientation": (
        r"member\s+of\s+the\s+lesbian",
        r"(lesbian|lgbtq|transgender|queer+questioning)",
        r"sexual\s+orientation",
    ),

    "veteran_status": (r"veteran",),
    "disability_status": (r"disabilit",),
    # Live Pax8 (2026-10-17, R-102283): "How Did You Hear About Us?*" had no
    # patterns, so it canonicalized to unmapped and the approved vault answer
    # was never consulted. These patterns claim only source-wording; a bare
    # "LinkedIn" label still maps to linkedin_url (tested).
    "how_heard": (
        r"how\s+did\s+you\s+hear",
        r"how\s+did\s+you\s+(find|learn|come\s+across)",
        r"hear\s+about\s+us",
        r"where\s+did\s+you\s+(hear|learn|find)",
        r"(?:^| )how\s+heard(?: |$)",
        r"referral\s+source",
    ),
}


def normalize_question(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text or "").lower()).strip()


def semantic_question(text: str) -> str:
    """Ignore decorative question numbering without changing persisted question IDs."""
    return re.sub(r'^\s*(?:(?:question|q)\s*)?(?:\d+[a-z]?[.):]|\(\d+[a-z]?\))\s+',
                  '',str(text or ''),flags=re.IGNORECASE)


def _legal_agreement_text(text: str) -> bool:
    normalized=normalize_question(semantic_question(text))
    if re.fullmatch(r'(?:terms and conditions|terms of service|privacy policy)(?: required)?',normalized):
        return True
    return bool(re.search(r'\b(?:agree|accept|authorize|acknowledge|consent)\b',normalized)
        and re.search(r'\b(?:terms|conditions|privacy|processing|screening|marketing|background checks?|'
                      r'electronic (?:communications|records|signatures?)|personal (?:data|information)|'
                      r'arbitration|non ?disclosure agreements?|nda)\b',normalized))


def _negates_fact(normalized: str) -> bool:
    """Negation changes meaning; punctuation-normalized contractions count too."""
    return bool(re.search(
        r'\b(?:not|never|no|without|cannot|zero|free of|free from)\b'
        r'|\b(?:don|doesn|didn|won|wouldn|shouldn|couldn|mustn|needn|isn|aren|wasn|weren|haven|hasn|hadn|can) t\b'
        r'|\bsponsor\w* ?free\b', normalized))


def _receipt_only_text(text: str) -> bool:
    """Receipt only: never agreement, certification, negation, or added consent."""
    return bool(re.fullmatch(
        r'i acknowledge (?:receipt of|that i have received) (?:the )?terms and conditions(?: required)?',
        normalize_question(text),
    ))


def _receipt_only_allowed(text: str, field: BrowserField | None) -> bool:
    return (_receipt_only_text(text)
            and (field is None or field.control in {'checkbox', 'radio', 'select', 'combobox'})
            and not _is_signature_text(normalize_question(str(getattr(field, 'section', '') or '')))
            and all(not part or normalize_question(part) in {'yes', 'no'} or _receipt_only_text(part)
                    for part in (getattr(field, 'label', ''), getattr(field, 'group_label', ''),
                                 getattr(field, 'placeholder', ''))))


def _is_signature_text(normalized: str) -> bool:
    """True for signature/attestation/certification wording (F8C-R1).

    Takes the ALREADY-normalized question (lowercase, non-alphanumerics to
    spaces). Word boundaries keep "assign"/"designate"/"resign" out while
    "sign", "signature", "e signature" and "certify" match. A sign-on
    bonus is compensation, not a signing act; neither are the authentication
    senses ("sign in", "sign up", "sign on" as portal access) — those
    must never trip the guard, since section tracking now feeds it headings
    like a "Sign In" block.
    """
    if "bonus" in normalized:
        return False
    if re.search(r"\bsign\s*(in|up|on)\b", normalized) and not (
        re.search(r"\bsignature\b", normalized)
        or re.search(r"\bcertif\w*\b", normalized)
        or re.search(r"\battest\w*\b", normalized)
        or re.search(r"\backnowledg\w*\b", normalized)
        or "under penalty of perjury" in normalized
    ):
        return False
    return bool(
        re.search(r"\bsign(ature)?\b", normalized)
        or re.search(r"\bcertif\w*\b", normalized)
        or re.search(r"\battest\w*\b", normalized)
        or re.search(r"\backnowledg\w*\b", normalized)
        or "under penalty of perjury" in normalized
    )


def _guard_text(field: BrowserField | None, question_text: str) -> str:
    """F1 (Phase 8C review): the full meaning the policy guard must see.

    A bare identity control ("First name") inside a signature section
    carries its signing meaning in the legend, the control name, or the
    enclosing content-section heading — never in its own accessible name.
    The guard reads all of them; canonical classification still reads the
    field's own text only, so section context can block but never remap.
    """
    if field is None:
        return normalize_question(question_text)
    return normalize_question(" ".join([
        str(getattr(field, "group_label", "") or ""),
        str(getattr(field, "label", "") or ""),
        str(getattr(field, "name", "") or ""),
        str(getattr(field, "placeholder", "") or ""),
        str(getattr(field, "section", "") or ""),
        str(question_text or ""),
    ]))


# Operator standing instruction (2026-10-17): "ever worked here" wording is
# ALWAYS answered No, for any tenant. Guards keep skill-tenure wording ("how
# many years have you ever worked with python") on its normal path — the
# anchor alone would misfire there.
def _prior_employment_excluded(normalized: str) -> bool:
    """Limits of the operator's employer-specific No, including model routes."""
    return bool(
        re.search(r"\b(?:family|relative|spouse|partner|parents?|children|siblings?)\b", normalized)
        or re.search(r"\b(?:another|any|other|different)\s+(?:company|employer|organization)\b", normalized)
        or re.search(r"^\w+\s+you\s+(?:ever\s+)?(?:never|not)\b|^(?:haven|aren|weren|didn)\s+t\b", normalized)
        or re.search(r"\bworked\s+for\s+(?:more\s+than|at\s+least|over|\d+|one|two|three|five|ten)\b.*\b(?:years?|months?)\b", normalized)
        or (re.search(r"\bworked\s+with\b", normalized) and re.search(
            r"\b(?:years?|experience|python|sql|data|software|technology|tools?)\b", normalized))
        or (re.match(r"^(?:please|provide|describe|list|enter|what|when|how)\b", normalized)
            and re.search(r"\b(?:employment|employed|employee|worked)\b", normalized))
    )


def _ever_worked_here(normalized: str) -> bool:
    # Classify the question's subject, not incidental words in its conditional
    # follow-up (Pax8 mentions a manager's email). Never answer an employment
    # history detail, skill-tenure, or relative-employment question with No.
    if not re.match(r"^(?:have|had|are|were|do|did)\s+you\b", normalized):
        return False
    if _prior_employment_excluded(normalized):
        return False
    if re.search(r"\b(?:employed\s+(?:by|at)|(?:provided|performed)\s+services\s+(?:for|to))\b", normalized):
        return True
    if re.search(r"\b(?:current|former|previous)\s+(?:or\s+former\s+)?(?:employee|contractor)\b", normalized):
        return True
    if re.search(r"\bpreviously\s+(?:an?\s+)?(?:employee|contractor)\b", normalized):
        return True
    if re.search(r"\bworked\s+(?:for|at)\b", normalized):
        return True
    return bool(re.search(r"\bworked\s+with\b", normalized) and re.search(
        r"\b(?:affiliates?|subsidiaries|subsidiary|company|inc|llc|corp|corporation|employer|here|us)\b", normalized))


def historical_note_question(text: str) -> bool:
    normalized=normalize_question(text)
    match=re.fullmatch(r'copy (?:your|the) (?:authorized )?historical (.+?) (?:duration )?note exactly(?: without interpreting it as a duration)?',normalized)
    return bool(match and match[1] in EXPERIENCE_KEYS.values())


def canonical_key_for_question(text: str) -> tuple[str, float, str]:
    normalized = normalize_question(semantic_question(text))
    if not normalized:
        return "", 0.0, "empty"
    if historical_note_question(text):return 'historical_note',1.0,'literal_copy'
    if re.match(r'^during calendar (?:19|20)\d{2} ',normalized) and re.search(r'\bgovernment position\b',normalized):
        from src.workflow.answer_learning import government_question_supported
        if government_question_supported(text):return 'government_connections',0.98,'dated_disclosure'
    if _receipt_only_text(text):
        return 'terms_receipt_acknowledgment', 1.0, 'deterministic'
    if _legal_agreement_text(text):
        return '',0.0,'purpose_consent'
    if re.search(r'\bsponsor\w*\b', normalized) and _negates_fact(normalized):
        return '', 0.0, 'sensitive_scope'
    if re.search(r'\bsponsor\w*\b', normalized) and re.search(r'\bopt\b', normalized):
        if (re.match(r'^(?:do|will|would) you\b', normalized)
                and re.search(r'\b(?:require|need)\b', normalized)
                and re.search(r'\b(?:after|following|beyond|including) (?:your )?(?:f 1 )?(?:stem )?opt\b', normalized)
                and not re.search(r'\b(?:type|kind|which|what|explain|describe|excluding|except)\b', normalized)):
            return 'post_opt_sponsorship', 0.98, 'deterministic'
        return '', 0.0, 'sensitive_scope'
    # Work-permit support is an immigration question even without "sponsor".
    # Its incidental "country" must never consume an address-country fact.
    if re.search(r'\bemployer (?:support|assistance) to (?:obtain|maintain|obtain or maintain) authorization to work\b', normalized):
        if (_negates_fact(normalized)
                or not re.match(r'^(?:will|would|do) you (?:require|need)\b', normalized)):
            return '', 0.0, 'sensitive_scope'
        return 'future_sponsorship', 0.98, 'deterministic'
    # Family-bound facts with no approved canonical key (catalog: facts_to_collect_only_if_not_already_approved)
    # are never answered from the classifier, a profile fact or a vault row.
    if re.search(r'\b(?:security\s+clearance|clearance\s+(?:level|eligibility)|immigration\s+(?:status|category)|citizenship|permanent\s+resident|(?:type|kind)\s+of\s+(?:work\s+)?(?:authorization|permit))\b', normalized):
        return '', 0.0, 'sensitive_scope'
    consequential = ""
    if re.search(r'\b(?:non compete|non solicitation|non disclosure|restrictive covenant|confidentiality agreement|patent agreement)\b', normalized):
        consequential = 'restrictive_agreements'
    elif re.search(r'\b(?:government officials?|government agenc(?:y|ies)|state owned enterprise)\b', normalized):
        consequential = 'government_connections'
    elif re.search(r'\b(?:legally authorized|authorized to work|legal right to work|legally eligible for employment)\b', normalized):
        consequential = 'current_work_authorization'
    if consequential:
        positive_question = bool(re.match(r'^(?:are|do|have|will|would|is|does)\b', normalized)
                                 and re.search(r'\b(?:you|your)\b', normalized))
        reversed_meaning = _negates_fact(normalized)
        outside_family = consequential == 'government_connections' and bool(re.search(
            r'\b(?:cousins?|aunts?|uncles?|nieces?|nephews?|in-?laws?|relatives?|friends?|neighbou?rs?|partners?|extended family)\b', normalized)) or (consequential == 'government_connections' and bool(re.search(r'\bfamily\b', normalized)) and not re.search(r'\bimmediate family\b', normalized))
        detail_or_other_time = bool(re.search(r'\b(?:ever|formerly|experience|worked with|clearance|willing|interested)\b', normalized))
        if consequential == 'restrictive_agreements':
            positive_question = positive_question and bool(re.search(r'\b(?:bound|subject|under|obligations?)\b', normalized)
                or re.match(r'^do you (?:currently )?have\b', normalized))
        elif consequential == 'government_connections':
            positive_question = positive_question and (normalized.startswith('are ') or 'work for' in normalized)
        elif consequential == 'current_work_authorization':
            positive_question = positive_question and not normalized.startswith(('will ', 'would '))
        if not positive_question or reversed_meaning or outside_family or detail_or_other_time:
            return '', 0.0, 'sensitive_scope'
        # Meaning outranks incidental "country" / "state" address aliases.
        return consequential, 0.98, 'deterministic'
    if _ever_worked_here(normalized):
        return "prior_employment", 0.97, "deterministic"
    if re.search(r"\b(?:phone|telephone|mobile)\s+(?:device\s+)?type\b", normalized):
        return 'phone_device_type', 0.97, 'deterministic'
    if re.search(r"\bsms\s+(?:opt\s+in|consent)\b", normalized):
        return 'sms_opt_in', 0.97, 'deterministic'
    # Purpose-specific consent is a workflow-scoped human decision, never a standing fact.
    if re.search(r'\bconsent\b', normalized):
        return '', 0.0, 'purpose_consent'
    # "Phone Extension" contains "phone" but never holds the phone number
    # (live Allstate 2026-10-05, Astra-G2: the walk wrote the mobile number
    # into Phone Extension while Phone Number* stayed empty). Extension
    # wording is its own category with no profile answer, decided before the
    # broad phone alias can claim the question.
    if re.search(r"phone\s+ext(ension)?\b", normalized):
        return "phone_extension", 0.97, "deterministic"
    if re.search(r"phone\s*code\b", normalized) or re.search(
        r"(country|dialing|dialling|calling)\s*(phone\s*)?code\b", normalized
    ):
        return "country_phone_code", 0.97, "deterministic"
    from src.agents.experience_questions import interpret
    experience = interpret(text)
    if experience.canonical_key:
        return experience.canonical_key,0.97,'experience_meaning'
    if experience.reason=='multiple subjects require separate qualified facts':
        return '',0.0,'ambiguous'
    matches: list[tuple[str, float]] = []
    for key, patterns in ALIASES.items():
        for pattern in patterns:
            if re.search(pattern, normalized):
                # Longer, more specific patterns win over broad hints.
                matches.append((key, min(0.99, 0.84 + len(pattern) / 300)))
                break
    unique = {key for key, _ in matches}
    if not matches:
        return "", 0.0, "unmapped"
    if len(unique) > 1:
        if 'sponsorship_type' in unique and unique <= {'sponsorship_type', 'future_sponsorship', 'current_sponsorship'}:
            return 'sponsorship_type', 0.95, 'deterministic'
        # Explicit "currently"/"now" without "future" is the current-sponsorship question.
        if {'current_sponsorship', 'future_sponsorship'} <= unique and not re.search(r'\bfuture\b', normalized) and re.search(r'\b(?:currently|now)\b', normalized):
            return 'current_sponsorship', 0.95, 'deterministic'
        # Sponsorship wording often contains both now/future. Future sponsorship
        # is the canonical high-impact concept for combined questions.
        if "future_sponsorship" in unique and unique <= {"future_sponsorship", "current_sponsorship", "current_work_authorization"}:
            return "future_sponsorship", 0.94, "deterministic"
        best = sorted(matches, key=lambda item: item[1], reverse=True)[:2]
        if best[0][1] - best[1][1] < 0.08:
            return "", best[0][1], "ambiguous"
    return sorted(matches, key=lambda item: item[1], reverse=True)[0][0], sorted(matches, key=lambda item: item[1], reverse=True)[0][1], "deterministic"


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:24]
    return f"{prefix}_{digest}"


def _operator_email() -> tuple[str, str]:
    """Operator-local contact email (GCE_PORTAL_CREDENTIALS_FILE)."""
    import os

    path = str(os.environ.get("GCE_PORTAL_CREDENTIALS_FILE", "") or "").strip()
    if not path:
        return "", ""
    try:
        data = json.loads(__import__("pathlib").Path(path).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - a bad credentials file is never an error source
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    email = str(data.get("email") or "").strip()
    if "@" in email:
        return email, "operator_credentials.email"
    return "", ""


def _profile_value(profile: CandidateProfile, key: str) -> tuple[Any, str]:
    approved = dict(profile.approved_application_answers or {})
    for candidate in (key, key.replace("_", " "), key.title().replace("_", " ")):
        if candidate in approved:
            return approved[candidate], f"approved_application_answers.{candidate}"
    # TRI/Lever live (2026-10-11): the resume parser lifted "morgan@ri-web.tech"
    # — a legal-billing/mailing artifact, not the candidate's contact address.
    # The verified contact identity lives in the operator-local credentials
    # JSON (the same file the sign-in walls read), so when the profile carries
    # no explicit human-approved email and the operator file has one, the
    # operator file wins over a parsed resume email.
    # Ion/NL live (2026-10-12): a base resume whose contact line the parser
    # did not lift into ``profile.emails`` (e.g. contact embedded in the
    # header line) previously left email questions unmapped even though the
    # operator file holds the verified address. The operator file wins over
    # a parsed resume email — and it also fills the gap when nothing was
    # parsed at all.
    if key == "email" and not "email" in approved and getattr(profile, 'allow_operator_defaults', True):
        operator_email, operator_source = _operator_email()
        if operator_email:
            return operator_email, operator_source
    if key == "full_name" and profile.full_name:
        return profile.full_name, "profile.full_name"
    if key == "first_name" and profile.full_name:
        return profile.full_name.split()[0], "profile.full_name"
    if key == "last_name" and len(profile.full_name.split()) >= 2:
        return profile.full_name.split()[-1], "profile.full_name"
    if key == "email" and profile.emails:
        return profile.emails[0], "profile.emails[0]"
    if key == "phone" and profile.phones:
        return profile.phones[0], "profile.phones[0]"
    if key in {"city", "state", "country", "postal_code"} and profile.locations and getattr(profile, 'allow_operator_defaults', True):
        return profile.locations[0], "profile.locations[0]"
    return None, ""


def _options(field: BrowserField | None) -> list[str]:
    if field is None:
        return []
    return [str(opt.label or opt.value) for opt in field.options if not opt.disabled]


def _question_text(field: BrowserField) -> str:
    text = field.group_label or field.label or field.name or field.field_id
    if _receipt_only_text(text) and not _receipt_only_allowed(text, field):
        # Distinct identity also protects workflow human memory, which runs
        # before the resolver. A receipt's long text must not prefix-match a
        # newly added agreement or a signature carried by the section.
        parts = list(dict.fromkeys(str(part) for part in (
            field.section, field.group_label, field.label, field.placeholder) if part))
        return 'Additional acknowledgment decision: ' + ' | '.join(parts)
    if _is_signature_text(_guard_text(field, text)) and not _is_signature_text(normalize_question(text)):
        # Keep an ordinary name and a signing name distinct in durable human
        # memory as well as in the resolver. A section is part of the decision.
        section = str(getattr(field, 'section', '') or 'Application signature/certification')
        return f'{section}: {text}'
    return text


# Country names differ by portal ("United States" vs "United States of America").
# Only the country key uses this; every other key still needs an exact option.
_COUNTRY_ALIASES: dict[str, frozenset[str]] = {
    "united states": frozenset({"united states", "united states of america", "usa", "us", "u.s.", "u.s.a."}),
    "united kingdom": frozenset({"united kingdom", "uk", "u.k.", "great britain"}),
    "netherlands": frozenset({"netherlands", "the netherlands", "holland"}),
    "germany": frozenset({"germany", "deutschland"}),
    "ireland": frozenset({"ireland", "republic of ireland"}),
}


def _country_group(text: str) -> str:
    normalized = " ".join(text.lower().replace(",", " ").split())
    for canonical, names in _COUNTRY_ALIASES.items():
        if normalized in names:
            return canonical
    return ""


def _coerce_to_option(value: Any, options: list[str], key: str = "") -> Any:
    if isinstance(value, dict):
        if value.get("protected") is True:
            return None
        value = next((value[key] for key in ("value", "label", "answer", "text", "name") if value.get(key) not in (None, "")), None)
    if isinstance(value, (list, tuple)):
        values = [_coerce_to_option(item, options, key) for item in value]
        return [item for item in values if item not in (None, "")]
    if value is None:
        return None
    if not options:
        return value
    value_text = str(value).strip().lower()
    for option in options:
        if str(option).strip().lower() == value_text:
            return option
    yes_no = {"true": "yes", "false": "no", "1": "yes", "0": "no"}.get(value_text, value_text)
    for option in options:
        if str(option).strip().lower() == yes_no:
            return option
    if key == "country":
        group = _country_group(value_text)
        if group:
            for option in options:
                if _country_group(str(option)) == group:
                    return option
    if key == "state":
        state_aliases = {"nc": "north carolina"}
        wanted = state_aliases.get(value_text, value_text)
        matching = [option for option in options
                    if state_aliases.get(str(option).strip().lower(), str(option).strip().lower()) == wanted]
        if len(matching) == 1:
            return matching[0]
    if key == "how_heard":
        # Source-finder strategy (step 6): the vault holds the truthful source
        # ("LinkedIn"); tenants label it differently ("LinkedIn",
        # "Social Media - LinkedIn", "Job Board - LinkedIn"). Match the
        # squashed source token against the observed options. Exactly one hit
        # wins; zero or several fall through unchanged so the downstream
        # allowed-option check keeps the manual card (never fabricate a
        # source such as the company website).
        token = re.sub(r"[^a-z0-9]+", "", value_text)
        if len(token) >= 4:
            hits = [
                option
                for option in options
                if token in re.sub(r"[^a-z0-9]+", "", str(option).lower())
            ]
            if len(hits) == 1:
                return hits[0]
            if not hits and (token == 'linkedin' or re.match(r'^linkedin\b',value_text)):
                # The approved source remains LinkedIn. Some portals ask for
                # its channel instead of a platform: prefer the specific
                # social-network category, then a job-board category. Never
                # substitute an unrelated source such as the employer site.
                for names in ({'social', 'socialmedia', 'socialnetwork', 'professionalnetwork'},
                              {'jobboard', 'jobboards', 'onlinejobboard'}):
                    categories = [o for o in options if re.sub(r'[^a-z0-9]', '', str(o).lower()) in names]
                    if categories:
                        return categories[0] if len(categories) == 1 else value
    return value


@dataclass
class AnswerResolver:
    profile: CandidateProfile
    store: Any = None
    metadata: dict[str, AnswerMetadata] | None = None
    classifier: SemanticClassifier | None = None
    semantic_threshold: float = 0.82
    country_code: str = ""
    workflow_id: str = ""
    page_context: str = ""
    employer_scope: str = ""
    purpose: str = "application"

    def __post_init__(self) -> None:
        self.purpose='application' if self.purpose=='job_application' else str(self.purpose or '')
        self.metadata = dict(self.metadata or {})
        self._vault_answers: dict[str, str] = {}
        self._country_vault_answers: dict[str, str] = {}
        if self.store is not None:
            self.metadata.update(load_answer_metadata(self.store, self.profile.profile_id))
            # W5 (G11): the answer vault is an approved answer source between
            # the profile and the workflow's own human answers (04 §4.1:
            # human > vault > profile). Lookup failure never breaks resolving.
            try:
                from src.agents.answer_vault import vault_answers_for

                from src.agents.answer_vault import vault_country_answers_for

                self._vault_answers = vault_answers_for(
                    self.store,
                    profile_id=self.profile.profile_id,
                    country_code=self.country_code,
                )
                self._country_vault_answers = vault_country_answers_for(
                    self.store,
                    profile_id=self.profile.profile_id,
                    country_code=self.country_code,
                )
            except Exception:  # noqa: BLE001
                self._vault_answers = {}
                self._country_vault_answers = {}

    @property
    def allowed_keys(self) -> list[str]:
        return sorted(CANONICAL_CATEGORIES.keys() - {"full_name"})

    def resolve_field(self, field: BrowserField, state: PageState | None = None) -> QuestionResolution:
        question = _question_text(field)
        url = str(getattr(state, 'url', '') or '')
        resolution = self.resolve(question, field=field, required=field.required, observed_url=url)
        if state is not None:
            from urllib.parse import urlparse
            from src.agents.ats_flow import detect_adapter

            adapter = detect_adapter(url)
            resolution = resolution.model_copy(update={
                'ats': adapter.name if adapter else '', 'page_path': urlparse(url).path[:180],
            })
        return resolution

    def resolve(self, question_text: str, *, field: BrowserField | None = None, required: bool = True,
                observed_url: str = '') -> QuestionResolution:
        if self.purpose!='application':
            return self._needs(question_text,'application facts do not authorize this disclosure purpose',field,required)
        target = self.profile.approved_application_answers.get('workday_owner_target')
        if target:
            from src.workflow.workday_duplicate import workday_application_matches

            if (field is None or field.frame != 'main' or field.active_dialog or field.disabled or field.readonly
                    or not field.visible or not workday_application_matches(target, observed_url)):
                return self._needs(question_text, 'owner facts require the exact owned Workday application page',
                                    field, required, sensitive=True)
        normalized = normalize_question(question_text)
        precise_key, precise_confidence, precise_source = canonical_key_for_question(question_text)
        if target and precise_key == 'restrictive_agreements':
            if (not re.search(r'\b(?:non compete|non solicitation)\b', normalized)
                    or re.search(r'\b(?:non disclosure|restrictive covenant|confidentiality|patent|other agreements?)\b', normalized)):
                return self._needs(question_text, 'owner approval covers only non-compete and non-solicitation obligations',
                                    field, required, sensitive=True)
            precise_key = 'non_compete_obligations'
        mapped = load_question_mapping(self.store, normalized) if self.store is not None else None
        receipt_only = _receipt_only_allowed(question_text, field)
        if precise_source == 'purpose_consent':
            # A purpose consent is one human decision per application: ask, never reuse.
            return self._needs(question_text, 'purpose consent requires an explicit decision for this application',
                                field, required, sensitive=True)
        from src.agents.answer_policy_pack import government_scope_requires_exact
        if government_scope_requires_exact(question_text):
            scoped = self._learned_resolution('government_connections', question_text, field, required)
            if scoped is not None:
                return scoped
        if precise_source == 'sensitive_scope':
            return self._needs(question_text, 'standing answer does not cover this wording or polarity',
                               field, required, sensitive=True, status=ResolutionStatus.AMBIGUOUS)
        if _is_signature_text(_guard_text(field, question_text)) and not receipt_only:
            # F8C-R1: an electronic signature, attestation or certification is
            # never authorized by an ordinary identity fact. A stored first or
            # last name must not resolve "Electronic signature: First name" —
            # Only an explicit per-application signing decision answers it;
            # a confirmed semantic mapping is not authorization to sign.
            return self._needs(question_text, "signature/certification requires an explicit decision for this application",
                                field, required, sensitive=True)
        from src.agents.experience_questions import duration_intent, interpret
        if precise_key != 'prior_employment' and duration_intent(question_text):
            meaning = interpret(question_text,field)
            if meaning.canonical_key:
                return self._experience_resolution(meaning.canonical_key,question_text,field,required)
            return self._needs(question_text,meaning.reason or 'qualified experience meaning is unavailable',field,required).model_copy(
                update={'issue_kind':'scope_conflict','experience_meaning':meaning.model_dump(mode='json')})
        owned_native_name = False
        if (field is not None and field.form_scoped and field.frame == "main"
                and not field.active_dialog and field.control == "textbox" and field.input_type == "text"
                and field.name == "name" and normalized in {"name", "full name"}):
            from src.agents.ats_flow.lever import lever_route

            from src.etl.url_trust import icims_route

            route = lever_route(observed_url) or icims_route(observed_url)
            owned_native_name = bool(route and route[2] == "apply")
        if owned_native_name:
            key, confidence, source = "full_name", 1.0, "deterministic"
        elif _ever_worked_here(normalized):
            # The current operator instruction supersedes incidental old
            # mappings such as Pax8 -> email. Do not rewrite their history.
            key, confidence, source = "prior_employment", 0.97, "operator_rule"
        elif precise_key in {'phone_device_type', 'sms_opt_in', 'current_work_authorization',
                             'current_sponsorship', 'future_sponsorship', 'post_opt_sponsorship', 'sponsorship_type',
                             'phone_extension','country_phone_code','prior_employment','how_heard',
                             'restrictive_agreements', 'non_compete_obligations', 'government_connections',
                             'terms_receipt_acknowledgment'}:
            # These explicit control meanings must not inherit an old broad
            # phone mapping or an inferred consent response.
            key, confidence, source = precise_key, precise_confidence, precise_source
        elif mapped:
            key = str(mapped.get("canonical_key") or "")
            confidence = float(mapped.get("confidence") or 1.0)
            source = "confirmed_mapping" if int(mapped.get("user_confirmed") or 0) else "mapping"
        else:
            key, confidence, source = canonical_key_for_question(question_text)
            if not key and source not in {'ambiguous','sensitive_scope','purpose_consent'}:
                from src.agents.answer_policy_pack import load_runtime_policy
                catalog_key=dict(load_runtime_policy(self.country_code).question_aliases).get(normalized)
                if catalog_key:
                    key,confidence,source=catalog_key,1.0,'country_policy_alias'
            if not key and source != "ambiguous" and self.classifier is not None:
                scoped_classify = getattr(type(self.classifier), 'classify_for_field', None)
                if callable(scoped_classify):
                    llm_key, llm_conf = self.classifier.classify_for_field(question_text,
                        allowed_keys=self.allowed_keys, field=field,
                        context={'country_code':self.country_code,'employer':self.employer_scope})
                else:
                    llm_key, llm_conf = self.classifier.classify(question_text, allowed_keys=self.allowed_keys)
                if llm_key in CANONICAL_CATEGORIES and llm_conf >= self.semantic_threshold:
                    key, confidence, source = llm_key, float(llm_conf), "semantic_classifier"
                elif llm_key:
                    return self._needs(question_text, "semantic classification confidence below threshold", field, required, status=ResolutionStatus.AMBIGUOUS)
        if key == "full_name" and not owned_native_name:
            return self._needs(question_text, "full name requires an owned supported ATS identity field", field, required)
        if not key:
            status = ResolutionStatus.AMBIGUOUS if source == "ambiguous" else ResolutionStatus.NEEDS_INPUT
            return self._needs(question_text, "no canonical mapping", field, required, status=status, confidence=confidence)
        precise_owner_variants = {'post_opt_sponsorship', 'non_compete_obligations'}
        if target:
            from src.workflow.passport_owner_facts import WORKDAY_OWNER_ANSWER_KEYS

            precise_owner_variants.update(WORKDAY_OWNER_ANSWER_KEYS)
        if key in precise_owner_variants and (precise_key != key or precise_source != 'deterministic'):
            return self._needs(question_text, 'owner facts require deterministic matching question meaning',
                                field, required, key=key, sensitive=True)
        if key == 'terms_receipt_acknowledgment' and not receipt_only:
            return self._needs(question_text, 'standing receipt acknowledgment does not cover this act',
                                field, required, key=key, sensitive=True)

        scoped = self._learned_resolution(key, question_text, field, required)
        if scoped is not None:
            return scoped

        if key == "prior_employment":
            if _prior_employment_excluded(normalized):
                return self._needs(question_text, "standing employer-employment No does not cover this wording",
                                   field, required, key=key, status=ResolutionStatus.AMBIGUOUS)
            options = _options(field)
            answer = _coerce_to_option("No", options, key)
            if options and answer not in options:
                return self._needs(question_text, "approved No is not an allowed option", field, required,
                                   key=key, confidence=confidence, expected_answer="No",
                                   expected_source="operator_rule", mismatch=True)
            return QuestionResolution(status=ResolutionStatus.RESOLVED, question_text=question_text,
                                      canonical_key=key, confidence=confidence, answer=answer,
                                      source="operator_rule",
                                      source_reference="operator standing instruction: ever-worked-here is always No",
                                      required=required, options=options)

        meta = self.metadata.get(key) or default_metadata(key)
        if key == 'government_connections':
            # Legacy scalar rows cannot prove country, jurisdiction, relationship
            # and time scope. Exact current-workflow human replay is owned by
            # _HumanAnswerProvider before this resolver, never by this scalar.
            return self._needs(question_text, 'government disclosure requires an exact scoped human decision',
                               field, required, key=key, sensitive=True)
        # Jurisdiction-bound profile facts answer only their reviewed country (answer_policy_pack).
        value, source_ref = _profile_value(self.profile, key) if fact_applies(key, self.country_code) else (None, "")
        if key == 'terms_receipt_acknowledgment':
            # Standing receipt permission must be explicitly saved by a human;
            # profile defaults, mappings, and country seeds cannot grant it.
            value, source_ref = self._vault_answers.get(key), 'answer_vault'
        if (CANONICAL_CATEGORIES.get(key, ("", ""))[0] == "consent"
                and str(source_ref or "").startswith("approved_application_answers.")):
            # F5 (Phase 8C review): a shared profile's permission is not an
            # application decision. Consent-category answers resolve only
            # from application-bound evidence — the vault exclusion above
            # already blocks cross-application vault reuse, and this
            # workflow's own explicit human rows answer through the human
            # provider without reaching the resolver. A bare profile value
            # stays an honest need, however many workflows read it.
            return self._needs(question_text, "consent requires an explicit decision for this application",
                               field, required, key=key, confidence=confidence, sensitive=True)
        sensitive = key in SENSITIVE_KEYS or bool(meta.sensitive)
        # Precedence: an approved vault fact outranks an approved profile fact
        # (human > vault > profile). Consent keys still never reuse the vault.
        if CANONICAL_CATEGORIES.get(key, ("", ""))[0] != "consent" or not source_ref.startswith("approved_application_answers."):
            # Demographics can come only from explicit operator-created vault
            # rows (never seeds); a changed option set must be re-asked.
            # S8-C03: consent-category answers (SMS/contact permissions) are
            # never reused across applications from the vault — each
            # application needs its own explicit decision.
            vault_value = None
            if CANONICAL_CATEGORIES.get(key, ("", ""))[0] != "consent":
                vault_value = self._vault_answers.get(key)
            if vault_value not in (None, ""):
                value, source_ref = str(vault_value), "answer_vault"
        if value is None or value == "":
            return self._needs(question_text, f"no approved answer for {key}", field, required, key=key, confidence=confidence, sensitive=sensitive)
        if not meta.user_approved:
            return self._needs(question_text, f"answer for {key} is not user-approved", field, required, key=key, confidence=confidence, sensitive=sensitive)
        if not meta.safe_for_auto_use:
            return self._needs(question_text, f"answer for {key} is not safe for auto-use", field, required, key=key, confidence=confidence, sensitive=sensitive)
        if key in DEMOGRAPHIC_KEYS and source_ref != "answer_vault" and str(value).strip().lower() not in {"prefer not to answer", "i don't wish to answer", "decline to self identify"}:
            return self._needs(question_text, f"demographic answer for {key} requires explicit configured choice", field, required, key=key, confidence=confidence, sensitive=True)
        options = _options(field)
        if key in DEMOGRAPHIC_KEYS and source_ref == "answer_vault" and not options:
            return self._needs(question_text, f"verify available options before reusing {key}", field, required, key=key, confidence=confidence, sensitive=True)
        answer = _coerce_to_option(value, options, key)
        if answer in (None, "", []):
            return self._needs(
                question_text,
                f"protected answer for {key} requires explicit confirmation for this application",
                field,
                required,
                key=key,
                confidence=confidence,
                sensitive=sensitive,
            )
        if options and str(answer).strip().lower() not in {o.strip().lower() for o in options}:
            return self._needs(question_text, f"approved answer for {key} is not an allowed option", field, required,
                               key=key, confidence=confidence, sensitive=sensitive,
                               expected_answer=value, expected_source=source_ref, mismatch=True)
        return QuestionResolution(
            status=ResolutionStatus.RESOLVED,
            question_text=question_text,
            canonical_key=key,
            confidence=confidence,
            answer=answer,
            source="vault" if source_ref == "answer_vault" else (meta.source or "candidate_profile"),
            source_reference=meta.source_reference or source_ref,
            sensitive=sensitive,
            required=required,
            options=options,
        )

    def _learned_resolution(self, key: str, question: str, field: BrowserField | None,
                             required: bool) -> QuestionResolution | None:
        from src.agents.experience_questions import EXPERIENCE_KEYS
        if key in EXPERIENCE_KEYS:
            return self._experience_resolution(key,question,field,required)
        if key=='historical_note' and not historical_note_question(question):
            return self._needs(question,'only the explicitly approved historical note may be copied verbatim',field,required,key=key)
        if self.store is None:
            if key=='historical_note':return self._needs(question,'verbatim copying requires an exact source decision and separate future permission',field,required,key=key)
            return None
        if key == 'government_connections':
            from src.workflow.answer_learning import government_question_supported
            if not government_question_supported(question):
                return self._needs(question,'government-related question has a different disclosure intent',
                    field,required,key=key,sensitive=True).model_copy(update={'issue_kind':'scope_conflict'})
        from src.workflow.answer_learning import reuse_policy_for, semantic_scope
        policy = reuse_policy_for(self.store,key,self.country_code,self.profile.profile_id,
                                  semantic_scope(question,key,str(getattr(field,'section','') or ''))['purpose'])
        if policy and policy['mode'] == 'never':
            return self._needs(question,'category reuse permission is disabled',field,required,key=key).model_copy(
                update={'issue_kind':'scope_conflict'})
        from src.agents.answer_vault import learned_vault_answer_for
        has_authority, fact = learned_vault_answer_for(self.store,key,question,
            country_code=self.country_code,profile_id=self.profile.profile_id,
            employer=self.employer_scope,workflow_id=self.workflow_id,page_context=self.page_context,
            section=str(getattr(field,'section','') or ''))
        if not has_authority:
            if key=='historical_note':return self._needs(question,'verbatim copying requires an exact source decision and separate future permission',field,required,key=key)
            return None
        if fact is None:
            return self._needs(question,'approved learned fact does not cover this scope or has expired',
                               field,required,key=key,sensitive=key in SENSITIVE_KEYS).model_copy(update={'issue_kind':'scope_conflict'})
        value = fact['answer']
        options = _options(field)
        option_control = field is not None and field.control in {'combobox','select','radio','multiselect','listbox'}
        if option_control and (not field.options_complete or not options):
            return self._needs(question,'available options are incomplete; refresh before reusing the approved fact',
                field,required,key=key,expected_answer=value,expected_source='answer_vault_scoped',mismatch=True)
        if options:
            choices = value if isinstance(value,list) else [value]
            rendered = []
            for choice in choices:
                text = str(choice).strip().casefold()
                text = {'true':'yes','false':'no'}.get(text,text)
                exact = [o for o in options if o.strip().casefold()==text]
                aliases = [o for o in options if o.strip().casefold() in {a.strip().casefold() for a in fact['aliases']}]
                hits = exact if len(exact)==1 else aliases
                if len(hits)!=1:
                    return self._needs(question,'approved learned fact has no unique exact option or approved alias',
                        field,required,key=key,expected_answer=value,expected_source='answer_vault_scoped',mismatch=True)
                rendered.append(hits[0])
            value = rendered if isinstance(value,list) else rendered[0]
        return QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=question,canonical_key=key,
            answer=value,source='vault',source_reference=fact['fact_id'],confidence=1.0,
            sensitive=key in SENSITIVE_KEYS,required=required,options=options)

    def _experience_resolution(self,key,question,field,required):
        from src.agents.experience_questions import interpret, format_experience_answer
        from src.workflow.answer_learning import qualified_experience_answer, effective_reuse_policy
        meaning = interpret(question,field)
        def need(reason):
            return self._needs(question,reason,field,required,key=key).model_copy(update={
                'issue_kind':'scope_conflict','experience_meaning':meaning.model_dump(mode='json')})
        if not meaning.supported or meaning.canonical_key!=key:
            return need(meaning.reason or 'meaning mapping does not establish compatible experience subject')
        if self.store is None:
            return need('a scalar profile value is not a qualified experience fact')
        policy = effective_reuse_policy(self.store,key,self.country_code,self.profile.profile_id,question,field.model_dump(mode='json') if field else {})
        if policy and policy['mode']=='never':return need('experience reuse permission is disabled')
        fact = qualified_experience_answer(self.store,key,question,country_code=self.country_code,
            profile_id=self.profile.profile_id,employer=self.employer_scope,workflow_id=self.workflow_id,
            page_context=self.page_context,field=field,purpose=self.purpose)
        if fact is None:
            return need('no single current approved experience fact covers type, units, time and scope; clarify or confirm a qualified revision')
        answer = format_experience_answer(fact['quantity'],meaning,field)
        if answer is None:
            return need('approved quantity has no unique supported option or compatible numeric constraints')
        return QuestionResolution(status=ResolutionStatus.RESOLVED,question_text=question,canonical_key=key,
            confidence=1.0,answer=answer,source='vault',source_reference=fact['fact_id'],
            fact_references=fact['fact_references'],experience_meaning={**fact['experience_meaning'],
                'fact_as_of':fact['temporal_basis'],'calculation':('explicit comparison over exact approved quantity; compatible unit conversion only'
                    if meaning.predicate else 'exact approved quantity; compatible unit conversion only')},
            required=required,options=_options(field))

    def _needs(
        self,
        question_text: str,
        reason: str,
        field: BrowserField | None,
        required: bool,
        *,
        status: ResolutionStatus = ResolutionStatus.NEEDS_INPUT,
        key: str = "",
        confidence: float = 0.0,
        sensitive: bool = False,
        expected_answer: Any = None,
        expected_source: str = "",
        mismatch: bool = False,
    ) -> QuestionResolution:
        return QuestionResolution(
            status=status,
            question_text=question_text,
            canonical_key=key,
            confidence=confidence,
            reason=reason,
            sensitive=sensitive or key in SENSITIVE_KEYS,
            required=required,
            options=_options(field),
            expected_answer=expected_answer,
            expected_source=expected_source,
            mismatch=mismatch,
            options_complete=bool(getattr(field, 'options_complete', True)) if field is not None else True,
        )


def default_metadata(key: str) -> AnswerMetadata:
    category, sensitivity = CANONICAL_CATEGORIES.get(key, ("", ""))
    return AnswerMetadata(
        canonical_key=key,
        category=category,
        sensitivity=sensitivity,
        sensitive=bool(sensitivity),
        user_approved=True,
        safe_for_auto_use=True,
    )


def load_answer_metadata(store: Any, profile_id: str = "") -> dict[str, AnswerMetadata]:
    if store is None:
        return {}
    with store.transaction() as conn:
        rows = conn.execute(
            "SELECT * FROM answer_metadata WHERE profile_id IN ('', ?) ORDER BY profile_id",
            (str(profile_id or ""),),
        ).fetchall()
    data: dict[str, AnswerMetadata] = {}
    for row in rows:
        category, sensitivity = CANONICAL_CATEGORIES.get(row["canonical_key"], (row["category"], row["sensitivity"]))
        data[row["canonical_key"]] = AnswerMetadata(
            canonical_key=row["canonical_key"],
            source=row["source"] or "candidate_profile",
            source_reference=row["source_reference"] or "",
            user_approved=bool(row["user_approved"]),
            safe_for_auto_use=bool(row["safe_for_auto_use"]),
            confidence=float(row["confidence"] or 1.0),
            category=category or "",
            sensitivity=sensitivity or "",
            sensitive=bool(sensitivity),
            created_at=row["created_at"] or utc_now(),
            updated_at=row["updated_at"] or utc_now(),
        )
    return data


def save_answer_metadata(store: Any, profile_id: str, metadata: AnswerMetadata) -> None:
    now = utc_now()
    category, sensitivity = CANONICAL_CATEGORIES.get(metadata.canonical_key, (metadata.category, metadata.sensitivity))
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO answer_metadata
            (profile_id, canonical_key, category, sensitivity, source, source_reference,
             user_approved, safe_for_auto_use, confidence, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(profile_id, canonical_key) DO UPDATE SET
                category = excluded.category,
                sensitivity = excluded.sensitivity,
                source = excluded.source,
                source_reference = excluded.source_reference,
                user_approved = excluded.user_approved,
                safe_for_auto_use = excluded.safe_for_auto_use,
                confidence = excluded.confidence,
                updated_at = excluded.updated_at
            """,
            (
                str(profile_id or ""), metadata.canonical_key, category, sensitivity,
                metadata.source, metadata.source_reference, int(metadata.user_approved),
                int(metadata.safe_for_auto_use), float(metadata.confidence),
                metadata.created_at or now, now,
            ),
        )


def load_question_mapping(store: Any, normalized_question: str) -> dict[str, Any] | None:
    if store is None or not normalized_question:
        return None
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT * FROM question_mappings WHERE normalized_question = ?",
            (normalized_question,),
        ).fetchone()
    return dict(row) if row and not str(row['source']).startswith('revoked:') else None


def revoke_question_mapping(store: Any, mapping_id: str) -> bool:
    """Retain the meaning record while withdrawing it from active retrieval.

    Mapping revocation never changes candidate facts or their reuse permission.
    """
    with store.transaction() as conn:
        row=conn.execute('SELECT source FROM question_mappings WHERE mapping_id=?',(mapping_id,)).fetchone()
        if row is None:raise ValueError('unknown question mapping')
        if str(row['source']).startswith('revoked:'):return False
        conn.execute('UPDATE question_mappings SET source=?,user_confirmed=0,confidence=0,updated_at=? WHERE mapping_id=?',
            ('revoked:'+str(row['source']),utc_now(),mapping_id))
    return True


def save_question_mapping(store: Any, question_text: str, canonical_key: str, *, confidence: float = 1.0, user_confirmed: bool = True, source: str = "user") -> str:
    normalized = normalize_question(question_text)
    if canonical_key not in CANONICAL_CATEGORIES:
        raise ValueError(f"unknown canonical key: {canonical_key}")
    mapping_id = _det_id("qmap", normalized, canonical_key)
    now = utc_now()
    with store.transaction() as conn:
        conn.execute(
            """
            INSERT INTO question_mappings
            (mapping_id, normalized_question, canonical_key, confidence, user_confirmed, source, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(normalized_question) DO UPDATE SET
                canonical_key = excluded.canonical_key,
                confidence = excluded.confidence,
                user_confirmed = excluded.user_confirmed,
                source = excluded.source,
                updated_at = excluded.updated_at
            """,
            (mapping_id, normalized, canonical_key, float(confidence), int(user_confirmed), source, now, now),
        )
        actual=conn.execute('SELECT mapping_id FROM question_mappings WHERE normalized_question=?',(normalized,)).fetchone()
    return str(actual['mapping_id'])


def resolution_payload(resolution: QuestionResolution) -> dict[str, Any]:
    payload = resolution.model_dump(mode="json")
    if resolution.sensitive and resolution.answer not in (None, ""):
        payload["answer"] = "[protected]"
    return payload


__all__ = [
    "ALIASES",
    "CANONICAL_CATEGORIES",
    "DEMOGRAPHIC_KEYS",
    "SENSITIVE_KEYS",
    "reusable_answer_policy",
    "AnswerMetadata",
    "AnswerResolver",
    "QuestionResolution",
    "ResolutionStatus",
    "SemanticClassifier",
    "canonical_key_for_question",
    "_is_signature_text",
    "default_metadata",
    "load_answer_metadata",
    "load_question_mapping",
    "normalize_question",
    "resolution_payload",
    "save_answer_metadata",
    "save_question_mapping",
]
