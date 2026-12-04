from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Sequence

from src.agents import agent_prompts, llm
from src.workflow.compat import CompanyResearchResult, JobContext, OutreachDraft, OutreachPack, ResumePlan


logger = logging.getLogger("agents.outreach")


@dataclass(frozen=True)
class ChannelDraft:
    """A cited, channel-specific outreach draft (Phase 13).

    ``claims`` link candidate statements to evidence IDs; ``citations`` are the
    source labels used for company/contact personalization.
    """

    channel: str
    subject: str
    body: str
    claims: tuple[dict[str, Any], ...] = ()
    citations: tuple[str, ...] = ()
    engine: str = "deterministic"
    llm_used: bool = False
    warnings: tuple[str, ...] = field(default_factory=tuple)


class OutreachAgent:
    """Draft-only outreach generator with deterministic fallback and optional LLM drafting."""

    def __init__(self, model: Any | None = None) -> None:
        self.model = model

    def build_pack(
        self,
        job: JobContext,
        research: CompanyResearchResult | None = None,
        resume_plan: ResumePlan | None = None,
        profile_summary: str = "",
    ) -> OutreachPack:
        if self.model is not None:
            pack = self._build_pack_with_model(job, research, resume_plan, profile_summary)
        else:
            pack = self._build_pack_deterministic(job, research, resume_plan, profile_summary)
        logger.info("outreach engine=%s job=%s | %s", pack.engine, job.company, job.title)
        return pack

    def _build_pack_deterministic(
        self,
        job: JobContext,
        research: CompanyResearchResult | None,
        resume_plan: ResumePlan | None,
        profile_summary: str,
    ) -> OutreachPack:
        context = self._context(job, research)
        skills = self._skills(resume_plan)
        profile = profile_summary.strip() or "my background in data engineering, analytics, and AI-enabled business systems"
        notes = self._personalization_notes(job, research, resume_plan)
        warnings = self._warnings(research, resume_plan)

        drafts = (
            OutreachDraft(
                audience="recruiter",
                subject=f"{job.title} at {job.company}",
                body=(
                    f"Hi, I recently came across the {job.title} role at {job.company}. "
                    f"The role stood out because {context}. My background includes {profile}; "
                    f"I would be grateful if you could review my profile for this opening."
                    f"{skills}"
                ),
            ),
            OutreachDraft(
                audience="hiring_manager",
                subject=f"Interest in {job.title} role",
                body=(
                    f"Hi, I am interested in the {job.title} role on your team at {job.company}. "
                    f"From the job context, {context}. I have worked on relevant data systems and would be excited "
                    f"to understand the team's priorities for this role."
                    f"{skills}"
                ),
            ),
            OutreachDraft(
                audience="referral",
                subject=f"Referral guidance for {job.company}",
                body=(
                    f"Hi, I noticed the {job.title} opening at {job.company} and it looks aligned with {profile}. "
                    f"If you are comfortable, I would appreciate any guidance on the team or whether a referral would make sense. "
                    f"The business context I picked up is: {context}."
                ),
            ),
            OutreachDraft(
                audience="alumni",
                subject=f"Advice on {job.company} role",
                body=(
                    f"Hi, I am exploring the {job.title} opportunity at {job.company}. "
                    f"Given the role's focus and {context}, I would appreciate any advice on how to best position my background."
                    f"{skills}"
                ),
            ),
            OutreachDraft(
                audience="follow_up",
                subject=f"Following up on {job.title}",
                body=(
                    f"Hi, I wanted to follow up on my interest in the {job.title} role at {job.company}. "
                    f"I remain interested because {context}. Please let me know if there is any additional information I can provide."
                ),
            ),
        )
        return OutreachPack(job=job, drafts=drafts, personalization_notes=notes, warnings=warnings)

    def _build_pack_with_model(
        self,
        job: JobContext,
        research: CompanyResearchResult | None,
        resume_plan: ResumePlan | None,
        profile_summary: str,
    ) -> OutreachPack:
        context = self._context(job, research)
        profile = profile_summary.strip() or "data engineering and AI"
        prompt = self._draft_prompt(job, context, profile)
        try:
            body = self._invoke_model(prompt).strip()
        except Exception as exc:
            return self._fallback_pack(job, research, resume_plan, profile_summary, f"LLM call failed: {exc}")
        if not body:
            return self._fallback_pack(job, research, resume_plan, profile_summary, "LLM returned an empty response")

        drafts = (
            OutreachDraft(audience="recruiter", subject=f"{job.title} at {job.company}", body=body, draft_only=True),
            OutreachDraft(
                audience="follow_up",
                subject=f"Following up on {job.title}",
                body=f"Hi, I wanted to follow up on my interest in the {job.title} role at {job.company}. Please let me know if there is anything else I can provide.",
                draft_only=True,
            ),
        )
        notes = self._personalization_notes(job, research, resume_plan) + ("LLM-assisted draft: review before sending.",)
        warnings = self._warnings(research, resume_plan) + ("Generated by LLM; verify no invented facts before sending.",)
        return OutreachPack(job=job, drafts=drafts, personalization_notes=notes, warnings=warnings, engine="llm", llm_used=True)

    def _fallback_pack(
        self,
        job: JobContext,
        research: CompanyResearchResult | None,
        resume_plan: ResumePlan | None,
        profile_summary: str,
        reason: str,
    ) -> OutreachPack:
        pack = self._build_pack_deterministic(job, research, resume_plan, profile_summary)
        return OutreachPack(
            job=pack.job,
            drafts=pack.drafts,
            personalization_notes=pack.personalization_notes,
            warnings=pack.warnings + (reason,),
            engine="deterministic",
            llm_used=False,
        )

    # --- Phase 13: channel-specific cited draft -----------------------------

    def build_channel_draft(
        self,
        job: JobContext,
        *,
        channel: str,
        recipient: str = "",
        contact_name: str = "",
        contact_title: str = "",
        audience: str = "recruiter",
        evidence: Sequence[dict[str, Any]] = (),
        company_context: str = "",
        contact_context: str = "",
        citations: Sequence[str] = (),
    ) -> ChannelDraft:
        """Build one channel-specific draft with evidence-linked claims.

        Deterministic by default; an injected model may rewrite the wording but
        its claim IDs are constrained to the supplied evidence.
        """
        claim_items = self._claim_items(evidence)
        base = self._deterministic_channel_draft(
            job,
            channel=channel,
            recipient=recipient,
            contact_name=contact_name,
            contact_title=contact_title,
            audience=audience,
            claim_items=claim_items,
            company_context=company_context,
        )
        if self.model is None or not base.body:
            return base
        try:
            refined = self._refine_channel_draft(
                job,
                base,
                channel=channel,
                recipient=recipient,
                audience=audience,
                evidence=evidence,
                company_context=company_context,
                contact_context=contact_context,
                citations=citations,
            )
        except Exception as exc:  # noqa: BLE001 - advisory only
            return ChannelDraft(**{**base.__dict__, "warnings": base.warnings + (f"LLM draft failed: {exc}",)})
        return refined

    @staticmethod
    def _claim_items(evidence: Sequence[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
        items: list[dict[str, Any]] = []
        for item in evidence:
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            ids = [str(value) for value in (item.get("evidence_ids") or []) if str(value)]
            if not ids and item.get("evidence_id"):
                ids = [str(item["evidence_id"])]
            items.append({"text": text, "evidence_ids": ids})
        return tuple(items)

    def _deterministic_channel_draft(
        self,
        job: JobContext,
        *,
        channel: str,
        recipient: str,
        contact_name: str,
        contact_title: str,
        audience: str,
        claim_items: tuple[dict[str, Any], ...],
        company_context: str,
    ) -> ChannelDraft:
        normalized = str(channel or "").strip().lower()
        greeting = f"Hi {contact_name.split()[0]}," if contact_name else "Hi,"
        highlights = "; ".join(item["text"] for item in claim_items[:3]).rstrip(".")
        context = (company_context or f"the {job.title} role at {job.company}").rstrip(".")
        warnings: list[str] = ["Draft-only: do not send without explicit human approval."]
        if not claim_items:
            warnings.append("No candidate evidence supplied; the draft makes no specific candidate claims.")

        if normalized in {"linkedin", "connection"}:
            subject = ""
            body = (
                f"{greeting} I came across the {job.title} role at {job.company} and would like to connect. "
                + (f"I've worked on {highlights}. " if highlights else "")
                + "Would you be open to a brief chat?"
            )
        elif normalized in {"email", "mail"}:
            subject = f"{job.title} at {job.company}"
            body = (
                f"{greeting}\n\n"
                f"I am interested in the {job.title} role at {job.company}. "
                f"I noticed {context}. "
                + (f"My background includes {highlights}. " if highlights else "")
                + "I would be grateful for the chance to discuss how I can contribute.\n\nThank you."
            )
        else:
            subject = f"{job.title} at {job.company}"
            body = (
                f"{greeting} I am interested in the {job.title} role at {job.company}. "
                + (f"My background includes {highlights}. " if highlights else "")
                + "Would you be open to connecting?"
            )
        return ChannelDraft(
            channel=normalized or "unknown",
            subject=subject,
            body=body.strip(),
            claims=claim_items,
            citations=tuple(company_context and [company_context] or []),
            engine="deterministic",
            llm_used=False,
            warnings=tuple(warnings),
        )

    def _refine_channel_draft(
        self,
        job: JobContext,
        base: ChannelDraft,
        *,
        channel: str,
        recipient: str,
        audience: str,
        evidence: Sequence[dict[str, Any]],
        company_context: str,
        contact_context: str,
        citations: Sequence[str],
    ) -> ChannelDraft:
        from pydantic import BaseModel, ConfigDict, Field

        class _DraftOut(BaseModel):
            model_config = ConfigDict(extra="forbid")
            subject: str = ""
            body: str
            claims: list[dict[str, Any]] = Field(default_factory=list)
            citations: list[str] = Field(default_factory=list)

        prompt = agent_prompts.outreach_channel_user(
            channel=channel,
            recipient=recipient,
            job_title=job.title,
            company=job.company,
            audience=audience,
            evidence=list(evidence),
            company_context=company_context,
            contact_context=contact_context,
        )
        from src.agents.observability import invoke_structured_tracked

        draft = invoke_structured_tracked(self.model, prompt, _DraftOut, stage="outreach_channel", agent="outreach_agent")
        allowed = {str(item.get("evidence_id")) for item in evidence if item.get("evidence_id")}
        claims: list[dict[str, Any]] = []
        for claim in draft.claims:
            ids = [str(eid) for eid in (claim.get("evidence_ids") or []) if str(eid) in allowed]
            text = str(claim.get("text") or "").strip()
            if text and (ids or not allowed):
                claims.append({"text": text, "evidence_ids": ids})
        body = draft.body.strip() or base.body
        return ChannelDraft(
            channel=base.channel,
            subject=(draft.subject or base.subject).strip(),
            body=body,
            claims=tuple(claims) if claims else base.claims,
            citations=tuple(dict.fromkeys([*draft.citations, *citations])),
            engine="llm",
            llm_used=True,
            warnings=base.warnings + ("Generated by an LLM; verify no invented facts before sending.",),
        )

    def _draft_prompt(self, job: JobContext, context: str, profile: str) -> str:
        return agent_prompts.outreach_draft_user(job.title, job.company, context, profile)

    def _invoke_model(self, prompt: str) -> str:
        return llm.invoke_text(self.model, prompt)

    def _context(self, job: JobContext, research: CompanyResearchResult | None) -> str:
        if research:
            if research.role_context:
                return research.role_context.rstrip(".")
            if research.mission_summary:
                return research.mission_summary.rstrip(".")
            if research.company_domain:
                return f"the company appears focused on {research.company_domain}"
        return f"it aligns with the {job.title} work I am targeting"

    def _skills(self, resume_plan: ResumePlan | None) -> str:
        if not resume_plan or not resume_plan.assessment.matched_keywords:
            return ""
        skills = ", ".join(resume_plan.assessment.matched_keywords[:5])
        return f" I can bring directly relevant experience around {skills}."

    def _personalization_notes(
        self,
        job: JobContext,
        research: CompanyResearchResult | None,
        resume_plan: ResumePlan | None,
    ) -> tuple[str, ...]:
        notes = [f"Personalized to {job.company} and the {job.title} role."]
        if research:
            notes.append(f"Company/domain context: {research.company_domain}.")
            if research.business_keywords:
                notes.append("Business keywords: " + ", ".join(research.business_keywords[:6]) + ".")
        else:
            notes.append("No company research supplied; drafts use job title and company only.")
        if resume_plan and resume_plan.assessment.matched_keywords:
            notes.append("Resume alignment: " + ", ".join(resume_plan.assessment.matched_keywords[:6]) + ".")
        else:
            notes.append("No resume plan supplied; drafts avoid specific skill claims beyond profile summary.")
        return tuple(notes)

    def _warnings(self, research: CompanyResearchResult | None, resume_plan: ResumePlan | None) -> tuple[str, ...]:
        warnings = ["Draft-only: do not send without human review and explicit approval."]
        if not research:
            warnings.append("Company research missing; personalize further before sending.")
        if resume_plan and resume_plan.assessment.missing_keywords:
            warnings.append("Do not claim missing JD keywords unless verified in the base resume.")
        return tuple(warnings)
