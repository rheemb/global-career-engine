"""Bounded JD-analysis agent (Phase 4).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/jd_analysis.py``.

:class:`JDAnalysisAgent` turns a *validated* :class:`JDExtractionResult` into a
typed :class:`~workflow.domain.JDAnalysis`. It has no browser, send, or
profile-mutation tools; it only reads already-extracted JD text and returns
requirements, skills, tools, responsibilities, seniority, and explicit
unknowns.

Two paths exist:

- Deterministic (default, no model): a transparent heuristic pass over the JD
  text. It always cites real JD spans and never fabricates content.
- Model-assisted (injected model): the model is asked for a bounded JSON
  schema. Output is normalized and schema-validated through
  :mod:`agents.llm`, so malformed or schema-invalid output raises a typed
  :class:`~agents.llm.LLMOutputError` instead of being accepted.

In both paths, skills introduced with "e.g." / "such as" are marked
``is_example`` and downgraded to ``PREFERRED`` so they are never treated as
individually mandatory requirements.
"""

from __future__ import annotations

import re
import time
from typing import Any, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.agents import agent_prompts, llm
from src.workflow.domain import (
    JDAnalysis,
    JDExtractionResult,
    JDExtractionStatus,
    JDRequirement,
    RequirementKind,
)

ANALYZER_VERSION = "jd-analyst/v2"
#: W1 (gap G5): analyzer v2 classifies every detected line and *excludes*
#: compensation/benefits/boilerplate/EEO lines from requirements at the source.
#: The spec (03 §3.1) names the category set; ``excluded_categories`` keeps the
#: counts so the exclusion is visible, never silent.
CATEGORIES: tuple[str, ...] = ("requirement", "preferred", "responsibility", "benefits", "boilerplate", "eeoc")

# Explicit exclusion vocabularies (audit G5 — the owner's Visa JD paste: a
# benefits paragraph and EEO language became "requirements"). These only
# recognize terms that already appear in the JD text.
_BENEFITS_RE = re.compile(
    r"\b(401\s*\(?k\)?|403b|roth|pension|retirement plan|fsa|hsa|hra|"
    r"medical(?! leave)|dental|vision|health (?:insurance|plan|coverage)|"
    r"life insurance|disability insurance|paid time off|pto\b|paid vacation|"
    r"vacation days|sick days|paid holidays?|parental leave|tuition reimbursement|"
    r"wellness|gym membership|commuter benefits|employee discount|equity|"
    r"stock options|rsus?|espp|sign[- ]on bonus|annual bonus|performance bonus|"
    r"compensation package|may be eligible|eligibility for benefits|"
    r"base pay|salary|"
    # Multi-country vocabulary nod (doc 09): Dutch compensation terms appear in
    # NL postings mixed with English (the benchmark's non-English-mixed row).
    r"pensioen|salaris|reiskosten)",
    re.IGNORECASE,
)
_EEO_RE = re.compile(
    r"\b(equal (?:employment )?opportunit\w+|eoe\b|affirmative action|"
    r"applicants? (?:will receive|are considered)|consideration for employment|"
    r"without regard to|race,? color,? religion|national origin|"
    r"protected veteran|veteran status|genetic information|"
    r"reasonable accommodation|drug[- ]free workplace|background check)",
    re.IGNORECASE,
)
_BOILERPLATE_HINT_RE = re.compile(
    r"\b(we are unable to sponsor|unable to provide (?:work|visa) sponsorship|"
    r"(?<!\w)(?:us|u\.s\.|uk|gb|nl|de) (?:citizens?(?:hip)?|persons?|persons) (?:only|currently)|"
    r"authorization to work|eligible to work|right to work)",
    re.IGNORECASE,
)

