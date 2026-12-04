"""Bounded candidate-matching node (Phase 4; v2 in W2 — gaps G6/G7).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/candidate_matching.py``.

:class:`CandidateMatcher` compares a typed :class:`~workflow.domain.JDAnalysis`
against a read-only set of :class:`~workflow.domain.CandidateEvidence` and
returns a typed :class:`~workflow.domain.CandidateMatch`. It is a decision
node, not an executor: it cannot browse, send, or mutate the candidate profile.

Status semantics (kept deliberately distinct):

- ``STRONG``: direct evidence supports the requirement (v2: coverage clears the
  STRONG bar **and** at least one matched skill/tool key term — filler tokens
  never qualify).
- ``PARTIAL``: evidence supports only part of the requirement (v2 thresholds:
  ≥ 2 distinct named matched terms **or** coverage ≥ 0.25; an adjacent-industry
  peer hit also lands here).
- ``MISSING``: the evidence set is available but nothing supports the requirement.
- ``UNKNOWN``: not enough information to decide — no evidence at all, an
  illustrative alternative with no matching evidence, a lone-term requirement
  that did not match, or a claimed-but-unnamed model match (the owner's
  "Matched 1 term(s)" complaint: without names, a match is unknowable).

v2 changes (03-agent-system-spec §3.2 matcher protocol):

- **Matched terms are returned by name** (``matched_terms`` per requirement) —
  "Matched 1 term(s)" without naming is banned at the schema level.
- **Adjacency protocol**: when a requirement term is covered only via an
  adjacent industry (``industry_adjacency.yaml``), the entry is PARTIAL with
  ``adjacency_used`` set to the industry path (e.g. ``healthcare→pharma``) —
  a peer hit is never STRONG; peer coverage is scaled by the family weight.
- Evidence may be supplied as an :class:`~agents.evidence.builder.EvidenceSet`
  (profile template + resume) or as plain ``CandidateEvidence`` records.
- The model path's claimed terms are validated against the requirement's own
  token vocabulary: invented unnamed matches are dropped, and a model PARTIAL
  with zero real named terms is demoted to UNKNOWN.
- The model call is observed (C3 ``invoke_structured_tracked``); typed failures
  propagate unchanged (a malformed model output is an error, never a silent
  fallback), and the no-model deterministic run records its own
  ``mode="deterministic"`` invocation — never silent.
"""

from __future__ import annotations

import re
import time
from typing import Any, Iterable, Sequence

from pydantic import BaseModel, ConfigDict, Field

from src.agents import agent_prompts
from src.agents.domain_taxonomy import (
    DomainLevel,
    classify_text,
    match_level,
    requirement_text as _domain_requirement_text,
)
from src.agents.evidence.adjacency import AdjacencyGraph, adjacency_path
from src.agents.evidence.builder import EvidenceSet, build_evidence_set
from src.workflow.domain import (
    CandidateEvidence,
    CandidateMatch,
    EvidenceMetric,
    JDAnalysis,
    JDRequirement,
    MatchStatus,
    RequirementMatch,
    EvidenceVerificationStatus,
)

MATCHER_VERSION = "candidate-matcher/v2"

_STOPWORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", "of",
    "with", "is", "are", "was", "were", "be", "been", "being", "have", "has",
    "had", "will", "would", "could", "should", "can", "you", "your", "we",
    "our", "they", "their", "this", "that", "from", "by", "as", "into",
    "across", "role", "team", "teams", "job", "work", "experience", "skills",
    "including", "strong", "build", "building", "using", "used", "new", "help",
    "ability", "responsibilities", "requirements", "preferred", "company",
    "required", "must", "need", "years", "year", "plus", "nice", "have",
}
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9+#./\-]{1,}")
_STRONG_THRESHOLD = 0.6
#: W2 thresholds (03 §3.2): PARTIAL needs ≥2 distinct named matched terms or
#: coverage ≥ 0.25 — a single lucky token is never "partial support".
_PARTIAL_MIN_TERMS = 2
_PARTIAL_MIN_COVERAGE = 0.25
#: Generic requirement-text tokens that never count as skill/tool evidence on
#: their own (03 §3.2: "filler tokens never qualify" for STRONG). Matched
#: terms outside this set are what make a match real.
_FILLER_TERMS = {
    "industry", "industries", "familiarity", "familiar", "knowledge", "understanding",
    "comfortable", "proficiency", "proficient", "background", "exposure",
    "expertise", "experience", "experienced", "track", "record",
    "demonstrated", "proven", "solid", "extensive", "relevant", "related",
    "working", "general", "good", "deep", "broad",
}


