from __future__ import annotations

import re
from collections import Counter

from src.workflow.compat import JobContext, ResumeBulletSelection, ResumeKeywordAssessment, ResumePlan


DEFAULT_STOP_WORDS = {
    "the", "a", "an", "and", "or", "but", "in", "on", "at", "to", "for", "of", "with", "is", "are",
    "was", "were", "be", "been", "being", "have", "has", "had", "will", "would", "could", "should", "can",
    "you", "your", "we", "our", "they", "their", "this", "that", "from", "by", "as", "into", "across",
    "role", "team", "teams", "job", "work", "experience", "skills", "including", "strong", "build", "building",
    "using", "used", "new", "help", "ability", "responsibilities", "requirements", "preferred", "company",
}


DEFAULT_TECH_KEYWORDS = {
    "python", "sql", "spark", "pyspark", "aws", "azure", "gcp", "kafka", "airflow", "databricks", "snowflake",
    "dbt", "docker", "kubernetes", "terraform", "java", "scala", "pandas", "numpy", "tableau", "power",
    "bi", "etl", "elt", "data", "pipeline", "pipelines", "warehouse", "warehousing", "lake", "lakehouse",
    "governance", "compliance", "risk", "finance", "analytics", "machine", "learning", "ml", "ai", "rag",
    "langchain", "openai", "llm", "embedding", "api", "rest", "microservices", "postgres", "mongodb",
}


def normalize_keyword(value: str) -> str:
    return value.strip().lower()


def extract_keywords(
    text: str,
    allowed_keywords: set[str] | None = None,
    stop_words: set[str] | None = None,
    max_keywords: int = 40,
) -> tuple[str, ...]:
    allowed = {normalize_keyword(word) for word in (allowed_keywords or DEFAULT_TECH_KEYWORDS)}
    stops = {normalize_keyword(word) for word in (stop_words or DEFAULT_STOP_WORDS)}
    words = [normalize_keyword(word) for word in re.findall(r"[A-Za-z][A-Za-z0-9+#./-]{1,}", text)]

    counts: Counter[str] = Counter()
    for word in words:
        if word in stops:
            continue
        canonical = "power bi" if word == "power" and "bi" in words else word
        if canonical in allowed:
            counts[canonical] += 1

    ordered = sorted(counts, key=lambda keyword: (-counts[keyword], keyword))
    return tuple(ordered[:max_keywords])


def extract_resume_bullets(resume_text: str) -> tuple[str, ...]:
    bullets: list[str] = []
    for line in resume_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith(("-", "*", "â€¢")):
            cleaned = re.sub(r"^[\-*â€¢]\s*", "", stripped).strip()
            if len(cleaned) >= 20:
                bullets.append(cleaned)
    return tuple(bullets)


def compute_ats_score(resume_text: str, jd_text: str) -> float:
    """DEPRECATED legacy keyword overlap (0.0-1.0).

    This is a simple keyword-overlap heuristic, **not** an employer ATS result.
    Prefer :func:`layoff_pilot.resume_alignment.evaluate_alignment`, which yields
    the explainable, versioned original-vs-tailored ``ResumeJDAlignmentReport``.
    Retained unchanged for backward compatibility with existing callers and
    stored artifacts.
    """
    agent = ResumeWriterAgent()
    resume_keywords = set(extract_keywords(resume_text, agent.allowed_keywords, agent.stop_words, max_keywords=200))
    jd_keywords = extract_keywords(jd_text or "", agent.allowed_keywords, agent.stop_words)
    if not jd_keywords:
        return 0.0
    matched = [keyword for keyword in jd_keywords if keyword in resume_keywords]
    return round(len(matched) / len(jd_keywords), 2)