# Explicit, reviewable vocabularies. None of these invent content; they only
# recognize terms that already appear in the JD text.
_SKILL_TERMS: tuple[str, ...] = (
    "python", "sql", "r", "java", "scala", "go", "javascript", "typescript",
    "pyspark", "pandas", "numpy", "spark", "hadoop", "kafka", "airflow", "dbt",
    "machine learning", "deep learning", "data science", "statistics",
    "data engineering", "analytics", "etl", "elt", "data modeling",
    "clinical trial", "clinical trials", "clinical development", "data sciences",
    "data standards", "data analysis", "data analyses", "operational decision support",
)
_TOOL_TERMS: tuple[str, ...] = (
    "aws", "azure", "gcp", "snowflake", "databricks", "redshift", "bigquery",
    "docker", "kubernetes", "terraform", "tableau", "power bi", "looker",
    "git", "jenkins", "postgres", "mongodb", "athena", "glue", "lambda",
    "cdash", "sdtm", "gcp", "ich", "sop", "sops",
)
_DOMAIN_TERMS: tuple[str, ...] = (
    "data pipeline", "data pipelines", "data warehouse", "data lake",
    "data governance", "governance", "compliance", "finance", "fintech",
    "healthcare", "insurance", "e-commerce", "saas", "llm", "ai", "machine learning",
    "clinical trial", "clinical trials", "clinical development", "protocol",
    "study startup", "study conduct", "study close-out", "good clinical practice",
    "good clinical practices", "federal regulations", "local regulations",
)

_ALL_TERMS: tuple[str, ...] = tuple(dict.fromkeys(_SKILL_TERMS + _TOOL_TERMS + _DOMAIN_TERMS))

_REQUIRED_CUES = re.compile(
    r"\b(required|requirements?|must|minimum|need(?:ed)?|proficien\w*|expertise|strong|"
    r"demonstrated|experience with|knowledge of|familiar|ability to|degree|years?)\b",
    re.IGNORECASE,
)
_PREFERRED_CUES = re.compile(
    r"\b(preferred|nice to have|bonus|desired|ideally|advantage|preferably|a plus|plus)\b",
    re.IGNORECASE,
)
_EXAMPLE_CUES = re.compile(r"(?:\be\.g\.|\beg\b|such as|for example|including|i\.e\.)", re.IGNORECASE)
_RESPONSIBILITY_CUES = re.compile(
    r"^\s*(build|design|develop|own|lead|partner|collaborate|maintain|deliver|manage|"
    r"create|implement|drive|support|analy[sz]e|define|execute|scale|optimi[sz]e|monitor|"
    r"deploy|improve|work with|help|ensure|provide|write|model|architect)\b",
    re.IGNORECASE,
)
_REQUIREMENT_HEADING = re.compile(
    r"^(requirements?|qualifications?|minimum qualifications|basic qualifications|"
    r"preferred qualifications|what you'?ll need|what you'?ll bring|what we'?re looking for|who you are|"
    r"what you bring|"
    r"skills|required skills|nice to have)\b",
    re.IGNORECASE,
)
_RESPONSIBILITY_HEADING = re.compile(
    r"^(responsibilities|what you'?ll do|the role|about the role|your role|duties|"
    r"day to day|the opportunity)\b",
    re.IGNORECASE,
)
_NON_REQUIREMENT_HEADING = re.compile(
    r"^(what we offer|benefits|compensation|base pay range|about the team|about the role|"
    r"apply for this job|create a job alert|equal employment opportunity information|"
    r"equal opportunity information|privacy policy)\b",
    re.IGNORECASE,
)
_INLINE_SECTION_BOUNDARY_RE = re.compile(
    r"(?=\b(?:responsibilities|what you bring|what you'?ll bring|what we offer|what you'?ll do|"
    r"about the team(?:\s*\+\s*role)?|about the role|apply for this job|"
    r"create a job alert|equal employment opportunity information|"
    r"equal opportunity information)\b)",
    re.IGNORECASE,
)
_SENIORITY_RE = re.compile(
    r"\b(intern|entry[- ]level|junior|associate|mid[- ]level|senior|staff|principal|"
    r"lead|manager|director|head|vp|vice president)\b",
    re.IGNORECASE,
)
_YEARS_RE = re.compile(r"(\d{1,2})\s*\+?\s*(?:-|to)?\s*\d{0,2}\s*\+?\s*years?", re.IGNORECASE)
_BULLET_RE = re.compile(r"^[•\-\*\u2022\u00b7]\s*")
_NUMBERED_BULLET_RE = re.compile(r"^\d{1,2}[\.\)]\s+")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#./\-]*")

