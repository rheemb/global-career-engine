"""Explainable resume / JD alignment (Phase 11).

Replaces the opaque keyword-overlap "ATS score" with a transparent,
versioned :class:`~layoff_pilot.domain.ResumeJDAlignmentReport` that compares
the **original** and **tailored** resumes under the same JD, evidence and
scorer configuration.

Design rules (see ``target.md`` section 11 and the Phase 11 prompt):

- Configurable, transparent components: required/preferred keyword coverage,
  skill coverage, responsibility alignment and experience alignment, plus
  formatting validation, unsupported claims and critical missing requirements.
- Every component exposes ``numerator``/``denominator``/``weight``/``score`` and
  ``citations``. The aggregate is the weight-renormalized mean over applicable
  components (N/A components are dropped, not scored as zero).
- Coverage uses SETS of alias-normalized terms, so repeating a keyword cannot
  inflate it. ``is_example`` requirements are alternatives and never treated as
  individually mandatory.
- A missing/invalid JD yields ``not_evaluable`` (scores are ``None``), never a
  zero and never a fallback to the source/opportunity score.
- Unsupported claims block approval irrespective of the score.
- This is a configured alignment score, not an employer ATS result. The
  opportunity prioritization in ``config/scoring.yaml`` stays separate.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Sequence

import yaml

from src.ingestion.candidate_evidence import evidence_text, evidence_version
from src.agents.claim_validation import _is_safety_reason
from src.workflow.domain import (
    AlignmentComponent,
    CandidateEvidence,
    ClaimReport,
    JDAnalysis,
    JDRequirement,
    RequirementKind,
    ResumeJDAlignmentReport,
    utc_now,
)
from src.paths import PROJECT_ROOT

logger = logging.getLogger("agents.resume_alignment")

if TYPE_CHECKING:  # pragma: no cover - typing only
    from src.agents.resume_tailoring import ResumeDraft

SCORER_VERSION = "alignment/v1"
CONFIG_PATH = PROJECT_ROOT / "config" / "resume_alignment.yaml"

COMPONENT_NAMES: tuple[str, ...] = (
    "required_keyword_coverage",
    "preferred_keyword_coverage",
    "skill_coverage",
    "responsibility_alignment",
    "experience_alignment",
)

_DEFAULT_WEIGHTS = {
    "required_keyword_coverage": 0.30,
    "preferred_keyword_coverage": 0.10,
    "skill_coverage": 0.20,
    "responsibility_alignment": 0.25,
    "experience_alignment": 0.15,
}

_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#./\-]*")
_YEARS_RE = re.compile(r"(\d{1,2})\s*\+?\s*years?", re.IGNORECASE)


@dataclass(frozen=True)
class AlignmentConfig:
    scorer_version: str = SCORER_VERSION
    weights: dict[str, float] = field(default_factory=lambda: dict(_DEFAULT_WEIGHTS))
    requirement_overlap_threshold: float = 0.5
    responsibility_overlap_threshold: float = 0.4
    min_words: int = 40
    max_words: int = 1400
    required_sections: tuple[str, ...] = ("summary", "experience", "skills", "education")
    forbid_placeholders: tuple[str, ...] = ("{{", "}}", "lorem ipsum", "todo", "tbd")
    stopwords: frozenset[str] = frozenset()
    aliases: dict[str, str] = field(default_factory=dict)
    limitations_note: str = (
        "Alignment is a configured, transparent score over the supplied JD, resume and "
        "evidence. It is not an employer ATS result."
    )
    weight_explanation: str = ""


def load_alignment_config(path: str | Path | None = None) -> AlignmentConfig:
    target = Path(path) if path is not None else CONFIG_PATH
    data: dict[str, Any] = {}
    if target.exists():
        loaded = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
        if isinstance(loaded, dict):
            data = loaded
    weights = dict(_DEFAULT_WEIGHTS)
    for name, value in (data.get("weights") or {}).items():
        if name in weights:
            try:
                weights[name] = float(value)
            except (TypeError, ValueError):
                continue
    formatting = data.get("formatting") or {}
    stopwords = frozenset(str(word).strip().lower() for word in (data.get("stopwords") or []) if str(word).strip())
    aliases = {str(key).strip().lower(): str(value).strip().lower() for key, value in (data.get("aliases") or {}).items()}
    config = AlignmentConfig(
        scorer_version=str(data.get("scorer_version") or SCORER_VERSION),
        weights=weights,
        requirement_overlap_threshold=float(data.get("requirement_overlap_threshold", 0.5)),
        responsibility_overlap_threshold=float(data.get("responsibility_overlap_threshold", 0.4)),
        min_words=int(formatting.get("min_words", 40)),
        max_words=int(formatting.get("max_words", 1400)),
        required_sections=tuple(str(item).lower() for item in (formatting.get("required_sections") or ("summary", "experience", "skills", "education"))),
        forbid_placeholders=tuple(str(item).lower() for item in (formatting.get("forbid_placeholders") or ("{{", "}}", "lorem ipsum", "todo", "tbd"))),
        stopwords=stopwords,
        aliases=aliases,
        limitations_note=str(data.get("limitations_note") or AlignmentConfig.limitations_note),
    )
    # A human-readable explanation of the exact weights/formula, carried on the report.
    ordered = ", ".join(f"{name}={config.weights[name]:.2f}" for name in COMPONENT_NAMES)
    explanation = (
        f"weights: {ordered}; "
        "score = 100 * sum(weight_i * score_i over applicable components) / sum(weight_i over applicable components)"
    )
    return AlignmentConfig(**{**config.__dict__, "weight_explanation": explanation})


# ---------------------------------------------------------------------------
# Term normalization
# ---------------------------------------------------------------------------


def _apply_aliases(text: str, aliases: dict[str, str]) -> str:
    result = str(text or "").lower()
    for key, canonical in aliases.items():
        result = re.sub(rf"(?<![a-z0-9]){re.escape(key)}(?![a-z0-9])", canonical, result)
    return result


def _norm_text(text: str, config: AlignmentConfig) -> str:
    return re.sub(r"\s+", " ", _apply_aliases(text, config.aliases)).strip()


def _tokens(text: str, config: AlignmentConfig) -> set[str]:
    normalized = _apply_aliases(text, config.aliases)
    return {
        token
        for token in _WORD_RE.findall(normalized)
        if len(token) > 1 and token not in config.stopwords
    }


def _canonical_term(term: str, config: AlignmentConfig) -> str:
    return _norm_text(term, config)


def _term_present(term: str, norm_text: str, tokens: set[str]) -> bool:
    canonical = term.strip()
    if not canonical:
        return False
    if canonical in norm_text:
        return True
    parts = _WORD_RE.findall(canonical)
    return bool(parts) and all(part in tokens for part in parts)


# ---------------------------------------------------------------------------
# Version evaluation
# ---------------------------------------------------------------------------


def _requirement_key_terms(requirement: JDRequirement, config: AlignmentConfig) -> set[str]:
    blob = " ".join([requirement.text, *requirement.skills, *requirement.tools])
    return _tokens(blob, config)


def _requirement_covered(requirement: JDRequirement, key_terms: set[str], tokens: set[str], norm_text: str, config: AlignmentConfig) -> bool:
    skill_tools = [_canonical_term(term, config) for term in (*requirement.skills, *requirement.tools)]
    if skill_tools and all(_term_present(term, norm_text, tokens) for term in skill_tools):
        return True
    if not key_terms:
        return False
    return len(key_terms & tokens) / len(key_terms) >= config.requirement_overlap_threshold


def _coverage_component(
    name: str,
    items: Sequence[JDRequirement],
    tokens: set[str],
    norm_text: str,
    config: AlignmentConfig,
) -> AlignmentComponent:
    evaluable = [item for item in items if _requirement_key_terms(item, config)]
    covered: list[str] = []
    missing: list[str] = []
    for requirement in evaluable:
        key_terms = _requirement_key_terms(requirement, config)
        if _requirement_covered(requirement, key_terms, tokens, norm_text, config):
            covered.append(requirement.requirement_id)
        else:
            missing.append(requirement.requirement_id)
    denominator = len(evaluable)
    score = (len(covered) / denominator) if denominator else None
    limitations = [f"missing: {', '.join(missing)}"] if missing else []
    return AlignmentComponent(
        name=name,
        applicable=denominator > 0,
        numerator=float(len(covered)),
        denominator=float(denominator),
        weight=config.weights.get(name, 0.0),
        score=score,
        matched_requirement_ids=covered,
        citations=covered,
        limitations=limitations,
    )


def _required_skills(analysis: JDAnalysis, config: AlignmentConfig) -> list[str]:
    terms: list[str] = []
    for requirement in analysis.requirements:
        if requirement.kind is not RequirementKind.REQUIRED or requirement.is_example:
            continue
        terms.extend(requirement.skills)
        terms.extend(requirement.tools)
    # Deduplicate on the canonical form so aliases/OR groups count once.
    seen: dict[str, str] = {}
    for term in terms:
        canonical = _canonical_term(term, config)
        if canonical:
            seen.setdefault(canonical, canonical)
    return list(seen.values())


def _skill_component(analysis: JDAnalysis, tokens: set[str], norm_text: str, config: AlignmentConfig) -> AlignmentComponent:
    skills = _required_skills(analysis, config)
    present = [term for term in skills if _term_present(term, norm_text, tokens)]
    denominator = len(skills)
    score = (len(present) / denominator) if denominator else None
    missing = [term for term in skills if term not in present]
    return AlignmentComponent(
        name="skill_coverage",
        applicable=denominator > 0,
        numerator=float(len(present)),
        denominator=float(denominator),
        weight=config.weights.get("skill_coverage", 0.0),
        score=score,
        citations=present,
        limitations=[f"missing skills: {', '.join(missing)}"] if missing else [],
    )


def _responsibility_component(analysis: JDAnalysis, tokens: set[str], config: AlignmentConfig) -> AlignmentComponent:
    responsibilities = [item for item in analysis.responsibilities if item.strip()]
    supported: list[str] = []
    for index, responsibility in enumerate(responsibilities, 1):
        key_terms = _tokens(responsibility, config)
        if not key_terms:
            continue
        overlap = len(key_terms & tokens) / len(key_terms)
        if overlap >= config.responsibility_overlap_threshold:
            supported.append(f"responsibility-{index}")
    denominator = len([item for item in responsibilities if _tokens(item, config)])
    score = (len(supported) / denominator) if denominator else None
    return AlignmentComponent(
        name="responsibility_alignment",
        applicable=denominator > 0,
        numerator=float(len(supported)),
        denominator=float(denominator),
        weight=config.weights.get("responsibility_alignment", 0.0),
        score=score,
        citations=supported,
        limitations=[] if denominator else ["JD lists no responsibilities to align"],
    )


def _candidate_years(evidence: Sequence[CandidateEvidence]) -> tuple[int | None, list[str]]:
    best: int | None = None
    citations: list[str] = []
    for item in evidence:
        matches = [int(value) for value in _YEARS_RE.findall(evidence_text(item))]
        if matches:
            citations.append(item.evidence_id)
            candidate = max(matches)
            best = candidate if best is None else max(best, candidate)
    return best, citations


def _experience_component(analysis: JDAnalysis, evidence: Sequence[CandidateEvidence], config: AlignmentConfig) -> AlignmentComponent:
    required = analysis.years_experience
    if required is None:
        return AlignmentComponent(
            name="experience_alignment",
            applicable=False,
            weight=config.weights.get("experience_alignment", 0.0),
            score=None,
            limitations=["JD does not state years of experience (N/A; weight renormalized)"],
        )
    candidate_years, citations = _candidate_years(evidence)
    if candidate_years is None:
        return AlignmentComponent(
            name="experience_alignment",
            applicable=False,
            weight=config.weights.get("experience_alignment", 0.0),
            score=None,
            numerator=0.0,
            denominator=1.0,
            limitations=["candidate years not stated in evidence (N/A; weight renormalized)"],
        )
    met = candidate_years >= required
    return AlignmentComponent(
        name="experience_alignment",
        applicable=True,
        numerator=1.0,
        denominator=1.0,
        weight=config.weights.get("experience_alignment", 0.0),
        score=1.0 if met else 0.0,
        citations=citations,
        limitations=[] if met else [f"JD asks {required}+ years; evidence shows {candidate_years}"],
    )


def _formatting(text: str, config: AlignmentConfig) -> tuple[bool, list[str]]:
    lowered = str(text or "").lower()
    words = len(_WORD_RE.findall(lowered))
    issues: list[str] = []
    if words < config.min_words:
        issues.append(f"resume has {words} words (minimum {config.min_words})")
    if words > config.max_words:
        issues.append(f"resume has {words} words (maximum {config.max_words})")
    for placeholder in config.forbid_placeholders:
        if placeholder and placeholder in lowered:
            issues.append(f"unresolved placeholder: {placeholder!r}")
    for section in config.required_sections:
        if section and section not in lowered:
            issues.append(f"missing section heading: {section}")
    return (not issues), issues


def _aggregate(components: dict[str, AlignmentComponent], config: AlignmentConfig) -> float | None:
    applicable = [component for component in components.values() if component.applicable and component.score is not None]
    total_weight = sum(max(0.0, config.weights.get(component.name, component.weight)) for component in applicable)
    if not applicable or total_weight <= 0:
        return None
    weighted = sum(
        max(0.0, config.weights.get(component.name, component.weight)) * float(component.score)
        for component in applicable
    )
    return round(100.0 * weighted / total_weight, 2)


def _evaluate_version(
    text: str,
    *,
    analysis: JDAnalysis,
    evidence: Sequence[CandidateEvidence],
    config: AlignmentConfig,
) -> dict[str, AlignmentComponent]:
    tokens = _tokens(text, config)
    norm_text = _norm_text(text, config)
    required = [item for item in analysis.requirements if item.kind is RequirementKind.REQUIRED and not item.is_example]
    preferred = [item for item in analysis.requirements if item.kind is RequirementKind.PREFERRED]
    components = {
        "required_keyword_coverage": _coverage_component("required_keyword_coverage", required, tokens, norm_text, config),
        "preferred_keyword_coverage": _coverage_component("preferred_keyword_coverage", preferred, tokens, norm_text, config),
        "skill_coverage": _skill_component(analysis, tokens, norm_text, config),
        "responsibility_alignment": _responsibility_component(analysis, tokens, config),
        "experience_alignment": _experience_component(analysis, evidence, config),
    }
    return components


def _component_values(components: dict[str, AlignmentComponent], name: str) -> AlignmentComponent:
    return components.get(name) or AlignmentComponent(name=name, applicable=False, score=None)


def _assembly_id(parts: Iterable[str]) -> str:
    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"align_{digest}"


def _text_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def draft_to_text(draft: ResumeDraft | None) -> str:
    if draft is None:
        return ""
    parts: list[str] = []
    for section in draft.sections:
        if section.text:
            parts.append(section.text)
        parts.extend(bullet.text for bullet in section.bullets)
    return "\n".join(parts)


def _not_evaluable(*, job_revision_id: str, original_text: str, tailored_text: str, config: AlignmentConfig, reason: str, evidence_version_value: str = "") -> ResumeJDAlignmentReport:
    return ResumeJDAlignmentReport(
        report_id=_assembly_id(["not-evaluable", job_revision_id, _text_hash(original_text), _text_hash(tailored_text), config.scorer_version]),
        job_revision_id=job_revision_id or "unknown",
        jd_hash="",
        evidence_version=evidence_version_value,
        scorer_version=config.scorer_version,
        original_artifact_id=f"original:{_text_hash(original_text)[:16]}" if original_text else "",
        tailored_artifact_id=f"tailored:{_text_hash(tailored_text)[:16]}" if tailored_text else "",
        components=[],
        original_components=[],
        original_score=None,
        tailored_score=None,
        aggregate_score=None,
        not_evaluable=True,
        formatting_valid=True,
        limitations=[reason, config.limitations_note],
    )


def evaluate_alignment(
    *,
    analysis: JDAnalysis | None,
    original_text: str,
    tailored_text: str = "",
    evidence: Sequence[CandidateEvidence] = (),
    claim_report: ClaimReport | None = None,
    config: AlignmentConfig | None = None,
    workflow_id: str = "",
    job_revision_id: str = "",
) -> ResumeJDAlignmentReport:
    """Compare the original and tailored resumes under identical inputs."""
    config = config or load_alignment_config()
    revision_id = job_revision_id or (analysis.job_revision_id if analysis is not None else "")
    ev_version = evidence_version(evidence) if evidence else ""

    has_jd = analysis is not None and bool(
        analysis.requirements or analysis.skills or analysis.tools or analysis.responsibilities or analysis.summary
    )
    if not has_jd:
        return _not_evaluable(
            job_revision_id=revision_id,
            original_text=original_text,
            tailored_text=tailored_text,
            config=config,
            reason="JD is missing or not analysable; alignment is not evaluable (not zero).",
            evidence_version_value=ev_version,
        )

    assert analysis is not None
    original_components = _evaluate_version(original_text or "", analysis=analysis, evidence=evidence, config=config)
    tailored_components = _evaluate_version(tailored_text or original_text or "", analysis=analysis, evidence=evidence, config=config)
    original_score = _aggregate(original_components, config)
    tailored_score = _aggregate(tailored_components, config)

    components: list[AlignmentComponent] = []
    for name in COMPONENT_NAMES:
        component = tailored_components[name]
        original_component = original_components.get(name)
        components.append(component.model_copy(update={"original_score": original_component.score if original_component else None}))

    formatting_valid, formatting_issues = _formatting(tailored_text or original_text or "", config)
    unsupported_claims = (
        [f"{claim.section}: {claim.text[:160]}" for claim in claim_report.claims if claim.support_status.value in {"UNSUPPORTED", "AMBIGUOUS"}]
        if claim_report is not None
        else []
    )
    # W3 (C1): the deterministic safety-floor subset — only these block.
    safety_blocks = (
        [
            f"{claim.section}: {span}"
            for claim in claim_report.claims
            for span in (claim.unsupported_spans or [])
            if any(_is_safety_reason(reason) for reason in (claim.unsupported_reasons or []))
        ]
        if claim_report is not None
        else []
    )
    required_component = _component_values(tailored_components, "required_keyword_coverage")
    required_total = [item for item in analysis.requirements if item.kind is RequirementKind.REQUIRED and not item.is_example]
    critical_missing = [
        item.requirement_id
        for item in required_total
        if item.requirement_id not in set(required_component.matched_requirement_ids)
    ]

    jd_hash = analysis.source_hash or _text_hash(" ".join(item.text for item in analysis.requirements))
    report_id = _assembly_id(
        [
            workflow_id or "preview",
            revision_id or "unknown",
            jd_hash,
            ev_version,
            config.scorer_version,
            _text_hash(original_text),
            _text_hash(tailored_text or original_text),
        ]
    )

    limitations = [
        config.limitations_note,
        config.weight_explanation,
        "N/A components are excluded and the remaining weights are renormalized.",
        "Coverage uses distinct normalized terms; repeating a keyword cannot inflate it, and 'e.g.'/OR alternatives are never mandatory.",
    ]
    if unsupported_claims:
        limitations.append("Unsupported/ambiguous claims are flagged for review (they ride along with a badge, C1).")
    if safety_blocks:
        limitations.append("Fabricated-content safety blocks present: repair the draft before approval.")
    if not tailored_text:
        limitations.append("No tailored resume was supplied; the tailored column mirrors the original text.")
    limitations = [note for note in limitations if note]

    return ResumeJDAlignmentReport(
        report_id=report_id,
        job_revision_id=revision_id or "unknown",
        jd_hash=jd_hash,
        evidence_version=ev_version,
        scorer_version=config.scorer_version,
        original_artifact_id=f"original:{_text_hash(original_text)[:16]}" if original_text else "",
        tailored_artifact_id=f"tailored:{_text_hash(tailored_text or original_text)[:16]}" if (tailored_text or original_text) else "",
        components=components,
        original_components=[original_components[name] for name in COMPONENT_NAMES],
        required_coverage=_component_values(tailored_components, "required_keyword_coverage").score,
        preferred_coverage=_component_values(tailored_components, "preferred_keyword_coverage").score,
        skill_coverage=_component_values(tailored_components, "skill_coverage").score,
        responsibility_alignment=_component_values(tailored_components, "responsibility_alignment").score,
        experience_alignment=_component_values(tailored_components, "experience_alignment").score,
        formatting_valid=formatting_valid,
        formatting_issues=formatting_issues,
        unsupported_claims=unsupported_claims,
        safety_blocks=safety_blocks,
        critical_missing_requirements=critical_missing,
        original_score=original_score,
        tailored_score=tailored_score,
        aggregate_score=tailored_score,
        not_evaluable=False,
        limitations=limitations,
    )


def evaluate_alignment_from_texts(
    *,
    jd_text: str,
    original_text: str,
    tailored_text: str = "",
    evidence: Sequence[CandidateEvidence] = (),
    claim_report: ClaimReport | None = None,
    config: AlignmentConfig | None = None,
    workflow_id: str = "",
    job_revision_id: str = "",
    title: str = "",
    company: str = "",
) -> ResumeJDAlignmentReport:
    """Build a :class:`JDAnalysis` from raw JD text, then evaluate alignment.

    Empty JD text is not-evaluable: it is never scored as zero and never falls
    back to the source/opportunity score.
    """
    config = config or load_alignment_config()
    if not str(jd_text or "").strip():
        return _not_evaluable(
            job_revision_id=job_revision_id,
            original_text=original_text,
            tailored_text=tailored_text,
            config=config,
            reason="JD text is empty; alignment is not evaluable (not zero).",
        )
    from src.agents.jd_analysis import analyze_jd_text

    analysis = analyze_jd_text(
        jd_text,
        job_revision_id=job_revision_id or "unknown",
        title=title,
        company=company,
    )
    return evaluate_alignment(
        analysis=analysis,
        original_text=original_text,
        tailored_text=tailored_text,
        evidence=evidence,
        claim_report=claim_report,
        config=config,
        workflow_id=workflow_id,
        job_revision_id=job_revision_id,
    )


# ---------------------------------------------------------------------------
# Serialization / persistence
# ---------------------------------------------------------------------------


def component_payload(component: AlignmentComponent) -> dict[str, Any]:
    return {
        "name": component.name,
        "applicable": component.applicable,
        "numerator": component.numerator,
        "denominator": component.denominator,
        "weight": component.weight,
        "score": component.score,
        "original_score": component.original_score,
        "matched_requirement_ids": list(component.matched_requirement_ids),
        "citations": list(component.citations),
        "limitations": list(component.limitations),
    }


def alignment_payload(report: ResumeJDAlignmentReport) -> dict[str, Any]:
    return {
        "ok": True,
        "report_id": report.report_id,
        "job_revision_id": report.job_revision_id,
        "jd_hash": report.jd_hash,
        "evidence_version": report.evidence_version,
        "scorer_version": report.scorer_version,
        "original_artifact_id": report.original_artifact_id,
        "tailored_artifact_id": report.tailored_artifact_id,
        "original_score": report.original_score,
        "tailored_score": report.tailored_score,
        "aggregate_score": report.aggregate_score,
        "delta": report.delta,
        "not_evaluable": report.not_evaluable,
        "blocks_approval": report.blocks_approval,
        "required_coverage": report.required_coverage,
        "preferred_coverage": report.preferred_coverage,
        "skill_coverage": report.skill_coverage,
        "responsibility_alignment": report.responsibility_alignment,
        "experience_alignment": report.experience_alignment,
        "formatting_valid": report.formatting_valid,
        "formatting_issues": list(report.formatting_issues),
        "unsupported_claims": list(report.unsupported_claims),
        "critical_missing_requirements": list(report.critical_missing_requirements),
        "limitations": list(report.limitations),
        "components": [component_payload(component) for component in report.components],
        "original_components": [component_payload(component) for component in report.original_components],
        "generated_at": report.generated_at,
    }


def persist_alignment(store: Any, report: ResumeJDAlignmentReport, *, workflow_id: str = "", job_revision_id: str = "") -> str:
    """Persist an alignment report and its components (migration 005 tables)."""
    now = utc_now()
    with store.transaction() as conn:  # type: ignore[attr-defined]
        conn.execute(
            """
            INSERT OR REPLACE INTO alignment_reports
            (report_id, workflow_id, job_revision_id, jd_hash, evidence_version, scorer_version,
             original_artifact_id, tailored_artifact_id, original_score, tailored_score, aggregate_score,
             delta, not_evaluable, formatting_valid, unsupported_claims_json, critical_missing_json,
             payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                report.report_id,
                workflow_id,
                job_revision_id or report.job_revision_id,
                report.jd_hash,
                report.evidence_version,
                report.scorer_version,
                report.original_artifact_id,
                report.tailored_artifact_id,
                report.original_score,
                report.tailored_score,
                report.aggregate_score,
                report.delta,
                1 if report.not_evaluable else 0,
                1 if report.formatting_valid else 0,
                json.dumps(list(report.unsupported_claims)),
                json.dumps(list(report.critical_missing_requirements)),
                report.model_dump_json(),
                now,
            ),
        )
        for component in report.components:
            component_id = _assembly_id(["component", report.report_id, component.name])
            conn.execute(
                """
                INSERT OR REPLACE INTO alignment_components
                (component_id, report_id, name, applicable, numerator, denominator, weight, score,
                 original_score, citations_json, limitations_json, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    component_id,
                    report.report_id,
                    component.name,
                    1 if component.applicable else 0,
                    component.numerator,
                    component.denominator,
                    component.weight,
                    component.score,
                    component.original_score,
                    json.dumps(list(component.citations)),
                    json.dumps(list(component.limitations)),
                    component.model_dump_json(),
                    now,
                ),
            )
    return report.report_id


def load_alignment_report(store: Any, report_id: str) -> ResumeJDAlignmentReport | None:
    with store.transaction() as conn:  # type: ignore[attr-defined]
        row = conn.execute("SELECT payload_json FROM alignment_reports WHERE report_id = ?", (report_id,)).fetchone()
    if row is None:
        return None
    payload = row["payload_json"] if hasattr(row, "keys") else row[0]
    return ResumeJDAlignmentReport.model_validate_json(payload)


# ---------------------------------------------------------------------------
# Graph integration
# ---------------------------------------------------------------------------


def build_alignment_node(
    *,
    analysis: JDAnalysis,
    evidence: Sequence[CandidateEvidence] = (),
    original_text: str,
    config: AlignmentConfig | None = None,
    draft_cache: dict[str, ResumeDraft] | None = None,
    store: Any | None = None,
) -> Any:
    """Return an ``EVALUATE_ALIGNMENT`` node for the shared graph.

    The tailored draft is read from ``draft_cache`` (shared with the tailor
    node); the report is returned on the graph state and optionally persisted.
    """
    resolved_config = config or load_alignment_config()
    cache = draft_cache if draft_cache is not None else {}

    def alignment_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        resolved_analysis = workflow.jd_analysis or analysis
        draft = cache.get(workflow.workflow_id)
        tailored_text = draft_to_text(draft)
        report = evaluate_alignment(
            analysis=resolved_analysis,
            original_text=original_text,
            tailored_text=tailored_text,
            evidence=evidence,
            claim_report=state.get("claim_report"),
            config=resolved_config,
            workflow_id=workflow.workflow_id,
            job_revision_id=workflow.job_revision_id,
        )
        workflow.alignment_report_id = report.report_id
        if store is not None:
            try:
                persist_alignment(store, report, workflow_id=workflow.workflow_id, job_revision_id=workflow.job_revision_id)
            except Exception:
                pass
        return {"workflow": workflow, "alignment_report": report}

    return alignment_node


def build_tailoring_alignment_nodes(
    *,
    evidence: Sequence[CandidateEvidence],
    profile: Any,
    template: Any,
    existing_resume: str,
    existing_sections: dict[str, str] | None = None,
    model: Any | None = None,
    strategy: str = "deterministic",
    config: AlignmentConfig | None = None,
    store: Any | None = None,
    target_industry_context: str = "",
    base_resume_path: Any | None = None,
    track_file_path: Any | None = None,
    base_bullet_constraints: Any | None = None,
) -> tuple[Any, Any, Any]:
    """Return ``(tailor_node, validate_claims_node, evaluate_alignment_node)``.

    They share one draft cache so the alignment node compares the exact tailored
    draft produced by the tailor node (no re-tailoring, no drift). The
    deterministic base-resume tracker runs before the LLM to supply per-bullet
    length constraints.
    """
    from src.agents.claim_validation import _is_safety_reason, validate_claims
    from src.agents.resume_tailoring import (
        STRATEGY_DETERMINISTIC,
        STRATEGY_MODEL,
        ResumeTailor,
        TailoringError,
        bullet_list,
        derive_constraints_from_sections,
        get_base_bullet_constraints,
        persist_tailoring,
        no_meaningful_identical_draft,
        record_resume_version,
    )
    from pathlib import Path as _Path

    resolved_config = config or load_alignment_config()
    cache: dict[str, ResumeDraft] = {}

    def _constraints(state: dict[str, Any]) -> Any:
        provided = state.get("base_resume_constraints")
        if provided:
            return provided
        if base_bullet_constraints is not None:
            return base_bullet_constraints
        if base_resume_path is not None and _Path(base_resume_path).exists():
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
        constraints = _constraints(state)
        tailor = ResumeTailor(model=model)
        draft = tailor.tailor(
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
            base_bullet_constraints=constraints,
        )
        # Forward-motion guarantee (C1): a model draft that FABRICATES content
        # (metric/date/employer/credential safety blocks, or domain fabrication
        # — healthcare/pharma claims are evidence-locked in both modes) is never
        # used as-is; fall back to the deterministic evidence-only draft.
        # Ordinary unsupported/ambiguous *flags* keep the model draft: they ride
        # along to approval with a badge (C1), never a dead end.
        if strategy == STRATEGY_MODEL and model is not None:
            probe = validate_claims(
                draft.claims, evidence=evidence, resume_version_id="probe", profile=profile
            )
            domain_fabrication = any(
                any("unsupported domain claim" in (reason or "").lower() for reason in (claim.unsupported_reasons or []))
                for claim in probe.claims
            )
            if probe.blocks_approval or domain_fabrication:
                logger.info(
                    "model draft hit the safety floor for %s; falling back to deterministic draft",
                    workflow.workflow_id,
                )
                draft = tailor.tailor(
                    analysis=analysis,
                    evidence=evidence,
                    profile=profile,
                    template=template,
                    existing_resume=existing_resume,
                    existing_sections=existing_sections,
                    workflow_id=workflow.workflow_id,
                    job_revision_id=workflow.job_revision_id or "rev-1",
                    strategy=STRATEGY_DETERMINISTIC,
                    target_industry_context=target_industry_context,
                    base_bullet_constraints=constraints,
                )
                draft = draft.model_copy(update={"tailoring_observability": {
                    **draft.tailoring_observability,
                    "draft_origin": "deterministic_fallback",
                    "fallback_reason": "The model draft failed claim safety validation. The fallback preserves authored wording.",
                }})
        cache[workflow.workflow_id] = draft
        record_resume_version(workflow, draft)
        logger.info("Résumé draft for %s: %s, %d bullets rewritten. %s", workflow.workflow_id,
                    draft.tailoring_observability["draft_origin"], draft.tailoring_observability["bullets_changed"],
                    draft.tailoring_observability.get("fallback_reason", ""))
        originals = [str(item.get("text") or "").strip() for item in bullet_list(_constraints(state)) if str(item.get("text") or "").strip()]
        return {"workflow": workflow, "tailoring_no_meaningful": no_meaningful_identical_draft(draft, originals)}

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

    def alignment_node(state: dict[str, Any]) -> dict[str, Any]:
        workflow = state["workflow"].model_copy(deep=True)
        analysis = workflow.jd_analysis
        if analysis is None:
            raise TailoringError("alignment node requires a JDAnalysis")
        draft = cache.get(workflow.workflow_id)
        report = evaluate_alignment(
            analysis=analysis,
            original_text=existing_resume,
            tailored_text=draft_to_text(draft),
            evidence=evidence,
            claim_report=state.get("claim_report"),
            config=resolved_config,
            workflow_id=workflow.workflow_id,
            job_revision_id=workflow.job_revision_id,
        )
        workflow.alignment_report_id = report.report_id
        # W3 (G9): record the ALIGN pass so the graph's loop budget counts.
        workflow.attempts_by_stage = {
            **workflow.attempts_by_stage,
            "evaluate_alignment": workflow.attempts_by_stage.get("evaluate_alignment", 0) + 1,
        }
        if store is not None:
            try:
                persist_alignment(store, report, workflow_id=workflow.workflow_id, job_revision_id=workflow.job_revision_id)
            except Exception:
                pass
        return {"workflow": workflow, "alignment_report": report}

    return tailor_node, claims_node, alignment_node


__all__ = [
    "SCORER_VERSION",
    "CONFIG_PATH",
    "COMPONENT_NAMES",
    "AlignmentConfig",
    "load_alignment_config",
    "draft_to_text",
    "evaluate_alignment",
    "evaluate_alignment_from_texts",
    "component_payload",
    "alignment_payload",
    "persist_alignment",
    "load_alignment_report",
    "build_alignment_node",
    "build_tailoring_alignment_nodes",
]