class CandidateMatchingError(RuntimeError):
    """Raised when matching cannot be performed on the supplied inputs."""


# --- internal structured-output schema -------------------------------------


class _EntryDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    requirement_id: str = Field(min_length=1)
    status: str = "UNKNOWN"
    evidence_ids: list[str] = Field(default_factory=list)
    matched_terms: list[str] = Field(default_factory=list)
    rationale: str = ""

    def normalized_status(self) -> MatchStatus:
        value = str(self.status or "UNKNOWN").strip().upper()
        try:
            return MatchStatus(value)
        except ValueError:
            return MatchStatus.UNKNOWN


class _MatchDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    entries: list[_EntryDraft] = Field(default_factory=list)
    overall: str = "UNKNOWN"
    rationale: str = ""


# --- deterministic helpers -------------------------------------------------


def _tokens(text: str) -> set[str]:
    return {
        token
        for token in _WORD_RE.findall((text or "").lower())
        if token not in _STOPWORDS and len(token) > 1
    }


def _evidence_terms(evidence: CandidateEvidence) -> set[str]:
    terms: set[str] = set()
    for field in (evidence.approved_skills, evidence.approved_tools, evidence.approved_responsibilities):
        for item in field:
            terms.update(_tokens(item))
    terms.update(_tokens(evidence.source_quote))
    terms.update(_tokens(evidence.source_span))
    for metric in evidence.metrics:
        terms.update(_tokens(metric.description))
    return terms


def _requirement_terms(requirement: JDRequirement) -> set[str]:
    terms: set[str] = set()
    for item in requirement.skills:
        terms.update(_tokens(item))
    for item in requirement.tools:
        terms.update(_tokens(item))
    terms.update(_tokens(requirement.text))
    return terms


def _requirement_key_terms(requirement: JDRequirement) -> set[str]:
    key: set[str] = set()
    for item in requirement.skills:
        key.update(_tokens(item))
    for item in requirement.tools:
        key.update(_tokens(item))
    return key


def _named_terms(terms: Iterable[str]) -> list[str]:
    """Deterministic, de-duplicated term names for ``matched_terms``."""
    return sorted({str(term or "").strip() for term in terms if str(term or "").strip()})


class _AdjacencyLookup:
    """Deterministic requirement-term → peer-industry lookup (v2 protocol).

    Indexes each owned industry's peers' vocab hint terms (03 §3.5 ``terms``)
    plus the peer industry's own name. A term found only here is "covered via
    adjacency": PARTIAL + ``adjacency_used``, never STRONG. Built per run from
    the evidence set's industries and graph — pure data, no heuristics.
    """

    def __init__(self, industries: Sequence[str], graph: AdjacencyGraph) -> None:
        self._term_peers: dict[str, tuple[str, str, float]] = {}
        self.industries = [str(item or "").strip() for item in industries if str(item or "").strip()]
        for owned in self.industries:
            key = owned.strip().lower().replace(" ", "_")
            for peer in graph.peers(key):
                path = adjacency_path(key, peer)
                weight = graph.weight(peer)
                vocab = list(graph.hint_terms(peer))
                vocab.append(peer.replace("_", " "))
                for term in vocab:
                    for token in _tokens(term):
                        self._term_peers.setdefault(token, (peer, path, weight))

    def lookup(self, term: str) -> tuple[str, str, float] | None:
        """``(peer_industry, path, weight)`` when the term is adjacent-only covered."""
        return self._term_peers.get(str(term or "").strip().lower())

    def __bool__(self) -> bool:
        return bool(self._term_peers)