# Soft skills / personality / boilerplate that must never be reported as a
# technical requirement (Part 5). Used to (a) drop soft-skill-only requirement
# lines and (b) filter model-returned skills.
_SOFT_SKILL_RE = re.compile(
    r"\b(communications?|communicate|interpersonal|team ?player|teamwork|collaborat\w*|"
    r"leadership|self[- ]?motivated|independently|work independently|detail[- ]?oriented|"
    r"time management|organizational|problem[- ]?solving|critical thinking|adaptab\w*|"
    r"flexib\w*|proactive|positive attitude|work ethic|multitask\w*|prioriti[sz]\w*|"
    r"stakeholder (?:management|engagement)|presentation skills|written and verbal|"
    r"verbal and written|professional demeanor|willingness to travel|ability to travel|"
    r"travel|equal opportunity|eoe|reasonable accommodation|mentor\w*)\b",
    re.IGNORECASE,
)
# Generic, non-technical qualification boilerplate (years/degree phrasing).
_BOILERPLATE_RE = re.compile(
    r"^\s*(?:\d{1,2}\s*\+?\s*(?:-|to)?\s*\d{0,2}\s*\+?\s*years?|"
    r"bachelor'?s?|master'?s?|ph\.?d\.?|degree\b)",
    re.IGNORECASE,
)


def _is_soft_skill(text: str) -> bool:
    return bool(_SOFT_SKILL_RE.search(str(text or "")))


def _detect_category(text: str) -> str:
    """Classify a JD line into the spec's category set (03 §3.1).

    Exclusions win over cue words: a line reading ``Requirements: 401(k) and
    PTO`` is ``benefits`` even though it sits under a requirements heading and
    contains the word "requirements". Order: benefits → EEO → boilerplate →
    responsibility → preferred → requirement.
    """
    unit = str(text or "")
    if _BENEFITS_RE.search(unit):
        return "benefits"
    if _EEO_RE.search(unit):
        return "eeoc"
    if _is_soft_skill(unit) or _BOILERPLATE_HINT_RE.search(unit):
        return "boilerplate"
    # Years/degree prefixes are boilerplate ONLY when the line carries no
    # technical terms: "5+ years with Python and SQL" is a real requirement.
    if _BOILERPLATE_RE.match(unit) and not (_detect_terms(unit, _SKILL_TERMS) or _detect_terms(unit, _TOOL_TERMS)):
        return "boilerplate"
    if _RESPONSIBILITY_CUES.search(unit):
        return "responsibility"
    if _PREFERRED_CUES.search(unit):
        return "preferred"
    return "requirement"


def _category_of_draft(text: str, proposed: str) -> str:
    """Validate a model-proposed category against the deterministic one.

    The deterministic classifier is authoritative: the model may not talk a
    benefits line back into a requirement (no upgrade), nor exclude a real
    requirement by claiming it is benefits/EEO (no exclusion by proposal).
    Only demotions within {requirement, preferred, responsibility} are honored.
    """
    deterministic = _detect_category(text)
    if proposed in {"requirement", "preferred", "responsibility"}:
        if deterministic != "requirement" and proposed == "requirement":
            return deterministic  # no upgrade
        return proposed
    return deterministic  # exclusion categories are code-side only


def _is_non_technical(text: str, *, skills: list[str], tools: list[str]) -> bool:
    """True when a requirement line carries no hard skill/tool and is noise."""
    if skills or tools:
        return False
    unit = str(text or "").strip()
    if not unit:
        return True
    return bool(_is_soft_skill(unit) or _BOILERPLATE_RE.match(unit))


class JDAnalysisError(RuntimeError):
    """Raised when a JD cannot be analyzed (invalid or empty extraction)."""


# --- internal structured-output schema -------------------------------------


