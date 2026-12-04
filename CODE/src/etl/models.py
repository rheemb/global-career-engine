"""Core data models for normalized discovery/ETL records (Phase 1).

Provenance: copied and refactored from
``career-voyage/src/career_voyage/models.py``. This module holds the
discovery-side records (source jobs, companies, contacts, immigrants signals)
and adds ETL provenance: the batch/snapshot identifiers, raw versus normalized
hashes, and the source locator that the destination requires for traceability.

It is contracts only: no parser, database, network, or import-time I/O. Records
that require review/verification remain records; a "verified" record never
implies execution authorization (see docs/architecture/decisions.md, D9/D14).
"""

from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator


Freshness = Literal["fresh_7d", "fresh_30d", "probable_fresh_30d", "older", "unknown"]
Priority = Literal["high", "good", "possible", "low"]
LifecycleState = Literal[
    "generated",
    "needs_review",
    "verified",
    "rejected",
    "needs_more_evidence",
    "archived",
]
ReviewEntityType = Literal[
    "job_candidate",
    "company_candidate",
    "contact_candidate",
    "outreach_draft",
]
EvidenceType = Literal[
    "job_board_listing",
    "search_result",
    "company_website",
    "career_page",
    "ats_job",
    "official_source",
    "sponsor_list",
    "human_reviewed",
    "personal_proof",
]
ApplicationStatus = Literal["planned", "submitted", "rejected", "no_response", "reply_received", "closed"]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class EtlProvenance(BaseModel):
    """Traceability envelope attached to every ETL-produced record (Phase 2/6).

    ``batch_id`` identifies an immutable committed DuckDB batch; ``raw_hash`` and
    ``normalized_hash`` distinguish the original observation from the cleaned
    row; ``source_locator`` records where the field came from (for example the
    original JD URL or an ATS external id) so a reviewer can verify it.
    """

    batch_id: str = ""
    source_snapshot_id: str = ""
    source_locator: str = ""
    raw_hash: str = ""
    normalized_hash: str = ""
    provider: str = ""
    site: str = ""
    query: str = ""
    captured_at: str = ""


class JDExtractionSnapshot(BaseModel):
    """Traceability record for a JD extraction (Phase 3).

    Links a result to its original/resolved URLs, extraction method/status, the
    source hash the extractor computed, a content hash, and diagnostic counts.
    ``raw_artifact_ref`` mirrors the extractor's field; raw HTML persistence is
    not implemented (matching the source extractor, which leaves it empty).
    """

    schema_version: int = 1
    extraction_id: str
    original_url: str
    resolved_url: str = ""
    ats: str = ""
    status: str = ""
    method: str = ""
    source_hash: str = ""
    content_hash: str = ""
    text_length: int = 0
    diagnostics_count: int = 0
    retryable: bool = False
    raw_artifact_ref: str = ""
    captured_at: str = ""


class EvidenceRecord(BaseModel):
    source_url: str = ""
    excerpt: str = ""
    extraction_method: str = "rule_based"


class AITrace(BaseModel):
    enabled: bool = False
    provider: str = ""
    model: str = ""
    task: str = ""
    confidence: float = 0.0
    source_url: str = ""
    excerpt: str = ""


class SourceRecord(BaseModel):
    source_type: str
    source_name: str
    source_provider: str = ""
    source_site: str = ""
    source_url: str = ""
    query: str = ""
    found_at: str = Field(default_factory=utc_now)
    result_date: str | None = None
    freshness: Freshness = "unknown"


class ImmigrationSignals(BaseModel):
    visa_sponsorship: bool = False
    relocation_support: bool = False
    work_permit_support: bool = False
    official_sponsor_match: bool = False
    signal_phrases: list[str] = Field(default_factory=list)
    evidence: list[EvidenceRecord] = Field(default_factory=list)


class JobScore(BaseModel):
    relevance_score: float = 0.0
    immigration_score: float = 0.0
    freshness_score: float = 0.0
    source_score: float = 0.0
    total_score: float = 0.0
    priority: Priority = "low"


