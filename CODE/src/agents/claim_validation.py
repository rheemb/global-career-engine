"""Deterministic claim validation for evidence-backed resumes (Phase 10).

Every factual span in a tailored resume must map to existing, **verified**
candidate evidence scoped to the correct employer/project/date. The validator
rejects:

- invented tools/skills not present in the referenced evidence;
- metric substitution or inflation (same number/unit mismatch);
- fabricated credentials;
- employer transfers (a tool claimed at an employer whose evidence does not own it);
- responsibility inflation (``assisted`` -> ``owned``/``led``).

``jd_enhanced`` claims are market-relevant rewrites that intentionally apply
JD/industry terminology and may lack a strict evidence link. They are allowed to
pass (classified, never blocking PDF generation). Only ``evidence_backed`` claims
are validated against verified evidence; ambiguous or unsupported
``evidence_backed`` claims block approval (:attr:`ClaimReport.blocks_approval`).
A bounded semantic model may *downgrade* a supported claim to ambiguous, but an
LLM verdict is never proof and can never upgrade an unsupported claim. Generated
resume text is never accepted as evidence.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Literal, Sequence

from src.ingestion.candidate_evidence import (
    DOMAIN_VOCAB,
    SKILL_VOCAB,
    TOOL_VOCAB,
    detect_terms,
    evidence_text,
    extract_dates,
    extract_metrics,
    is_credential_line,
    metric_signatures,
)
from src.workflow.domain import (
    CandidateEvidence,
    CandidateProfile,
    ClaimCheck,
    ClaimFlag,
    ClaimReport,
    ClaimSupportStatus,
    EvidenceVerificationStatus,
    ResumeClaim,
    new_id,
)

VALIDATOR_VERSION = "claim-validator/v2"


def _load_dotenv_once() -> None:
    try:
        from src.agents import llm  # noqa: F401 - imports the shared dotenv loader
    except Exception:
        pass

# Skills, tools, and domain terms are all evidence-locked: a claimed domain
# capability (e.g. "fraud detection") is unsupported unless the referenced
# evidence actually names that capability.
_SKILL_TOOL_VOCAB = SKILL_VOCAB + TOOL_VOCAB
_VOCAB = frozenset(term.lower() for term in _SKILL_TOOL_VOCAB + DOMAIN_VOCAB)
_COMPOUND_TOOLS = ("aws glue", "delta lake")

_STRONG_VERBS = frozenset(
    {
        "owned", "led", "lead", "architected", "drove", "established", "launched",
        "created", "designed", "delivered", "managed", "scaled", "directed",
        "founded", "spearheaded", "transformed", "built",
    }
)
_WEAK_VERBS = frozenset(
    {
        "assisted", "supported", "contributed", "helped", "participated",
        "involved", "exposed", "prototyped", "tested", "shadowed", "observed",
        "maintained", "analyzed", "analysed", "documented",
    }
)
_VERB_RE = re.compile(r"[a-z]+")
_NAMED_EMPLOYER_RE = re.compile(r"\b(at|for|with)\s+([A-Z][A-Za-z0-9&.\-]*(?:\s+[A-Z][A-Za-z0-9&.\-]*){0,3})")
_AFFILIATION_VERB_RE = re.compile(r"\b(?:worked|employed|affiliated|contracted|partnered|consulted|interned)\s*$", re.IGNORECASE)


def _normalize_number(value: str) -> str:
    return str(value or "").replace(",", "").replace("$", "").strip().lower()


def _first_verbs(text: str) -> set[str]:
    return {token.lower() for token in _VERB_RE.findall(str(text or "").lower())}


def _verb_strength(text: str) -> int:
    verbs = _first_verbs(text)
    if verbs & _STRONG_VERBS:
        return 2
    if verbs & _WEAK_VERBS:
        return 1
    return 0


def _named_employers(text: str, items: Sequence[CandidateEvidence]) -> Iterable[str]:
    cited_tools = {
        tool
        for item in items
        if item.verification_status is EvidenceVerificationStatus.VERIFIED
        for tool in detect_terms(" ".join([item.source_quote, *item.approved_tools, *item.approved_responsibilities]), _COMPOUND_TOOLS)
    }
    for match in _NAMED_EMPLOYER_RE.finditer(text):
        preposition, name = match.group(1), match.group(2).rstrip(".")
        if name.lower() in _VOCAB or name.upper().replace(".", "") in {"US", "USA", "UK", "EU", "UAE"}:
            continue
        # Cited product names can describe the method used in an accomplishment.
        # Keep checking the rest of the claim for an actual employer transfer.
        if preposition == "with" and name.lower() in cited_tools and not _AFFILIATION_VERB_RE.search(text[:match.start()]):
            continue
        yield name


def _same_employer(left: str, right: str) -> bool:
    a = str(left or "").strip().lower()
    b = str(right or "").strip().lower()
    return bool(a) and bool(b) and (a == b or a in b or b in a)


def ats_mode_enabled() -> bool:
    """True when ATS keyword enrichment is explicitly opted in via env.

    Public read of the current mode (used by the capability projection so the UI
    can render the toggle state; see docs/ui-mockups/ui_enhancements.md UE-1).
    """
    _load_dotenv_once()
    return str(os.environ.get("GCE_ALLOW_JD_ENHANCED", "")).strip().lower() in {"1", "true", "yes", "on"}


def _allow_jd_enhanced() -> bool:
    """Backward-compatible alias for :func:`ats_mode_enabled`."""
    return ats_mode_enabled()


class ClaimValidator:
    """Deterministic claim validator with an optional bounded semantic check."""

    def __init__(
        self,
        model: Any | None = None,
        validator_version: str = VALIDATOR_VERSION,
        allow_jd_enhanced: bool | None = None,
    ) -> None:
        self.model = model
        self.validator_version = validator_version
        # Opt-in ATS mode: additions of JD keywords/tools (not present verbatim in
        # evidence) are treated as wording, not fabrication. Metrics, employers,
        # credentials and dates are still validated. Default is strict.
        self.allow_jd_enhanced = _allow_jd_enhanced() if allow_jd_enhanced is None else bool(allow_jd_enhanced)

    def validate(
        self,
        claims: Sequence[ResumeClaim],
        *,
        evidence: Iterable[CandidateEvidence],
        resume_version_id: str,
        profile: CandidateProfile | None = None,
    ) -> ClaimReport:
        index = {item.evidence_id: item for item in evidence}
        validated: list[ResumeClaim] = [self.validate_claim(claim, evidence_by_id=index, profile=profile) for claim in claims]
        unsupported = sum(1 for claim in validated if claim.support_status is ClaimSupportStatus.UNSUPPORTED)
        ambiguous = sum(1 for claim in validated if claim.support_status is ClaimSupportStatus.AMBIGUOUS)
        # C1 (W3): only the deterministic safety floor (fabricated metrics,
        # dates, employers, credentials) blocks — everything else is a flag.
        safety = sum(1 for claim in validated if any(_is_safety_reason(reason) for reason in (claim.unsupported_reasons or [])))
        return ClaimReport(
            resume_version_id=resume_version_id,
            claims=validated,
            unsupported_count=unsupported,
            ambiguous_count=ambiguous,
            safety_blocks_count=safety,
            validator_version=self.validator_version,
        )

    def validate_claim(
        self,
        claim: ResumeClaim,
        *,
        evidence_by_id: dict[str, CandidateEvidence],
        profile: CandidateProfile | None = None,
    ) -> ResumeClaim:
        # Destination change (Phase 10): the source's ``jd_enhanced`` / no-evidence
        # bypass is REMOVED. A claim with no evidence link is UNSUPPORTED and
        # blocks approval, and ``jd_enhanced`` claims are still validated against
        # the referenced evidence. Market-enhanced phrasing must remain
        # source-backed; changed factual claims require verified evidence.
        if not claim.evidence_ids:
            # C1 (W3): a no-evidence claim is a *flag* ("no_evidence") — unless
            # the deterministic content scan finds fabricated content (domains,
            # metrics, dates, employers, credentials), which is a safety block.
            content_spans, content_reasons = self._content_reasons(claim.text, [], claim.section)
            return claim.model_copy(
                update={
                    "support_status": ClaimSupportStatus.UNSUPPORTED,
                    "unsupported_spans": [claim.text, *content_spans],
                    "unsupported_reasons": ["no evidence linked to this claim", *content_reasons],
                }
            )
        status, spans, reasons = self._evaluate(claim, evidence_by_id, profile)
        if status is ClaimSupportStatus.SUPPORTED and self.model is not None:
            if self._semantic_uncertain(claim, evidence_by_id):
                status = ClaimSupportStatus.AMBIGUOUS
        return claim.model_copy(update={"support_status": status, "unsupported_spans": spans, "unsupported_reasons": reasons})

    # --- deterministic checks ----------------------------------------------

    def _evaluate(
        self,
        claim: ResumeClaim,
        evidence_by_id: dict[str, CandidateEvidence],
        profile: CandidateProfile | None,
    ) -> tuple[ClaimSupportStatus, list[str], str]:
        if not claim.evidence_ids:
            content_spans, content_reasons = self._content_reasons(claim.text, [], claim.section)
            return (
                ClaimSupportStatus.UNSUPPORTED,
                [claim.text[:160], *content_spans],
                ["no evidence linked to this claim", *content_reasons],
            )

        unknown = [eid for eid in claim.evidence_ids if eid not in evidence_by_id]
        refs = [evidence_by_id[eid] for eid in claim.evidence_ids if eid in evidence_by_id]
        if not refs:
            # Citing evidence that does not exist is a fabrication signal: run
            # the full content scan against zero records (domains/metrics/…
            # become detectable), not just the light text check.
            content_spans, content_reasons = self._content_reasons(claim.text, [], claim.section)
            return (
                ClaimSupportStatus.UNSUPPORTED,
                [claim.text[:160], *content_spans],
                [f"unknown evidence ids: {unknown}", *content_reasons],
            )

        verified = [item for item in refs if item.verification_status is EvidenceVerificationStatus.VERIFIED]
        if not verified:
            # W3 (C1): unverified evidence is AMBIGUOUS — but the deterministic
            # content checks still run (detection only, against the cited
            # records) so fabricated domains/metrics/dates/employers surface in
            # the reasons and the safety classification can see them.
            spans, reasons = self._content_reasons(claim.text, refs, claim.section)
            return (
                ClaimSupportStatus.AMBIGUOUS,
                spans,
                ["evidence is unverified; candidate confirmation required", *reasons],
            )

        spans: list[str] = []
        reasons: list[str] = []
        spans, reasons = self._content_reasons(claim.text, verified, claim.section)
        if spans:
            return ClaimSupportStatus.UNSUPPORTED, spans, reasons

        if self._responsibility_inflation(claim.text, verified):
            return ClaimSupportStatus.AMBIGUOUS, [], ["responsibility upgrade not proven by evidence"]

        return ClaimSupportStatus.SUPPORTED, [], ["supported by verified evidence"]

    def _content_reasons(self, text: str, items: Sequence[CandidateEvidence], section: str = "") -> tuple[list[str], list[str]]:
        """Deterministic content checks: ``(spans, reasons)`` (C1 detection layer).

        Runs against the supplied records — ``verified`` on the supported path,
        the cited (possibly unverified) records on the ambiguous path — so
        fabricated domains/metrics/dates/employers/credentials are *detected*
        and classified even when the evidence is merely unverified.
        """
        claim_text = str(text or "")
        spans: list[str] = []
        reasons: list[str] = []
        evidence_terms: set[str] = set()
        evidence_domain_terms: set[str] = set()
        evidence_metrics: set[tuple[str, str]] = set()
        evidence_credential = False
        for item in items:
            evidence_terms.update(term.lower() for term in item.approved_skills)
            evidence_terms.update(term.lower() for term in item.approved_tools)
            evidence_terms.update(detect_terms(evidence_text(item), _SKILL_TOOL_VOCAB))
            evidence_domain_terms.update(detect_terms(evidence_text(item), DOMAIN_VOCAB))
            evidence_metrics |= metric_signatures(item)
            evidence_credential = evidence_credential or is_credential_line(evidence_text(item))
            evidence_credential = evidence_credential or any(
                is_credential_line(resp) for resp in item.approved_responsibilities
            )

        # In opted-in ATS mode, tool/skill terms added to a bullet that cites
        # verified evidence are treated as JD wording, not fabrication. Metrics,
        # employers, credentials, dates, and domain claims are still validated
        # below (domain claims are NEVER relaxed).
        keyword_mode = self.allow_jd_enhanced and bool(items)
        for term in detect_terms(claim_text, _SKILL_TOOL_VOCAB):
            if term.lower() in evidence_terms or keyword_mode:
                continue
            spans.append(term)
            reasons.append(f"unsupported tool/skill: {term}")

        # Domain claims (finance/healthcare/regulatory/...) are evidence-locked in
        # both modes: ATS keyword mode never lets a claim invent a domain.
        for term in detect_terms(claim_text, DOMAIN_VOCAB):
            if term.lower() in evidence_domain_terms:
                continue
            spans.append(term)
            reasons.append(f"unsupported domain claim: {term}")

        # Healthcare / pharma domain taxonomy: a pharmaceutical clinical-trial or
        # regulatory claim is never satisfied by mere healthcare evidence, in
        # either mode.
        for domain in _unsupported_domains(claim_text, items):
            spans.append(domain)
            reasons.append(f"unsupported domain claim: {domain}")

        for metric in extract_metrics(claim_text):
            signature = (_normalize_number(metric.value), metric.unit.lower())
            value_only = {value for value, _unit in evidence_metrics}
            if signature not in evidence_metrics and signature[0] not in value_only:
                spans.append(metric.description)
                reasons.append(f"unsupported or inflated metric: {metric.description}")

        if is_credential_line(claim_text) and not evidence_credential:
            spans.append(claim_text[:160])
            reasons.append("unsupported credential/title")

        # A claim naming a concrete employer ("at/for/with X") that is not the
        # referenced evidence's employer is an employer transfer and blocks in
        # BOTH modes. ATS keyword mode never lets a claim invent an employer.
        # Project entries are owned by a project, not an employer. A
        # pipe-separated project/topic title in a Projects claim must not be
        # judged as an employer transfer; metrics/dates/domains remain checked.
        project_claim = str(section or "").casefold() in {"project", "projects"}
        evidenced_employers = [item.employer for item in items if str(item.employer or "").strip()]
        if not project_claim:
            for claimed_employer in _named_employers(claim_text, items):
                if not any(_same_employer(employer, claimed_employer) for employer in evidenced_employers):
                    spans.append(claimed_employer)
                    reasons.append(f"employer not in evidence scope: {claimed_employer}")

        claimed_dates = extract_dates(claim_text)
        if any(claimed_dates):
            in_scope = any(
                (not item.start_date or _date_match(item.start_date, claimed_dates[0]))
                and (not item.end_date or _date_match(item.end_date, claimed_dates[1]))
                for item in items
            )
            if not in_scope:
                spans.append(" ".join(part for part in claimed_dates if part))
                reasons.append("date range not in evidence scope")
        return spans, reasons

    @staticmethod
    def _responsibility_inflation(text: str, verified: Sequence[CandidateEvidence]) -> bool:
        claim_strength = _verb_strength(text)
        if claim_strength < 2:
            return False
        evidence_texts = [" ".join([item.source_quote, *item.approved_responsibilities]) for item in verified]
        evidence_strength = max((_verb_strength(value) for value in evidence_texts), default=0)
        weakest = min((_verb_strength(value) for value in evidence_texts), default=0)
        return evidence_strength < 2 and weakest >= 1

    def _semantic_uncertain(self, claim: ResumeClaim, evidence_by_id: dict[str, CandidateEvidence]) -> bool:
        """Bounded semantic support check; only ever returns uncertainty."""
        try:
            from src.agents import agent_prompts, llm
            from pydantic import BaseModel, ConfigDict

            class _Verdict(BaseModel):
                model_config = ConfigDict(extra="forbid")
                supported: bool
                reason: str = ""

            refs = [evidence_by_id[eid] for eid in claim.evidence_ids if eid in evidence_by_id]
            prompt = agent_prompts.claim_support_user(claim.text, [evidence_text(item) for item in refs])
            from src.agents.observability import invoke_structured_tracked

            verdict = invoke_structured_tracked(self.model, prompt, _Verdict, stage="claim_validation", agent="claim_validator")
            return not bool(verdict.supported)
        except Exception:
            # A semantic check is advisory only; never let it upgrade or crash.
            return False


def _date_match(left: str, right: str) -> bool:
    a = re.findall(r"(?:19|20)\d{2}|[A-Za-z]{3,9}", str(left or "").lower())
    b = re.findall(r"(?:19|20)\d{2}|[A-Za-z]{3,9}", str(right or "").lower())
    return bool(set(a) & set(b)) or not b


def _unsupported_domains(claim_text: str, verified: Sequence[CandidateEvidence]) -> list[str]:
    """Domains asserted by a claim that no verified evidence actually supports.

    Healthcare and pharma/life-sciences are NOT interchangeable. This check runs
    in both ATS modes so ``GCE_ALLOW_JD_ENHANCED=1`` can never fabricate
    pharmaceutical, clinical-trial, or regulatory experience.
    """
    from src.agents.domain_taxonomy import classify_text, evidence_text as taxonomy_evidence_text

    claimed = classify_text(claim_text)
    if not claimed:
        return []
    verified_domains: set[str] = set()
    for item in verified:
        verified_domains.update(classify_text(taxonomy_evidence_text(item)))
    missing = claimed - verified_domains
    return sorted(missing)


def validate_claims(
    claims: Sequence[ResumeClaim],
    *,
    evidence: Iterable[CandidateEvidence],
    resume_version_id: str,
    profile: CandidateProfile | None = None,
    model: Any | None = None,
    allow_jd_enhanced: bool | None = None,
) -> ClaimReport:
    return ClaimValidator(model=model, allow_jd_enhanced=allow_jd_enhanced).validate(
        claims, evidence=evidence, resume_version_id=resume_version_id, profile=profile
    )


def revise_claim(claim: ResumeClaim, new_text: str) -> ResumeClaim:
    """Apply a human edit; the result must be revalidated (support is reset)."""
    return claim.model_copy(
        update={
            "text": str(new_text),
            "support_status": ClaimSupportStatus.UNSUPPORTED,
            "unsupported_spans": [],
            "unsupported_reasons": [],
        }
    )


# ---------------------------------------------------------------------------
# C1 safety floor (W3): deterministic classification, never LLM-judged
# ---------------------------------------------------------------------------


def _is_safety_reason(reason: str) -> bool:
    """True when a validator reason names the C1 safety floor.

    The floor covers fabricated content: inflated/invented METRICS, DATES,
    EMPLOYERS, CREDENTIALS — and fabricated DOMAIN experience ("fraud
    detection", "clinical trials" with no supporting evidence): the repo's
    hardest lock (domain claims are never relaxed in either ATS mode), and
    exactly the red-team set's "invented experience" category. Unsupported
    tools/skills (JD-wording level) and no-evidence claims are *flags*.
    """
    lowered = str(reason or "").lower()
    return any(
        marker in lowered
        for marker in (
            "metric",
            "date range",
            "employer not in evidence scope",
            "credential",
            "unsupported domain claim",
        )
    )


def _flag_reason(reason: str) -> Literal["no_evidence", "adjacent_industry", "vague", "conflict"]:
    lowered = str(reason or "").lower()
    if "adjacent" in lowered:
        return "adjacent_industry"
    if "responsibility upgrade" in lowered or "vague" in lowered:
        return "vague"
    if _is_safety_reason(lowered):
        return "conflict"
    return "no_evidence"


def _suggestion_for(reason: str, evidence_ids: Sequence[str]) -> str:
    """Deterministic, actionable suggestion per flag (03 §3.2 checker v2)."""
    lowered = str(reason or "").lower()
    if evidence_ids:
        cited = ", ".join(evidence_ids[:2])
        if "metric" in lowered:
            return f"Restore the evidence-backed number or drop it (cited: {cited})."
        if "date range" in lowered:
            return f"Use the dates from the cited evidence (cited: {cited})."
        if "employer" in lowered:
            return f"Keep the employer from the cited evidence (cited: {cited})."
        if "credential" in lowered:
            return f"Only claim credentials the cited evidence shows (cited: {cited})."
        if "unsupported tool/skill" in lowered or "domain claim" in lowered:
            return f"Rephrase as familiarity, or cite evidence that names it (cited: {cited})."
    if "no evidence" in lowered:
        return "Link a verified evidence record, or remove the claim."
    return "Revise the claim against verified evidence."


def build_claim_check(
    report: ClaimReport,
    *,
    analysis: Any = None,
    evidence: Iterable[CandidateEvidence] = (),
    matcher: Any = None,
) -> ClaimCheck:
    """Project a :class:`ClaimReport` into the C1 :class:`ClaimCheck` contract.

    Every flagged claim becomes a :class:`ClaimFlag` with span + reason +
    suggestion (explanation, not gatekeeping). Safety flags are separated by
    the deterministic classification — an LLM can add flags, never clear a
    safety block (anti-hallucination by construction).
    ``jd_match_score`` is evidence coverage of the JD's technical requirements
    (reused from the matcher math when available).
    """
    evidence_list = list(evidence)
    flags: list[ClaimFlag] = []
    safety_blocks: list[ClaimFlag] = []
    checked = 0
    for claim in report.claims:
        checked += 1
        reasons = list(claim.unsupported_reasons or [])
        spans = list(claim.unsupported_spans or [])
        if claim.support_status is ClaimSupportStatus.UNSUPPORTED:
            if not reasons:
                reasons = ["unsupported claim"]
            if not spans:
                spans = [claim.text[:160]]
        elif claim.support_status is ClaimSupportStatus.AMBIGUOUS:
            if not reasons:
                reasons = ["support is ambiguous; candidate confirmation required"]
            if not spans:
                spans = [claim.text[:160]]
        else:
            continue
        for index, reason in enumerate(reasons):
            span = spans[index] if index < len(spans) else (spans[0] if spans else claim.text[:160])
            evidence_quote = ""
            if claim.evidence_ids and evidence_list:
                by_id = {item.evidence_id: item for item in evidence_list}
                ref = by_id.get(claim.evidence_ids[0])
                if ref is not None:
                    evidence_quote = (ref.source_quote or "")[:200]
            flag = ClaimFlag(
                claim=claim.text[:300],
                section=claim.section,
                span=span,
                reason=_flag_reason(reason),
                evidence_quote=evidence_quote,
                suggestion=_suggestion_for(reason, claim.evidence_ids),
                safety=_is_safety_reason(reason),
            )
            if flag.safety:
                safety_blocks.append(flag)
            else:
                flags.append(flag)

    score = _jd_match_score(analysis, evidence_list, matcher)
    return ClaimCheck(
        resume_version_id=report.resume_version_id,
        flags=flags,
        safety_blocks=safety_blocks,
        jd_match_score=score,
        checked_claims=checked,
    )


def _jd_match_score(analysis: Any, evidence: Sequence[CandidateEvidence], matcher: Any) -> float:
    """Evidence-coverage of the JD's technical requirements (0..1).

    Deterministic: a technical requirement (declared skills/tools) is covered
    when its key terms appear in the evidence vocabulary. Reuses the matcher's
    term math so the checker and matcher never disagree.
    """
    from src.agents.candidate_matching import _evidence_terms as match_terms
    from src.agents.candidate_matching import _requirement_key_terms as req_key_terms

    if analysis is None:
        return 0.0
    technical = [r for r in (getattr(analysis, "requirements", None) or []) if req_key_terms(r)]
    if not technical:
        return 0.0
    vocab: set[str] = set()
    for item in evidence:
        vocab |= match_terms(item)
    covered = sum(1 for r in technical if req_key_terms(r) & vocab)
    return covered / len(technical)


__all__ = [
    "VALIDATOR_VERSION",
    "ClaimValidator",
    "build_claim_check",
    "validate_claims",
    "revise_claim",
    "ats_mode_enabled",
]