def apply_domain_guard(
    requirement: JDRequirement,
    supporting_evidence: Sequence[CandidateEvidence],
    status: MatchStatus,
    rationale: str,
) -> tuple[MatchStatus, str]:
    """Supplement a token-based match with deterministic domain semantics.

    Healthcare and pharma/life-sciences are NOT interchangeable: a requirement
    asking for pharmaceutical clinical-trial experience is never STRONG on
    healthcare-only evidence. ADJACENT never upgrades a status; it only
    explains transferable context. UNKNOWN is left untouched.
    """
    if status is MatchStatus.UNKNOWN:
        return status, rationale
    required = classify_text(_domain_requirement_text(requirement))
    if not required:
        return status, rationale
    level = match_level(requirement, list(supporting_evidence))
    label = ",".join(sorted(required))
    if level is DomainLevel.EXACT:
        return status, rationale + f" Domain: exact ({label} verified)."
    if level is DomainLevel.ADJACENT:
        note = (
            f" Domain: adjacent — requires {label} but only related-domain "
            "experience is verified; not direct evidence of the requested domain."
        )
        if status is MatchStatus.STRONG:
            return MatchStatus.PARTIAL, rationale + note
        return status, rationale + note
    note = f" Domain: no verified domain match for {label}."
    if status is MatchStatus.STRONG:
        return MatchStatus.PARTIAL, rationale + note
    return status, rationale + note