class CompanyScore(BaseModel):
    immigration_score: float = 0.0
    freshness_score: float = 0.0
    tech_score: float = 0.0
    source_score: float = 0.0
    total_score: float = 0.0
    priority: Priority = "low"


class RecentHiringStats(BaseModel):
    recent_job_count_7d: int = 0
    recent_job_count_30d: int = 0
    matching_roles_count: int = 0


class RecordStatus(BaseModel):
    confidence: Literal["low", "medium", "high"] = "low"
    review_status: str = "pending"
    last_checked: str = Field(default_factory=utc_now)


class JobRecord(BaseModel):
    job_id: str
    country: str
    company_name: str
    job_title: str
    location: str = ""
    posting_date: str | None = None
    freshness: Freshness = "unknown"
    apply_url: str = ""
    source_url: str = ""
    job_url_direct: str = ""
    job_url: str = ""
    provider_id: str = ""
    jd_refs: list[str] = Field(default_factory=list)
    detail_status: str = 'disabled'
    source_type: str
    source_provider: str = ""
    source_site: str = ""
    role_keyword: str = ""
    description: str = ""
    tags: list[str] = Field(default_factory=list)
    immigration_signals: ImmigrationSignals = Field(default_factory=ImmigrationSignals)
    scores: JobScore = Field(default_factory=JobScore)
    ai_assisted: AITrace = Field(default_factory=AITrace)
    provenance: EtlProvenance = Field(default_factory=EtlProvenance)
    found_at: str = Field(default_factory=utc_now)

    @field_validator("job_id", "country", "company_name", "job_title", "source_type")
    @classmethod
    def required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class CompanyRecord(BaseModel):
    company_id: str
    company_name: str
    countries: list[str] = Field(default_factory=list)
    company_website: str = ""
    career_site_url: str = ""
    ats_platform: str = ""
    source_records: list[SourceRecord] = Field(default_factory=list)
    recent_hiring: RecentHiringStats = Field(default_factory=RecentHiringStats)
    immigration_signals: ImmigrationSignals = Field(default_factory=ImmigrationSignals)
    tags: list[str] = Field(default_factory=list)
    scoring: CompanyScore = Field(default_factory=CompanyScore)
    status: RecordStatus = Field(default_factory=RecordStatus)
    notes: str = ""

    @field_validator("company_id", "company_name")
    @classmethod
    def required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ContactSourceRecord(BaseModel):
    source_type: str = "manual"
    source_name: str = "manual"
    source_url: str = ""
    found_at: str = Field(default_factory=utc_now)
    confidence: Literal["unknown", "low", "medium", "high"] = "unknown"


