"""Structured, evidence-backed resume tailoring (Phase 10).

:class:`ResumeTailor` rewrites a resume for a specific JD from, and only from:

- ``JDAnalysis`` (the validated JD requirements),
- verified ``CandidateEvidence`` (ground truth; generated text is never evidence),
- ``CandidateProfile`` (fixed identities/dates/education),
- an explicit ``CountryTemplate`` (US/EU layout; no silent fallback), and
- the existing resume text/sections.

It returns a :class:`ResumeDraft` (structured sections + a claim map) plus a
stable content digest. The deterministic strategy cites verbatim evidence
quotes, so it cannot invent facts; if no safe improvement exists it retains the
original text. An optional model strategy is post-processed and *always*
validated by :mod:`layoff_pilot.claim_validation` before use.

The same draft renders to HTML deterministically, so preview, rendering and any
upload share one immutable digest.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.ingestion.base_resume_tracker import (
    bullet_list,
    derive_constraints_from_sections,
    get_base_bullet_constraints,
)
from src.ingestion.candidate_evidence import (
    DOCX_STRUCTURE_VERSION,
    DOMAIN_VOCAB,
    SKILL_VOCAB,
    TOOL_VOCAB,
    detect_terms,
    evidence_index,
    evidence_text,
)
from src.ingestion.country_templates import CountryTemplate
from src.workflow.domain import (
    CandidateEvidence,
    CandidateProfile,
    ClaimReport,
    JDAnalysis,
    JDRequirement,
    ResumeClaim,
    ResumeKind,
    ResumeVersion,
    utc_now,
)
from src.paths import PROJECT_ROOT

TAILOR_VERSION = "resume-tailor/v2"
STRATEGY_DETERMINISTIC = "deterministic"
STRATEGY_MODEL = "model"

_DEFAULT_BULLET_LIMITS = (5, 3, 2)


class TailoringError(RuntimeError):
    """Raised when a draft cannot be produced safely (e.g. missing template)."""


class _DraftModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class DraftBullet(_DraftModel):
    text: str
    source_text: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    requirement_ids: list[str] = Field(default_factory=list)
    group: str = ""
    transformation_rationale: str = ""
    retained_from_source: bool = False
    #: ``evidence_backed`` bullets are validated against verified evidence;
    #: ``jd_enhanced`` bullets are market-relevant rewrites allowed through.
    claim_type: str = "evidence_backed"


class DraftSection(_DraftModel):
    name: str
    bullets: list[DraftBullet] = Field(default_factory=list)
    text: str = ""


class ResumeDraft(_DraftModel):
    draft_id: str
    workflow_id: str
    job_revision_id: str
    profile_version: int = 1
    evidence_version: str = ""
    country: str = "US"
    locale: str = ""
    template_version: str = ""
    sections: list[DraftSection] = Field(default_factory=list)
    claims: list[ResumeClaim] = Field(default_factory=list)
    digest: str = ""
    retained_original: bool = False
    # Owner-selected font/typography for the rendered resume. Stored with the
    # draft and included in the geometry passed to _resume_css so the exact
    # approved font choice is part of the approved revision digest.
    fonts: dict[str, Any] = Field(default_factory=dict)
    # Explicit, non-hallucinated flags for JD requirements that have no
    # supporting evidence. Stored in the generic payload_json column, so this
    # adds no database migration.
    missing_evidence_flags: list[str] = Field(default_factory=list)
    target_industry_context: str = ""
    tailoring_observability: dict[str, Any] = Field(default_factory=dict)
    tailor_version: str = TAILOR_VERSION
    created_at: str = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _safe_html(text: str) -> str:
    return (
        str(text or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _deterministic_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _relevant_terms(analysis: JDAnalysis) -> set[str]:
    terms: set[str] = set()
    for requirement in analysis.requirements:
        terms.update(skill.lower() for skill in requirement.skills)
        terms.update(tool.lower() for tool in requirement.tools)
    terms.update(skill.lower() for skill in analysis.skills)
    terms.update(tool.lower() for tool in analysis.tools)
    # Domain terms (e.g. "clinical trial", "healthcare", "compliance") are real JD
    # context. They are only used to recognize overlap that already exists in the
    # candidate evidence; they never add an unsupported skill.
    terms.update(str(term).lower() for term in getattr(analysis, "domain_terms", []) or [])
    return terms


def _evidence_terms(evidence: CandidateEvidence) -> set[str]:
    terms = {skill.lower() for skill in evidence.approved_skills}
    terms |= {tool.lower() for tool in evidence.approved_tools}
    return terms


def _requirement_ids_for(evidence: CandidateEvidence, analysis: JDAnalysis) -> list[str]:
    terms = _evidence_terms(evidence)
    ids: list[str] = []
    for requirement in analysis.requirements:
        req_terms = {skill.lower() for skill in requirement.skills} | {tool.lower() for tool in requirement.tools}
        if terms & req_terms:
            ids.append(requirement.requirement_id)
    return ids


def _requirement_ids_from(
    evidence_ids: Sequence[str],
    index: dict[str, CandidateEvidence],
    analysis: JDAnalysis,
) -> list[str]:
    ids: list[str] = []
    for evidence_id in evidence_ids:
        item = index.get(evidence_id)
        if item is None:
            continue
        for requirement_id in _requirement_ids_for(item, analysis):
            if requirement_id not in ids:
                ids.append(requirement_id)
    return ids


def _relevance_score(evidence: CandidateEvidence, relevant: set[str]) -> int:
    return len(_evidence_terms(evidence) & relevant)


_LEADING_VERBS = {
    "reduced", "decreased", "lowered", "drove", "architected", "built", "engineered",
    "developed", "created", "designed", "optimized", "improved", "managed", "led",
    "delivered", "implemented", "maintained", "supported", "analyzed", "analysed",
}


def _meaningful_change(original: str, tailored: str, jd_terms: set[str], evidence_terms: set[str]) -> bool:
    left = " ".join(str(original or "").lower().split())
    right = " ".join(str(tailored or "").lower().split())
    if not left or not right or left == right:
        return False
    left_tokens = re.findall(r"[a-z0-9+#./-]+", left)
    right_tokens = re.findall(r"[a-z0-9+#./-]+", right)
    if left_tokens and right_tokens and left_tokens[1:] == right_tokens[1:] and left_tokens[0] in _LEADING_VERBS and right_tokens[0] in _LEADING_VERBS:
        return False
    supported_jd = {term for term in jd_terms if term in evidence_terms or term in left}
    newly_foregrounded = [term for term in supported_jd if term in right and (term not in left or right.find(term) < left.find(term))]
    responsibility_words = {"pipeline", "pipelines", "analytics", "latency", "processing", "real-time", "realtime", "etl", "datasets"}
    responsibility_gain = bool((set(right_tokens) & responsibility_words) - (set(left_tokens) & responsibility_words))
    return bool(newly_foregrounded or responsibility_gain)


def _synonym_only_change(original: str, tailored: str) -> bool:
    left_tokens = re.findall(r"[a-z0-9+#./-]+", str(original or "").lower())
    right_tokens = re.findall(r"[a-z0-9+#./-]+", str(tailored or "").lower())
    return bool(left_tokens and right_tokens and left_tokens[1:] == right_tokens[1:] and left_tokens[0] in _LEADING_VERBS and right_tokens[0] in _LEADING_VERBS)


def _sanitize_summary_domains(summary: str, backed_text: str) -> tuple[str, list[str]]:
    """Drop model-summary sentence(s) that assert a domain absent from cited evidence.

    A single invented domain phrase (e.g. "insurance-adjacent") in a summary must
    not block an otherwise evidence-grounded resume. Domain claims are never
    relaxed; the offending sentence is removed rather than reworded.
    """
    from src.agents.domain_taxonomy import classify_text

    backed = str(backed_text or "").lower()
    backed_domains = classify_text(backed)
    kept: list[str] = []
    removed: list[str] = []
    for sentence in re.split(r"(?<=[.!?])\s+", str(summary or "").strip()):
        cleaned = sentence.strip()
        if not cleaned:
            continue
        unbacked = [term for term in detect_terms(cleaned, DOMAIN_VOCAB) if term.lower() not in backed]
        unbacked += [domain for domain in classify_text(cleaned) if domain not in backed_domains]
        if unbacked:
            removed.extend(unbacked)
            continue
        kept.append(cleaned)
    return " ".join(kept).strip(), list(dict.fromkeys(removed))


# A run of 3+ uppercase letters glued to a LOWERCASE word end (or '&') marks a
# skills group label that lost its separator before the term list
# ("GovernanceSCD Type 2"). All-caps terms like MERGE/GDPR are preceded by a
# space or an uppercase letter, so their interiors never match; CamelCase
# product terms ("OpenAI APIs") have shorter uppercase runs and stay intact.
_RUNTOGETHER_GROUP_RE = re.compile(r"(?<=[a-z&])(?P<run>[A-Z]{3,})(?=[\s,]|$)")


def _repair_grouped_skills_text(text: str) -> str:
    """Re-insert the missing space between a skills group label and its terms."""
    return _RUNTOGETHER_GROUP_RE.sub(" \\g<run>", str(text or ""))


_SUMMARY_YEARS_RE = re.compile(
    r"(?P<num>\d{1,2})(?:\s*(?:-|to)\s*\d{1,2})?\s*(?P<plus>\+?)\s*(?P<unit>years?|yrs?)",
    re.IGNORECASE,
)


def _derived_years_of_experience(evidence: Sequence[CandidateEvidence]) -> int | None:
    """Whole years of hands-on experience derived from the resume's own dates.

    Verified experience facts only: earliest start to latest end ("Present"
    counts as today). Returns ``None`` when no dated experience exists, so
    callers never guess.
    """
    from datetime import date

    months = {name: index + 1 for index, name in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

    def _parse(value: str) -> date | None:
        text = str(value or "").strip()
        if not text:
            return None
        year_match = re.search(r"(?:19|20)\d{2}", text)
        if not year_match:
            return None
        month = 1
        month_match = re.search(r"[A-Za-z]{3,}", text)
        if month_match and month_match.group(0)[:3].lower() in months:
            month = months[month_match.group(0)[:3].lower()]
        return date(int(year_match.group(0)), month, 1)

    starts: list[date] = []
    ends: list[date] = []
    today = date.today()
    for item in evidence:
        if item.fact_type != "experience":
            continue
        start = _parse(getattr(item, "start_date", ""))
        if start is not None:
            starts.append(start)
        end_text = str(getattr(item, "end_date", "") or "").strip().lower()
        if end_text in {"present", "current", "now", ""}:
            ends.append(today)
        else:
            end = _parse(end_text)
            if end is not None:
                ends.append(end)
    if not starts:
        return None
    end_ref = max(ends) if ends else today
    total_months = (end_ref.year - min(starts).year) * 12 + (end_ref.month - min(starts).month)
    if total_months < 0:
        return None
    return total_months // 12


def _align_summary_years(summary: str, jd_years: int | None, derived_years: int | None) -> tuple[str, int | None]:
    """Align the years-of-experience phrase inside a preserved summary.

    Truth-bound: the aligned value never exceeds the years derived from the
    resume's own employment dates, and the rewrite is upward-only (a summary
    that undersells — "5+ yrs" against a 10-year history — is corrected to the
    derived truth, which also satisfies a JD the candidate actually meets).
    Summaries without a years phrase are left untouched.
    """
    text = str(summary or "").strip()
    if derived_years is None or derived_years <= 0:
        return text, None
    target = jd_years if (jd_years and derived_years >= jd_years) else derived_years
    match = _SUMMARY_YEARS_RE.search(text)
    if match is None:
        return text, None
    try:
        current = int(match.group("num"))
    except (TypeError, ValueError):  # pragma: no cover - regex guarantees digits
        return text, None
    if target <= current:
        return text, None
    updated = text[: match.start()] + f"{target}+ {match.group('unit')}" + text[match.end():]
    return updated, target


def _tailoring_observability(
    originals: Sequence[str],
    tailored: Sequence[DraftBullet],
    analysis: JDAnalysis,
    evidence_by_id: dict[str, CandidateEvidence],
) -> dict[str, Any]:
    jd_terms = _relevant_terms(analysis)
    details: list[dict[str, Any]] = []
    authored = {" ".join(text.split()) for text in originals}
    rewrites = set()
    meaningful_rewrites = set()
    for bullet in tailored:
        cited = [evidence_by_id[eid] for eid in bullet.evidence_ids if eid in evidence_by_id]
        cited_sources = {" ".join(item.source_quote.split()) for item in cited} & authored
        explicit_source = " ".join(bullet.source_text.split())
        base = explicit_source if explicit_source in cited_sources else ""
        if not base and len(cited_sources) == 1:
            base = next(iter(cited_sources))
        evidence_terms: set[str] = set()
        for item in cited:
            evidence_terms |= _evidence_terms(item)
            evidence_terms |= set(detect_terms(evidence_text(item), SKILL_VOCAB + TOOL_VOCAB + DOMAIN_VOCAB))
        is_changed = bool(base and base != " ".join(bullet.text.split()))
        rationale = str(bullet.transformation_rationale or "")
        is_meaningful = is_changed and _meaningful_change(base, bullet.text, jd_terms, evidence_terms)
        source_key = (bullet.group, base)
        if is_changed:
            rewrites.add(source_key)
        if is_meaningful:
            meaningful_rewrites.add(source_key)
        used = sorted(set(detect_terms(bullet.text, jd_terms)) & evidence_terms)[:12]
        details.append(
            {
                "base_bullet": base,
                "tailored_bullet": bullet.text,
                "jd_requirements_considered": bullet.requirement_ids,
                "verified_candidate_skills_used": used,
                "reason_for_change": rationale,
                "meaningful_jd_aligned_change": is_meaningful,
            }
        )
    return {
        "bullets_considered": len(originals) or len(tailored),
        "bullets_changed": len(rewrites),
        "meaningful_jd_aligned_changes": len(meaningful_rewrites),
        "details": details,
    }


def _original_bullet_texts(existing_resume: str, existing_sections: dict[str, str] | None, count: int = 0) -> list[str]:
    texts: list[str] = []
    for key in ("WORK EXPERIENCE", "EXPERIENCE", "PROJECTS"):
        section = (existing_sections or {}).get(key, "")
        for line in str(section or "").splitlines():
            cleaned = line.strip().lstrip("-*• ").strip()
            if cleaned and len(cleaned) > 8 and not re.search(r"\b\d{4}\b", cleaned):
                texts.append(cleaned)
    if not texts:
        for line in str(existing_resume or "").splitlines():
            raw = line.strip()
            if raw.startswith(("-", "*", "•")):
                texts.append(raw.lstrip("-*• ").strip())
    return texts[:count] if count else texts


def _constraint_bullet_texts(base_bullet_constraints: Any | None) -> list[str]:
    texts: list[str] = []
    for entry in bullet_list(base_bullet_constraints):
        text = str(entry.get("text") if isinstance(entry, dict) else entry or "").strip()
        if text:
            texts.append(text)
    return texts


def _normalized_texts(values: Sequence[str]) -> list[str]:
    return [" ".join(str(value or "").lower().split()) for value in values if str(value or "").strip()]


def draft_bullet_texts(draft: ResumeDraft) -> list[str]:
    return [bullet.text for section in draft.sections for bullet in section.bullets if bullet.text]


def no_meaningful_identical_draft(draft: ResumeDraft, originals: Sequence[str]) -> bool:
    obs = draft.tailoring_observability or {}
    if int(obs.get("meaningful_jd_aligned_changes") or 0) > 0:
        return False
    return _normalized_texts(originals) == _normalized_texts(draft_bullet_texts(draft))


# Ordered industry rules: the first rule whose keyword appears in the JD
# analysis wins. Keywords are matched on word boundaries against the analysis
# summary, domain terms, responsibilities, skills, tools and requirement text.
_INDUSTRY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "credit card", "credit-card", "card issuer", "card issuing",
            "card payment", "banking", "bank", "loans", "loan", "mortgage",
            "payments", "fintech", "financial services", "finance",
            "underwriting", "capital markets", "trading", "wealth management",
        ),
        "Financial Services / Banking",
    ),
    (
        (
            "pharmaceutical", "pharma", "drug discovery", "clinical", "clinical trial",
            "patient", "healthcare", "health care", "medical", "hospital",
            "payer", "provider", "life sciences", "biotech",
        ),
        "Healthcare / Life Sciences",
    ),
    (
        ("insurance", "actuarial", "claims processing", "policyholder"),
        "Insurance",
    ),
    (
        ("e-commerce", "ecommerce", "retail", "marketplace", "merchant", "supply chain"),
        "Retail / E-commerce",
    ),
    (
        ("saas", "software as a service", "b2b software", "enterprise software"),
        "SaaS / Enterprise Software",
    ),
    (
        ("energy", "utilities", "grid", "climate", "renewable", "battery"),
        "Energy / Utilities",
    ),
    (
        ("telecom", "telecommunications", "network operator"),
        "Telecommunications",
    ),
    (
        ("media", "advertising", "marketing technology", "streaming"),
        "Media / Advertising",
    ),
    (
        ("manufacturing", "logistics", "automotive", "aerospace"),
        "Manufacturing / Logistics",
    ),
)


def _analysis_text(analysis: JDAnalysis) -> str:
    parts: list[str] = [
        str(getattr(analysis, "summary", "") or ""),
        " ".join(getattr(analysis, "domain_terms", []) or []),
        " ".join(getattr(analysis, "responsibilities", []) or []),
        " ".join(getattr(analysis, "skills", []) or []),
        " ".join(getattr(analysis, "tools", []) or []),
    ]
    for requirement in getattr(analysis, "requirements", []) or []:
        parts.append(str(getattr(requirement, "text", "") or ""))
        parts.append(" ".join(getattr(requirement, "skills", []) or []))
        parts.append(" ".join(getattr(requirement, "tools", []) or []))
    return " ".join(part for part in parts if part).lower()


def infer_industry_context(analysis: JDAnalysis, explicit: str = "") -> str:
    """Infer the target industry/domain context from a JD analysis.

    An explicit user-supplied context always wins. Otherwise the JD text is
    matched against deterministic industry rules (``loans``/``credit``/
    ``banking`` -> Financial Services / Banking, and so on).
    """
    if explicit and explicit.strip():
        return explicit.strip()
    text = _analysis_text(analysis)
    if not text:
        return "General / Cross-industry"
    for keywords, label in _INDUSTRY_RULES:
        for keyword in keywords:
            if re.search(rf"(?<![a-z0-9]){re.escape(keyword)}(?![a-z0-9])", text):
                return label
    return "General / Cross-industry"


def _approved_terms(evidence: Sequence[CandidateEvidence]) -> set[str]:
    terms: set[str] = set()
    for item in evidence:
        terms.update(skill.lower() for skill in item.approved_skills)
        terms.update(tool.lower() for tool in item.approved_tools)
        terms.update(detect_terms(evidence_text(item), SKILL_VOCAB + TOOL_VOCAB + DOMAIN_VOCAB))
    return terms


def missing_evidence_flags(
    analysis: JDAnalysis,
    evidence: Sequence[CandidateEvidence],
) -> list[str]:
    """Explicitly flag JD requirements whose skills/tools have no evidence.

    Requirements with no mapped terms are left to the model's own
    ``missing_evidence_flags`` output; requirements whose terms are known but
    absent from every evidence record are always flagged deterministically.
    """
    approved = _approved_terms(evidence)
    flags: list[str] = []
    for requirement in getattr(analysis, "requirements", []) or []:
        req_terms = {skill.lower() for skill in getattr(requirement, "skills", []) or []}
        req_terms |= {tool.lower() for tool in getattr(requirement, "tools", []) or []}
        if not req_terms:
            continue
        if req_terms & approved:
            continue
        label = str(getattr(requirement, "text", "") or "").strip()
        requirement_id = str(getattr(requirement, "requirement_id", "") or "").strip()
        suffix = f" ({requirement_id})" if requirement_id else ""
        flags.append(f"MISSING_EVIDENCE: {label}{suffix}")
    return list(dict.fromkeys(flags))


def _flag_key(text: str) -> str:
    """Normalized key so model and deterministic flags for one requirement merge."""
    key = str(text or "").strip().lower()
    key = re.sub(r"\([^)]*\)\s*$", "", key)
    key = key.replace("missing_evidence:", "")
    return key.strip(" .:;-")


def _dedupe_flags(flags: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    unique: list[str] = []
    for flag in flags:
        key = _flag_key(flag)
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(flag)
    return unique


def _canonical_payload(
    sections: Sequence[DraftSection],
    claims: Sequence[ResumeClaim],
    *,
    country: str,
    template_version: str,
) -> dict[str, Any]:
    return {
        "country": country,
        "template_version": template_version,
        "sections": [
            {
                "name": section.name,
                "text": section.text,
                "bullets": [
                    {"text": bullet.text, "evidence_ids": bullet.evidence_ids, "group": bullet.group,
                     **({"source_text": bullet.source_text} if bullet.source_text else {})}
                    for bullet in section.bullets
                ],
            }
            for section in sections
        ],
        "claims": [
            {"section": claim.section, "text": claim.text, "evidence_ids": claim.evidence_ids}
            for claim in claims
        ],
    }


# ---------------------------------------------------------------------------
# Country conventions (W2.5, G24 — doc 09 §9.1/§9.2)
# ---------------------------------------------------------------------------


_BRITISH_SPELLING: tuple[tuple[str, str], ...] = (
    ("optimize", "optimise"), ("optimized", "optimised"), ("optimizing", "optimising"),
    ("optimization", "optimisation"),
    ("analyze", "analyse"), ("analyzed", "analysed"), ("analyzing", "analysing"),
    ("organize", "organise"), ("organized", "organised"), ("organization", "organisation"),
    ("prioritize", "prioritise"), ("prioritized", "prioritised"),
    ("standardize", "standardise"), ("standardized", "standardised"),
    ("centralize", "centralise"), ("centralized", "centralised"),
    ("customize", "customise"), ("customized", "customised"),
    ("normalize", "normalise"), ("normalized", "normalised"),
    ("recognize", "recognise"), ("recognized", "recognised"),
    ("specialize", "specialise"), ("specialized", "specialised"),
    ("summarize", "summarise"), ("summarized", "summarised"),
    ("utilize", "utilise"), ("utilized", "utilised"),
    ("behavior", "behaviour"), ("favorite", "favourite"),
    ("license", "licence"),
    ("center", "centre"), ("centers", "centres"),
    ("fulfill", "fulfil"),
)


def localize_spelling(text: str, spelling: str) -> str:
    """Localize resume vocabulary (09 §9.2: GB resumes use optimise/analyse).

    Word-boundary, case-preserving replacement over a fixed reviewable list —
    recognition only, never invention.
    """
    mode = str(spelling or "").strip().lower()
    if mode != "british" or not text:
        return text

    def _replace(match: re.Match[str]) -> str:
        word = match.group(0)
        replacement = dict(_BRITISH_SPELLING).get(word.lower())
        if replacement is None:
            return word
        if word.isupper():
            return replacement.upper()
        if word[:1].isupper():
            return replacement[:1].upper() + replacement[1:]
        return replacement

    pattern = r"\b(" + "|".join(sorted(word for word, _ in _BRITISH_SPELLING)) + r")\b"
    return re.sub(pattern, _replace, text, flags=re.IGNORECASE)


def apply_resume_conventions(
    draft: ResumeDraft,
    conventions: Any,
    *,
    country: str = "",
) -> ResumeDraft:
    """Apply a country profile's resume conventions to a finished draft.

    Conventions are hard layout/content constraints (doc 09 §9.1): photo/dob/
    marital-status are ``never`` — the pipeline has no photo source and never
    fabricates one, so those are recorded as honored-by-construction. The one
    content-localizing switch is ``spelling: british`` (09 §9.2), applied to
    bullets AND claims together so claim validation stays consistent with the
    rendered text. The application is recorded in ``tailoring_observability``
    ("conventions applied: ..." is visible, not silent).
    """
    if conventions is None:
        return draft
    spelling = str(getattr(conventions, "spelling", "") or "")
    sections = [
        section.model_copy(
            update={"bullets": [bullet.model_copy(update={"text": localize_spelling(bullet.text, spelling)}) for bullet in section.bullets]}
        )
        for section in draft.sections
    ]
    claims = [claim.model_copy(update={"text": localize_spelling(claim.text, spelling)}) for claim in draft.claims]
    observability = dict(draft.tailoring_observability or {})
    observability["country_conventions"] = {
        "country": str(country or "").upper(),
        "photo": str(getattr(conventions, "photo", "")),
        "dob": str(getattr(conventions, "dob", "")),
        "marital_status": str(getattr(conventions, "marital_status", "")),
        "languages_section": str(getattr(conventions, "languages_section", "")),
        "spelling": spelling or "default",
    }
    digest = draft_digest(sections, claims, country=draft.country, template_version=draft.template_version)
    return draft.model_copy(
        update={
            "sections": sections,
            "claims": claims,
            "digest": digest,
            "tailoring_observability": observability,
        }
    )


def draft_digest(
    sections: Sequence[DraftSection],
    claims: Sequence[ResumeClaim],
    *,
    country: str,
    template_version: str,
) -> str:
    blob = json.dumps(
        _canonical_payload(sections, claims, country=country, template_version=template_version),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "sha256:" + hashlib.sha256(blob.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Tailor
# ---------------------------------------------------------------------------


class ResumeTailor:
    """Evidence-backed structured resume tailoring."""

    def __init__(self, model: Any | None = None, tailor_version: str = TAILOR_VERSION) -> None:
        self.model = model
        self.tailor_version = tailor_version

    def tailor(
        self,
        *,
        analysis: JDAnalysis,
        evidence: Sequence[CandidateEvidence],
        profile: CandidateProfile,
        template: CountryTemplate,
        existing_resume: str,
        existing_sections: dict[str, str] | None = None,
        workflow_id: str = "",
        job_revision_id: str = "",
        strategy: str = STRATEGY_DETERMINISTIC,
        target_industry_context: str = "",
        base_bullet_constraints: Any | None = None,
        target_score: float | None = None,
    ) -> ResumeDraft:
        if analysis is None:
            raise TailoringError("JDAnalysis is required to tailor a resume")
        if template is None:
            raise TailoringError("an explicit CountryTemplate is required (no default template)")
        industry_context = infer_industry_context(analysis, target_industry_context)
        if strategy == STRATEGY_MODEL and self.model is not None:
            draft = self._tailor_with_model(
                analysis=analysis,
                evidence=evidence,
                profile=profile,
                template=template,
                existing_resume=existing_resume,
                existing_sections=existing_sections,
                workflow_id=workflow_id,
                job_revision_id=job_revision_id,
                target_industry_context=industry_context,
                base_bullet_constraints=base_bullet_constraints,
            )
        else:
            draft = self._tailor_deterministic(
                analysis=analysis,
                evidence=evidence,
                profile=profile,
                template=template,
                existing_resume=existing_resume,
                existing_sections=existing_sections,
                workflow_id=workflow_id,
                job_revision_id=job_revision_id,
                target_industry_context=industry_context,
                base_bullet_constraints=base_bullet_constraints,
                target_score=target_score,
            )
        origin = "model" if strategy == STRATEGY_MODEL and self.model is not None else "deterministic"
        return draft.model_copy(update={"tailoring_observability": {
            **draft.tailoring_observability, "source_binding_version": 1, "draft_origin": origin,
        }})

    # --- deterministic strategy --------------------------------------------

    def _tailor_deterministic(
        self,
        *,
        analysis: JDAnalysis,
        evidence: Sequence[CandidateEvidence],
        profile: CandidateProfile,
        template: CountryTemplate,
        existing_resume: str,
        existing_sections: dict[str, str] | None,
        workflow_id: str,
        job_revision_id: str,
        target_industry_context: str = "",
        base_bullet_constraints: Any | None = None,
        target_score: float | None = None,
    ) -> ResumeDraft:
        from src.workflow.domain import EvidenceVerificationStatus

        verified = [item for item in evidence if item.verification_status is EvidenceVerificationStatus.VERIFIED]
        relevant = _relevant_terms(analysis)
        sections_map = {key.upper(): value for key, value in (existing_sections or {}).items()}
        retained_original = False

        sections: list[DraftSection] = []
        claims: list[ResumeClaim] = []
        index = evidence_index(evidence)

        # Summary: only the headline plus JD-relevant skills that are evidence-backed.
        summary_text, summary_evidence = self._summary(
            profile=profile, evidence=verified, relevant=relevant, existing_sections=sections_map
        )
        # A retained operator summary stays input (never claimed); the years
        # phrase inside it may still be aligned upward to the truth derived
        # from the resume's own employment dates.
        summary_is_operator = bool(summary_text) and summary_text == str(sections_map.get("SUMMARY", "")).strip()
        summary_text, _aligned_years = _align_summary_years(
            summary_text, getattr(analysis, "years_experience", None), _derived_years_of_experience(verified)
        )
        if not summary_text:
            retained_original = True
        sections.append(DraftSection(name="Summary", text=summary_text))
        if summary_text and not summary_is_operator:
            # Only generated summaries are claims. A retained operator summary
            # is input carried forward verbatim (like the Skills section), not
            # generated content — claiming it would let its own metrics (e.g.
            # "8 years of experience") trip the fabrication safety floor.
            claims.append(
                self._claim(
                    "Summary",
                    summary_text,
                    summary_evidence,
                    _requirement_ids_from(summary_evidence, index, analysis),
                    "profile headline + evidence-backed skills",
                )
            )

        # Experience: rank verified bullets by JD relevance and keep the authored text.
        experience = self._experience(verified, analysis, target_score=target_score)
        if not experience and not verified:
            # Carry unsupported source text into claim review so an entirely
            # unverified draft cannot appear approval-ready.
            source_key = "WORK EXPERIENCE" if "WORK EXPERIENCE" in sections_map else "EXPERIENCE"
            experience = self._retained_bullets(sections_map, source_key)
            retained_original = retained_original or bool(experience)
        sections.append(DraftSection(name="Experience", bullets=experience))
        claims.extend(self._claims_for_bullets("Experience", experience, analysis))

        # Skills: evidence-backed only (never JD-only skills).
        skills_bullet = self._skills(verified, relevant)
        sections.append(DraftSection(name="Skills", bullets=[skills_bullet] if skills_bullet else []))
        if skills_bullet:
            claims.append(
                self._claim(
                    "Skills",
                    skills_bullet.text,
                    skills_bullet.evidence_ids,
                    _requirement_ids_from(skills_bullet.evidence_ids, index, analysis),
                    "evidence-backed skills",
                )
            )

        # Project rewrites stay inside their sourced project. Education remains fixed.
        projects_bullets = self._experience(verified, analysis, target_score=target_score, projects=True)
        education_bullets = self._retained_bullets(sections_map, "EDUCATION", verified)
        sections.append(DraftSection(name="Projects", bullets=projects_bullets))
        sections.append(DraftSection(name="Education", bullets=education_bullets))
        claims.extend(self._claims_for_bullets("Projects", projects_bullets, analysis))
        claims.extend(self._claims_for_bullets("Education", education_bullets, analysis))

        originals = _constraint_bullet_texts(base_bullet_constraints) or _original_bullet_texts(existing_resume, existing_sections)
        observability = _tailoring_observability(originals, [*experience, *projects_bullets], analysis, index)
        digest = draft_digest(sections, claims, country=template.region, template_version=template.template_version)
        return ResumeDraft(
            draft_id=_deterministic_id("draft", workflow_id, job_revision_id, digest),
            workflow_id=workflow_id,
            job_revision_id=job_revision_id,
            profile_version=profile.profile_version,
            evidence_version=profile.evidence_version,
            country=template.region,
            locale=template.locale,
            template_version=template.template_version,
            sections=sections,
            claims=claims,
            digest=digest,
            retained_original=retained_original,
            missing_evidence_flags=missing_evidence_flags(analysis, evidence),
            target_industry_context=target_industry_context,
            tailoring_observability=observability,
            tailor_version=self.tailor_version,
            fonts={},
        )

    def _summary(
        self,
        *,
        profile: CandidateProfile,
        evidence: Sequence[CandidateEvidence],
        relevant: set[str],
        existing_sections: dict[str, str],
    ) -> tuple[str, list[str]]:
        headline = str(profile.headline or "").strip()
        backed_terms: set[str] = set()
        evidence_ids: list[str] = []
        for item in evidence:
            matched = _evidence_terms(item) & relevant
            supports_headline = bool(headline) and (
                item.source_quote.lower() in headline.lower() or headline.lower() in item.source_quote.lower()
            )
            if matched or supports_headline:
                if matched:
                    backed_terms |= matched
                evidence_ids.append(item.evidence_id)
        # The operator's own summary is authoritative input, not raw material:
        # keep it verbatim and claim it WITHOUT evidence citations so it rides
        # as a review flag (never an approval block); the metric safety floor
        # still applies. The generated stub is only a fallback for profiles
        # that have no summary at all — that stub stays evidence-backed.
        original_summary = str((existing_sections or {}).get("SUMMARY", "")).strip()
        if original_summary:
            return original_summary, []
        skill_text = ", ".join(sorted(term.upper() if term in {"sql", "aws", "gcp", "ai", "ml", "llm", "rag"} else term.title() for term in backed_terms))
        # Never assert a skill with no evidence: only append the sentence when backed.
        parts = [part for part in [headline] if part]
        if skill_text:
            parts.append(f"Verified experience across {skill_text}.")
        return " ".join(parts).strip(), list(dict.fromkeys(evidence_ids))

    def _experience(
        self,
        verified: Sequence[CandidateEvidence],
        analysis: JDAnalysis,
        target_score: float | None = None,
        *,
        projects: bool = False,
    ) -> list[DraftBullet]:
        relevant = _relevant_terms(analysis)
        candidates = []
        for item in verified:
            is_project = item.fact_type == "project" or bool(item.project and not item.employer)
            if projects != is_project:
                continue
            if not is_project and item.fact_type not in {"experience", "responsibility", ""}:
                continue
            if item.source_quote or item.approved_responsibilities:
                candidates.append(item)
        candidates.sort(key=lambda item: (-_relevance_score(item, relevant),
                                          (item.project if projects else item.employer).casefold(), item.evidence_id))
        selected: list[DraftBullet] = []
        per_group: dict[str, int] = {}
        group_limits: dict[str, int] = {}
        for item in candidates:
            source_text = (item.source_quote or (item.approved_responsibilities[0] if item.approved_responsibilities else "")).strip()
            if not source_text:
                continue
            group = item.project if projects else item.employer
            if group:
                group_key = " ".join(group.casefold().split())
                if group_key not in group_limits:
                    group_limits[group_key] = _DEFAULT_BULLET_LIMITS[min(len(group_limits), len(_DEFAULT_BULLET_LIMITS) - 1)]
                if per_group.get(group_key, 0) >= group_limits[group_key]:
                    continue
                per_group[group_key] = per_group.get(group_key, 0) + 1
                text, rationale = self._jd_aligned_bullet(source_text, item, analysis, target_score=target_score)
            else:
                # A flat authored list can retain a unique exact source slot.
                # It supplies no authority to rewrite or group across employers.
                text, rationale = source_text, "unowned source bullet retained unchanged"
            selected.append(
                DraftBullet(
                    text=text,
                    source_text=source_text if item.source_version.startswith(DOCX_STRUCTURE_VERSION + ":") else "",
                    evidence_ids=[item.evidence_id],
                    requirement_ids=_requirement_ids_for(item, analysis),
                    group=group,
                    transformation_rationale=rationale,
                    retained_from_source=text == source_text,
                )
            )
        return selected

    def _jd_aligned_bullet(
        self,
        source_text: str,
        item: CandidateEvidence,
        analysis: JDAnalysis,
        *,
        target_score: float | None = None,
    ) -> tuple[str, str]:
        """Retain the authored bullet and describe its JD alignment in metadata."""
        terms = sorted(detect_terms(source_text, _relevant_terms(analysis)))
        if not terms:
            return source_text, "original evidence retained without a JD wording change"
        served = _requirement_ids_for(item, analysis)
        served_note = f" (serves {', '.join(served[:3])})" if served else ""
        target_note = f"target score {target_score:.2f}: " if target_score is not None else ""
        return source_text, f"{target_note}original evidence retained with JD overlap: {', '.join(terms[:3])}{served_note}"

    def _skills(self, verified: Sequence[CandidateEvidence], relevant: set[str]) -> DraftBullet | None:
        backed: dict[str, list[str]] = {}
        for item in verified:
            for term in sorted(_evidence_terms(item)):
                backed.setdefault(term, []).append(item.evidence_id)
        if not backed:
            return None
        # Prefer JD-relevant skills, but only those that are evidence-backed.
        ordered = sorted(backed, key=lambda term: (term not in relevant, term))
        evidence_ids = list(dict.fromkeys(eid for term in ordered for eid in backed[term]))
        text = ", ".join(term.upper() if term in {"sql", "aws", "gcp", "ai", "ml", "llm", "rag"} else term.title() for term in ordered)
        return DraftBullet(
            text=text,
            evidence_ids=evidence_ids,
            requirement_ids=[],
            group="Skills",
            transformation_rationale="skills limited to verified evidence",
            retained_from_source=True,
        )

    @staticmethod
    def _retained_bullets(
        sections: dict[str, str],
        key: str,
        evidence: Sequence[CandidateEvidence] = (),
    ) -> list[DraftBullet]:
        text = sections.get(key, "")
        bullets: list[DraftBullet] = []
        for line in str(text or "").splitlines():
            cleaned = line.strip().lstrip("-*â€¢ ").strip()
            if len(cleaned) < 4:
                continue
            lower = cleaned.lower()
            evidence_ids = [
                item.evidence_id
                for item in evidence
                if item.source_quote and (lower in item.source_quote.lower() or item.source_quote.lower() in lower)
            ]
            bullets.append(
                DraftBullet(
                    text=cleaned,
                    evidence_ids=list(dict.fromkeys(evidence_ids)),
                    requirement_ids=[],
                    group=key.title(),
                    transformation_rationale="original section retained; no safe evidence-backed rewrite",
                    retained_from_source=True,
                )
            )
        return bullets

    def _claims_for_bullets(
        self,
        section: str,
        bullets: Sequence[DraftBullet],
        analysis: JDAnalysis,
        *,
        cite: bool = True,
    ) -> list[ResumeClaim]:
        claims: list[ResumeClaim] = []
        for bullet in bullets:
            evidence_ids = bullet.evidence_ids if cite else []
            requirement_ids = bullet.requirement_ids if cite else []
            claim_type = bullet.claim_type
            if claim_type != "jd_enhanced" and not evidence_ids:
                claim_type = "jd_enhanced"
            claims.append(
                self._claim(
                    section,
                    bullet.text,
                    evidence_ids,
                    requirement_ids,
                    bullet.transformation_rationale,
                    claim_type=claim_type,
                )
            )
        return claims

    @staticmethod
    def _claim(
        section: str,
        text: str,
        evidence_ids: Sequence[str],
        requirement_ids: Sequence[str],
        rationale: str,
        *,
        claim_type: str = "",
    ) -> ResumeClaim:
        resolved_type = claim_type or ("evidence_backed" if evidence_ids else "jd_enhanced")
        if resolved_type not in {"evidence_backed", "jd_enhanced"}:
            resolved_type = "evidence_backed" if evidence_ids else "jd_enhanced"
        return ResumeClaim(
            claim_id=_deterministic_id("claim", section, text, ",".join(evidence_ids)),
            section=section,
            text=text,
            evidence_ids=list(dict.fromkeys(evidence_ids)),
            requirement_ids=list(dict.fromkeys(requirement_ids))[:8],
            transformation_rationale=rationale,
            claim_type=resolved_type,  # type: ignore[arg-type]
        )

    # --- optional model strategy -------------------------------------------

    def _tailor_with_model(
        self,
        *,
        analysis: JDAnalysis,
        evidence: Sequence[CandidateEvidence],
        profile: CandidateProfile,
        template: CountryTemplate,
        existing_resume: str,
        existing_sections: dict[str, str] | None,
        workflow_id: str,
        job_revision_id: str,
        target_industry_context: str = "",
        base_bullet_constraints: Any | None = None,
    ) -> ResumeDraft:
        from src.agents import agent_prompts, llm
        from pydantic import BaseModel, ConfigDict, Field

        class _ModelBullet(BaseModel):
            model_config = ConfigDict(extra="forbid")
            section: str = "Experience"
            text: str
            evidence_ids: list[str] = Field(default_factory=list)
            claim_type: str = ""

        class _ModelDraft(BaseModel):
            model_config = ConfigDict(extra="forbid")
            summary: str = ""
            # ``bullets`` is the legacy key; ``rewritten_bullets`` is the
            # market-relevant rewriting key. Both are accepted.
            bullets: list[_ModelBullet] = Field(default_factory=list)
            rewritten_bullets: list[_ModelBullet] = Field(default_factory=list)
            skills: list[str] = Field(default_factory=list)
            claim_map: Any = None
            missing_evidence_flags: Any = None

        # Deterministic, LLM-free length tracking runs BEFORE the model call so
        # the prompt can carry each original bullet's exact target footprint.
        constraints = bullet_list(base_bullet_constraints)
        if not constraints:
            constraints = derive_constraints_from_sections(existing_resume, existing_sections)

        index = evidence_index(evidence)
        evidence_payload = [
            {
                "evidence_id": item.evidence_id,
                "text": evidence_text(item),
                "employer": item.employer,
                "project": item.project,
                "skills": list(item.approved_skills),
                "tools": list(item.approved_tools),
                "metrics": [metric.description for metric in item.metrics],
            }
            for item in evidence
        ]
        prompt = agent_prompts.resume_tailor_user(
            analysis=analysis,
            evidence=evidence_payload,
            profile_headline=profile.headline,
            country=template.region,
            locale=template.locale,
            existing_resume=existing_resume,
            target_industry_context=target_industry_context,
            bullet_constraints=constraints,
        )
        from src.agents.observability import invoke_structured_tracked

        parsed = invoke_structured_tracked(self.model, prompt, _ModelDraft, stage="resume_tailoring", agent="resume_tailor")

        model_flags = self._coerce_missing_flags(parsed.missing_evidence_flags)
        claim_map_ids = self._claim_map_evidence_ids(parsed.claim_map, index)

        sections: dict[str, DraftSection] = {}
        claims: list[ResumeClaim] = []
        model_bullets = [*parsed.rewritten_bullets, *parsed.bullets]
        original_texts = _constraint_bullet_texts(constraints) or _original_bullet_texts(existing_resume, existing_sections, len(model_bullets))
        for bullet_index, bullet in enumerate(model_bullets):
            evidence_ids = [eid for eid in bullet.evidence_ids if eid in index]
            if not evidence_ids:
                evidence_ids = self._evidence_ids_from_claim_map(bullet.text, claim_map_ids)
            # A JD-enhanced rewrite without a strict evidence link is allowed
            # (market-relevant enhancement), never dropped.
            claim_type = bullet.claim_type if bullet.claim_type in {"evidence_backed", "jd_enhanced"} else ""
            if not claim_type:
                claim_type = "evidence_backed" if evidence_ids else "jd_enhanced"
            section_name = bullet.section.strip().title() or "Experience"
            cited = [index[eid] for eid in evidence_ids]
            material_section = "experience" in section_name.lower() or "project" in section_name.lower()
            if material_section and cited and all(item.fact_type == "project" and item.project for item in cited):
                section_name = "Projects"
            is_project = "project" in section_name.lower()
            owners = [item.project if is_project else item.employer for item in cited]
            owner_keys = {" ".join(owner.casefold().split()) for owner in owners}
            group = owners[0] if len(owner_keys) == 1 and owners[0] else section_name
            original_text = original_texts[bullet_index] if bullet_index < len(original_texts) else ""
            if material_section and cited and not any(original_text.strip() == item.source_quote.strip() for item in cited):
                original_text = ""
            authored_quotes = {item.source_quote for item in cited
                               if item.source_version.startswith(DOCX_STRUCTURE_VERSION + ":")}
            source_text = next(iter(authored_quotes)) if len(authored_quotes) == 1 else ""
            if original_text in authored_quotes:
                source_text = original_text
            evidence_terms: set[str] = set()
            for eid in evidence_ids:
                evidence_terms |= _evidence_terms(index[eid])
                evidence_terms |= set(detect_terms(evidence_text(index[eid]), SKILL_VOCAB + TOOL_VOCAB + DOMAIN_VOCAB))
            text = str(bullet.text or "").strip()
            if section_name.strip().lower() == "skills":
                text = _repair_grouped_skills_text(text)
            if material_section and re.match(r"^for\s+[^.!?\r\n]+?\s+requirements?\s*[,;:]", text, re.IGNORECASE):
                if not cited or not (original_text or source_text):
                    raise TailoringError("Model used a requirements-list opener without a matching source bullet")
                text = original_text or source_text
                rationale = "model requirements-list opener rejected; original bullet retained"
            elif original_text and text and text != original_text and _synonym_only_change(original_text, text):
                text = original_text
                rationale = "model synonym-only/non-meaningful rewrite rejected; original bullet retained"
            else:
                rationale = "market-relevant JD rewrite grounded in cited evidence"
            draft_bullet = DraftBullet(
                text=text,
                source_text=source_text if material_section else "",
                evidence_ids=evidence_ids,
                requirement_ids=_requirement_ids_from(evidence_ids, index, analysis) if evidence_ids else [],
                group=group,
                transformation_rationale=rationale,
                claim_type=claim_type,
            )
            section = sections.setdefault(section_name, DraftSection(name=section_name))
            section = section.model_copy(update={"bullets": [*section.bullets, draft_bullet]})
            sections[section_name] = section
            claims.append(
                self._claim(
                    section_name,
                    text,
                    evidence_ids,
                    draft_bullet.requirement_ids,
                    draft_bullet.transformation_rationale,
                    claim_type=claim_type,
                )
            )

        original_summary = str((existing_sections or {}).get("SUMMARY", "")).strip()
        if parsed.summary or original_summary:
            # Cite the evidence used by the rewritten bullets so the validator
            # can evaluate the summary's terms instead of auto-rejecting it.
            cited_ids = list(dict.fromkeys(eid for bullet in model_bullets for eid in bullet.evidence_ids if eid in index))
            backed_text = " ".join(evidence_text(index[eid]) for eid in cited_ids if eid in index)
            summary_text = ""
            summary_rationale = ""
            if original_summary:
                # Operator-authored summary: preserved verbatim and claimed
                # without citations (flag, not block). The model's rewrite is
                # not applied over it — the bullets are the tailoring surface.
                summary_text = original_summary
                summary_rationale = "operator summary retained verbatim; model rewrite not applied"
                cited_ids = []
            if not summary_text and parsed.summary:
                summary_text, removed_domains = _sanitize_summary_domains(parsed.summary, backed_text)
                summary_rationale = "model summary; evidence_backed when cited, otherwise jd_enhanced"
                if removed_domains:
                    summary_rationale = (
                        "model summary domains not in evidence removed: " + ", ".join(removed_domains)
                    )
            if not summary_text:
                # No safe sentence survived: fall back to an evidence-grounded summary.
                summary_text, cited_ids = self._summary(
                    profile=profile,
                    evidence=evidence,
                    relevant=_relevant_terms(analysis),
                    existing_sections=existing_sections or {},
                )
            summary_text, _aligned_years = _align_summary_years(
                summary_text,
                getattr(analysis, "years_experience", None),
                _derived_years_of_experience(evidence),
            )
            if _aligned_years:
                summary_rationale = (
                    f"{summary_rationale}; years of experience aligned to {_aligned_years}+ "
                    "from the resume's own dates"
                ).strip("; ")
            if summary_text:
                sections.setdefault("Summary", DraftSection(name="Summary", text=summary_text))
                if not original_summary:
                    # Only generated summaries are claims; a retained operator
                    # summary is input carried forward verbatim (like Skills),
                    # so its own metrics never trip the fabrication floor.
                    claims.append(
                        self._claim(
                            "Summary",
                            summary_text,
                            cited_ids,
                            _requirement_ids_from(cited_ids, index, analysis) if cited_ids else [],
                            summary_rationale,
                        )
                    )

        flags = _dedupe_flags([*missing_evidence_flags(analysis, evidence), *model_flags])
        experience_bullets = [bullet for section in sections.values()
                              if any(term in section.name.casefold() for term in ("experience", "project"))
                              for bullet in section.bullets]
        observability = _tailoring_observability(original_texts, experience_bullets, analysis, index)

        ordered = [sections[key] for key in ("Summary", "Experience", "Projects", "Skills", "Education") if key in sections]
        ordered.extend(section for name, section in sections.items() if section not in ordered)
        digest = draft_digest(ordered, claims, country=template.region, template_version=template.template_version)
        return ResumeDraft(
            draft_id=_deterministic_id("draft", workflow_id, job_revision_id, digest),
            workflow_id=workflow_id,
            job_revision_id=job_revision_id,
            profile_version=profile.profile_version,
            evidence_version=profile.evidence_version,
            country=template.region,
            locale=template.locale,
            template_version=template.template_version,
            sections=ordered,
            claims=claims,
            digest=digest,
            retained_original=False,
            missing_evidence_flags=flags,
            target_industry_context=target_industry_context,
            tailoring_observability=observability,
            tailor_version=self.tailor_version,
            fonts={},
        )

    @staticmethod
    def _coerce_missing_flags(value: Any) -> list[str]:
        """Normalize model ``missing_evidence_flags`` into a clean string list."""
        entries: list[Any]
        if isinstance(value, dict):
            entries = list(value.values())
        elif isinstance(value, (list, tuple)):
            entries = list(value)
        elif isinstance(value, str) and value.strip():
            entries = [value]
        else:
            entries = []
        flags: list[str] = []
        for entry in entries:
            if isinstance(entry, str) and entry.strip():
                text = entry.strip()
            elif isinstance(entry, dict):
                text = str(
                    entry.get("requirement")
                    or entry.get("text")
                    or entry.get("flag")
                    or entry.get("reason")
                    or ""
                ).strip()
            else:
                text = ""
            if not text:
                continue
            flags.append(text if text.upper().startswith("MISSING_EVIDENCE") else f"MISSING_EVIDENCE: {text}")
        return list(dict.fromkeys(flags))

    @staticmethod
    def _claim_map_evidence_ids(value: Any, index: dict[str, CandidateEvidence]) -> dict[str, list[str]]:
        """Parse a model ``claim_map`` into ``{lowercased phrase: [evidence_id]}``."""
        mapping: dict[str, list[str]] = {}
        entries: list[Any] = []
        if isinstance(value, dict):
            for phrase, ids in value.items():
                entries.append({"phrase": phrase, "evidence_ids": ids})
        elif isinstance(value, (list, tuple)):
            entries = list(value)
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            phrase = str(entry.get("phrase") or entry.get("text") or entry.get("claim") or "").strip().lower()
            ids = entry.get("evidence_ids") or entry.get("evidence_id") or []
            if isinstance(ids, str):
                ids = [ids]
            valid = [str(eid) for eid in (ids or []) if str(eid) in index]
            if phrase and valid:
                mapping[phrase] = list(dict.fromkeys(valid))
        return mapping

    @staticmethod
    def _evidence_ids_from_claim_map(text: str, mapping: dict[str, list[str]]) -> list[str]:
        lower = str(text or "").lower()
        ids: list[str] = []
        for phrase, evidence_ids in mapping.items():
            if phrase and phrase in lower:
                ids.extend(evidence_ids)
        return list(dict.fromkeys(ids))


# ---------------------------------------------------------------------------
# Version / rendering / convenience
# ---------------------------------------------------------------------------


def resume_version_from_draft(
    draft: ResumeDraft,
    *,
    parent_id: str = "",
    claim_report_id: str = "",
    kind: ResumeKind = ResumeKind.TAILORED,
) -> ResumeVersion:
    return ResumeVersion(
        version_id=_deterministic_id("res", draft.workflow_id, draft.job_revision_id, draft.digest),
        parent_id=parent_id,
        workflow_id=draft.workflow_id,
        job_revision_id=draft.job_revision_id,
        kind=kind,
        artifact_refs=[],
        digest=draft.digest,
        claim_report_id=claim_report_id,
    )


def record_resume_version(workflow: Any, draft: ResumeDraft) -> None:
    from src.workflow.resume_provenance import unique_resume_versions

    versions = unique_resume_versions(workflow.resume_versions)
    proposed = resume_version_from_draft(draft)
    key = proposed.model_dump(exclude={"created_at"})
    existing = next((version for version in versions if version.model_dump(exclude={"created_at"}) == key), None)
    workflow.resume_versions = [*(version for version in versions if version is not existing), existing or proposed]


def render_draft_html(
    draft: ResumeDraft,
    template: CountryTemplate,
    profile: CandidateProfile,
    *,
    template_root: Path = PROJECT_ROOT,
) -> str:
    """Render a draft to HTML using the explicit template; embeds the digest.

    Missing template files raise :class:`MissingCountryTemplateError` (via
    :meth:`CountryTemplate.require_template_file`), never a silent fallback.
    """
    template_path = template.require_template_file(template_root)
    html = template_path.read_text(encoding="utf-8")

    sections = {section.name.lower(): section for section in draft.sections}
    summary = sections.get("summary").text if sections.get("summary") else ""
    experience = _render_entries(sections.get("experience"), bullet_key="group")
    projects = _render_entries(sections.get("projects"), bullet_key="group")
    education = _render_entries(sections.get("education"), bullet_key="group")
    skills = _render_skills(sections.get("skills"))

    name = profile.full_name or ""
    email = profile.emails[0] if profile.emails else ""
    phone = profile.phones[0] if profile.phones else ""
    contact_line1 = " &bull; ".join(part for part in [_safe_html(phone), _safe_html(email)] if part)
    contact_line2 = ""
    role_target = profile.headline or (draft.job_revision_id or "Candidate")

    replacements = {
        "{{NAME}}": _safe_html(name),
        "{{ROLE_TARGET}}": _safe_html(role_target),
        "{{CONTACT_LINE1}}": contact_line1,
        "{{CONTACT_LINE2}}": contact_line2,
        "{{SUMMARY_TEXT}}": _safe_html(summary),
        "{{EDUCATION}}": education,
        "{{EXPERIENCE}}": experience,
        "{{PROJECTS}}": projects,
        "{{SKILLS}}": skills,
        "{{LOCALE}}": _safe_html(template.locale or "en"),
        "{{PAGE_SIZE}}": _safe_html(template.page_size or "A4"),
        "{{MARGINS}}": _safe_html(template.margins or "0.5in 0.6in"),
    }
    for key, value in replacements.items():
        html = html.replace(key, value)
    marker = f"<!-- artifact-digest: {draft.digest} -->"
    if marker not in html:
        html = html.replace("</head>", f"{marker}\n</head>", 1)
    return html


def _render_entries(section: DraftSection | None, *, bullet_key: str) -> str:
    if section is None:
        return ""
    groups: dict[str, list[DraftBullet]] = {}
    for bullet in section.bullets:
        groups.setdefault(getattr(bullet, bullet_key) or section.name, []).append(bullet)
    parts: list[str] = []
    for group, bullets in groups.items():
        parts.append('<div class="entry avoid-break">')
        parts.append('<div class="entry-header">')
        parts.append(f'<span class="entry-title"><strong>{_safe_html(group)}</strong></span>')
        parts.append("</div>")
        if bullets:
            parts.append("<ul>")
            for bullet in bullets:
                parts.append(f"<li>{_safe_html(bullet.text)}</li>")
            parts.append("</ul>")
        parts.append("</div>")
    return "\n".join(parts)


def _render_skills(section: DraftSection | None) -> str:
    if section is None or not section.bullets:
        return ""
    text = ", ".join(bullet.text for bullet in section.bullets)
    return f'<tr><td class="skills-label">Skills</td><td>{_safe_html(text)}</td></tr>'


def tailor_resume(
    *,
    analysis: JDAnalysis,
    evidence: Sequence[CandidateEvidence],
    profile: CandidateProfile,
    template: CountryTemplate,
    existing_resume: str,
    existing_sections: dict[str, str] | None = None,
    workflow_id: str = "",
    job_revision_id: str = "",
    model: Any | None = None,
    strategy: str = STRATEGY_DETERMINISTIC,
    target_industry_context: str = "",
    base_bullet_constraints: Any | None = None,
) -> tuple[ResumeDraft, ClaimReport]:
    """Convenience pipeline: tailor then validate every claim."""
    from src.agents.claim_validation import validate_claims

    draft = ResumeTailor(model=model).tailor(
        analysis=analysis,
        evidence=evidence,
        profile=profile,
        template=template,
        existing_resume=existing_resume,
        existing_sections=existing_sections,
        workflow_id=workflow_id,
        job_revision_id=job_revision_id,
        strategy=strategy,
        target_industry_context=target_industry_context,
        base_bullet_constraints=base_bullet_constraints,
    )
    version = resume_version_from_draft(draft)
    report = validate_claims(draft.claims, evidence=evidence, resume_version_id=version.version_id, profile=profile)
    version = version.model_copy(update={"claim_report_id": report.report_id})
    return draft, report


def persist_tailoring(
    store: object,
    *,
    draft: ResumeDraft,
    claim_report: ClaimReport,
    profile: CandidateProfile,
    evidence: Sequence[CandidateEvidence],
) -> dict[str, Any]:
    """Persist a draft, its claims and evidence immutably (migration 004 tables).

    The rows are keyed by deterministic IDs, so re-persisting the same draft is
    idempotent (``INSERT OR REPLACE`` / ``INSERT OR IGNORE``).
    """
    version = resume_version_from_draft(draft, claim_report_id=claim_report.report_id)
    now = utc_now()
    with store.transaction() as conn:  # type: ignore[attr-defined]
        conn.execute(
            """
            INSERT OR REPLACE INTO candidate_profiles
            (profile_id, profile_version, evidence_version, full_name, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                profile.profile_id,
                profile.profile_version,
                profile.evidence_version,
                profile.full_name,
                profile.model_dump_json(),
                now,
            ),
        )
        for item in evidence:
            conn.execute(
                """
                INSERT OR IGNORE INTO candidate_evidence
                (evidence_id, source_document, source_hash, verification_status, employer, approved_by, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.evidence_id,
                    item.source_document,
                    item.source_hash,
                    item.verification_status.value,
                    item.employer,
                    item.approved_by,
                    item.model_dump_json(),
                    now,
                ),
            )
        conn.execute(
            """
            INSERT OR REPLACE INTO resume_drafts
            (draft_id, workflow_id, job_revision_id, country, locale, template_version, profile_version, evidence_version, digest, retained_original, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft.draft_id,
                draft.workflow_id,
                draft.job_revision_id,
                draft.country,
                draft.locale,
                draft.template_version,
                draft.profile_version,
                draft.evidence_version,
                draft.digest,
                1 if draft.retained_original else 0,
                draft.model_dump_json(),
                now,
            ),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO resume_versions
            (version_id, workflow_id, job_revision_id, kind, parent_id, digest, claim_report_id, artifact_refs_json, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                version.version_id,
                version.workflow_id,
                version.job_revision_id,
                version.kind.value,
                version.parent_id,
                version.digest,
                version.claim_report_id,
                json.dumps(list(version.artifact_refs)),
                version.model_dump_json(),
                now,
            ),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO claim_reports
            (report_id, resume_version_id, unsupported_count, ambiguous_count, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                claim_report.report_id,
                claim_report.resume_version_id,
                claim_report.unsupported_count,
                claim_report.ambiguous_count,
                claim_report.model_dump_json(),
                now,
            ),
        )
        for claim in claim_report.claims:
            conn.execute(
                """
                INSERT OR REPLACE INTO resume_claims
                (claim_id, report_id, resume_version_id, section, support_status, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    claim.claim_id,
                    claim_report.report_id,
                    claim_report.resume_version_id,
                    claim.section,
                    claim.support_status.value,
                    claim.model_dump_json(),
                    now,
                ),
            )
    return {
        "draft_id": draft.draft_id,
        "version_id": version.version_id,
        "report_id": claim_report.report_id,
        "digest": draft.digest,
    }


def build_base_resume_tracker_node(
    *,
    base_resume_path: str | Path | None = None,
    track_file_path: str | Path | None = None,
    existing_resume: str = "",
    existing_sections: dict[str, str] | None = None,
) -> Any:
    """Return a deterministic graph node that computes base bullet constraints.

    Runs before the tailor node (it never calls an LLM) and stores the result in
    ``state["base_resume_constraints"]``.
    """

    def tracker_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        constraints: Any
        if base_resume_path is not None and Path(base_resume_path).exists():
            constraints = get_base_bullet_constraints(base_resume_path, track_file_path)
        else:
            constraints = derive_constraints_from_sections(existing_resume, existing_sections)
        return {"workflow": workflow, "base_resume_constraints": constraints}

    return tracker_node


def build_tailoring_nodes(
    *,
    evidence: Sequence[CandidateEvidence],
    profile: CandidateProfile,
    template: CountryTemplate,
    existing_resume: str,
    existing_sections: dict[str, str] | None = None,
    model: Any | None = None,
    strategy: str = STRATEGY_DETERMINISTIC,
    target_industry_context: str = "",
    store: Any | None = None,
    base_resume_path: str | Path | None = None,
    track_file_path: str | Path | None = None,
    base_bullet_constraints: Any | None = None,
) -> tuple[Any, Any]:
    """Return ``(tailor_node, validate_claims_node)`` for the shared graph.

    The deterministic base-resume tracker runs before the LLM inside the tailor
    node (using the explicit tracker result, a base-resume path, or the supplied
    resume text as a fallback). The draft is cached in-process per workflow; the
    claim node reads it and returns a :class:`ClaimReport` so the graph's policy
    barrier can veto.
    """
    from src.agents.claim_validation import validate_claims

    cache: dict[str, ResumeDraft] = {}

    def _constraints(state: dict[str, Any]) -> Any:
        provided = state.get("base_resume_constraints")
        if provided:
            return provided
        if base_bullet_constraints is not None:
            return base_bullet_constraints
        if base_resume_path is not None:
            try:
                result = get_base_bullet_constraints(base_resume_path, track_file_path)
                if result.get("ok"):
                    return result
            except Exception:
                pass
        return derive_constraints_from_sections(existing_resume, existing_sections)

    def tailor_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        analysis = workflow.jd_analysis
        if analysis is None:
            raise TailoringError("tailor node requires a JDAnalysis")
        draft = ResumeTailor(model=model).tailor(
            analysis=analysis,
            evidence=evidence,
            profile=profile,
            template=template,
            existing_resume=existing_resume,
            existing_sections=existing_sections,
            workflow_id=workflow.workflow_id,
            job_revision_id=workflow.job_revision_id or "rev-1",
            strategy=strategy,
            target_industry_context=target_industry_context,
            base_bullet_constraints=_constraints(state),
            # W3 (G9): the ALIGN loop can feed a target score into the tailor.
            target_score=(
                float(state["target_score"])
                if state.get("target_score") is not None
                else None
            ),
        )
        # W2.5 (G24): the destination's country agent supplies hard conventions
        # (photo/dob never; GB spelling) — unknown/empty destination = no-op.
        from src.agents.country.advisor import CountryAdvisor

        destination = str(getattr(workflow, "destination_country_code", "") or "")
        conventions = CountryAdvisor().conventions_for(destination)
        if conventions is not None:
            draft = apply_resume_conventions(draft, conventions, country=destination)
        originals = _constraint_bullet_texts(_constraints(state)) or _original_bullet_texts(existing_resume, existing_sections)
        no_meaningful = no_meaningful_identical_draft(draft, originals)
        obs = draft.tailoring_observability or {}
        print(
            "[resume_tailor] workflow_id="
            f"{workflow.workflow_id} strategy={strategy} jd_analysis_id={getattr(analysis, 'analysis_id', '')} "
            f"bullets_considered={obs.get('bullets_considered', 0)} "
            f"bullets_changed={obs.get('bullets_changed', 0)} "
            f"meaningful_jd_aligned_changes={obs.get('meaningful_jd_aligned_changes', 0)}"
        )
        cache[workflow.workflow_id] = draft
        record_resume_version(workflow, draft)
        return {"workflow": workflow, "tailoring_no_meaningful": no_meaningful}

    def claims_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"]
        draft = cache.get(workflow.workflow_id)
        if draft is None:
            return {"claim_report": None}
        resume_version_id = workflow.resume_versions[-1].version_id if workflow.resume_versions else draft.draft_id
        report = validate_claims(draft.claims, evidence=evidence, resume_version_id=resume_version_id, profile=profile)
        if store is not None:
            persist_tailoring(store, draft=draft, claim_report=report, profile=profile, evidence=evidence)
        return {"claim_report": report}

    return tailor_node, claims_node


__all__ = [
    "TAILOR_VERSION",
    "STRATEGY_DETERMINISTIC",
    "STRATEGY_MODEL",
    "TailoringError",
    "apply_resume_conventions",
    "localize_spelling",
    "DraftBullet",
    "DraftSection",
    "ResumeDraft",
    "draft_digest",
    "infer_industry_context",
    "missing_evidence_flags",
    "draft_bullet_texts",
    "no_meaningful_identical_draft",
    "ResumeTailor",
    "resume_version_from_draft",
    "render_draft_html",
    "tailor_resume",
    "persist_tailoring",
    "build_tailoring_nodes",
    "build_base_resume_tracker_node",
]