def _match_requirement(
    requirement: JDRequirement,
    evidence: Sequence[CandidateEvidence],
    *,
    adjacency: _AdjacencyLookup | None = None,
) -> tuple[MatchStatus, list[str], list[str], str, str]:
    """Deterministic v2 core for one requirement.

    Returns ``(status, evidence_ids, matched_terms, adjacency_used, rationale)``.
    Never returns an unnamed match: whenever any term matched, ``matched_terms``
    carries the concrete token names and the rationale quotes them.
    """
    if not evidence:
        return (
            MatchStatus.UNKNOWN,
            [],
            [],
            "",
            "No candidate evidence was supplied; support cannot be determined.",
        )
    key_terms = _requirement_key_terms(requirement)
    terms = _requirement_terms(requirement)
    if not terms:
        return (
            MatchStatus.UNKNOWN,
            [],
            [],
            "",
            "Requirement has insufficient concrete terms to evaluate.",
        )
    # A LONG requirement resting on a single *real* term (filler words don't
    # count) that did not match is unknowable (UNKNOWN), not unsupported
    # (MISSING) — 03 §3.2 "single-token long-requirement matches → UNKNOWN".
    # A bare tool word ("Snowflake") that misses is a real, knowable gap →
    # MISSING, and so is a long requirement with ≥2 unmatched real terms.
    real_terms = terms - _FILLER_TERMS
    lone_term = len(real_terms) <= 1 and len(requirement.text.split()) > 3

    direct_evidence_ids: list[str] = []
    direct_terms: set[str] = set()
    best_coverage = 0.0
    peer_evidence_ids: list[str] = []
    peer_terms: dict[str, tuple[str, str, float]] = {}
    peer_coverage = 0.0
    for item in evidence:
        item_terms = _evidence_terms(item)
        overlap = terms & item_terms
        if overlap:
            if key_terms:
                coverage = len(key_terms & item_terms) / len(key_terms)
            else:
                coverage = len(overlap) / len(terms)
            direct_evidence_ids.append(item.evidence_id)
            direct_terms.update(overlap)
            best_coverage = max(best_coverage, coverage)
            continue
        peer_evidence_ids.append(item.evidence_id)

    # Scoring hook (03 §3.5): a requirement term NOT covered directly is looked
    # up through adjacency. Uncovered terms map to peer-industry vocab; the
    # grounding facts are the non-overlapping evidence records (the closest
    # supporting context — the protocol requires quoting a supporting fact).
    uncovered = terms - direct_terms
    if adjacency is not None:
        for term in sorted(uncovered):
            hit = adjacency.lookup(term)
            if hit is not None:
                peer, path, weight = hit
                peer_terms[term] = (peer, path, weight)

    matched_terms = _named_terms(set(direct_terms) | set(peer_terms))
    adjacency_used = ""
    if peer_terms:
        # Deterministic path label: the peer term appearing EARLIEST in the
        # requirement text names the path (e.g. healthcare→pharma).
        text_lower = requirement.text.lower()
        first_term = min(peer_terms, key=lambda term: (text_lower.find(term), term))
        adjacency_used = peer_terms[first_term][1]
        # Coverage math (03 §3.5): direct 1.0 × peer_weight, per matched term.
        peer_coverage = sum((1.0 / len(terms)) * weight for _, _, weight in peer_terms.values())
    if direct_evidence_ids:
        evidence_ids = direct_evidence_ids
        effective_coverage = best_coverage
        # STRONG requires a real term: an explicit skill/tool key term when the
        # requirement declares them, else any non-filler matched token (03 §3.2:
        # filler tokens never qualify).
        has_key_hit = (
            bool(key_terms & direct_terms)
            if key_terms
            else bool(direct_terms - _FILLER_TERMS)
        )
        peer_hit = bool(peer_terms)
    elif peer_evidence_ids and peer_terms:
        evidence_ids = list(dict.fromkeys(peer_evidence_ids))
        effective_coverage = peer_coverage
        has_key_hit = False  # a peer hit is never direct skill/tool proof
        peer_hit = True
    else:
        evidence_ids = []
        effective_coverage = 0.0
        has_key_hit = False
        peer_hit = False

    if not evidence_ids:
        if requirement.is_example:
            return (
                MatchStatus.UNKNOWN,
                [],
                [],
                "",
                "Illustrative alternative; no matching evidence is required.",
            )
        if lone_term:
            return (
                MatchStatus.UNKNOWN,
                [],
                [],
                "",
                "The requirement's single concrete term did not match any "
                "evidence; support cannot be determined.",
            )
        rationale = "No candidate evidence supports this requirement."
        level = match_level(requirement, list(evidence))
        if level is DomainLevel.ADJACENT:
            rationale += (
                " Domain: adjacent — related-domain experience exists but the "
                "requested domain is not directly verified."
            )
        elif level is DomainLevel.NO_MATCH:
            rationale += " Domain: no verified domain match."
        return (MatchStatus.MISSING, [], [], "", rationale)

    best_id = evidence_ids[0]
    named = ", ".join(f"'{term}'" for term in matched_terms[:6]) if matched_terms else "(none)"
    if peer_hit and direct_terms:
        paths = sorted({path for _, path, _ in peer_terms.values()})
        peer_named = ", ".join(f"'{term}'" for term in sorted(peer_terms)) if peer_terms else ""
        rationale = (
            f"Matched term(s) {named} against {best_id} (coverage={effective_coverage:.2f}); "
            f"term(s) {peer_named} via adjacent industry ({', '.join(paths)})."
        )
    elif peer_hit:
        paths = sorted({path for _, path, _ in peer_terms.values()})
        rationale = (
            f"Matched term(s) {named} via adjacent industry ({', '.join(paths)}) "
            f"against {best_id} (scaled coverage={effective_coverage:.2f})."
        )
    else:
        rationale = f"Matched term(s) {named} against {best_id} (coverage={effective_coverage:.2f})."

    if peer_hit:
        # Adjacency protocol: an adjacency-supported match lands at PARTIAL,
        # never STRONG (03 §3.2) — even when direct terms also matched.
        status = MatchStatus.PARTIAL
    elif effective_coverage >= _STRONG_THRESHOLD and has_key_hit:
        status = MatchStatus.STRONG
    elif len(direct_terms) >= _PARTIAL_MIN_TERMS or effective_coverage >= _PARTIAL_MIN_COVERAGE:
        status = MatchStatus.PARTIAL
    else:
        status = MatchStatus.UNKNOWN

    supporting = [item for item in evidence if item.evidence_id in set(evidence_ids)]
    status, rationale = apply_domain_guard(requirement, supporting, status, rationale)
    return status, evidence_ids, matched_terms, adjacency_used, rationale


