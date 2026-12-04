"""Versioned domain and workflow-state contracts (Phase 1).

Provenance: copied and refactored from
``layoff-pilot/src/layoff_pilot/domain.py``. It remains standalone: it depends
only on the standard library and Pydantic, and never imports a source-repo
module, a runtime service, or ``workflow.compat``. That keeps it safe to import
from LangGraph state, storage, and adapters without import cycles or side
effects. Legacy dataclass shims live in :mod:`workflow.compat` and import this
module lazily; this module stays authoritative for workflow contracts.

Phase 1 scope: contracts only. This module does not wire routes, send Telegram,
open a database, call a model, perform import-time I/O, or change runtime
behavior. Country/domain base-version identity, parser provenance, and the ETL
batch references are defined in :mod:`ingestion.contracts` and
:mod:`etl.models`, not here.

Design rules encoded here (see docs/architecture/decisions.md):
- ``ExecutionMode`` is ``AUTONOMOUS`` or ``UI``. Mode only changes the human
  interaction channel; it never changes business transitions or authorization.
- ``TargetCountry`` is a resume *template region* (``US`` or ``EU``) and is kept
  separate from the real ``destination_country_code``. Country codes that are
  not unambiguously in a region (e.g. ``gb``, ``ch``) map to ``None`` and must be
  chosen explicitly rather than silently defaulted.
- Evidence, claims, artifacts, and approvals are versioned and reference each
  other by ID/digest; unsupported claims are represented explicitly so later
  phases can block them.
"""

from __future__ import annotations

import uuid
import hashlib
import json
from datetime import datetime, timezone
from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

SCHEMA_VERSION = 1
DEFAULT_GRAPH_VERSION = "workflow-graph/v1"


def utc_now() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    """Return a short, opaque, URL/callback-safe identifier."""
    return f"{prefix}_{uuid.uuid4().hex}"


def _require_nonempty(value: str) -> str:
    if not str(value or "").strip():
        raise ValueError("value must be a non-empty string")
    return str(value).strip()


NonEmptyStr = Annotated[str, AfterValidator(_require_nonempty)]
Confidence = Annotated[float, Field(ge=0.0, le=1.0)]
Revision = Annotated[int, Field(ge=1)]