class ContactRecord(BaseModel):
    contact_id: str
    company_name: str
    name: str = ""
    title: str = ""
    country: str = ""
    location: str = ""
    linkedin_url: str = ""
    email: str = ""
    email_confidence: Literal["unknown", "low", "medium", "high"] = "unknown"
    potential_emails: str = ""
    source_records: list[ContactSourceRecord] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    notes: str = ""
    source_job_id: str = ""
    source_company_id: str = ""
    status: RecordStatus = Field(default_factory=RecordStatus)

    @field_validator("contact_id", "company_name")
    @classmethod
    def contact_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ConnectionTarget(BaseModel):
    target_id: str
    use_case: str
    target_label: str
    target_type: str
    company_name: str = ""
    country: str = ""
    role_context: str = ""
    source_contact_id: str = ""
    source_job_id: str = ""
    reason: str = ""
    priority: Priority = "possible"
    tags: list[str] = Field(default_factory=list)
    status: RecordStatus = Field(default_factory=RecordStatus)
    created_at: str = Field(default_factory=utc_now)

    @field_validator("target_id", "use_case", "target_label", "target_type")
    @classmethod
    def target_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ConnectionDraftRecord(BaseModel):
    draft_id: str
    use_case: str
    target: str
    context: str = ""
    target_id: str = ""
    job_id: str = ""
    selected_fact_sources: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    missing_info: list[str] = Field(default_factory=list)
    linkedin_draft: str = ""
    email_subject: str = ""
    email_draft: str = ""
    follow_up_draft: str = ""
    created_at: str = Field(default_factory=utc_now)
    status: RecordStatus = Field(default_factory=RecordStatus)

    @field_validator("draft_id", "use_case", "target")
    @classmethod
    def draft_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class JobCandidateRecord(BaseModel):
    candidate_id: str
    discovery_run_id: str = ""
    source_job_id: str = ""
    country: str
    company_name: str
    job_title: str
    location: str = ""
    role_keyword: str = ""
    posting_date: str | None = None
    source_url: str = ""
    apply_url: str = ""
    description: str = ""
    state: LifecycleState = "generated"
    review_warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("candidate_id", "country", "company_name", "job_title")
    @classmethod
    def candidate_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ContactCandidateRecord(BaseModel):
    candidate_id: str
    source_contact_id: str = ""
    company_name: str
    name: str = ""
    title: str = ""
    country: str = ""
    location: str = ""
    linkedin_url: str = ""
    email: str = ""
    email_confidence: Literal["unknown", "low", "medium", "high"] = "unknown"
    potential_emails: str = ""
    state: LifecycleState = "generated"
    review_warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("candidate_id", "company_name")
    @classmethod
    def contact_candidate_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class CompanyCandidateRecord(BaseModel):
    candidate_id: str
    source_company_id: str = ""
    company_name: str
    countries: list[str] = Field(default_factory=list)
    company_website: str = ""
    career_site_url: str = ""
    ats_platform: str = ""
    state: LifecycleState = "generated"
    review_warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("candidate_id", "company_name")
    @classmethod
    def company_candidate_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class VerifiedContactRecord(BaseModel):
    verified_contact_id: str
    candidate_id: str
    review_decision_id: str
    company_name: str
    name: str = ""
    title: str = ""
    country: str = ""
    linkedin_url: str = ""
    email: str = ""
    verified_at: str = Field(default_factory=utc_now)

    @field_validator("verified_contact_id", "candidate_id", "review_decision_id", "company_name")
    @classmethod
    def verified_contact_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class VerifiedCompanyRecord(BaseModel):
    verified_company_id: str
    candidate_id: str
    review_decision_id: str
    company_name: str
    countries: list[str] = Field(default_factory=list)
    company_website: str = ""
    career_site_url: str = ""
    ats_platform: str = ""
    verified_at: str = Field(default_factory=utc_now)

    @field_validator("verified_company_id", "candidate_id", "review_decision_id", "company_name")
    @classmethod
    def verified_company_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class EvidenceRecordV2(BaseModel):
    evidence_id: str
    entity_type: ReviewEntityType
    entity_id: str
    evidence_type: EvidenceType
    source_url: str = ""
    excerpt: str = ""
    confidence: Literal["unknown", "low", "medium", "high"] = "unknown"
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: str = Field(default_factory=utc_now)

    @field_validator("evidence_id", "entity_id")
    @classmethod
    def evidence_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ReviewDecisionRecord(BaseModel):
    decision_id: str
    entity_type: ReviewEntityType
    entity_id: str
    previous_state: LifecycleState
    new_state: LifecycleState
    reviewer: str = "local_user"
    reason: str = ""
    notes: str = ""
    evidence_urls_inspected: list[str] = Field(default_factory=list)
    decided_at: str = Field(default_factory=utc_now)

    @field_validator("decision_id", "entity_id")
    @classmethod
    def decision_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class VerifiedJobRecord(BaseModel):
    verified_job_id: str
    candidate_id: str
    review_decision_id: str
    company_name: str
    job_title: str
    country: str
    apply_url: str = ""
    source_url: str = ""
    verified_at: str = Field(default_factory=utc_now)

    @field_validator("verified_job_id", "candidate_id", "review_decision_id", "company_name", "job_title", "country")
    @classmethod
    def verified_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ApplicationActionRecord(BaseModel):
    application_id: str
    verified_job_id: str
    status: ApplicationStatus = "planned"
    notes: str = ""
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("application_id", "verified_job_id")
    @classmethod
    def application_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class OutcomeEventRecord(BaseModel):
    outcome_id: str
    entity_type: Literal["application", "outreach"]
    entity_id: str
    outcome_type: str
    notes: str = ""
    occurred_at: str = Field(default_factory=utc_now)

    @field_validator("outcome_id", "entity_id", "outcome_type")
    @classmethod
    def outcome_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class PersonalProofAssetRecord(BaseModel):
    asset_id: str
    source_file: str
    label: str
    summary: str = ""
    url: str = ""
    tags: list[str] = Field(default_factory=list)
    safe_to_share: bool = False
    created_at: str = Field(default_factory=utc_now)

    @field_validator("asset_id", "source_file", "label")
    @classmethod
    def proof_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class OutreachProofSelectionRecord(BaseModel):
    selection_id: str
    verified_job_id: str
    verified_contact_id: str
    selected_asset_ids: list[str] = Field(default_factory=list)
    omitted_asset_ids: list[str] = Field(default_factory=list)
    match_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    status: Literal["needs_review", "approved", "rejected"] = "needs_review"
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("selection_id", "verified_job_id", "verified_contact_id")
    @classmethod
    def selection_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class VerifiedOutreachDraftRecord(BaseModel):
    draft_id: str
    verified_job_id: str
    verified_contact_id: str
    proof_selection_id: str
    subject: str = ""
    body: str = ""
    status: Literal["needs_review", "approved", "rejected", "gmail_draft_created"] = "needs_review"
    gmail_draft_id: str = ""
    gmail_message_id: str = ""
    gmail_pushed_at: str = ""
    created_at: str = Field(default_factory=utc_now)
    updated_at: str = Field(default_factory=utc_now)

    @field_validator("draft_id", "verified_job_id", "verified_contact_id", "proof_selection_id")
    @classmethod
    def verified_draft_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ConfigBundle(BaseModel):
    discovery: dict[str, Any]
    countries: dict[str, Any]
    roles: dict[str, Any]
    sources: dict[str, Any]
    scoring: dict[str, Any]
    api_providers: dict[str, Any]