class _RequirementDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1)
    kind: str = "REQUIRED"
    category: str = ""  # v2: model-proposed classification; validated below
    source_span: str = ""
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    is_example: bool = False

    @field_validator("kind")
    @classmethod
    def _normalize_kind(cls, value: str) -> str:
        normalized = str(value or "REQUIRED").strip().upper()
        if normalized not in {"REQUIRED", "PREFERRED"}:
            raise ValueError("kind must be REQUIRED or PREFERRED")
        return normalized


class _JDAnalysisDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    summary: str = ""
    requirements: list[_RequirementDraft] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    domain_terms: list[str] = Field(default_factory=list)
    responsibilities: list[str] = Field(default_factory=list)
    seniority: str = ""
    years_experience: int | None = None
    unknowns: list[str] = Field(default_factory=list)


# --- deterministic text helpers --------------------------------------------


def _clean_unit(value: str) -> str:
    text = _BULLET_RE.sub("", value.strip())
    text = _NUMBERED_BULLET_RE.sub("", text)
    return text.strip()


def _units(text: str) -> list[tuple[str | None, str]]:
    """Split JD text into (section_mode, unit) pairs."""
    mode: str | None = None
    result: list[tuple[str | None, str]] = []
    for raw_line in text.replace("\r", "\n").split("\n"):
        for fragment in _INLINE_SECTION_BOUNDARY_RE.split(raw_line):
            line = _clean_unit(fragment)
            if not line:
                continue
            requirement_heading = _REQUIREMENT_HEADING.match(line)
            if requirement_heading:
                mode = "requirements"
                line = line[requirement_heading.end():].lstrip(" :\t-–—")
                if not line:
                    continue
            responsibility_heading = _RESPONSIBILITY_HEADING.match(line)
            if responsibility_heading:
                mode = "responsibilities"
                line = line[responsibility_heading.end():].lstrip(" :\t-–—")
                if not line:
                    continue
            if _NON_REQUIREMENT_HEADING.match(line) and len(line) <= 48:
                # Short lines are genuine section headings ("Benefits", "What we
                # offer"); a long content line that merely *starts* with one of
                # these words (e.g. "Base pay range $140,000 - ... plus sign-on
                # bonus") must stay a classifiable unit, not vanish as a heading.
                mode = None
                continue
            pieces = [line] if len(line) < 40 else re.split(r"(?<=[.!?])\s+", line)
            for piece in pieces:
                cleaned = piece.strip()
                if len(cleaned) >= 15 or _EXAMPLE_CUES.search(cleaned):
                    result.append((mode, cleaned))
    return result


def _detect_terms(text: str, vocabulary: tuple[str, ...]) -> list[str]:
    lower = text.lower()
    found: list[str] = []
    for term in vocabulary:
        if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", lower):
            found.append(term)
    return list(dict.fromkeys(found))


def _detect_seniority(text: str) -> str:
    match = _SENIORITY_RE.search(text or "")
    return match.group(1).lower() if match else ""


def _detect_years(text: str) -> int | None:
    match = _YEARS_RE.search(text or "")
    if not match:
        return None
    try:
        value = int(match.group(1))
    except (TypeError, ValueError):  # pragma: no cover - regex guarantees digits
        return None
    return value if 0 < value < 60 else None


def _summary(text: str, title: str, company: str) -> str:
    cleaned = re.sub(r"\s+", " ", text or "").strip()
    if cleaned:
        first = re.split(r"(?<=[.!?])\s+", cleaned)[0].strip()
        return first[:280]
    if title or company:
        return f"{title or 'Role'} at {company or 'company'}".strip()
    return ""


def _span_supported(span: str, text: str) -> bool:
    candidate = re.sub(r"\s+", " ", span or "").strip().lower()
    if not candidate:
        return False
    return candidate in re.sub(r"\s+", " ", text or "").lower()