class DomainModel(BaseModel):
    """Mutable, strictly validated base for workflow-level records."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)


class FrozenDomainModel(BaseModel):
    """Immutable base for evidence/claim/artifact records."""

    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------------------
# Enumerations
# ---------------------------------------------------------------------------


class ExecutionMode(str, Enum):
    AUTONOMOUS = "AUTONOMOUS"
    UI = "UI"


class TargetCountry(str, Enum):
    US = "US"
    EU = "EU"


class InitiatorSource(str, Enum):
    CRON = "cron"
    TELEGRAM_URL = "telegram_url"
    UI = "ui"
    CLI = "cli"


class WorkflowStatus(str, Enum):
    # Automated lifecycle statuses (driven by the LangGraph workflow).
    READY = "READY"
    RUNNING = "RUNNING"
    WAITING_APPROVAL = "WAITING_APPROVAL"
    HELD = "HELD"
    RETRY_SCHEDULED = "RETRY_SCHEDULED"
    NEEDS_INPUT = "NEEDS_INPUT"
    RECONCILING = "RECONCILING"
    COMPLETED = "COMPLETED"
    PDF_GENERATED = "PDF_GENERATED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    SAVED = "SAVED"
    IGNORED = "IGNORED"
    # User-tracked application pipeline statuses (manual, additive).
    APPLIED = "APPLIED"
    INTERVIEW = "INTERVIEW"
    OFFER = "OFFER"
    REJECTED = "REJECTED"
    REJECTED_BY_EMPLOYER = "REJECTED_BY_EMPLOYER"


#: Single source of truth for statuses a user may set manually (via the grid,
#: the bulk action bar, or the side-pane dropdown). Automated transitions may
#: still move a workflow through any :class:`WorkflowStatus`; these are the only
#: values accepted from user-initiated requests.
MANUAL_WORKFLOW_STATUSES: frozenset[WorkflowStatus] = frozenset(
    {
        WorkflowStatus.APPLIED,
        WorkflowStatus.INTERVIEW,
        WorkflowStatus.OFFER,
        WorkflowStatus.REJECTED,
        WorkflowStatus.REJECTED_BY_EMPLOYER,
        # W7 follow-up (operator feedback): the Needs Input attention cards offer
        # "Handle manually" actions that record a user decision on a stopped
        # workflow — paused (SAVED, "come back later"), parked forever (IGNORED,
        # "archive"), or withdrawn (CANCELLED). These are durable statuses a
        # user may set; the graph never assigns SAVED/IGNORED on its own and only
        # the explicit CANCEL path assigns CANCELLED.
        WorkflowStatus.SAVED,
        WorkflowStatus.IGNORED,
        WorkflowStatus.CANCELLED,
    }
)

#: Human labels for the manual statuses (UI display order).
MANUAL_STATUS_LABELS: dict[str, str] = {
    "APPLIED": "Applied",
    "INTERVIEW": "Interview",
    "OFFER": "Offer",
    "REJECTED": "Rejected",
    "REJECTED_BY_EMPLOYER": "Rejected by Employer",
    "SAVED": "Archived (come back later)",
    "IGNORED": "Archived",
    "CANCELLED": "Withdrawn",
}


def parse_manual_status(value: object) -> WorkflowStatus | None:
    """Return the canonical :class:`WorkflowStatus` for a user-supplied value.

    Returns ``None`` for anything not in :data:`MANUAL_WORKFLOW_STATUSES`, so a
    caller can reject arbitrary strings before they reach the database.
    """
    key = str(value or "").strip().upper()
    for status in MANUAL_WORKFLOW_STATUSES:
        if status.value == key:
            return status
    return None


class JDExtractionStatus(str, Enum):
    SUCCESS = "SUCCESS"
    PARTIAL = "PARTIAL"
    NOT_FOUND = "NOT_FOUND"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class JDExtractionMethod(str, Enum):
    ATS_API = "ATS_API"
    JSON_LD = "JSON_LD"
    EMBEDDED_DATA = "EMBEDDED_DATA"
    HTML = "HTML"
    BROWSER = "BROWSER"
    MANUAL = "MANUAL"


class RequirementKind(str, Enum):
    REQUIRED = "REQUIRED"
    PREFERRED = "PREFERRED"


class MatchStatus(str, Enum):
    STRONG = "STRONG"
    PARTIAL = "PARTIAL"
    MISSING = "MISSING"
    UNKNOWN = "UNKNOWN"


class EvidenceVerificationStatus(str, Enum):
    UNVERIFIED = "UNVERIFIED"
    VERIFIED = "VERIFIED"
    REJECTED = "REJECTED"


class ClaimSupportStatus(str, Enum):
    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    AMBIGUOUS = "AMBIGUOUS"
    REVERTED = "REVERTED"


class ResumeKind(str, Enum):
    ORIGINAL = "ORIGINAL"
    TAILORED = "TAILORED"


class JevDecisionKind(str, Enum):
    IGNORE = "IGNORE"
    SAVE = "SAVE"
    CONTINUE = "CONTINUE"
    NOTIFY_USER = "NOTIFY_USER"
    REQUEST_APPROVAL = "REQUEST_APPROVAL"
    STOP = "STOP"


class ApprovalType(str, Enum):
    RESUME = "RESUME"
    APPLICATION = "APPLICATION"
    APPLICATION_SUBMIT = "APPLICATION_SUBMIT"
    OUTREACH = "OUTREACH"
    MISSING_INPUT = "MISSING_INPUT"


class ApprovalStatus(str, Enum):
    PENDING = "PENDING"
    HELD = "HELD"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUPERSEDED = "SUPERSEDED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class ApprovalAction(str, Enum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"
    HOLD = "HOLD"
    EDIT = "EDIT"
    REGENERATE = "REGENERATE"
    SKIP = "SKIP"
    CANCEL = "CANCEL"


class ErrorCategory(str, Enum):
    SOURCE = "SOURCE"
    EXTRACTION = "EXTRACTION"
    VALIDATION = "VALIDATION"
    MODEL = "MODEL"
    POLICY = "POLICY"
    APPROVAL = "APPROVAL"
    EXECUTION = "EXECUTION"
    INFRA = "INFRA"
    UNKNOWN = "UNKNOWN"


# ---------------------------------------------------------------------------
# Execution context and target-country mapping
# ---------------------------------------------------------------------------

_US_DESTINATIONS = {"us", "usa", "united states", "united states of america"}
_EU_DESTINATIONS = {
    "eu",
    "europe",
    "european union",
    "de",
    "ie",
    "nl",
    "fr",
    "es",
    "it",
    "se",
    "dk",
    "be",
    "at",
    "pl",
    "pt",
    "fi",
}


def workflow_destination_code(workflow: object | None) -> str:
    """The specific persisted destination country (e.g. ``NL``), or ``""``.

    Single source of truth: :attr:`WorkflowState.destination_country_code` is
    the authoritative per-job country. Region-only workflows (e.g. Telegram
    ``/country eu``) leave it empty; callers must not invent a country.
    """
    return str(getattr(workflow, "destination_country_code", "") or "").strip().upper()


def workflow_region(workflow: object | None) -> str:
    """The persisted template region (``US``/``EU``), or ``""``."""
    target = getattr(workflow, "target_country", None)
    return str(getattr(target, "value", "") or "").strip().upper()


def display_country(workflow: object | None) -> str:
    """The country/region label to show for a workflow.

    Prefers the specific destination (``NL``); falls back to the template
    region (``EU``) for region-only workflows. Never invents a country.
    """
    return workflow_destination_code(workflow) or workflow_region(workflow)


def _canonical_destination(destination: str) -> str:
    """Normalize a persisted destination to the registry's country key.

    Intake paths may persist a full country name (e.g. ``NETHERLANDS``); the
    base-resume registry is keyed by two-letter codes, so a missing alias
    turns every registry lookup into "No base resume found". Reuse the shared
    canonicalizer plus the jobspy Country table (name → ISO code) — lazy
    imports so domain.py stays free of heavy intake deps at import time.
    """
    country = str(destination or "").strip().upper()
    if not country or country == "UK":
        return "GB" if country == "UK" else country
    try:
        from src.ingestion.contracts import canonical_country_code

        return canonical_country_code(country)
    except ValueError:
        pass
    except Exception:  # noqa: BLE001 - canonicalization must never break projections
        return country
    try:
        from src.etl.vendor.jobspy.model import Country as _JobspyCountry

        for country_def in _JobspyCountry:
            names = [str(part).lower() for part in country_def.value]
            if country.lower() in names:
                iso = str(country_def.value[1]).split(":")[0]
                if len(iso) == 2 and iso.isalpha():
                    return iso.upper()
    except Exception:  # noqa: BLE001 - normalization is opportunistic
        pass
    return country


def application_country_code(workflow: object | None) -> str:
    """Country for approved-answer reuse; an EU template is not a country.

    Older US workflows persisted only target_country=US. That is unambiguous,
    unlike the DE default used solely for EU resume-template selection.
    """
    destination = _canonical_destination(workflow_destination_code(workflow))
    return destination or ("US" if workflow_region(workflow) == "US" else "")


def resume_country_code(workflow: object | None) -> str:
    """The registry country key for base-resume lookup.

    Prefers the specific destination. Region-only workflows keep the
    pre-existing documented default (``US`` for the US region, ``DE`` for
    anything else) so Telegram EU jobs continue to resolve; the value is
    surfaced in projections instead of being silently substituted.
    """
    destination = _canonical_destination(workflow_destination_code(workflow))
    if destination:
        return destination
    return "US" if workflow_region(workflow) == "US" else "DE"


def target_country_for_destination(destination_country_code: str) -> TargetCountry | None:
    """Map a destination country/region code to a resume template region.

    Returns ``None`` when the mapping is ambiguous and must be chosen
    explicitly. Notably ``gb`` and ``ch`` are not treated as EU here: the
    migration plan requires an explicit configured template preference for them
    rather than an incorrect assumption.
    """
    code = str(destination_country_code or "").strip().lower()
    if not code:
        return None
    if code in _US_DESTINATIONS:
        return TargetCountry.US
    if code in _EU_DESTINATIONS:
        return TargetCountry.EU
    return None


class WorkflowInitiator(DomainModel):
    source: InitiatorSource
    actor_id: str = ""
    correlation_id: str = ""


# ---------------------------------------------------------------------------
# JD extraction and analysis
# ---------------------------------------------------------------------------


class JDExtractionSource(DomainModel):
    original_url: NonEmptyStr
    resolved_url: str = ""
    ats: str = ""
    board_slug: str = ""
    external_job_id: str = ""


class JDExtractionContent(DomainModel):
    title: str = ""
    company: str = ""
    location: str = ""
    plain_text: str = ""
    structured_sections: dict[str, str] = Field(default_factory=dict)


class JDExtractionDiagnostic(DomainModel):
    attempt: Revision = 1
    method: JDExtractionMethod
    http_status: int | None = None
    duration_ms: int | None = None
    reason: str = ""
    retryable: bool = False


class JDExtractionResult(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    extraction_id: str = Field(default_factory=lambda: new_id("jd"))
    status: JDExtractionStatus
    source: JDExtractionSource
    content: JDExtractionContent = Field(default_factory=JDExtractionContent)
    confidence: Confidence = 0.0
    method: JDExtractionMethod
    diagnostics: list[JDExtractionDiagnostic] = Field(default_factory=list)
    source_hash: str = ""
    extracted_at: str = Field(default_factory=utc_now)
    extractor_version: str = "jd-extraction/v1"
    raw_artifact_ref: str = ""

    @model_validator(mode="after")
    def _success_requires_content(self) -> "JDExtractionResult":
        if self.status == JDExtractionStatus.SUCCESS and not self.content.plain_text.strip():
            raise ValueError("SUCCESS extraction requires non-empty content.plain_text")
        return self


class JDRequirement(DomainModel):
    requirement_id: NonEmptyStr
    text: NonEmptyStr
    kind: RequirementKind
    source_span: str = ""
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    is_example: bool = False
    # W1 analyzer v2 (gap G5): what the line *is* — benefits/EEO/boilerplate
    # lines are excluded from requirements at the source, never matched.
    category: str = "requirement"
    # W2.5 (G24): the JD mentions sponsorship/permit/visa vocabulary for this
    # line (country agent flagged). The matcher treats the owner's profile
    # work-authorization answer as covering it instead of scoring MISSING.
    immigration_relevant: bool = False


class JDAnalysis(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    analysis_id: str = Field(default_factory=lambda: new_id("jda"))
    job_revision_id: NonEmptyStr
    source_hash: str = ""
    summary: str = ""
    requirements: list[JDRequirement] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    tools: list[str] = Field(default_factory=list)
    domain_terms: list[str] = Field(default_factory=list)
    responsibilities: list[str] = Field(default_factory=list)
    seniority: str = ""
    years_experience: int | None = None
    unknowns: list[str] = Field(default_factory=list)
    analyzer_version: str = "jd-analyst/v2"
    # W1: which path produced this analysis ("model" | "deterministic") — the
    # mode badge's data source; plus counts of lines excluded by category so
    # the exclusion policy is visible, never silent.
    mode: str = "deterministic"
    excluded_categories: dict[str, int] = Field(default_factory=dict)
    # W2.5 (G24) country context: which destination's agent advised this
    # analysis, which immigration/permit terms were flagged in the JD, and the
    # English-priority note for NL/DE postings (visible, not silent).
    country: str = ""
    immigration_terms: list[str] = Field(default_factory=list)
    language_note: str = ""
    generated_at: str = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Candidate profile, evidence, and match
# ---------------------------------------------------------------------------


class EvidenceMetric(DomainModel):
    description: NonEmptyStr
    value: str = ""
    unit: str = ""
    baseline: str = ""


class CandidateEvidence(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    evidence_id: str = Field(default_factory=lambda: new_id("ev"))
    source_document: NonEmptyStr
    source_version: str = ""
    source_hash: str = ""
    source_span: str = ""
    source_quote: str = ""
    fact_type: str = ""
    employer: str = ""
    project: str = ""
    start_date: str = ""
    end_date: str = ""
    metrics: list[EvidenceMetric] = Field(default_factory=list)
    approved_tools: list[str] = Field(default_factory=list)
    approved_skills: list[str] = Field(default_factory=list)
    approved_responsibilities: list[str] = Field(default_factory=list)
    verification_status: EvidenceVerificationStatus = EvidenceVerificationStatus.UNVERIFIED
    approved_by: str = ""
    created_at: str = Field(default_factory=utc_now)


class HistoryFactSource(FrozenDomainModel):
    source_ref: str = ''
    source_digest: str = ''
    source_version: str = ''
    source_quote: str = ''
    user_approved: bool = False


def _history_identity(prefix: str, data: Any, keys: tuple[str, ...]) -> Any:
    if isinstance(data, dict) and not data.get('record_id'):
        facts = [' '.join(str(data.get(key) or '').split()).casefold() for key in keys]
        digest = hashlib.sha256(json.dumps(facts, ensure_ascii=False).encode('utf-8')).hexdigest()[:24]
        return {**data, 'record_id': f'{prefix}_{digest}'}
    return data


class EmploymentEntry(DomainModel):
    employer: NonEmptyStr
    title: str = ""
    start_date: str = ""
    end_date: str = ""
    location: str = ""
    summary: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    record_id: str = ''
    is_current: bool | None = None
    provenance: dict[str, HistoryFactSource] = Field(default_factory=dict)

    @model_validator(mode='before')
    @classmethod
    def _identity(cls, data: Any) -> Any:
        return _history_identity('employment', data, ('employer', 'title', 'start_date', 'end_date'))


class EducationEntry(DomainModel):
    institution: NonEmptyStr
    degree: str = ""
    field: str = ""
    start_date: str = ""
    end_date: str = ""
    record_id: str = ''
    gpa: str = ''
    gpa_scale: str = ''
    provenance: dict[str, HistoryFactSource] = Field(default_factory=dict)

    @model_validator(mode='before')
    @classmethod
    def _identity(cls, data: Any) -> Any:
        return _history_identity('education', data, ('institution', 'degree', 'field', 'start_date', 'end_date'))


class ProjectEntry(DomainModel):
    name: NonEmptyStr
    summary: str = ""
    url: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    record_id: str = ''


class CandidatePreferences(DomainModel):
    countries: list[str] = Field(default_factory=list)
    work_modes: list[Literal['remote', 'hybrid', 'onsite']] = Field(default_factory=list)
    job_types: list[str] = Field(default_factory=list)
    salary_min: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    salary_currency: str = ''
    relocation: bool | None = None


class CandidateStory(DomainModel):
    record_id: str = ''
    title: NonEmptyStr
    situation: str = ''
    task: str = ''
    action: str = ''
    result: str = ''
    evidence_ids: list[str] = Field(default_factory=list)


class CandidateProfile(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    profile_id: str = Field(default_factory=lambda: new_id("prof"))
    profile_version: Revision = 1
    full_name: str = ""
    headline: str = ""
    emails: list[str] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    locations: list[str] = Field(default_factory=list)
    skills: list[str] = Field(default_factory=list)
    employment: list[EmploymentEntry] = Field(default_factory=list)
    education: list[EducationEntry] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    projects: list[ProjectEntry] = Field(default_factory=list)
    preferences: CandidatePreferences = Field(default_factory=CandidatePreferences)
    stories: list[CandidateStory] = Field(default_factory=list)
    approved_application_answers: dict[str, str] = Field(default_factory=dict)
    # Restrictive projection policy; never an authentication/approval claim.
    allow_operator_defaults: bool = True
    evidence_version: str = ""
    updated_at: str = Field(default_factory=utc_now)


class RequirementMatch(DomainModel):
    requirement_id: NonEmptyStr
    status: MatchStatus
    evidence_ids: list[str] = Field(default_factory=list)
    #: W2 (G6): matched terms are returned BY NAME — unnamed matches are banned.
    matched_terms: list[str] = Field(default_factory=list)
    #: W2 (G6): adjacent-industry path when the match came via a peer family
    #: (e.g. "healthcare→pharma"); empty for direct matches.
    adjacency_used: str = ""
    rationale: str = ""


class CandidateMatch(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    match_id: str = Field(default_factory=lambda: new_id("match"))
    job_revision_id: NonEmptyStr
    profile_version: Revision = 1
    evidence_version: str = ""
    entries: list[RequirementMatch] = Field(default_factory=list)
    overall: MatchStatus = MatchStatus.UNKNOWN
    rationale: str = ""
    matcher_version: str = "candidate-matcher/v1"
    generated_at: str = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Resume claims and versions
# ---------------------------------------------------------------------------


class ResumeClaim(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    claim_id: str = Field(default_factory=lambda: new_id("claim"))
    section: NonEmptyStr
    text: NonEmptyStr
    atomic_claims: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)
    requirement_ids: list[str] = Field(default_factory=list)
    transformation_rationale: str = ""
    # ``evidence_backed`` claims are validated against verified evidence;
    # ``jd_enhanced`` claims are market-relevant JD/industry rewrites that may
    # introduce JD terminology without a strict evidence link and are allowed
    # through (flagged, never blocking PDF generation).
    claim_type: Literal["evidence_backed", "jd_enhanced"] = "evidence_backed"
    support_status: ClaimSupportStatus = ClaimSupportStatus.UNSUPPORTED
    unsupported_spans: list[str] = Field(default_factory=list)
    # W3 (C1): the validator's per-span reason strings, parallel to
    # ``unsupported_spans`` — the checker classifies safety vs flag from these.
    unsupported_reasons: list[str] = Field(default_factory=list)


class ClaimReport(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    report_id: str = Field(default_factory=lambda: new_id("claimreport"))
    resume_version_id: NonEmptyStr
    claims: list[ResumeClaim] = Field(default_factory=list)
    unsupported_count: int = 0
    ambiguous_count: int = 0
    # W3 (C1, gap G8): only fabricated metrics/dates/employers/credentials
    # (the deterministic safety floor) block; unsupported/ambiguous claims are
    # informational flags that ride along with a badge, never dead-ends.
    safety_blocks_count: int = 0
    validator_version: str = "claim-validator/v2"
    generated_at: str = Field(default_factory=utc_now)

    @property
    def blocks_approval(self) -> bool:
        return self.safety_blocks_count > 0


# ---------------------------------------------------------------------------
# C1 ClaimCheck — the honest checker's output (W3, gaps G8/G9)
# ---------------------------------------------------------------------------


class ClaimFlag(DomainModel):
    """One flagged (or safety-blocked) claim span with explanation."""

    claim: str
    section: str = ""
    span: str = ""
    reason: Literal["no_evidence", "adjacent_industry", "vague", "conflict"] = "no_evidence"
    #: What WAS found (the adjacent-industry / partial-support case).
    evidence_quote: str = ""
    #: Deterministic, actionable next step ("cite ev_x", "rephrase as familiarity", "remove").
    suggestion: str = ""
    safety: bool = False


class ClaimCheck(FrozenDomainModel):
    """C1 checker output: explanation flags + the code-side safety floor.

    ``flags`` are informational — they never block. ``safety_blocks`` (only
    fabricated metrics/dates/employers/credentials, classified deterministically
    in code, never by an LLM) route the tailor repair loop.
    """

    schema_version: int = SCHEMA_VERSION
    check_id: str = Field(default_factory=lambda: new_id("claimcheck"))
    resume_version_id: NonEmptyStr
    flags: list[ClaimFlag] = Field(default_factory=list)
    safety_blocks: list[ClaimFlag] = Field(default_factory=list)
    #: 0..1 evidence-coverage of the JD's technical requirements (drives the
    #: ALIGN→TAILOR loop against ``min_jd_alignment``).
    jd_match_score: float = 0.0
    checked_claims: int = 0
    checker_version: str = "claim-checker/v2"
    generated_at: str = Field(default_factory=utc_now)


class ResumeVersion(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    version_id: str = Field(default_factory=lambda: new_id("res"))
    parent_id: str = ""
    workflow_id: NonEmptyStr
    job_revision_id: NonEmptyStr
    kind: ResumeKind
    artifact_refs: list[str] = Field(default_factory=list)
    digest: str = ""
    claim_report_id: str = ""
    created_at: str = Field(default_factory=utc_now)


class AlignmentComponent(DomainModel):
    name: NonEmptyStr
    applicable: bool = True
    numerator: float = 0.0
    denominator: float = 0.0
    weight: float = Field(default=0.0, ge=0.0)
    score: float | None = None
    matched_requirement_ids: list[str] = Field(default_factory=list)
    # Phase 11: auditable citations for the matched items (requirement IDs,
    # skill names, responsibility labels, or evidence IDs) and the same
    # component's score on the original resume for an explicit comparison.
    citations: list[str] = Field(default_factory=list)
    original_score: float | None = None
    limitations: list[str] = Field(default_factory=list)


class ResumeJDAlignmentReport(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    report_id: str = Field(default_factory=lambda: new_id("align"))
    job_revision_id: NonEmptyStr
    jd_hash: str = ""
    evidence_version: str = ""
    scorer_version: str = "alignment/v1"
    original_artifact_id: str = ""
    tailored_artifact_id: str = ""
    components: list[AlignmentComponent] = Field(default_factory=list)
    # Phase 11: the identical component set evaluated on the original resume.
    original_components: list[AlignmentComponent] = Field(default_factory=list)
    required_coverage: float | None = None
    preferred_coverage: float | None = None
    skill_coverage: float | None = None
    responsibility_alignment: float | None = None
    experience_alignment: float | None = None
    formatting_valid: bool = True
    formatting_issues: list[str] = Field(default_factory=list)
    unsupported_claims: list[str] = Field(default_factory=list)
    # W3 (C1): the subset of flagged claims that hit the deterministic safety
    # floor (fabricated metrics/dates/employers/credentials). Only these block.
    safety_blocks: list[str] = Field(default_factory=list)
    critical_missing_requirements: list[str] = Field(default_factory=list)
    original_score: float | None = None
    tailored_score: float | None = None
    aggregate_score: float | None = None
    not_evaluable: bool = False
    limitations: list[str] = Field(default_factory=list)
    generated_at: str = Field(default_factory=utc_now)

    @property
    def delta(self) -> float | None:
        if self.original_score is None or self.tailored_score is None:
            return None
        return round(self.tailored_score - self.original_score, 6)

    @property
    def blocks_approval(self) -> bool:
        """C1 (W3): only fabricated-content safety blocks block approval;
        unsupported/ambiguous claims are informational flags with a badge."""
        return bool(self.safety_blocks)


# ---------------------------------------------------------------------------
# Approval domain
# ---------------------------------------------------------------------------


class ApprovalContext(DomainModel):
    summary: str = ""
    artifact_refs: list[str] = Field(default_factory=list)
    artifact_digest: str = ""
    missing_requirements: list[str] = Field(default_factory=list)
    policy_version: str = ""
    extra: dict[str, Any] = Field(default_factory=dict)


class ApprovalRequest(DomainModel):
    schema_version: int = SCHEMA_VERSION
    approval_id: str = Field(default_factory=lambda: new_id("appr"))
    workflow_id: NonEmptyStr
    job_id: str = ""
    application_case_id: str = ""
    approval_type: ApprovalType
    execution_mode: ExecutionMode
    target_country: TargetCountry
    status: ApprovalStatus = ApprovalStatus.PENDING
    requested_action: NonEmptyStr
    available_actions: list[ApprovalAction] = Field(
        default_factory=lambda: [
            ApprovalAction.APPROVE,
            ApprovalAction.REJECT,
            ApprovalAction.HOLD,
        ]
    )
    context: ApprovalContext = Field(default_factory=ApprovalContext)
    request_revision: Revision = 1
    created_at: str = Field(default_factory=utc_now)
    expires_at: str = ""
    resolved_at: str = ""
    resolved_by: str = ""
    resolution: str = ""
    delivery_status: str = ""
    notification_ref: str = ""

    @field_validator("available_actions")
    @classmethod
    def _actions_not_empty(cls, value: list[ApprovalAction]) -> list[ApprovalAction]:
        if not value:
            raise ValueError("available_actions must not be empty")
        return value


class ApprovalResolution(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    approval_id: NonEmptyStr
    action: ApprovalAction
    actor_id: str = ""
    source: str = "ui"
    note: str = ""
    supersedes_revision: Revision = 1
    resolved_at: str = Field(default_factory=utc_now)


class ExecutionGrant(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    grant_id: str = Field(default_factory=lambda: new_id("grant"))
    approval_id: NonEmptyStr
    workflow_id: NonEmptyStr
    action: NonEmptyStr
    target: str = ""
    artifact_digest: str = ""
    issued_at: str = Field(default_factory=utc_now)
    used_at: str = ""


# ---------------------------------------------------------------------------
# Jev, policy, application, outreach, errors
# ---------------------------------------------------------------------------


class JevDecisionRecord(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    decision: JevDecisionKind
    rationale: str = ""
    confidence: Confidence | None = None
    risk_score: float | None = None
    policy_version: str = ""
    decided_at: str = Field(default_factory=utc_now)


class PolicyResult(DomainModel):
    decision: str = ""
    allowed: bool = False
    requires_approval: bool = False
    reason: str = ""
    policy_version: str = ""


class ApplicationResult(DomainModel):
    status: str = "UNKNOWN"
    confirmation_ref: str = ""
    submitted_at: str = ""
    notes: str = ""


class ContactReference(DomainModel):
    contact_id: str = Field(default_factory=lambda: new_id("contact"))
    name: str = ""
    title: str = ""
    company: str = ""
    channel: str = ""
    source_url: str = ""
    confidence: Confidence = 0.0
    observed_at: str = ""


class OutreachVersion(FrozenDomainModel):
    schema_version: int = SCHEMA_VERSION
    version_id: str = Field(default_factory=lambda: new_id("out"))
    channel: str = ""
    recipient: str = ""
    subject: str = ""
    body: str = ""
    artifact_digest: str = ""
    approval_id: str = ""
    created_at: str = Field(default_factory=utc_now)


class OutreachResult(DomainModel):
    status: str = "UNKNOWN"
    receipt_ref: str = ""
    sent_at: str = ""
    notes: str = ""


class WorkflowError(DomainModel):
    stage: str = ""
    category: ErrorCategory = ErrorCategory.UNKNOWN
    retryable: bool = False
    attempt: Revision = 1
    safe_message: str = ""
    diagnostic_ref: str = ""
    occurred_at: str = Field(default_factory=utc_now)


# ---------------------------------------------------------------------------
# Durable workflow state
# ---------------------------------------------------------------------------


class WorkflowState(DomainModel):
    schema_version: int = SCHEMA_VERSION
    graph_version: str = DEFAULT_GRAPH_VERSION
    workflow_id: NonEmptyStr
    thread_id: str = ""
    execution_mode: ExecutionMode
    target_country: TargetCountry
    destination_country_code: str = ""
    locale: str = ""
    template_version: str = ""
    initiator: WorkflowInitiator
    job_id: str = ""
    job_revision_id: str = ""
    application_case_id: str = ""
    current_stage: str = "START"
    status: WorkflowStatus = WorkflowStatus.READY
    jd: JDExtractionResult | None = None
    jd_analysis: JDAnalysis | None = None
    candidate_profile_version: Revision = 1
    candidate_evidence_version: str = ""
    candidate_match: CandidateMatch | None = None
    # Profile/base-resume selection (Phase 1): the deterministically selected or
    # user-overridden profile domain, its id, and how it was chosen. Persisted so
    # a workflow restart never re-selects a different profile.
    selected_profile_domain: str = ""
    selected_profile_id: str = ""
    profile_selection_source: str = ""
    intake_profile_binding: dict[str, Any] = Field(default_factory=dict)
    jev_decision: JevDecisionRecord | None = None
    policy_version: str = ""
    policy_result: PolicyResult | None = None
    resume_versions: list[ResumeVersion] = Field(default_factory=list)
    alignment_report_id: str = ""
    approval_ids: list[str] = Field(default_factory=list)
    active_approval_id: str = ""
    application_result: ApplicationResult | None = None
    contacts: list[ContactReference] = Field(default_factory=list)
    outreach_versions: list[OutreachVersion] = Field(default_factory=list)
    outreach_results: list[OutreachResult] = Field(default_factory=list)
    errors: list[WorkflowError] = Field(default_factory=list)
    attempts_by_stage: dict[str, int] = Field(default_factory=dict)
    next_retry_at: str = ""
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)
    started_at: str = ""
    completed_at: str = ""

    @model_validator(mode="before")
    @classmethod
    def _default_thread_id(cls, data: Any) -> Any:
        if isinstance(data, dict):
            workflow_id = data.get("workflow_id")
            if workflow_id and not data.get("thread_id"):
                data = {**data, "thread_id": workflow_id}
        return data

    @model_validator(mode="after")
    def _thread_matches_workflow(self) -> "WorkflowState":
        if self.thread_id and self.thread_id != self.workflow_id:
            raise ValueError("thread_id must equal workflow_id (one thread per workflow)")
        return self


__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_GRAPH_VERSION",
    "utc_now",
    "new_id",
    "ExecutionMode",
    "TargetCountry",
    "InitiatorSource",
    "WorkflowStatus",
    "MANUAL_WORKFLOW_STATUSES",
    "MANUAL_STATUS_LABELS",
    "parse_manual_status",
    "JDExtractionStatus",
    "JDExtractionMethod",
    "RequirementKind",
    "MatchStatus",
    "EvidenceVerificationStatus",
    "ClaimSupportStatus",
    "ResumeKind",
    "JevDecisionKind",
    "ApprovalType",
    "ApprovalStatus",
    "ApprovalAction",
    "ErrorCategory",
    "target_country_for_destination",
    "workflow_destination_code",
    "workflow_region",
    "display_country",
    "resume_country_code",
    "application_country_code",
    "WorkflowInitiator",
    "JDExtractionSource",
    "JDExtractionContent",
    "JDExtractionDiagnostic",
    "JDExtractionResult",
    "JDRequirement",
    "JDAnalysis",
    "EvidenceMetric",
    "CandidateEvidence",
    "EmploymentEntry",
    "HistoryFactSource",
    "EducationEntry",
    "ProjectEntry",
    "CandidateProfile",
    "RequirementMatch",
    "CandidateMatch",
    "ResumeClaim",
    "ClaimReport",
    "ResumeVersion",
    "AlignmentComponent",
    "ResumeJDAlignmentReport",
    "ApprovalContext",
    "ApprovalRequest",
    "ApprovalResolution",
    "ExecutionGrant",
    "JevDecisionRecord",
    "PolicyResult",
    "ApplicationResult",
    "ContactReference",
    "OutreachVersion",
    "OutreachResult",
    "WorkflowError",
    "WorkflowState",
]
