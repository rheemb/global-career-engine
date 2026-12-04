"""Version-one handoff contracts; policy remains in existing shared services.

These are additive wire types, not a replacement database, answer vault, channel
authorization service or destination resolver. M1 consumers must validate them.
"""
from __future__ import annotations
from datetime import datetime
from enum import Enum
from typing import Any, Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid')
    schema_version: Literal['gce-next/v1'] = 'gce-next/v1'

class RevisionRef(Contract):
    record_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    digest: str | None = None

class CommandEnvelope(Contract):
    operation_id: str = Field(min_length=1)
    expected_revision: int = Field(ge=0)
    target_id: str = Field(min_length=1)
    command: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)

class ChannelContext(Contract):
    channel: Literal['ui','cli','telegram']
    principal_id: str = Field(min_length=1)
    workflow_id: str = Field(min_length=1)
    access_policy_revision: int = Field(ge=1)
    displayed_approval: RevisionRef | None = None
    origin: str | None = None
    automatic_notifications: bool = False

class ResolutionState(str, Enum):
    VERIFIED_EMPLOYER_POSTING='VERIFIED_EMPLOYER_POSTING'
    VERIFIED_APPLICATION_DESTINATION='VERIFIED_APPLICATION_DESTINATION'
    BOARD_NATIVE_APPLICATION='BOARD_NATIVE_APPLICATION'
    AMBIGUOUS_DESTINATION='AMBIGUOUS_DESTINATION'
    EXPIRED_POSTING='EXPIRED_POSTING'
    LOGIN_REQUIRED='LOGIN_REQUIRED'
    UNRESOLVED='UNRESOLVED'

class SourceObservation(Contract):
    observation_id: str = Field(min_length=1)
    opportunity_id: str = Field(min_length=1)
    source_url: str = Field(min_length=1)
    provider: str = Field(min_length=1)
    provider_id: str | None = None
    job_url: str | None = None
    job_url_direct: str | None = None
    jd_refs: list[str] = Field(default_factory=list)
    observed_at: datetime
    country: str | None = None

class DestinationResolution(Contract):
    observation: SourceObservation
    revision: int = Field(ge=1)
    state: ResolutionState = ResolutionState.UNRESOLVED
    posting_url: str | None = None
    apply_url: str | None = None
    candidates: list[str] = Field(default_factory=list)
    employer_id: str | None = None
    requisition_issuer: str | None = None
    requisition_id: str | None = None
    posting_verified: bool = False
    application_verified: bool = False
    evidence_refs: list[str] = Field(default_factory=list)
    evidence_digest: str | None = None
    reason_code: str = Field(min_length=1)
    checked_at: datetime | None = None
    expires_at: datetime | None = None

    @model_validator(mode='after')
    def verification_shape(self):
        if self.state == ResolutionState.VERIFIED_EMPLOYER_POSTING and not self.posting_verified:
            raise ValueError('Verified posting state requires posting verification')
        if self.state == ResolutionState.VERIFIED_APPLICATION_DESTINATION and not self.application_verified:
            raise ValueError('Verified application state requires application verification')
        if self.posting_verified or self.application_verified:
            if not all((self.employer_id,self.requisition_issuer,self.requisition_id,
                        self.evidence_refs,self.evidence_digest,self.checked_at,self.expires_at)):
                raise ValueError('Verification requires employer/requisition/evidence/time references')
            if self.expires_at <= self.checked_at:
                raise ValueError('Proof expiry must follow verification')
        if self.posting_verified and not self.posting_url:
            raise ValueError('Missing verified posting URL')
        if self.application_verified and not self.apply_url:
            raise ValueError('Missing verified application URL')
        return self

class ExperienceFact(Contract):
    fact: RevisionRef
    subject: str = Field(min_length=1)
    experience_type: Literal['professional','personal','academic','mixed','unknown'] = 'unknown'
    quantity: float | None = Field(default=None,ge=0)
    unit: Literal['years','months','hours'] | None = None
    supported_intervals: list[dict[str, str | None]] = Field(default_factory=list)
    as_of: datetime | None = None
    last_confirmed_at: datetime | None = None
    conditions: dict[str, Any] = Field(default_factory=dict)
    source_refs: list[str] = Field(default_factory=list)
    approved_answer_refs: list[RevisionRef] = Field(default_factory=list)
    status: Literal['unverified','approved','revoked','superseded'] = 'unverified'
    allowed_uses: list[str] = Field(default_factory=list)
    future_reuse_approved: bool = False


class AnswerFactReference(Contract):
    store: Literal['answer_vault_scoped','passport_fact_revisions']
    record_id: str = Field(min_length=1)
    revision: int = Field(ge=1)
    source_answer_id: str = ''
    source_hash: str = Field(min_length=1)

class EventEnvelope(Contract):
    event_id: str = Field(min_length=1)
    target: RevisionRef
    operation_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    occurred_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)

class BrowserEnvelope(Contract):
    request_id: str = Field(min_length=1)
    session_generation: int = Field(ge=1)
    observation_id: str = Field(min_length=1)
    action_policy: Literal['observe','prepare','explicitly_authorized_submit']
    method: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)

CONTRACT_TYPES=(RevisionRef,CommandEnvelope,ChannelContext,SourceObservation,
                DestinationResolution,ExperienceFact,EventEnvelope,BrowserEnvelope)
