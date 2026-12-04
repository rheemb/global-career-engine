"""Check the current source and owner for facts cited in a material draft."""
from __future__ import annotations

from src.workflow.question_authority import digest
from src.workflow.domain import ClaimSupportStatus, EvidenceVerificationStatus


def owner_key(value: str) -> str:
    return " ".join(value.casefold().split())


GENERIC_GROUPS = {"", "experience", "work experience", "professional experience", "project", "projects"}


def check_material_facts(store, draft) -> str:
    """Return a fingerprint of the exact cited facts and their authority revisions."""
    from src.agents.resume_tailoring import ResumeDraft
    from src.agents.claim_validation import validate_claims
    from src.ingestion.candidate_evidence import DOCX_STRUCTURE_VERSION
    from src.workflow.domain import ResumeClaim
    from src.workflow.approval_readiness import passport_blockers, resume_evidence_ids
    from src.workflow.passport import _evidence, _latest, check_docx_evidence_aliases

    parsed = draft if isinstance(draft, ResumeDraft) else ResumeDraft.model_validate(draft)
    blockers = passport_blockers(store, parsed)
    if blockers:
        raise ValueError(" ".join(blockers))
    sources = {}
    snapshot = {}
    with store._read() as conn:
        for evidence_id in sorted(resume_evidence_ids(parsed)):
            source = _evidence(conn, evidence_id)
            sources[evidence_id] = source
            revision = _latest(conn, evidence_id)
            snapshot[evidence_id] = {
                "source": source.model_dump(mode="json"),
                "revision": dict(revision) if revision is not None else None,
            }
        check_docx_evidence_aliases(conn, sources.values())

    for section in parsed.sections:
        name = owner_key(section.name)
        if "experience" not in name and "project" not in name:
            continue
        for bullet in section.bullets:
            group = owner_key(bullet.group)
            refs = set(bullet.evidence_ids)
            for claim in parsed.claims:
                if owner_key(claim.text) == owner_key(bullet.text):
                    refs.update(claim.evidence_ids)
            if group in GENERIC_GROUPS and all(
                not sources[ref].employer and not sources[ref].project for ref in refs
            ):
                # The renderer separately verifies exact retained text and its original slot.
                continue
            if group in GENERIC_GROUPS or not refs:
                raise ValueError("A tailored material bullet needs source evidence for its exact employer or project.")
            for ref in refs:
                evidence = sources[ref]
                owner = evidence.project if "project" in name else evidence.employer
                if owner_key(owner) != group or evidence.verification_status != EvidenceVerificationStatus.VERIFIED:
                    raise ValueError("A material bullet cites a fact outside its verified employer or project.")
            structured_quotes = {sources[ref].source_quote for ref in refs
                                 if sources[ref].source_version.startswith(DOCX_STRUCTURE_VERSION + ":")}
            if (structured_quotes and bullet.source_text not in structured_quotes) or (
                bullet.source_text and not any(sources[ref].source_quote == bullet.source_text for ref in refs)
            ):
                raise ValueError("A tailored bullet needs the exact source quote it replaces.")
            report = validate_claims(
                [ResumeClaim(section=section.name, text=bullet.text, evidence_ids=sorted(refs))],
                evidence=[sources[ref] for ref in sorted(refs)], resume_version_id=parsed.draft_id,
                allow_jd_enhanced=False,
            )
            if report.blocks_approval:
                raise ValueError("A material claim is not supported by facts for its employer or project.")
            # Positive scoped support. The deterministic safety floor only
            # rejects fabricated metrics/dates/employers/credentials; an
            # unsupported skill or an inflated responsibility under the correct
            # employer is still an unsupported claim and must not reach a
            # published material. A bullet that is not changed keeps its
            # untouched-original-slot treatment above.
            unsupported = [
                claim for claim in report.claims
                if claim.support_status is not ClaimSupportStatus.SUPPORTED
            ]
            if unsupported:
                reasons: list[str] = []
                for claim in unsupported:
                    reasons.extend(claim.unsupported_reasons or ["no positive scoped support"])
                raise ValueError(
                    "A material bullet is not positively supported by the facts it cites: "
                    + "; ".join(dict.fromkeys(reasons))
                )
    return digest(snapshot)
