"""Evidence-backed candidate profile construction (Phase 10).

This module turns a parsed resume / personal profile into versioned
:class:`~layoff_pilot.domain.CandidateEvidence` and a
:class:`~layoff_pilot.domain.CandidateProfile`. It never invents facts: every
evidence record carries a verbatim source span from the source document, and
everything starts ``UNVERIFIED`` until the candidate confirms it (``verify_*``).

Generated resume text is **never** used as evidence. Evidence is the input to
tailoring and the ground truth for claim validation.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Sequence

from src.workflow.domain import (
    CandidateEvidence,
    CandidateProfile,
    EducationEntry,
    EmploymentEntry,
    EvidenceMetric,
    EvidenceVerificationStatus,
    ProjectEntry,
    utc_now,
)

EVIDENCE_EXTRACTOR_VERSION = "candidate-evidence/v1"
DOCX_STRUCTURE_VERSION = "docx-structure/v1"

# Reviewable vocabularies; recognition only, never invention.
SKILL_VOCAB: tuple[str, ...] = (
    "python", "sql", "r", "java", "scala", "go", "javascript", "typescript",
    "pyspark", "pandas", "numpy", "spark", "hadoop", "kafka", "airflow", "dbt",
    "machine learning", "deep learning", "data science", "statistics",
    "data engineering", "analytics", "etl", "elt", "data modeling", "nlp",
    "llm", "large language model", "large language models", "generative ai",
    "rag", "rest", "microservices", "ci/cd",
)
TOOL_VOCAB: tuple[str, ...] = (
    "aws", "azure", "gcp", "snowflake", "databricks", "redshift", "bigquery",
    "docker", "kubernetes", "terraform", "tableau", "power bi", "looker",
    "git", "jenkins", "postgres", "postgresql", "mysql", "mongodb", "athena",
    "glue", "lambda", "s3", "composer", "dataflow", "emr", "openai",
    "elasticsearch", "logstash", "kibana", "elastic stack", "fivetran",
    "azure data factory",
)
_DOMAIN_VOCAB: tuple[str, ...] = (
    "finance", "fintech", "healthcare", "insurance", "e-commerce", "saas",
    "governance", "compliance", "risk", "fraud", "regulatory", "audit",
    "security", "privacy", "gdpr", "ccpa", "hipaa", "ehr", "ehrs",
    "electronic health record", "electronic health records", "bitcoin", "ethereum",
)
DOMAIN_VOCAB: tuple[str, ...] = _DOMAIN_VOCAB
_ALL_VOCAB: tuple[str, ...] = tuple(dict.fromkeys(SKILL_VOCAB + TOOL_VOCAB + _DOMAIN_VOCAB))

_CREDENTIAL_HINTS = (
    "certified", "certification", "certificate", "accreditation",
    "aws certified", "azure certified", "gcp certified", "scrum master",
    "pmp", "cfa", "cpa", "security+", "cissp",
)

_BULLET_RE = re.compile(r"^[\-\*\u2022\u00b7]\s*")
_YEAR_RE = re.compile(r"\b(?:19|20)\d{2}\b")
_MONTHS = r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?"
_RANGE_RE = re.compile(
    rf"(?P<start>(?:{_MONTHS}\s+)?(?:19|20)\d{{2}})\s*[-â€“â€”]+\s*(?P<end>Present|Current|Now|(?:{_MONTHS}\s+)?(?:19|20)\d{{2}})",
    re.IGNORECASE,
)
_SECTION_RE = re.compile(r"^[A-Z][A-Z0-9 &/]{3,}$")
_METRIC_RE = re.compile(
    r"(?P<phrase>(?:\$|\bby\b\s*)?\d[\d,]*(?:\.\d+)?\s*(?:%|percent|million|billion|bn|k|x|hours?|days?|weeks?|months?|years?|ms|fps|tb|gb|pb|records?|rows?|users?|customers?))",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"(?:\+\d[\d\s().\-]{6,}\d|\(\d{3}\)\s*\d{3}[\-\s]?\d{4})")
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#./\-]*")


class EvidenceError(RuntimeError):
    """Raised when evidence/profile construction cannot proceed."""


# ---------------------------------------------------------------------------
# Small deterministic helpers
# ---------------------------------------------------------------------------


def source_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def _det_id(prefix: str, *parts: str) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _clean_bullet(line: str) -> str:
    return _BULLET_RE.sub("", str(line).strip()).strip()


def detect_terms(text: str, vocabulary: Sequence[str]) -> list[str]:
    lower = str(text or "").lower()
    found: list[str] = []
    for term in vocabulary:
        if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", lower):
            found.append(term)
    return list(dict.fromkeys(found))


def extract_metrics(text: str) -> list[EvidenceMetric]:
    metrics: list[EvidenceMetric] = []
    for match in _METRIC_RE.finditer(str(text or "")):
        phrase = match.group("phrase").strip()
        number = re.search(r"\d[\d,]*(?:\.\d+)?", phrase)
        if not number:
            continue
        value = number.group(0)
        unit = phrase[number.end():].strip()
        metrics.append(EvidenceMetric(description=phrase, value=value, unit=unit))
    return metrics


def extract_dates(text: str) -> tuple[str, str]:
    match = _RANGE_RE.search(str(text or ""))
    if not match:
        return "", ""
    return match.group("start").strip(), match.group("end").strip()


def is_credential_line(text: str) -> bool:
    lower = str(text or "").lower()
    return any(hint in lower for hint in _CREDENTIAL_HINTS)


def _is_header(line: str) -> bool:
    return bool(_YEAR_RE.search(line)) and len(line) <= 160 and not _BULLET_RE.match(line)


def _is_heading(line: str) -> bool:
    stripped = line.strip().rstrip(":")
    return bool(_SECTION_RE.match(stripped)) or stripped.upper() in {
        "SUMMARY", "PROFILE", "EXPERIENCE", "WORK EXPERIENCE", "PROJECTS",
        "EDUCATION", "SKILLS", "TECHNICAL SKILLS", "CERTIFICATIONS",
    }


def _employer_from_header(line: str) -> str:
    text = _RANGE_RE.sub("", line).strip(" ,-|â€“â€”\t")
    text = re.sub(r"\((?:19|20)\d{2}.*?\)", "", text).strip()
    for separator in (" | ", " â€“ ", " â€” ", " @ ", " at "):
        if separator in text:
            text = text.split(separator)[-1].strip()
    text = text.split(",")[-1].strip() if "," in text and len(text.split(",")[-1].strip()) <= 60 else text
    return text[:120] if text else line.strip()[:120]


def _section_of(line: str, current: str) -> str:
    if _is_heading(line):
        return line.strip().rstrip(":").upper()
    return current


# ---------------------------------------------------------------------------
# Evidence extraction
# ---------------------------------------------------------------------------


def extract_candidate_evidence(
    text: str,
    *,
    source_document: str,
    source_version: str = "",
    source_sections: dict[str, str] | None = None,
    document_hash: str = "",
    approved_by: str = "",
) -> list[CandidateEvidence]:
    """Extract verbatim evidence spans from resume/profile text.

    Deterministic: the same document yields the same evidence IDs. Everything is
    ``UNVERIFIED`` until :func:`verify_evidence` confirms it.
    """
    if not str(source_document or "").strip():
        raise EvidenceError("source_document is required")
    body = str(text or "")
    doc_hash = document_hash or source_hash(body)

    evidence: list[CandidateEvidence] = []
    current_employer = ""
    current_project = ""
    current_section = "HEADER"
    start_date = end_date = ""

    for raw_line in body.replace("\r", "\n").split("\n"):
        line = raw_line.strip()
        if not line:
            continue
        if _is_heading(line):
            current_section = _section_of(line, current_section)
            if "PROJECT" in current_section:
                current_project = line
                current_employer = ""
            elif "WORK" in current_section or "EXPERIENCE" in current_section:
                current_project = ""
            continue

        dates = extract_dates(line)
        if dates != ("", ""):
            start_date, end_date = dates
        if _is_header(line):
            current_employer = _employer_from_header(line)
            current_section = "WORK EXPERIENCE" if "WORK" in current_section or current_section == "HEADER" else current_section
            continue

        cleaned = _clean_bullet(line)
        if len(cleaned) < 18:
            continue
        if _EMAIL_RE.search(cleaned) or _PHONE_RE.search(cleaned):
            # contact lines are profile facts, not achievement evidence
            continue

        fact_type = _fact_type_for(current_section, cleaned)
        skills = detect_terms(cleaned, SKILL_VOCAB)
        tools = detect_terms(cleaned, TOOL_VOCAB)
        metrics = extract_metrics(cleaned)
        evidence_id = _det_id("ev", doc_hash, current_employer, cleaned, str(len(evidence)))
        evidence.append(
            CandidateEvidence(
                evidence_id=evidence_id,
                source_document=source_document,
                source_version=source_version,
                source_hash=doc_hash,
                source_span=line,
                source_quote=cleaned,
                fact_type=fact_type,
                employer=current_employer if fact_type == "experience" else "",
                project=current_project if fact_type == "project" else "",
                start_date=start_date if fact_type == "experience" else "",
                end_date=end_date if fact_type == "experience" else "",
                metrics=metrics,
                approved_tools=tools,
                approved_skills=skills,
                approved_responsibilities=[cleaned] if fact_type in {"experience", "project", "certification"} else [],
                verification_status=EvidenceVerificationStatus.UNVERIFIED,
                approved_by="",
            )
        )
    _ = approved_by  # reserved for a future import-time approval seam
    return evidence


def _fact_type_for(section: str, line: str) -> str:
    upper = section.upper()
    if "CERTIF" in upper or is_credential_line(line):
        return "certification"
    if "PROJECT" in upper:
        return "project"
    if "EDUCAT" in upper:
        return "education"
    if "SKILL" in upper:
        return "skill"
    if "WORK" in upper or "EXPERIENCE" in upper:
        return "experience"
    return "summary"


def verify_evidence(evidence: CandidateEvidence, *, approved_by: str) -> CandidateEvidence:
    """Return a verified copy of an evidence record (candidate confirmation)."""
    if not str(approved_by or "").strip():
        raise EvidenceError("approved_by is required to verify evidence")
    return evidence.model_copy(
        update={
            "verification_status": EvidenceVerificationStatus.VERIFIED,
            "approved_by": approved_by,
        }
    )


def verify_all(evidence: Iterable[CandidateEvidence], *, approved_by: str) -> list[CandidateEvidence]:
    return [verify_evidence(item, approved_by=approved_by) for item in evidence]


def evidence_index(evidence: Iterable[CandidateEvidence]) -> dict[str, CandidateEvidence]:
    return {item.evidence_id: item for item in evidence}


def evidence_version(evidence: Iterable[CandidateEvidence]) -> str:
    """Legacy deterministic version for a set of evidence (ids + source hashes)."""
    parts = sorted(f"{item.evidence_id}:{item.source_hash}" for item in evidence)
    return "evv_" + hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()[:16]


def evidence_authority_fingerprint(evidence: Iterable[CandidateEvidence]) -> str:
    """Fingerprint evidence content and confirmation without extraction timestamps.

    This is not an approval check. Consumers must compare it with current,
    authoritative persisted evidence before using it to invalidate decisions.
    """
    parts = sorted(
        json.dumps(item.model_dump(mode="json", exclude={"created_at"}),
                   ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for item in evidence
    )
    return "evidence-authority-sha256:" + hashlib.sha256(
        json.dumps(parts, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def evidence_text(item: CandidateEvidence) -> str:
    """All searchable text for an evidence record (for claim support checks)."""
    parts = [item.source_quote, item.source_span, item.employer, item.project]
    parts.extend(item.approved_skills)
    parts.extend(item.approved_tools)
    parts.extend(item.approved_responsibilities)
    parts.extend(metric.description for metric in item.metrics)
    return " ".join(part for part in parts if part)


def metric_signatures(item: CandidateEvidence) -> set[tuple[str, str]]:
    return {(_normalize_number(metric.value), metric.unit.lower()) for metric in item.metrics}


def _normalize_number(value: str) -> str:
    return str(value or "").replace(",", "").replace("$", "").strip().lower()


# ---------------------------------------------------------------------------
# Profile construction
# ---------------------------------------------------------------------------


def _section(sections: dict[str, str], *names: str) -> str:
    for key, value in sections.items():
        if key.upper() in {name.upper() for name in names}:
            return value
    return ""


def _first_line(value: str) -> str:
    for line in str(value or "").splitlines():
        cleaned = _clean_bullet(line)
        if cleaned:
            return cleaned
    return ""


def build_candidate_profile(
    sections: dict[str, str],
    *,
    profile_id: str = "",
    profile_version: int = 1,
    evidence_version_value: str = "",
) -> CandidateProfile:
    """Build a versioned profile from parsed resume sections (deterministic)."""
    sections = {str(key): str(value) for key, value in (sections or {}).items()}
    combined = "\n".join(sections.values())
    contact = sections.get("contact", "")

    emails = [sections.get("email", "")] if sections.get("email") else []
    emails.extend(_EMAIL_RE.findall(contact))
    emails = [email for email in dict.fromkeys(emails) if email]

    phones = list(dict.fromkeys(_PHONE_RE.findall(contact)))

    skills = detect_terms(combined, _ALL_VOCAB)

    employment: list[EmploymentEntry] = []
    for line in sections.get("WORK EXPERIENCE", "").splitlines():
        stripped = line.strip()
        if stripped and _is_header(stripped):
            start, end = extract_dates(stripped)
            employer = _employer_from_header(stripped) or "Unknown"
            if not any(entry.employer == employer for entry in employment):
                employment.append(EmploymentEntry(employer=employer, start_date=start, end_date=end))

    projects: list[ProjectEntry] = []
    for line in sections.get("PROJECTS", "").splitlines():
        stripped = _clean_bullet(line)
        if stripped and len(stripped) >= 4 and not projects:
            projects.append(ProjectEntry(name=stripped[:120]))

    education: list[EducationEntry] = []
    for line in sections.get("EDUCATION", "").splitlines():
        stripped = _clean_bullet(line)
        if stripped and len(stripped) >= 4:
            education.append(EducationEntry(institution=stripped[:160]))

    certifications = [c for c in str(sections.get("certifications", "")).split("|") if c.strip()]

    return CandidateProfile(
        profile_id=profile_id or _det_id("prof", source_hash(combined), str(profile_version)),
        profile_version=max(1, int(profile_version)),
        full_name=str(sections.get("name", "")).strip(),
        headline=_first_line(_section(sections, "SUMMARY", "PROFILE", "HEADER")),
        emails=emails,
        phones=phones,
        locations=[],
        skills=skills,
        employment=employment,
        education=education,
        certifications=certifications,
        projects=projects,
        approved_application_answers={},
        evidence_version=evidence_version_value,
    )


def _attach_evidence_ids(
    entries: Sequence[EmploymentEntry],
    evidence: Sequence[CandidateEvidence],
) -> list[EmploymentEntry]:
    updated: list[EmploymentEntry] = []
    for entry in entries:
        ids = [item.evidence_id for item in evidence if item.employer and entry.employer and item.employer.lower() == entry.employer.lower()]
        updated.append(entry.model_copy(update={"evidence_ids": ids}))
    return updated


def build_profile_and_evidence(
    text: str,
    *,
    source_document: str,
    source_version: str = "",
    source_sections: dict[str, str] | None = None,
    approved_by: str = "",
    verify: bool = False,
    docx_layout: dict[str, Any] | None = None,
) -> tuple[CandidateProfile, list[CandidateEvidence]]:
    """Convenience pipeline: text/sections -> (profile, evidence)."""
    if docx_layout:
        evidence = _docx_evidence(docx_layout["sections"], source_document, source_version, source_hash(text))
    else:
        evidence = extract_candidate_evidence(
            text,
            source_document=source_document,
            source_version=source_version,
            source_sections=source_sections,
        )
    if verify:
        evidence = verify_all(evidence, approved_by=approved_by or "candidate")
    version = evidence_version(evidence)
    sections = dict(source_sections or {})
    if "name" not in sections and text:
        sections.setdefault("HEADER", text)
    profile = build_candidate_profile(
        sections or {"HEADER": text},
        evidence_version_value=version,
    )
    profile = profile.model_copy(update={"employment": _attach_evidence_ids(profile.employment, evidence)})
    return profile, evidence


def _docx_evidence(sections, source_document, source_version, document_hash):
    """Keep fixed headers out of claim evidence and reset ownership per section."""
    evidence = []
    for label, rows in sections.items():
        owner = ""
        start_date = end_date = ""
        for position, row in enumerate(rows):
            text = row["text"]
            material = label in {"Experience", "Projects"}
            if material and row["style"] == "Heading 3":
                owner = row["owner"]
                start_date, end_date = extract_dates(text)
                continue
            if material and row["style"] != "List Bullet":
                if label == "Experience":
                    dates = extract_dates(text)
                    if dates != ("", ""):
                        start_date, end_date = dates
                continue
            kind = {"Skills": "skill", "Experience": "experience", "Projects": "project"}.get(
                label, _fact_type_for(label, text))
            for line in ([text] if material else text.splitlines()):
                quote = line.strip()
                if not quote or _EMAIL_RE.search(quote) or _PHONE_RE.search(quote):
                    continue
                evidence.append(CandidateEvidence(
                    evidence_id=_det_id("ev", document_hash, "docx-structure-v1", label, str(position), owner, quote),
                    source_document=source_document, source_version=f"{DOCX_STRUCTURE_VERSION}:{source_version}",
                    source_hash=document_hash,
                    source_span=quote, source_quote=quote, fact_type=kind,
                    employer=owner if kind == "experience" else "",
                    project=owner if kind == "project" else "",
                    start_date=start_date if kind == "experience" else "",
                    end_date=end_date if kind == "experience" else "",
                    metrics=extract_metrics(quote), approved_skills=detect_terms(quote, SKILL_VOCAB),
                    approved_tools=detect_terms(quote, TOOL_VOCAB),
                    approved_responsibilities=[quote] if material else [],
                ))
    return evidence


def profile_and_evidence_from_resume(
    country: str = "us",
    *,
    resume_path: str | Path | None = None,
    approved_by: str = "",
    verify: bool = False,
) -> tuple[CandidateProfile, list[CandidateEvidence]]:
    """Parse the base resume (DOCX or text) into a profile + evidence.

    Reuses :func:`layoff_pilot.resume_source.load_resume_sections` and never
    overwrites base facts.
    """
    from src.ingestion.resume_source import load_resume_sections

    sections, text, path = load_resume_sections(country, resume_path=resume_path)
    source_document = Path(path).name if path else f"{country}.resume"
    layout = None
    if path and path.suffix.lower() == ".docx":
        from src.workflow.artifacts import MaterialFormatError, _canonical_content

        try:
            layout = _canonical_content(path, ("Summary", "Education", "Experience", "Projects", "Skills"))
        except MaterialFormatError:
            # Keep profile loading available for documents outside the canonical
            # format. The canonical material renderer still refuses those files.
            pass
    return build_profile_and_evidence(
        text,
        source_document=source_document,
        source_version=source_hash(text)[:12],
        source_sections=sections,
        approved_by=approved_by,
        verify=verify,
        docx_layout=layout,
    )


__all__ = [
    "EVIDENCE_EXTRACTOR_VERSION",
    "SKILL_VOCAB",
    "TOOL_VOCAB",
    "DOMAIN_VOCAB",
    "EvidenceError",
    "source_hash",
    "detect_terms",
    "extract_metrics",
    "extract_dates",
    "is_credential_line",
    "extract_candidate_evidence",
    "verify_evidence",
    "verify_all",
    "evidence_index",
    "evidence_version",
    "evidence_authority_fingerprint",
    "evidence_text",
    "metric_signatures",
    "build_candidate_profile",
    "build_profile_and_evidence",
    "profile_and_evidence_from_resume",
]
