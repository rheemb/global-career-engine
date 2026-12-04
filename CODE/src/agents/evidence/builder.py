"""C2 EvidenceSet — unified resume + profile evidence, adjacency-aware (W2).

Implements 02-architecture-blueprint §C2: matching and checking consume one
:class:`EvidenceSet` built from three sources, in strict precedence:

1. **template** — owner-authored ``my_profile.yaml`` facts (ground truth);
2. **resume** — parsed base-resume evidence (existing ``CandidateEvidence``,
   always carrying a verbatim ``span_quote``);
3. **vocab hints** — vocab-derived *hints* only (audit finding #7: they never
   become claims and never upgrade a match).

``span_quote`` is non-negotiable: resume facts quote the resume line, profile
facts quote the template line they were built from. ``covers()`` returns
``(covered, via_industry)`` — the adjacency dimension the Evidence tab renders.
"""

from __future__ import annotations

from typing import Any, Iterable, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.agents.evidence.adjacency import AdjacencyGraph, adjacency_path
from src.agents.evidence.profile_template import ProfileTemplate
from src.ingestion.candidate_evidence import DOMAIN_VOCAB, detect_terms
from src.workflow.domain import CandidateEvidence

FACT_SOURCES = ("template", "resume", "hints")
SourceKind = Literal["template", "resume", "hints"]


class ExperienceFact(BaseModel):
    """One verbatim-grounded fact (C2). ``source`` names the origin; the
    optional ``origin`` remembers the underlying evidence id for resume facts
    so evidence_ids round-trips stay intact."""

    model_config = ConfigDict(extra="forbid")

    fact_id: str
    text: str
    source: SourceKind
    industry: str = ""
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    span_quote: str = ""
    verified: bool = True
    origin: str = ""


class EvidenceSet(BaseModel):
    """The C2 evidence envelope: facts + industries + adjacency + ``covers``."""

    model_config = ConfigDict(extra="forbid")

    facts: list[ExperienceFact] = Field(default_factory=list)
    industries: list[str] = Field(default_factory=list)
    adjacency: AdjacencyGraph
    #: Vocabulary-derived hints (skill/tool names); consumed as boosts only.
    hints: list[str] = Field(default_factory=list)

    def covers(self, term: str) -> tuple[bool, str]:
        """``(covered?, via_industry)`` for one term.

        - direct: any fact's text/skills/tools mentions the term;
        - adjacency: no direct hit but the term maps to a peer industry of an
          owned industry — covered via that peer (``via_industry=peer``).
        """
        needle = str(term or "").strip().lower()
        if not needle:
            return False, ""
        for fact in self.facts:
            if not fact.verified:
                continue
            haystack = " ".join([fact.text, *fact.skills, *fact.tools]).lower()
            if needle in haystack:
                return True, ""
        for owned in self.industries:
            for peer in self.adjacency.peers(owned):
                for vocab in self.adjacency.hint_terms(peer):
                    if needle in vocab.lower() or vocab.lower() in needle:
                        return True, peer
        return False, ""

    def facts_with_industry(self, industry: str) -> list[ExperienceFact]:
        return [fact for fact in self.facts if fact.industry.lower() == str(industry).lower()]


def _norm(value: Any) -> str:
    return " ".join(str(value or "").split())


def _has_metric(text: str) -> bool:
    """True when the line contains a number-bearing metric (reuse ingest regex)."""
    from src.ingestion.candidate_evidence import extract_metrics

    return bool(extract_metrics(text))


def _det_fact_id(prefix: str, *parts: str) -> str:
    import hashlib

    digest = hashlib.sha1("|".join(str(part) for part in parts).encode("utf-8")).hexdigest()[:20]
    return f"{prefix}_{digest}"