class ApolloOrgRecord(BaseModel):
    apollo_id: str
    name: str
    website_url: str = ""
    linkedin_url: str = ""
    employee_count: int = 0
    industry: str = ""
    location: str = ""
    phone: str = ""
    short_description: str = ""
    source_query: str = ""
    country_filter: str = ""
    found_at: str = Field(default_factory=utc_now)
    status: RecordStatus = Field(default_factory=RecordStatus)

    @field_validator("apollo_id", "name")
    @classmethod
    def apollo_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ApolloPersonRecord(BaseModel):
    apollo_id: str
    first_name: str = ""
    last_name: str = ""
    name: str = ""
    title: str = ""
    headline: str = ""
    email: str = ""
    email_status: str = ""
    linkedin_url: str = ""
    organization_id: str = ""
    organization_name: str = ""
    location: str = ""
    seniority: str = ""
    departments: list[str] = Field(default_factory=list)
    source_query: str = ""
    country_filter: str = ""
    title_filter: str = ""
    found_at: str = Field(default_factory=utc_now)
    status: RecordStatus = Field(default_factory=RecordStatus)

    @field_validator("apollo_id")
    @classmethod
    def apollo_person_required_text(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ApolloContactEnrichmentRecord(BaseModel):
    apollo_id: str = ""
    email: str
    first_name: str = ""
    last_name: str = ""
    name: str = ""
    title: str = ""
    headline: str = ""
    email_status: str = ""
    linkedin_url: str = ""
    organization_id: str = ""
    organization_name: str = ""
    location: str = ""
    phone_numbers: list[str] = Field(default_factory=list)
    photo_url: str = ""
    source_query: str = ""
    found_at: str = Field(default_factory=utc_now)
    status: RecordStatus = Field(default_factory=RecordStatus)

    @field_validator("email")
    @classmethod
    def apollo_enrichment_required_email(cls, value: str) -> str:
        if not str(value or "").strip():
            raise ValueError("field is required")
        return str(value).strip()


class ApolloCreditUsage(BaseModel):
    credits_used: int = 0
    last_call_at: str = Field(default_factory=utc_now)
    last_call_endpoint: str = ""
    total_org_searches: int = 0
    total_people_searches: int = 0
    total_enrichments: int = 0
    notes: str = ""