def _overall(entries: Sequence[RequirementMatch]) -> MatchStatus:
    if not entries:
        return MatchStatus.UNKNOWN
    missing = any(entry.status == MatchStatus.MISSING for entry in entries)
    unknown = any(entry.status == MatchStatus.UNKNOWN for entry in entries)
    partial = any(entry.status == MatchStatus.PARTIAL for entry in entries)
    if missing:
        return MatchStatus.MISSING
    if unknown:
        return MatchStatus.UNKNOWN
    if partial:
        return MatchStatus.PARTIAL
    return MatchStatus.STRONG


def _evidence_payload(evidence: Sequence[CandidateEvidence]) -> list[dict[str, Any]]:
    return [
        {
            "evidence_id": item.evidence_id,
            "verification_status": item.verification_status.value,
            "source_quote": item.source_quote[:400],
            "approved_skills": item.approved_skills,
            "approved_tools": item.approved_tools,
            "approved_responsibilities": item.approved_responsibilities,
        }
        for item in evidence
    ]


def _validate_matched_terms(claimed: Sequence[str], requirement: JDRequirement) -> list[str]:
    """Keep only claimed terms the requirement actually contains (v2 protocol).

    A model may name any terms; the matcher only accepts names whose tokens
    appear in the requirement's own vocabulary — invented matches cannot
    survive validation.
    """
    allowed = _requirement_terms(requirement)
    kept = [term for term in claimed if set(_tokens(str(term))) & allowed]
    return _named_terms(kept)


def _derive_matched_terms(
    evidence_ids: Sequence[str],
    evidence_by_id: dict[str, CandidateEvidence],
    requirement: JDRequirement,
) -> list[str]:
    """Name the terms a cited-evidence match actually rests on.

    Used when the model claims STRONG/PARTIAL without naming terms: the claim
    is only kept when the cited evidence genuinely overlaps the requirement's
    own vocabulary — the names come from the overlap, never from the model.
    """
    requirement_terms = _requirement_terms(requirement)
    overlap: set[str] = set()
    for evidence_id in evidence_ids:
        item = evidence_by_id.get(evidence_id)
        if item is None:
            continue
        overlap |= requirement_terms & _evidence_terms(item)
    return _named_terms(overlap)


def _records_from_evidence_set(evidence_set: EvidenceSet) -> list[CandidateEvidence]:
    """EvidenceSet facts → matchable ``CandidateEvidence`` records.

    Every fact becomes a record so **profile facts are matchable** (G7 DoD):
    template facts keep their ``fact_*`` id (owner-attested → VERIFIED), resume
    facts round-trip on their original evidence id so downstream consumers of
    ``evidence_ids`` (tailoring, claims) keep working unchanged. Template
    records never enter the tailoring evidence index — the profile enriches
    matching, it never auto-creates resume claims (03 §3.4).
    """
    records: list[CandidateEvidence] = []
    for fact in evidence_set.facts:
        if not fact.text:
            continue
        records.append(
            CandidateEvidence(
                evidence_id=fact.origin or fact.fact_id,
                source_document=("profile_template" if fact.source == "template" else "evidence_set"),
                source_quote=fact.span_quote or fact.text,
                source_span=fact.span_quote or fact.text,
                approved_skills=list(fact.skills),
                approved_tools=list(fact.tools),
                metrics=[EvidenceMetric(description=metric) for metric in fact.metrics if metric],
                verification_status=(
                    EvidenceVerificationStatus.VERIFIED
                    if fact.verified
                    else EvidenceVerificationStatus.UNVERIFIED
                ),
            )
        )
    return records


