"""Candidate Passport entry points.

A preview is data, not an import, verification, permission, or approval. It
accepts already supplied plain text only; it does not open files or call tools.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
import uuid
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator

from src.etl.content_boundary import SourceRole, as_data, label_untrusted
from src.ingestion.candidate_evidence import (
    DOCX_STRUCTURE_VERSION, evidence_authority_fingerprint, extract_candidate_evidence, source_hash,
)
from src.workflow.contracts import ExperienceFact, RevisionRef
from src.workflow.domain import CandidateEvidence, EvidenceVerificationStatus

PREVIEW_PARSER_VERSION = "passport-document-preview/v1"
FACT_KINDS = frozenset({
    "VERIFIED_FACT", "USER_PROVIDED_FACT", "EXTRACTED_UNVERIFIED_FACT",
    "USER_PREFERENCE", "JOB_SPECIFIC_DECISION", "INFERENCE", "UNKNOWN",
})


class DocumentPreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source_label: str = Field(min_length=1, max_length=128)
    text: str = Field(max_length=100_000)

    @field_validator("source_label")
    @classmethod
    def logical_label_only(cls, value: str) -> str:
        if value.strip() != value or value in {".", ".."} or any(
            character in value for character in ("/", "\\", ":", "\x00", "\r", "\n")
        ):
            raise ValueError("source_label must be a logical label, not a path")
        return value


class DocumentPreview(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_label: str
    source_hash: str
    evidence: list[CandidateEvidence]


def preview_document(data: DocumentPreviewInput) -> DocumentPreview:
    """Extract candidate evidence without persisting or granting any authority."""
    # The document is external data: label it before any extraction. The text is
    # returned unchanged, so this cannot alter what the parser sees (GCE-026).
    content = as_data(label_untrusted(SourceRole.CANDIDATE_DOCUMENT, data.text))
    evidence = extract_candidate_evidence(content, source_document=data.source_label)
    return DocumentPreview(source_label=data.source_label, source_hash=source_hash(data.text), evidence=evidence)


def import_principals(conn, evidence_id: str) -> set[str]:
    """Return the durable review principals claiming this global evidence ID."""
    return {row[0] for row in conn.execute(
        "SELECT DISTINCT r.imported_by FROM passport_import_receipts r, "
        "json_each(CASE WHEN json_valid(r.evidence_ids_json) THEN r.evidence_ids_json ELSE '[]' END) ids "
        "WHERE ids.type='text' AND ids.value=?", (evidence_id,),
    )}


def _conflicts(conn, preview: DocumentPreview, principal: str | None = None) -> dict[str, str]:
    conflicts: dict[str, str] = {}
    for item in preview.evidence:
        if principal is not None and import_principals(conn, item.evidence_id) - {principal}:
            conflicts[item.evidence_id] = "conflict"
            continue
        row = conn.execute(
            "SELECT source_document,source_hash,verification_status,employer,approved_by,payload_json "
            "FROM candidate_evidence WHERE evidence_id=?", (item.evidence_id,)
        ).fetchone()
        if row is None:
            conflicts[item.evidence_id] = "new"
            continue
        try:
            existing = CandidateEvidence.model_validate_json(row["payload_json"])
            consistent = all(row[key] == getattr(existing, key) for key in
                             ("source_document", "source_hash", "employer", "approved_by"))
            consistent = consistent and row["verification_status"] == existing.verification_status.value
            matches = consistent and evidence_authority_fingerprint([existing]) == evidence_authority_fingerprint([item])
        except (ValueError, TypeError):
            matches = False
        conflicts[item.evidence_id] = "existing_unverified_match" if matches else "conflict"
    return conflicts


def review_document_conflicts(store, data: DocumentPreviewInput) -> tuple[DocumentPreview, dict[str, str]]:
    """Compare extracted IDs against existing evidence without changing either store."""
    preview = preview_document(data)
    with store._read() as conn:
        return preview, _conflicts(conn, preview)


def _digest(value) -> str:
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _principal(value: str) -> str:
    if (not isinstance(value, str) or value.strip() != value or not value
            or len(value) > 256 or any(ord(character) < 32 for character in value)):
        raise ValueError("a verified review principal is required")
    return value


def _snapshot(preview: DocumentPreview, conflicts: dict[str, str], principal: str) -> dict:
    return {"source_label": preview.source_label, "source_hash": preview.source_hash,
            "principal": principal,
            "facts": {item.evidence_id: {"fingerprint": evidence_authority_fingerprint([item]),
                                         "conflict": conflicts[item.evidence_id]}
                      for item in preview.evidence}}


def create_import_preview(store, data: DocumentPreviewInput, *,
                          principal: str = "legacy:local") -> dict:
    """Persist a short-lived private preview bound to one review principal.

    No evidence, fact revision, approval or use permission is changed. The
    default keeps older direct service callers explicit; the browser surface
    always supplies the verified proxy principal.
    """
    principal = _principal(principal)
    preview = preview_document(data)
    now = datetime.now(timezone.utc)
    preview_id = "passport-preview-" + uuid.uuid4().hex
    with store.transaction() as conn:
        conflicts = _conflicts(conn, preview, principal)
        snapshot = _snapshot(preview, conflicts, principal)
        conn.execute(
            "INSERT INTO passport_import_previews "
            "(preview_id,source_label,source_hash,source_text,parser_version,snapshot_json,created_at,expires_at,created_by) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (preview_id, data.source_label, preview.source_hash, data.text, PREVIEW_PARSER_VERSION,
             json.dumps(snapshot, ensure_ascii=False, sort_keys=True), now.isoformat(),
             (now + timedelta(minutes=15)).isoformat(), principal),
        )
    return {"preview_id": preview_id, "preview_hash": _digest(snapshot),
            "preview": preview, "conflicts": conflicts, "created_by": principal}


def confirm_import(store, *, preview_id: str, preview_hash: str,
                   selected_ids: list[str], operation_key: str,
                   principal: str = "legacy:local") -> dict:
    """Import explicitly selected, freshly rechecked evidence and an atomic receipt.

    The only permitted input is the server-stored preview; imported evidence is
    always unverified. A preview can be consumed only by the principal that
    created it, and a receipt is not consent to use any candidate fact.
    """
    principal = _principal(principal)
    if (not isinstance(selected_ids, list) or not selected_ids
            or any(not isinstance(item, str) or not item for item in selected_ids)
            or len(set(selected_ids)) != len(selected_ids)):
        raise ValueError("select at least one distinct evidence ID")
    if not isinstance(operation_key, str) or not operation_key.strip() or len(operation_key) > 128:
        raise ValueError("a bounded operation key is required")
    request_hash = _digest({"preview_id": preview_id, "preview_hash": preview_hash,
                            "selected_ids": sorted(selected_ids), "principal": principal})
    with store.transaction() as conn:
        receipt = conn.execute("SELECT * FROM passport_import_receipts WHERE operation_key=? OR preview_id=?",
                               (operation_key, preview_id)).fetchone()
        if receipt:
            if (receipt["operation_key"] != operation_key or receipt["request_hash"] != request_hash
                    or receipt["imported_by"] != principal):
                raise ValueError("import operation conflicts with an existing receipt")
            evidence_ids = json.loads(receipt["evidence_ids_json"])
            if any(import_principals(conn, identifier) != {principal} for identifier in evidence_ids):
                raise ValueError("import ownership is ambiguous; review the source")
            return {"receipt_id": receipt["receipt_id"], "evidence_ids": evidence_ids,
                    "status": "imported_unverified", "imported_by": receipt["imported_by"]}
        row = conn.execute("SELECT * FROM passport_import_previews WHERE preview_id=?", (preview_id,)).fetchone()
        if row is None or row["parser_version"] != PREVIEW_PARSER_VERSION:
            raise ValueError("preview missing or parser changed; preview again")
        if row["created_by"] != principal:
            raise ValueError("preview belongs to another review principal")
        if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            raise ValueError("preview expired; preview again")
        preview = preview_document(DocumentPreviewInput(source_label=row["source_label"], text=row["source_text"]))
        snapshot = json.loads(row["snapshot_json"])
        if row["source_hash"] != preview.source_hash or preview_hash != _digest(snapshot):
            raise ValueError("preview identity changed; preview again")
        current = _snapshot(preview, _conflicts(conn, preview, principal), principal)
        if current != snapshot:
            raise ValueError("preview or existing evidence changed; review again")
        items = {item.evidence_id: item for item in preview.evidence}
        if not set(selected_ids) <= set(items):
            raise ValueError("selection is not part of this preview")
        if any(current["facts"][item]["conflict"] == "conflict" for item in selected_ids):
            raise ValueError("selected evidence conflicts with an existing record")
        for evidence_id in sorted(selected_ids):
            item = items[evidence_id]
            if item.verification_status != EvidenceVerificationStatus.UNVERIFIED or item.approved_by:
                raise ValueError("import may not grant verification")
            if current["facts"][evidence_id]["conflict"] == "new":
                conn.execute(
                    "INSERT INTO candidate_evidence "
                    "(evidence_id,source_document,source_hash,verification_status,employer,approved_by,payload_json,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (item.evidence_id, item.source_document, item.source_hash, item.verification_status.value,
                     item.employer, item.approved_by, item.model_dump_json(), item.created_at),
                )
        receipt_id = "passport-import-" + uuid.uuid4().hex
        conn.execute("INSERT INTO passport_import_receipts "
                     "(receipt_id,operation_key,preview_id,request_hash,evidence_ids_json,created_at,imported_by) "
                     "VALUES (?,?,?,?,?,?,?)",
                     (receipt_id, operation_key, preview_id, request_hash,
                      json.dumps(sorted(selected_ids)), datetime.now(timezone.utc).isoformat(), principal))
        return {"receipt_id": receipt_id, "evidence_ids": sorted(selected_ids),
                "status": "imported_unverified", "imported_by": principal}


def _evidence(conn, evidence_id: str) -> CandidateEvidence:
    row = conn.execute("SELECT * FROM candidate_evidence WHERE evidence_id=?", (evidence_id,)).fetchone()
    if row is None:
        raise ValueError("source evidence is unavailable")
    try:
        item = CandidateEvidence.model_validate_json(row["payload_json"])
        consistent = item.evidence_id == evidence_id and all(
            row[key] == getattr(item, key) for key in ("source_document", "source_hash", "employer", "approved_by")
        ) and row["verification_status"] == item.verification_status.value
    except (ValueError, TypeError):
        consistent = False
    if not consistent:
        raise ValueError("source evidence is inconsistent")
    return item


def _latest(conn, evidence_id: str):
    return conn.execute("SELECT * FROM passport_fact_revisions WHERE evidence_id=? ORDER BY revision DESC LIMIT 1",
                        (evidence_id,)).fetchone()


def _answer_payload(conn, answer_id: str) -> dict | None:
    """Exact human-answer authority; actor and timestamps are only history."""
    row = conn.execute(
        "SELECT a.answer_id,a.question_id,a.workflow_id,a.value_json,q.question,q.status AS question_status "
        "FROM human_application_answers a LEFT JOIN application_questions q ON q.question_id=a.question_id "
        "WHERE a.answer_id=?", (answer_id,),
    ).fetchone()
    if row is None:
        return None
    return {key: row[key] for key in
            ("answer_id", "question_id", "workflow_id", "value_json", "question", "question_status")}


def answer_revision_ref(store, answer_id: str) -> RevisionRef | None:
    """Read-only current revision for an approved human answer, or None."""
    if not isinstance(answer_id, str) or not answer_id:
        return None
    with store._read() as conn:
        payload = _answer_payload(conn, answer_id)
    if payload is None or payload["question_status"] != "resolved":
        return None
    return RevisionRef(record_id=answer_id, revision=1, digest=_digest(payload))


def _answer_ref_blockers(conn, refs) -> list[str]:
    """The cited approved answer must still be the resolved, unchanged record."""
    problems: list[str] = []
    seen: set[str] = set()
    for ref in refs or ():
        if not isinstance(ref, RevisionRef) or ref.revision != 1 or not ref.digest:
            problems.append("approved answer reference is not a current revision")
            continue
        if ref.record_id in seen:
            problems.append("approved answer is cited more than once")
            continue
        seen.add(ref.record_id)
        payload = _answer_payload(conn, ref.record_id)
        if payload is None or payload["question_status"] != "resolved":
            problems.append("approved answer is unavailable or superseded")
            continue
        if not hmac.compare_digest(_digest(payload), ref.digest):
            problems.append("approved answer changed after the fact was proposed")
    return problems


_QUALIFIER_STOPWORDS = frozenset({"the", "and", "for", "with", "from", "into", "work", "role"})


def qualifier_blockers(item: CandidateEvidence, fact: ExperienceFact) -> list[str]:
    """Conservative visible-support check; experience type and scope stay attested."""
    source = " ".join(f"{item.source_span or ''} {item.source_quote or ''}".casefold().split())
    problems: list[str] = []
    tokens = [token for token in re.findall(r"[a-z0-9+#.]{2,}", fact.subject.casefold())
              if token not in _QUALIFIER_STOPWORDS]
    if fact.subject.strip().casefold() == 'r':
        # R is a literal language subject, not an arbitrary short-token match.
        # In particular Rust, senior, R&D and R+ do not attest R experience.
        tokens = ['r'] if re.search(r'(?<![a-z0-9+#&])r(?![a-z0-9+#&])', source) else []
    if not tokens or any(not re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", source)
                         for token in tokens):
        problems.append("subject is not supported by the source text")
    if fact.quantity is not None:
        if fact.unit is None:
            problems.append("quantity has no unit")
        else:
            number = format(fact.quantity, "g")
            unit = fact.unit[:-1] if fact.unit.endswith("s") else fact.unit
            qualifiers=fact.conditions.get('experience_qualifiers',{})
            if not isinstance(qualifiers,dict):
                problems.append('invalid experience qualification packet')
                qualifiers={}
            modifier=r'(?:calendar\s+)?' if qualifiers.get('workload')!='full_time_equivalent' else r'(?:(?:fte|full.time.equivalent)\s+)?'
            supported=bool(re.search(rf"(?<![\d.]){re.escape(number)}\s*\+?\s*{modifier}{re.escape(unit)}s?\b", source))
            words=('zero','one','two','three','four','five','six','seven','eight','nine','ten',
                   'eleven','twelve','thirteen','fourteen','fifteen','sixteen','seventeen','eighteen','nineteen','twenty')
            if math.isfinite(fact.quantity) and fact.quantity==int(fact.quantity) and 0<=fact.quantity<len(words):
                supported=supported or bool(re.search(rf"\b{words[int(fact.quantity)]}\s+{modifier}{re.escape(unit)}s?\b",source))
            if fact.quantity==0 and fact.unit=='months':
                subject=re.escape(fact.subject.casefold())
                if qualifiers.get('workload')=='full_time':
                    supported=supported or bool(re.search(r'\bnone (?:was|were) full.time employment\b',source) and
                        re.search(r'\bno other professional '+subject+r' experience\b',source))
                if qualifiers.get('employment_composition')=='self_employed':
                    supported=supported or bool(re.search(r'\bi have no self.employed '+subject+r' consulting experience\b',source))
            if not supported:
                problems.append("quantity is not supported by the source text")
    for interval in fact.supported_intervals:
        values = [str(interval.get(key) or "").strip().casefold() for key in ("start", "end")]
        if any(value and value not in source for value in values):
            problems.append("supported interval is not in the source text")
            break
    if fact.conditions.get('duration_basis')=='calendar_months_union':
        complete=bool(re.search(r'\bcomplete intervals\b',source) or
            re.search(r'\ball my professional '+re.escape(fact.subject.casefold())+r' experience intervals\b',source) and
            re.search(r'\bcomplete\b',source) and re.search(r'\bno other interval\b',source))
        once=bool(re.search(r'\b(?:each )?overlapping month once\b|\bcount calendar months of their union once\b',source))
        if not fact.supported_intervals or not complete or not once or re.search(r'\b(?:partial list|not complete|incomplete)\b',source):
            problems.append('calendar union requires explicitly complete intervals and count-once source support')
    return problems


def experience_qualifier_blockers(store, evidence_id: str) -> list[str]:
    """Read-only visible-support check for the current unverified proposal."""
    with store._read() as conn:
        row = _latest(conn, evidence_id)
        if not row or row["status"] != "unverified":
            return ["a current unverified proposal is required"]
        try:
            item = _evidence(conn, evidence_id)
            fact = ExperienceFact.model_validate_json(row["experience_json"])
        except (ValueError, TypeError):
            return ["the current proposal is invalid"]
    return qualifier_blockers(item, fact)


def _confirmation_hash(confirmation_id: str, evidence_id: str, expected_revision: int,
                       proposal_digest: str, allowed_uses, future_reuse_approved: bool,
                       expires_at: str | None) -> str:
    return _digest({"confirmation_id": confirmation_id, "evidence_id": evidence_id,
                    "expected_revision": expected_revision, "proposal_digest": proposal_digest,
                    "allowed_uses": list(allowed_uses),
                    "future_reuse_approved": bool(future_reuse_approved),
                    "expires_at": expires_at})


def _write_revision(conn, item: CandidateEvidence, fact: ExperienceFact, *, kind: str,
                    actor_id: str, expires_at: str | None = None) -> None:
    conn.execute("INSERT INTO passport_fact_revisions VALUES (?,?,?,?,?,?,?,?,?)", (
        item.evidence_id, fact.fact.revision, evidence_authority_fingerprint([item]), kind,
        fact.status, fact.model_dump_json(), actor_id, datetime.now(timezone.utc).isoformat(), expires_at))


def _invalidate_experience_approvals(conn, evidence_id: str) -> None:
    """Retire approved résumé and application gates that cite the replaced fact."""
    from src.agents.resume_tailoring import ResumeDraft
    from src.workflow.approval_readiness import resume_evidence_ids

    rows = conn.execute(
        "SELECT a.approval_id, d.payload_json FROM approvals a "
        "JOIN resume_drafts d ON d.draft_id=(SELECT draft_id FROM resume_drafts "
        "WHERE workflow_id=a.workflow_id ORDER BY created_at DESC,draft_id DESC LIMIT 1) "
        "WHERE a.status='APPROVED' AND (a.approval_type IN ('APPLICATION','APPLICATION_SUBMIT') "
        "OR (a.approval_type='RESUME' AND a.requested_action='approve_tailored_resume'))"
    ).fetchall()
    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        try:
            draft = ResumeDraft.model_validate_json(row["payload_json"])
        except (ValueError, TypeError):
            continue  # A malformed draft cannot establish a current approval.
        if evidence_id not in resume_evidence_ids(draft):
            continue
        approval_id = row["approval_id"]
        conn.execute("UPDATE approvals SET status='SUPERSEDED',updated_at=? WHERE approval_id=?",
                     (now, approval_id))
        conn.execute("UPDATE execution_grants SET revoked_at=?,revoked_reason=? "
                     "WHERE approval_id=? AND used_at='' AND revoked_at=''",
                     (now, "Passport experience fact changed", approval_id))


def propose_experience(store, *, evidence_id: str, expected_revision: int,
                       experience: ExperienceFact, actor_id: str,
                       kind: str = "EXTRACTED_UNVERIFIED_FACT") -> ExperienceFact:
    """Record an unverified, owner-reviewed proposal against existing evidence.

    Corrections are new unverified revisions; no previous use permission survives.
    Answer references need independent provenance validation and are not accepted yet.
    """
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor is required")
    if kind not in FACT_KINDS:
        raise ValueError("unknown fact kind")
    experience = ExperienceFact.model_validate(experience.model_dump(mode="python"))
    if (experience.fact.record_id != evidence_id or experience.fact.revision != expected_revision + 1
            or experience.status != "unverified" or experience.allowed_uses
            or experience.future_reuse_approved):
        raise ValueError("proposal cannot convey approval")
    if len(experience.approved_answer_refs) > 8:
        raise ValueError("too many approved answer references")
    if experience.source_refs != [evidence_id]:
        raise ValueError("proposal must reference its existing source evidence")
    with store.transaction() as conn:
        item = _evidence(conn, evidence_id)
        latest = _latest(conn, evidence_id)
        if (latest["revision"] if latest else 0) != expected_revision:
            raise ValueError("fact revision changed; review again")
        if latest and latest["source_fingerprint"] != evidence_authority_fingerprint([item]):
            raise ValueError("source evidence changed; review again")
        problems = _answer_ref_blockers(conn, experience.approved_answer_refs)
        if problems:
            raise ValueError(problems[0] + "; review the current approved answer")
        _write_revision(conn, item, experience, kind=kind, actor_id=actor_id)
        if latest and latest["status"] == "approved":
            _invalidate_experience_approvals(conn, evidence_id)
    return experience


def request_experience_confirmation(store, *, evidence_id: str, expected_revision: int,
                                    allowed_uses: list[str], future_reuse_approved: bool,
                                    requested_by: str, expires_at: datetime | None = None) -> dict:
    """Persist the exact proposal revision and scope a human is being asked to decide.

    The returned hash covers that displayed decision. Confirmation consumes this
    request; a caller-supplied actor string alone can never approve a revision.
    """
    if (not isinstance(requested_by, str) or not requested_by.strip() or not isinstance(allowed_uses, list)
            or not allowed_uses or any(not isinstance(use, str) for use in allowed_uses)
            or len(set(allowed_uses)) != len(allowed_uses)):
        raise ValueError("requester and distinct permitted uses are required")
    if not set(allowed_uses) <= {"resume", "application"}:
        raise ValueError("unknown permitted use")
    if type(future_reuse_approved) is not bool:
        raise ValueError("future reuse permission must be explicit")
    if expires_at is not None and (expires_at.tzinfo is None or expires_at <= datetime.now(timezone.utc)):
        raise ValueError("expiry must be a future timezone-aware instant")
    now = datetime.now(timezone.utc)
    confirmation_id = "passport-confirm-" + uuid.uuid4().hex
    with store.transaction() as conn:
        item = _evidence(conn, evidence_id)
        row = _latest(conn, evidence_id)
        if not row or row["revision"] != expected_revision or row["status"] != "unverified":
            raise ValueError("current unverified proposal required")
        if row["source_fingerprint"] != evidence_authority_fingerprint([item]):
            raise ValueError("source evidence changed; review again")
        proposal = ExperienceFact.model_validate_json(row["experience_json"])
        if (proposal.fact.record_id != evidence_id or proposal.fact.revision != expected_revision
                or proposal.status != "unverified" or proposal.allowed_uses
                or proposal.future_reuse_approved):
            raise ValueError("stored proposal cannot be confirmed")
        unsupported = qualifier_blockers(item, proposal)
        if unsupported:
            raise ValueError(unsupported[0] + "; review the source text")
        problems = _answer_ref_blockers(conn, proposal.approved_answer_refs)
        if problems:
            raise ValueError(problems[0] + "; review the current approved answer")
        proposal_digest = _digest(proposal.model_dump(mode="json"))
        expires = expires_at.isoformat() if expires_at else None
        conn.execute(
            "INSERT INTO passport_confirmation_requests VALUES (?,?,?,?,?,?,?,?,?,?)",
            (confirmation_id, evidence_id, expected_revision, proposal_digest,
             json.dumps(allowed_uses), int(future_reuse_approved), expires, requested_by,
             now.isoformat(), None),
        )
    return {"confirmation_id": confirmation_id,
            "confirmation_hash": _confirmation_hash(confirmation_id, evidence_id, expected_revision,
                proposal_digest, allowed_uses, future_reuse_approved, expires),
            "proposal_digest": proposal_digest, "expires_at": expires}


def confirm_experience(store, *, confirmation_id: str, confirmation_hash: str) -> ExperienceFact:
    """Consume one exact confirmation request; this does not modify consumer authority."""
    if (not isinstance(confirmation_id, str) or not confirmation_id
            or not isinstance(confirmation_hash, str) or not confirmation_hash):
        raise ValueError("confirmation request and hash are required")
    with store.transaction() as conn:
        request = conn.execute("SELECT * FROM passport_confirmation_requests WHERE confirmation_id=?",
                               (confirmation_id,)).fetchone()
        if request is None:
            raise ValueError("confirmation request is unavailable")
        if request["confirmed_at"]:
            raise ValueError("confirmation was already used")
        expected = _confirmation_hash(confirmation_id, request["evidence_id"], request["expected_revision"],
            request["proposal_digest"], json.loads(request["allowed_uses_json"]),
            bool(request["future_reuse_approved"]), request["expires_at"])
        if not hmac.compare_digest(expected, confirmation_hash):
            raise ValueError("confirmation does not match the requested revision and scope")
        created = datetime.fromisoformat(request["created_at"])
        if created + timedelta(minutes=15) <= datetime.now(timezone.utc):
            raise ValueError("confirmation expired; review again")
        evidence_id = request["evidence_id"]
        item = _evidence(conn, evidence_id)
        row = _latest(conn, evidence_id)
        if not row or row["revision"] != request["expected_revision"] or row["status"] != "unverified":
            raise ValueError("current unverified proposal required")
        if row["source_fingerprint"] != evidence_authority_fingerprint([item]):
            raise ValueError("source evidence changed; review again")
        proposal = ExperienceFact.model_validate_json(row["experience_json"])
        if _digest(proposal.model_dump(mode="json")) != request["proposal_digest"]:
            raise ValueError("proposal changed; review again")
        problems = _answer_ref_blockers(conn, proposal.approved_answer_refs)
        if problems:
            raise ValueError(problems[0] + "; review the current approved answer")
        payload = proposal.model_dump(mode="python")
        payload.update(fact=RevisionRef(record_id=evidence_id, revision=int(request["expected_revision"]) + 1),
                       status="approved", allowed_uses=json.loads(request["allowed_uses_json"]),
                       future_reuse_approved=bool(request["future_reuse_approved"]),
                       last_confirmed_at=datetime.now(timezone.utc))
        fact = ExperienceFact.model_validate(payload)
        _write_revision(conn, item, fact, kind=row["kind"],
                        actor_id=request["requested_by"], expires_at=request["expires_at"])
        used = conn.execute("UPDATE passport_confirmation_requests SET confirmed_at=? "
                            "WHERE confirmation_id=? AND confirmed_at IS NULL",
                            (datetime.now(timezone.utc).isoformat(), confirmation_id))
        if used.rowcount != 1:
            raise ValueError("confirmation was already used")
    return fact


def revoke_experience(store, *, evidence_id: str, expected_revision: int, actor_id: str) -> ExperienceFact:
    """Append a revocation; never erase the historical decision."""
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor is required")
    with store.transaction() as conn:
        item = _evidence(conn, evidence_id)
        row = _latest(conn, evidence_id)
        if not row or row["revision"] != expected_revision or row["status"] == "revoked":
            raise ValueError("current fact revision required")
        if row["source_fingerprint"] != evidence_authority_fingerprint([item]):
            raise ValueError("source evidence changed; review again")
        previous = ExperienceFact.model_validate_json(row["experience_json"])
        payload = previous.model_dump(mode="python")
        payload.update(fact=RevisionRef(record_id=evidence_id, revision=expected_revision + 1),
                       status="revoked", allowed_uses=[], future_reuse_approved=False)
        fact = ExperienceFact.model_validate(payload)
        _write_revision(conn, item, fact, kind=row["kind"], actor_id=actor_id)
        if row["status"] == "approved":
            _invalidate_experience_approvals(conn, evidence_id)
    return fact


def import_legacy_scalar(store, *, canonical_key: str, value: str, operation_key: str,
                         actor_id: str, source_label: str = "legacy-profile") -> ExperienceFact:
    """Import one legacy scalar without inventing experience type, dates or use.

    The fact is unverified and exposes its missing qualifiers to later consumers:
    experience_type unknown, no intervals, no as-of time, no allowed uses. A
    bounded operation key makes replay idempotent; a conflicting replay fails.
    """
    if not isinstance(canonical_key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", canonical_key):
        raise ValueError("canonical key is invalid")
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("legacy scalar must be bounded text")
    if not isinstance(actor_id, str) or not actor_id.strip():
        raise ValueError("actor is required")
    if not isinstance(operation_key, str) or not operation_key.strip() or len(operation_key) > 128:
        raise ValueError("a bounded operation key is required")
    if not isinstance(source_label, str) or not source_label.strip() or len(source_label) > 128:
        raise ValueError("a source label is required")
    subject = canonical_key.replace("_", " ")
    quantity = unit = None
    for prefix, candidate_unit in (("years_", "years"), ("months_", "months"), ("hours_", "hours")):
        if canonical_key.startswith(prefix) and len(canonical_key) > len(prefix):
            subject = canonical_key[len(prefix):].replace("_", " ")
            unit = candidate_unit
            try:
                quantity = float(value.strip())
            except ValueError:
                quantity = None
            break
    if quantity is not None and not math.isfinite(quantity):
        raise ValueError("legacy quantity is not finite")
    evidence_text = f"{canonical_key}={value}"
    evidence_id = "legacy-" + _digest({"key": canonical_key, "value": value})[:24]
    fact = ExperienceFact(
        fact=RevisionRef(record_id=evidence_id, revision=1), subject=subject,
        experience_type="unknown", quantity=quantity, unit=unit,
        conditions={}, source_refs=[evidence_id], status="unverified",
    )
    item = CandidateEvidence(
        evidence_id=evidence_id, source_document=source_label,
        source_hash=source_hash(evidence_text), source_span=evidence_text,
        source_quote=evidence_text, fact_type="legacy_scalar",
        verification_status=EvidenceVerificationStatus.UNVERIFIED, approved_by="",
    )
    snapshot = {"canonical_key": canonical_key, "value": value}
    with store.transaction() as conn:
        existing = conn.execute("SELECT * FROM passport_legacy_imports WHERE operation_key=?",
                                (operation_key,)).fetchone()
        if existing is not None:
            if existing["evidence_id"] != evidence_id or json.loads(existing["value_json"]) != snapshot:
                raise ValueError("legacy import conflicts with an existing operation")
            row = _latest(conn, evidence_id)
            if row is None:
                raise ValueError("legacy import receipt has no fact revision")
            return ExperienceFact.model_validate_json(row["experience_json"])
        row = conn.execute("SELECT * FROM candidate_evidence WHERE evidence_id=?", (evidence_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO candidate_evidence (evidence_id,source_document,source_hash,"
                "verification_status,employer,approved_by,payload_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                (item.evidence_id, item.source_document, item.source_hash,
                 item.verification_status.value, item.employer, item.approved_by,
                 item.model_dump_json(), item.created_at),
            )
        else:
            current = _evidence(conn, evidence_id)
            if (current.source_quote != evidence_text or current.approved_by
                    or current.verification_status is not EvidenceVerificationStatus.UNVERIFIED):
                raise ValueError("legacy scalar conflicts with existing evidence")
        latest = _latest(conn, evidence_id)
        if latest is None:
            _write_revision(conn, item, fact, kind="UNKNOWN", actor_id=actor_id)
        elif ExperienceFact.model_validate_json(latest["experience_json"]) != fact:
            raise ValueError("legacy evidence has a different fact revision")
        conn.execute("INSERT INTO passport_legacy_imports VALUES (?,?,?,?,?)",
                     (operation_key, evidence_id, canonical_key,
                      json.dumps(snapshot, ensure_ascii=False, sort_keys=True),
                      datetime.now(timezone.utc).isoformat()))
    return fact


def experience_history(store, evidence_id: str) -> list[dict]:
    with store._read() as conn:
        rows = conn.execute("SELECT * FROM passport_fact_revisions WHERE evidence_id=? ORDER BY revision",
                            (evidence_id,)).fetchall()
        return [{"fact": ExperienceFact.model_validate_json(row["experience_json"]),
                 "actor_id": row["actor_id"], "created_at": row["created_at"],
                 "expires_at": row["expires_at"], "kind": row["kind"],
                 "current": index == len(rows) - 1}
                for index, row in enumerate(rows)]


def current_experience(store, evidence_id: str, *, permitted_use: str,
                       conditions: dict, future_reuse: bool) -> ExperienceFact | None:
    """Return a current fact only for an explicitly matching, known scope and use.

    Exact scope comparison deliberately does not interpret country or purpose.
    This seam is not yet wired to answers or résumé generation.
    """
    if (not isinstance(conditions, dict) or not conditions or type(future_reuse) is not bool
            or any(not isinstance(key, str) or not key for key in conditions)):
        return None

    def known(value):
        if value is None or value == "" or value == [] or value == {}:
            return False
        if isinstance(value, dict):
            return all(isinstance(k, str) and bool(k) and known(v) for k, v in value.items())
        if isinstance(value, list):
            return all(known(v) for v in value)
        if isinstance(value, float):
            return math.isfinite(value)
        return isinstance(value, (str, int, bool))

    if not known(conditions):
        return None

    with store._read() as conn:
        row = _latest(conn, evidence_id)
        if not row or row["status"] != "approved" or len(import_principals(conn, evidence_id)) > 1:
            return None
        try:
            item = _evidence(conn, evidence_id)
            if row["source_fingerprint"] != evidence_authority_fingerprint([item]):
                return None
            if row["expires_at"] and datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
                return None
            fact = ExperienceFact.model_validate_json(row["experience_json"])
            if fact.fact.record_id != evidence_id or fact.fact.revision != row["revision"] or fact.status != "approved":
                return None
            if _answer_ref_blockers(conn, fact.approved_answer_refs):
                return None
            if (not known(fact.conditions) or _digest(fact.conditions) != _digest(conditions)
                    or permitted_use not in fact.allowed_uses
                    or (future_reuse and not fact.future_reuse_approved)):
                return None
            return fact
        except (ValueError, TypeError):
            return None


def claimed_evidence_ids(store) -> set[str]:
    """Evidence the Passport has imported or recorded a fact revision for."""
    with store._read() as conn:
        return _claimed_evidence_ids(conn)


def _claimed_evidence_ids(conn):
    ids = {str(row[0]) for row in conn.execute("SELECT DISTINCT evidence_id FROM passport_fact_revisions")}
    for row in conn.execute("SELECT evidence_ids_json FROM passport_import_receipts"):
        try:
            ids.update(str(item) for item in json.loads(row[0]) if isinstance(item, str))
        except (ValueError, TypeError):
            continue
    return ids


def check_docx_evidence_aliases(conn, sources):
    """Prevent an older Passport claim from losing authority on re-extraction."""
    structured = [item for item in sources if item.source_version.startswith(DOCX_STRUCTURE_VERSION + ":")]
    if not structured:
        return
    claimed = _claimed_evidence_ids(conn)
    pending = {(item.source_hash, " ".join(item.source_quote.split())) for item in structured
               if item.evidence_id not in claimed}
    document_hashes = {fingerprint for fingerprint, _quote in pending}
    if not document_hashes:
        return
    for identifier in claimed:
        row = conn.execute("SELECT source_hash FROM candidate_evidence WHERE evidence_id=?", (identifier,)).fetchone()
        if row is None or row["source_hash"] not in document_hashes:
            continue
        previous = _evidence(conn, identifier)
        if (previous.source_hash, " ".join(previous.source_quote.split())) in pending:
            raise ValueError("A source bullet already has Passport authority. Confirm its structured fact before material review.")


def guard_implicit_verification(store, evidence, *, legacy_evidence=()):
    """Never let system extraction promote Passport-claimed evidence to verified.

    Base-resume extraction may verify unclaimed evidence for existing consumers;
    an imported or revision-tracked fact keeps its unverified status until an
    explicit owner confirmation records authority.
    """
    claimed = claimed_evidence_ids(store)
    if not claimed:
        return list(evidence)
    claimed_quotes = {(item.source_hash, " ".join(item.source_quote.split())) for item in legacy_evidence
                      if item.evidence_id in claimed}
    return [item.model_copy(update={
        "verification_status": EvidenceVerificationStatus.UNVERIFIED, "approved_by": ""})
        if item.evidence_id in claimed or (item.source_hash, " ".join(item.source_quote.split())) in claimed_quotes
        else item for item in evidence]


def fact_authority_blockers(store, evidence_ids, *, permitted_use: str, country: str | None = None, workflow_id: str | None = None) -> list[str]:
    """Fail closed for evidence facts the Passport has claimed authority over.

    Evidence with no recorded fact revision keeps its existing consumer path; this
    read-only check never grants authority, expands legacy use or replaces approval.
    """
    ids = sorted({item for item in evidence_ids if isinstance(item, str) and item})
    if not ids:
        return []
    from src.workflow.passport_sections import _known_country, evidence_blockers
    blockers: list[str] = evidence_blockers(store, ids, permitted_use=permitted_use, country=country, workflow_id=workflow_id)
    with store._read() as conn:
        for evidence_id in ids:
            label = f"Passport fact for {evidence_id}"
            if len(import_principals(conn, evidence_id)) > 1:
                blockers.append(f"{label} has ambiguous import ownership; review the source.")
                continue
            row = _latest(conn, evidence_id)
            if row is None:
                continue
            try:
                item = _evidence(conn, evidence_id)
            except ValueError:
                blockers.append(f"{label} has no consistent source evidence; review it.")
                continue
            if row["source_fingerprint"] != evidence_authority_fingerprint([item]):
                blockers.append(f"{label} is stale because its source evidence changed; review it.")
                continue
            try:
                fact = ExperienceFact.model_validate_json(row["experience_json"])
            except (ValueError, TypeError):
                blockers.append(f"{label} is invalid; review it.")
                continue
            if fact.fact.record_id != evidence_id or fact.fact.revision != row["revision"]:
                blockers.append(f"{label} does not match its stored revision; review it.")
                continue
            if row["status"] != "approved" or fact.status != "approved":
                blockers.append(f"{label} is {row['status']}; confirm the current revision.")
                continue
            if row["expires_at"]:
                try:
                    expired = datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc)
                except (TypeError, ValueError):
                    expired = True
                if expired:
                    blockers.append(f"{label} expired; confirm a current revision.")
                    continue
            scope = fact.conditions
            expected_scope = {"country": country, "purpose": (
                "tailored-resume" if permitted_use == "resume" else permitted_use
            )}
            if "workflow_id" in scope:
                expected_scope["workflow_id"] = workflow_id
            if (not _known_country(country) or not workflow_id or scope != expected_scope
                    or ("workflow_id" not in scope and not fact.future_reuse_approved)):
                blockers.append(f"{label} does not match the current country, purpose and workflow scope.")
                continue
            problems = _answer_ref_blockers(conn, fact.approved_answer_refs)
            if problems:
                blockers.append(f"{label}: {problems[0]}; review it.")
                continue
            if permitted_use not in fact.allowed_uses:
                blockers.append(f"{label} does not permit {permitted_use} use.")
    return blockers