class ResumeWriterAgent:
    """Deterministic resume planner that does not invent experience."""

    def __init__(self, allowed_keywords: set[str] | None = None, stop_words: set[str] | None = None) -> None:
        self.allowed_keywords = {normalize_keyword(word) for word in (allowed_keywords or DEFAULT_TECH_KEYWORDS)}
        self.stop_words = {normalize_keyword(word) for word in (stop_words or DEFAULT_STOP_WORDS)}

    def build_plan(self, job: JobContext, resume_text: str, jd_text: str, max_bullets: int = 5) -> ResumePlan:
        resume_keywords = set(extract_keywords(resume_text, self.allowed_keywords, self.stop_words, max_keywords=200))
        jd_keywords = extract_keywords(jd_text or job.jd_text or job.title, self.allowed_keywords, self.stop_words)

        matched = tuple(keyword for keyword in jd_keywords if keyword in resume_keywords)
        missing = tuple(keyword for keyword in jd_keywords if keyword not in resume_keywords)
        ats_score = round((len(matched) / len(jd_keywords)) if jd_keywords else 0.0, 2)

        selected = self._select_bullets(resume_text, matched, max_bullets=max_bullets)
        warnings = self._guardrails(resume_text, jd_keywords, missing)
        summary = self._suggest_summary(job, matched, missing)

        return ResumePlan(
            job=job,
            assessment=ResumeKeywordAssessment(matched, missing, ats_score),
            selected_bullets=selected,
            suggested_summary=summary,
            warnings=warnings,
        )

    def _select_bullets(self, resume_text: str, matched_keywords: tuple[str, ...], max_bullets: int) -> tuple[ResumeBulletSelection, ...]:
        bullets = extract_resume_bullets(resume_text)
        scored: list[ResumeBulletSelection] = []
        for bullet in bullets:
            lower = bullet.lower()
            hits = tuple(keyword for keyword in matched_keywords if keyword in lower)
            if hits:
                scored.append(ResumeBulletSelection(bullet=bullet, matched_keywords=hits, score=len(hits)))
        scored.sort(key=lambda item: (-item.score, item.bullet.lower()))
        return tuple(scored[:max_bullets])

    def _suggest_summary(self, job: JobContext, matched: tuple[str, ...], missing: tuple[str, ...]) -> str:
        skills = ", ".join(keyword.upper() if keyword in {"sql", "aws", "gcp", "ai", "ml", "llm"} else keyword.title() for keyword in matched[:6])
        if not skills:
            return f"Position resume toward {job.title} at {job.company} using only verified base-resume experience."
        return f"Position resume for {job.title} at {job.company} by emphasizing verified experience in {skills}."

    def _guardrails(self, resume_text: str, jd_keywords: tuple[str, ...], missing: tuple[str, ...]) -> tuple[str, ...]:
        warnings: list[str] = []
        if missing:
            warnings.append("Do not add missing JD keywords as experience unless they are present in the base resume.")
        if not extract_resume_bullets(resume_text):
            warnings.append("No resume bullets were detected; bullet selection requires base resume bullet text.")
        if jd_keywords and len(missing) == len(jd_keywords):
            warnings.append("No JD keywords matched the base resume; require human review before tailoring.")
        return tuple(warnings)

    def tailor_structured(
        self,
        *,
        analysis: object,
        evidence: object,
        profile: object,
        template: object,
        existing_resume: str,
        existing_sections: dict[str, str] | None = None,
        workflow_id: str = "",
        job_revision_id: str = "",
        model: object | None = None,
        strategy: str = "deterministic",
    ):
        """Unified evidence-backed tailoring pipeline (Phase 10).

        Kept as a thin adapter so existing ranking-only callers are unchanged;
        the returned ``(ResumeDraft, ClaimReport)`` replaces keyword scoring for
        the evidence-backed workflow.
        """
        from src.agents.resume_tailoring import tailor_resume

        return tailor_resume(
            analysis=analysis,
            evidence=evidence,
            profile=profile,
            template=template,
            existing_resume=existing_resume,
            existing_sections=existing_sections,
            workflow_id=workflow_id,
            job_revision_id=job_revision_id,
            model=model,
            strategy=strategy,
        )


def build_resume_tailor(model: object | None = None):
    """Factory for the Phase 10 evidence-backed :class:`ResumeTailor`."""
    from src.agents.resume_tailoring import ResumeTailor

    return ResumeTailor(model=model)


def build_resume_alignment(**kwargs):
    """Phase 11 adapter for the explainable alignment engine."""
    from src.agents.resume_alignment import evaluate_alignment

    return evaluate_alignment(**kwargs)


__all__ = [
    "DEFAULT_STOP_WORDS",
    "DEFAULT_TECH_KEYWORDS",
    "normalize_keyword",
    "extract_keywords",
    "extract_resume_bullets",
    "compute_ats_score",
    "ResumeWriterAgent",
    "build_resume_tailor",
    "build_resume_alignment",
]