def _best_span(requirement_text: str, text: str) -> str:
    """Return the JD unit with the highest token overlap, or ``""``."""
    wanted = {token for token in _WORD_RE.findall(requirement_text.lower()) if len(token) > 3}
    if not wanted:
        return ""
    best_span = ""
    best_score = 0
    for line in re.split(r"[\n\r]+", text or ""):
        cleaned = _clean_unit(line)
        if len(cleaned) < 15:
            continue
        tokens = set(_WORD_RE.findall(cleaned.lower()))
        score = len(wanted & tokens)
        if score > best_score:
            best_score = score
            best_span = cleaned
    return best_span if best_score >= max(1, len(wanted) // 3) else ""


def _build_requirements(units: list[tuple[None | str, str]], excluded: dict[str, int] | None = None) -> list[JDRequirement]:
    requirements: list[JDRequirement] = []
    counts = excluded if excluded is not None else {}
    for mode, unit in units:
        skills = _detect_terms(unit, _SKILL_TERMS)
        tools = _detect_terms(unit, _TOOL_TERMS)
        # W1 exclusions run BEFORE the section/cue gate: a benefits/EEO/
        # boilerplate line is junk wherever the document put it, and the
        # exclusion is counted (visible), never silently dropped.
        category = _detect_category(unit)
        if category in {"benefits", "eeoc", "boilerplate"}:
            counts[category] = counts.get(category, 0) + 1
            continue
        preferred_cue = bool(_PREFERRED_CUES.search(unit))
        required_cue = bool(_REQUIRED_CUES.search(unit))
        if mode == "responsibilities" and not preferred_cue:
            continue
        if mode != "requirements" and not (required_cue or preferred_cue):
            continue
        is_example = bool(_EXAMPLE_CUES.search(unit))
        # Hard-skill policy: drop soft-skill / boilerplate-only requirement lines.
        if _is_non_technical(unit, skills=skills, tools=tools):
            counts["boilerplate"] = counts.get("boilerplate", 0) + 1
            continue
        kind = RequirementKind.PREFERRED if (preferred_cue or is_example) else RequirementKind.REQUIRED
        if category == "preferred" or kind is RequirementKind.PREFERRED:
            category = "preferred"
        elif category not in {"requirement", "responsibility"}:
            category = "requirement"
        requirements.append(
            JDRequirement(
                requirement_id=f"REQ-{len(requirements) + 1:03d}",
                text=unit[:600],
                kind=kind,
                source_span=unit[:800],
                skills=skills,
                tools=tools,
                is_example=is_example,
                category=category,
            )
        )
        if len(requirements) >= 25:
            break
    return requirements


def _build_responsibilities(units: list[tuple[str | None, str]]) -> list[str]:
    responsibilities: list[str] = []
    for mode, unit in units:
        if mode == "requirements" and not _RESPONSIBILITY_CUES.search(unit):
            continue
        if mode == "responsibilities" or _RESPONSIBILITY_CUES.search(unit):
            if unit not in responsibilities and len(unit) >= 12:
                responsibilities.append(unit[:400])
        if len(responsibilities) >= 12:
            break
    return responsibilities


def flag_immigration_terms(
    text: str,
    terms: Sequence[str],
    *,
    requirements: Sequence[JDRequirement] | None = None,
) -> tuple[list[str], list[JDRequirement]]:
    """Flag immigration/permit vocabulary in the JD (W2.5, doc 09 §9.1).

    Returns ``(matched_terms, requirements)``: the terms found (lowercased,
    de-duplicated, order-stable) and the requirement rows with
    ``immigration_relevant`` set when their span contains a flagged term.
    Phrase matching is substring-based, case-insensitive — terms like
    "EU Blue Card" or "highly skilled migrant" span word boundaries.
    """
    haystack = str(text or "")
    matched: list[str] = []
    for term in terms:
        needle = str(term or "").strip().lower()
        if needle and needle in haystack.lower():
            matched.append(needle)
    if not requirements or not matched:
        return matched, list(requirements or [])
    flagged: list[JDRequirement] = []
    for requirement in requirements:
        span = str(requirement.source_span or requirement.text or "").lower()
        # Honest rule: flag the requirement when a flagged term appears in its
        # own span/text — not because the term exists anywhere in the posting.
        relevant = bool(span) and any(term in span for term in matched)
        flagged.append(requirement.model_copy(update={"immigration_relevant": relevant}))
    return matched, flagged


def _country_note(destination: str, english_ok: bool) -> str:
    """Visible English-priority note (09 §9.2: NL/DE postings don't fail)."""
    if not destination:
        return ""
    if english_ok:
        return f"[{destination}] English-first market: language gap is not penalized."
    return f"[{destination}] English-priority false: a non-English JD is expected, not an error."


def apply_country_context(
    analysis: JDAnalysis,
    *,
    destination: str,
    immigration_terms: Sequence[str],
    english_ok: bool = True,
) -> JDAnalysis:
    """Advise an existing analysis with a country profile (additive, honest).

    Pure post-processing: flags immigration terms on requirements, records the
    matched terms + language note on the analysis. Never changes status or
    drops content — advisors advise, never fabricate (09 §9.6).
    """
    matched, requirements = flag_immigration_terms(
        analysis.summary + "\n" + "\n".join(requirement.text for requirement in analysis.requirements),
        immigration_terms,
        requirements=analysis.requirements,
    )
    return analysis.model_copy(
        update={
            "country": str(destination or "").strip().upper(),
            "immigration_terms": matched,
            "language_note": _country_note(destination, english_ok),
            "requirements": requirements,
        }
    )


def analyze_jd_text(
    text: str,
    *,
    job_revision_id: str,
    title: str = "",
    company: str = "",
    source_hash: str = "",
    mode: str = "deterministic",
) -> JDAnalysis:
    """Deterministically analyze JD text into a typed :class:`JDAnalysis`."""
    units = _units(text)
    excluded: dict[str, int] = {}
    requirements = _build_requirements(units, excluded)
    responsibilities = _build_responsibilities(units)
    unknowns: list[str] = []
    if not requirements:
        unknowns.append("No explicit required or preferred qualifications were detected in the JD.")
    if not _detect_seniority(text):
        unknowns.append("Seniority level is not stated in the JD.")
    if _detect_years(text) is None:
        unknowns.append("Years of experience are not stated in the JD.")
    analysis = JDAnalysis(
        job_revision_id=job_revision_id,
        source_hash=source_hash,
        summary=_summary(text, title, company),
        requirements=requirements,
        skills=_detect_terms(text, _SKILL_TERMS),
        tools=_detect_terms(text, _TOOL_TERMS),
        domain_terms=_detect_terms(text, _DOMAIN_TERMS),
        responsibilities=responsibilities,
        seniority=_detect_seniority(text),
        years_experience=_detect_years(text),
        unknowns=unknowns,
        analyzer_version=ANALYZER_VERSION,
        mode=mode,
        excluded_categories=excluded,
    )
    return analysis


def _from_draft(
    draft: _JDAnalysisDraft,
    *,
    job_revision_id: str,
    jd_text: str,
    source_hash: str,
    mode: str = "model",
) -> JDAnalysis:
    requirements: list[JDRequirement] = []
    excluded: dict[str, int] = {}
    unknowns = list(draft.unknowns)
    for item in draft.requirements:
        span = item.source_span.strip()
        if span and not _span_supported(span, jd_text):
            unknowns.append(f"Model cited a span not found verbatim in the JD for: {item.text[:80]}")
            span = ""
        if not span:
            span = _best_span(item.text, jd_text)
        is_example = item.is_example or bool(_EXAMPLE_CUES.search(item.text))
        skills = [s for s in dict.fromkeys(item.skills) if not _is_soft_skill(s)]
        tools = [t for t in dict.fromkeys(item.tools) if not _is_soft_skill(t)]
        # W1 exclusions are code-side: the model cannot talk a benefits/EEO
        # line back into a requirement, and its proposed category is validated.
        category = _category_of_draft(item.text, item.category)
        if category in {"benefits", "eeoc"}:
            excluded[category] = excluded.get(category, 0) + 1
            continue
        # Hard-skill policy: never accept a soft-skill / boilerplate-only line.
        if _is_non_technical(item.text, skills=skills, tools=tools):
            excluded["boilerplate"] = excluded.get("boilerplate", 0) + 1
            continue
        kind = RequirementKind.PREFERRED if (is_example or item.kind == "PREFERRED") else RequirementKind.REQUIRED
        requirements.append(
            JDRequirement(
                requirement_id=f"REQ-{len(requirements) + 1:03d}",
                text=item.text[:600],
                kind=kind,
                source_span=span[:800],
                skills=skills,
                tools=tools,
                is_example=is_example,
                category=category,
            )
        )
    if not _detect_seniority(draft.seniority or jd_text):
        unknowns.append("Seniority level is not stated in the JD.")
    return JDAnalysis(
        job_revision_id=job_revision_id,
        source_hash=source_hash,
        summary=draft.summary or _summary(jd_text, "", ""),
        requirements=requirements,
        skills=[s for s in dict.fromkeys(draft.skills or _detect_terms(jd_text, _SKILL_TERMS)) if not _is_soft_skill(s)],
        tools=[t for t in dict.fromkeys(draft.tools or _detect_terms(jd_text, _TOOL_TERMS)) if not _is_soft_skill(t)],
        domain_terms=list(dict.fromkeys(draft.domain_terms or _detect_terms(jd_text, _DOMAIN_TERMS))),
        responsibilities=[r[:400] for r in draft.responsibilities],
        seniority=_detect_seniority(draft.seniority) or _detect_seniority(jd_text),
        years_experience=draft.years_experience if draft.years_experience is not None else _detect_years(jd_text),
        unknowns=unknowns,
        analyzer_version=ANALYZER_VERSION,
        mode=mode,
        excluded_categories=excluded,
    )


class JDAnalysisAgent:
    """Bounded LLM agent that produces a typed :class:`JDAnalysis`."""

    def __init__(self, model: Any | None = None, analyzer_version: str = ANALYZER_VERSION) -> None:
        self.model = model
        self.analyzer_version = analyzer_version

    def analyze(self, extraction: JDExtractionResult, job_revision_id: str) -> JDAnalysis:
        if extraction.status not in {JDExtractionStatus.SUCCESS, JDExtractionStatus.PARTIAL}:
            raise JDAnalysisError(
                f"cannot analyze JD with extraction status {extraction.status.value}; "
                "a validated JD is required"
            )
        text = (extraction.content.plain_text or "").strip()
        if not text:
            raise JDAnalysisError("cannot analyze JD with empty content")
        if self.model is None:
            # Deterministic fallback — explicitly recorded (G4: never silent).
            from src.agents.observability import AgentInvocation, observe

            observe(
                AgentInvocation(
                    invocation_id=f"inv-{int(time.time() * 1000):x}",
                    stage="jd_analysis",
                    agent="jd_analyzer",
                    mode="deterministic",
                    parsed_ok=True,
                    duration_ms=0,
                )
            )
            return analyze_jd_text(
                text,
                job_revision_id=job_revision_id,
                title=extraction.content.title,
                company=extraction.content.company,
                source_hash=extraction.source_hash,
            )
        prompt = agent_prompts.jd_analysis_user(
            text,
            title=extraction.content.title,
            company=extraction.content.company,
        )
        # W1 (G4): the model call is observed — one AgentInvocation row, JSONL
        # + terminal line — while failure semantics stay unchanged.
        from src.agents.observability import invoke_structured_tracked

        draft = invoke_structured_tracked(
            self.model,
            prompt,
            _JDAnalysisDraft,
            stage="jd_analysis",
            agent="jd_analyzer",
        )
        # A model path must not silently fall back; typed failures propagate.
        return _from_draft(
            draft,
            job_revision_id=job_revision_id,
            jd_text=text,
            source_hash=extraction.source_hash,
        )


#: Public alias so other modules (alignment/review) can apply the same
#: hard-skill policy without importing a private name.
is_soft_skill = _is_soft_skill

__all__ = ["ANALYZER_VERSION", "CATEGORIES", "JDAnalysisError", "JDAnalysisAgent", "analyze_jd_text", "is_soft_skill"]