def fact_from_profile_template(template: ProfileTemplate) -> list[ExperienceFact]:
    """Build template facts: achievements verbatim + skills/tools/systems.

    Every fact quotes its source line (the template line is the span quote for
    owner-authored facts — they are owner-attested, hence ``verified=True``).
    """
    facts: list[ExperienceFact] = []
    primary = template.industries[0].name if template.industries else ""

    for index, achievement in enumerate(template.achievements):
        text = _norm(achievement)
        if not text:
            continue
        # Achievements carry only their own verbatim text — never the whole
        # profile's skill/tool lists (blanket-carrying would let any fact
        # "match" every tool the owner declares, which is exactly the
        # matching-truth bug W2 exists to kill). Dedicated skill/tool facts
        # below are the matchable surface for declared skills and tools.
        facts.append(
            ExperienceFact(
                fact_id=_det_fact_id("fact", "template", "achievement", text, str(index)),
                text=text,
                source="template",
                industry=primary,
                skills=[],
                tools=[],
                metrics=[text] if _has_metric(text) else [],
                span_quote=text,
                verified=True,
            )
        )

    for skill in template.skills:
        name = _norm(skill.name)
        if not name:
            continue
        detail = " | ".join(part for part in (f"level: {skill.level}" if skill.level else "", skill.evidence) if part)
        text = " ".join([name, detail]).strip()
        facts.append(
            ExperienceFact(
                fact_id=_det_fact_id("fact", "template", "skill", name),
                text=text or name,
                source="template",
                industry=primary,
                skills=[name],
                tools=[],
                metrics=[skill.evidence] if skill.evidence else [],
                span_quote=text or name,
                verified=True,
            )
        )

    for tool in template.tools:
        name = _norm(tool)
        if not name:
            continue
        facts.append(
            ExperienceFact(
                fact_id=_det_fact_id("fact", "template", "tool", name),
                text=name,
                source="template",
                industry=primary,
                skills=[],
                tools=[name],
                metrics=[],
                span_quote=name,
                verified=True,
            )
        )

    for industry in template.industries:
        systems = [_norm(system) for system in industry.systems if _norm(system)]
        if not systems:
            continue
        text = f"{industry.name} systems: " + ", ".join(systems)
        facts.append(
            ExperienceFact(
                fact_id=_det_fact_id("fact", "template", "industry", industry.name),
                text=text,
                source="template",
                industry=industry.name,
                skills=systems,
                tools=[],
                metrics=[industry.note] if industry.note else [],
                span_quote=text,
                verified=True,
            )
        )
    return facts


def fact_from_candidate_evidence(item: CandidateEvidence) -> ExperienceFact:
    """Wrap one parsed-resume evidence record as a resume-source fact.

    ``span_quote`` is the evidence's verbatim quote (non-negotiable, C2); the
    ``origin`` keeps the evidence id so downstream ``evidence_ids`` consumers
    (tailoring/claims) keep working unchanged.
    """
    industry = ""
    tags = detect_terms(" ".join([item.source_quote, item.source_span, item.employer]), DOMAIN_VOCAB)
    if tags:
        industry = tags[0]
    return ExperienceFact(
        fact_id=_det_fact_id("fact", "resume", item.evidence_id),
        text=item.source_quote or item.source_span,
        source="resume",
        industry=industry,
        skills=list(item.approved_skills),
        tools=list(item.approved_tools),
        metrics=[metric.description for metric in item.metrics],
        span_quote=item.source_quote or item.source_span,
        verified=item.verification_status.value == "VERIFIED",
        origin=item.evidence_id,
    )


def hint_terms_for(template: ProfileTemplate) -> list[str]:
    """Vocab-derived hint terms (owner-declared skills/tools/systems names).

    These are deliberately *hints*, not facts: they boost matching recall but
    are excluded from span-quote-bearing claims (audit finding #7).
    """
    hints: list[str] = []
    for skill in template.skills:
        if _norm(skill.name):
            hints.append(_norm(skill.name))
    hints.extend(_norm(tool) for tool in template.tools if _norm(tool))
    for industry in template.industries:
        for system in industry.systems:
            if _norm(system):
                hints.append(_norm(system))
    return list(dict.fromkeys(hints))


def build_evidence_set(
    *,
    template: ProfileTemplate | None = None,
    resume_evidence: Iterable[CandidateEvidence] = (),
    adjacency: AdjacencyGraph | None = None,
) -> EvidenceSet:
    """Build the C2 EvidenceSet with strict source precedence.

    Template facts first, resume facts second, vocab terms third (as hints).
    Deterministic: identical inputs yield identical fact IDs and order.
    """
    template = template or ProfileTemplate(version=1)
    adjacency = adjacency or AdjacencyGraph(version=1)

    facts: list[ExperienceFact] = fact_from_profile_template(template)
    seen: set[str] = {fact.text.lower() for fact in facts}
    for item in resume_evidence:
        fact = fact_from_candidate_evidence(item)
        if not fact.text or (fact.verified and fact.text.lower() in seen):
            continue
        if fact.verified:
            seen.add(fact.text.lower())
        facts.append(fact)

    industries = list(template.industry_names)
    # Declared pivots contribute the target industry to the owned set too
    # (the owner explicitly claims it — 03 §3.4 ``pivots``).
    for pivot in template.pivots:
        if pivot.to_industry and pivot.to_industry not in industries:
            industries.append(pivot.to_industry)

    return EvidenceSet(
        facts=facts,
        industries=industries,
        adjacency=adjacency,
        hints=hint_terms_for(template),
    )


def adjacency_used_label(owned: Sequence[str], peer: str) -> str:
    """``healthcare→pharma`` style label for the first owned industry."""
    if not owned:
        return peer
    return adjacency_path(owned[0], peer)


__all__ = [
    "FACT_SOURCES",
    "ExperienceFact",
    "EvidenceSet",
    "adjacency_used_label",
    "build_evidence_set",
    "fact_from_candidate_evidence",
    "fact_from_profile_template",
    "hint_terms_for",
]