class CandidateMatcher:
    """Decision node mapping JD requirements to candidate evidence IDs.

    v2 (W2): names every matched term, applies the PARTIAL/UNKNOWN thresholds,
    and supports adjacent-industry matching through ``industry_adjacency.yaml``
    (``adjacency_used`` per entry, never STRONG via peers). Evidence may be an
    :class:`~agents.evidence.builder.EvidenceSet` (profile template + resume)
    or plain ``CandidateEvidence`` records; a run-level deterministic
    invocation record is emitted on the no-model path (C3, G4).
    """

    def __init__(
        self,
        model: Any | None = None,
        matcher_version: str = MATCHER_VERSION,
        *,
        adjacency: AdjacencyGraph | None = None,
    ) -> None:
        self.model = model
        self.matcher_version = matcher_version
        self.adjacency = adjacency or AdjacencyGraph(version=1)

    def match(
        self,
        analysis: JDAnalysis,
        evidence: Iterable[CandidateEvidence] | EvidenceSet,
        *,
        profile_version: int = 1,
        evidence_version: str = "",
        answer_seeds: dict[str, str] | None = None,
    ) -> CandidateMatch:
        if isinstance(evidence, EvidenceSet):
            evidence_set = evidence
            evidence_records = _records_from_evidence_set(evidence_set)
        else:
            evidence_records = list(evidence)
            evidence_set = build_evidence_set(
                adjacency=self.adjacency, resume_evidence=evidence_records
            )
        # Extraction is evidence of a source span, not candidate confirmation.
        # Neither deterministic nor model-assisted matching may promote it.
        unverified_records = [item for item in evidence_records
                              if item.verification_status is not EvidenceVerificationStatus.VERIFIED]
        evidence_records = [item for item in evidence_records
                            if item.verification_status is EvidenceVerificationStatus.VERIFIED]
        started = time.monotonic()
        if self.model is None:
            entries, overall, rationale = self._deterministic(
                analysis.requirements, evidence_records, evidence_set,
                answer_seeds=answer_seeds or {},
            )
            self._observe_deterministic(int((time.monotonic() - started) * 1000))
        else:
            entries, overall, rationale = self._with_model(
                analysis.requirements, evidence_records, evidence_set
            )
            # W2.5: the owner-declaration coverage applies on BOTH paths —
            # the model must not score a declared work authorization MISSING.
            entries = self._apply_answer_seeds(analysis.requirements, entries, answer_seeds or {})
            overall = _overall(entries)
        # Unconfirmed overlapping observations cannot prove a qualification or
        # its absence. Keep a missing result actionable instead of a false gap.
        by_id = {requirement.requirement_id: requirement for requirement in analysis.requirements}
        for index, entry in enumerate(entries):
            requirement = by_id.get(entry.requirement_id)
            if (entry.status is MatchStatus.MISSING and requirement is not None
                    and any((_requirement_terms(requirement) - _FILLER_TERMS) & _evidence_terms(item)
                            for item in unverified_records)):
                entries[index] = entry.model_copy(update={"status": MatchStatus.UNKNOWN,
                    "evidence_ids": [], "matched_terms": [], "adjacency_used": "",
                    "rationale": "Unverified candidate evidence requires confirmation."})
        overall = _overall(entries)
        return CandidateMatch(
            job_revision_id=analysis.job_revision_id,
            profile_version=profile_version,
            evidence_version=evidence_version,
            entries=entries,
            overall=overall,
            rationale=rationale,
            matcher_version=self.matcher_version,
        )

    @staticmethod
    def _apply_answer_seeds(
        requirements: Sequence[JDRequirement],
        entries: list[RequirementMatch],
        seeds: dict[str, str],
    ) -> list[RequirementMatch]:
        """Owner-declaration coverage for immigration-flagged requirements.

        Used directly by the deterministic path; re-applied after the model
        path so both produce identical seed coverage. Requirements the model
        already matched STRONG/PARTIAL are left untouched.
        """
        if not seeds:
            return entries
        declaration = str(seeds.get("work_authorization") or seeds.get("work_authorization_us") or "").strip()
        if not declaration:
            return entries
        by_id = {entry.requirement_id: entry for entry in entries}
        updated: list[RequirementMatch] = []
        for requirement in requirements:
            entry = by_id.get(requirement.requirement_id)
            if (
                entry is None
                or not getattr(requirement, "immigration_relevant", False)
                or entry.status in {MatchStatus.STRONG, MatchStatus.PARTIAL}
            ):
                if entry is not None:
                    updated.append(entry)
                continue
            updated.append(
                RequirementMatch(
                    requirement_id=requirement.requirement_id,
                    status=MatchStatus.PARTIAL,
                    evidence_ids=entry.evidence_ids,
                    matched_terms=["work_authorization"],
                    rationale=(
                        "Covered by the owner's declared work authorization "
                        f"(profile answer): {declaration[:160]}"
                    ),
                )
            )
        return updated

    def _observe_deterministic(self, duration_ms: int) -> None:
        """Record the deterministic run (G4: the fallback is never silent)."""
        try:
            from src.agents.observability import AgentInvocation, observe

            observe(
                AgentInvocation(
                    invocation_id=f"inv-{int(time.time() * 1000):x}",
                    stage="candidate_matching",
                    agent="candidate_matcher",
                    mode="deterministic",
                    parsed_ok=True,
                    duration_ms=max(0, int(duration_ms)),
                )
            )
        except Exception:  # noqa: BLE001 - observability must never break matching
            pass

    def _deterministic(
        self,
        requirements: Sequence[JDRequirement],
        evidence: Sequence[CandidateEvidence],
        evidence_set: EvidenceSet,
        *,
        answer_seeds: dict[str, str] | None = None,
    ) -> tuple[list[RequirementMatch], MatchStatus, str]:
        lookup = _AdjacencyLookup(evidence_set.industries, evidence_set.adjacency)
        seeds = answer_seeds or {}
        entries: list[RequirementMatch] = []
        for requirement in requirements:
            # W2.5 (G24): an immigration-flagged requirement is covered by the
            # owner's declared work authorization (profile answers_seed) — the
            # owner's declaration, never the matcher's invention. Unmatched
            # requirements fall through to the normal evidence path.
            seeds_used = False
            if getattr(requirement, "immigration_relevant", False):
                declaration = str(
                    seeds.get("work_authorization") or seeds.get("work_authorization_us") or ""
                ).strip()
                if declaration:
                    entries.append(
                        RequirementMatch(
                            requirement_id=requirement.requirement_id,
                            status=MatchStatus.PARTIAL,
                            evidence_ids=[],
                            matched_terms=["work_authorization"],
                            rationale=(
                                "Covered by the owner's declared work authorization "
                                f"(profile answer): {declaration[:160]}"
                            ),
                        )
                    )
                    seeds_used = True
            if seeds_used:
                continue
            status, evidence_ids, matched_terms, adjacency_used, rationale = _match_requirement(
                requirement, evidence, adjacency=lookup
            )
            entries.append(
                RequirementMatch(
                    requirement_id=requirement.requirement_id,
                    status=status,
                    evidence_ids=evidence_ids,
                    matched_terms=matched_terms,
                    adjacency_used=adjacency_used,
                    rationale=rationale,
                )
            )
        overall = _overall(entries)
        return entries, overall, f"Deterministic match over {len(evidence)} evidence record(s)."

    def _with_model(
        self,
        requirements: Sequence[JDRequirement],
        evidence: Sequence[CandidateEvidence],
        evidence_set: EvidenceSet,
    ) -> tuple[list[RequirementMatch], MatchStatus, str]:
        prompt = agent_prompts.candidate_match_user(
            [
                {
                    "requirement_id": item.requirement_id,
                    "kind": item.kind.value,
                    "text": item.text,
                }
                for item in requirements
            ],
            _evidence_payload(evidence),
        )
        # W2: the model call is observed (C3); typed failures propagate — a
        # malformed model output is a typed error, never silently swallowed.
        from src.agents.observability import invoke_structured_tracked

        draft = invoke_structured_tracked(
            self.model,
            prompt,
            _MatchDraft,
            stage="candidate_matching",
            agent="candidate_matcher",
        )

        allowed_requirements = {item.requirement_id for item in requirements}
        allowed_evidence = {item.evidence_id for item in evidence}
        evidence_by_id = {item.evidence_id: item for item in evidence}
        by_requirement = {item.requirement_id: item for item in draft.entries}
        lookup = _AdjacencyLookup(evidence_set.industries, evidence_set.adjacency)
        entries: list[RequirementMatch] = []
        for requirement in requirements:
            item = by_requirement.get(requirement.requirement_id)
            if item is None:
                status, evidence_ids, matched_terms, adjacency_used, rationale = _match_requirement(
                    requirement, evidence, adjacency=lookup
                )
            else:
                # Constrain model output to known IDs; never trust invented links.
                evidence_ids = [eid for eid in item.evidence_ids if eid in allowed_evidence]
                matched_terms = _validate_matched_terms(item.matched_terms, requirement)
                adjacency_used = ""
                status = item.normalized_status()
                if not evidence:
                    status = MatchStatus.UNKNOWN
                    matched_terms = []
                if status in {MatchStatus.STRONG, MatchStatus.PARTIAL} and not evidence_ids:
                    status = MatchStatus.UNKNOWN
                rationale = item.rationale or "Model-assisted match."
                # v2: unnamed matches are banned. A claimed STRONG/PARTIAL
                # without named terms gets its names derived from the cited
                # evidence's real overlap; no real overlap → demoted to UNKNOWN.
                if status in {MatchStatus.STRONG, MatchStatus.PARTIAL} and not matched_terms:
                    matched_terms = _derive_matched_terms(evidence_ids, evidence_by_id, requirement)
                    if not matched_terms:
                        status = MatchStatus.UNKNOWN
                        rationale += " Demoted: no named matched terms."
                    else:
                        rationale += f" Matched term(s): {', '.join(matched_terms[:6])}."
                supporting = [evidence_by_id[eid] for eid in evidence_ids if eid in evidence_by_id]
                status, rationale = apply_domain_guard(requirement, supporting, status, rationale)
            entries.append(
                RequirementMatch(
                    requirement_id=requirement.requirement_id,
                    status=status,
                    evidence_ids=evidence_ids,
                    matched_terms=matched_terms,
                    adjacency_used=adjacency_used,
                    rationale=rationale,
                )
            )
        overall = _overall(entries)
        unknown_ids = [eid for eid in by_requirement if eid not in allowed_requirements]
        rationale = draft.rationale or f"Model-assisted match over {len(evidence)} evidence record(s)."
        if unknown_ids:
            rationale += f" Ignored {len(unknown_ids)} unknown requirement ID(s)."
        return entries, overall, rationale


__all__ = [
    "MATCHER_VERSION",
    "CandidateMatchingError",
    "CandidateMatcher",
    "apply_domain_guard",
    "build_evidence_set",
]
