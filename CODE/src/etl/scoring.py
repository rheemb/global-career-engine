"""Discovery priority scoring (Phase 2).

Consolidated from career-voyage's ``scoring/`` package (``role_scorer``,
``immigration_scorer``, ``freshness_scorer``, ``source_scorer``,
``priority_scorer`` and the ``score_job`` orchestration in ``scoring/__init__``).

Important: this is **discovery prioritization only**. It is intentionally
separate from resume/JD alignment (Phase 11). A source priority score must never
be presented as a resume alignment score or an employer ATS result.
"""

from __future__ import annotations

from src.etl.models import JobRecord, JobScore

ROLE_EXPANSIONS = {
    "data engineer": ("data engineer", "analytics engineer", "etl", "data platform", "data pipeline", "big data"),
    "analytics engineer": ("analytics engineer", "data engineer", "dbt", "analytics"),
    "data analyst": ("data analyst", "business intelligence", "bi analyst", "reporting analyst", "insights"),
    "machine learning engineer": ("machine learning engineer", "ml engineer", "machine learning"),
    "ai engineer": ("ai engineer", "artificial intelligence", "generative ai", "genai", "llm"),
    "cloud data engineer": ("cloud data engineer", "azure data", "aws data", "gcp data", "cloud data"),
    "databricks engineer": ("databricks", "spark", "pyspark"),
    "python data engineer": ("python", "data engineer"),
    "business intelligence engineer": ("business intelligence engineer", "bi engineer", "power bi", "tableau"),
    "etl developer": ("etl developer", "etl", "elt"),
    "data platform engineer": ("data platform engineer", "data platform", "data infrastructure"),
}

NON_ROLE_TITLE_PHRASES = ("data center", "datacenter")

STAFFING_TERMS = (
    "recruitment", "staffing", "talent solutions", "headhunter", "agency", "randstad",
    "hays", "robert half", "teksystems", "michael page", "adecco",
)


def score_role(job_title: str, description: str, role_keywords: list[str], scores_config: dict) -> float:
    title = (job_title or "").lower()
    desc = (description or "").lower()
    if any(phrase in title for phrase in NON_ROLE_TITLE_PHRASES):
        return 0.0
    title_hits = 0
    desc_hits = 0
    for keyword in role_keywords:
        phrases = ROLE_EXPANSIONS.get(keyword.lower(), (keyword.lower(),))
        if any(phrase in title for phrase in phrases):
            title_hits += 1
        if any(phrase in desc for phrase in phrases):
            desc_hits += 1
    if title_hits <= 0:
        return 0.0
    base = float(scores_config.get("high_demand_role", 15))
    return base + (title_hits - 1) * 5 + min(desc_hits, 3) * 2


def score_immigration(signals, scores_config: dict) -> float:
    score = 0.0
    if signals.official_sponsor_match:
        score += float(scores_config.get("official_sponsor_match", 50))
    if signals.visa_sponsorship:
        score += float(scores_config.get("visa_sponsorship_phrase", 30))
    if signals.relocation_support:
        score += float(scores_config.get("relocation_phrase", 25))
    if signals.work_permit_support:
        score += float(scores_config.get("work_permit_phrase", 20))
    return score


def score_freshness(freshness: str, source_type: str, scores_config: dict) -> float:
    if source_type == "official_job_bank":
        if freshness == "fresh_7d":
            return float(scores_config.get("official_job_bank_7d", 40))
        if freshness == "fresh_30d":
            return float(scores_config.get("official_job_bank_30d", 30))
    if source_type == "job_board":
        if freshness == "fresh_7d":
            return float(scores_config.get("job_board_7d", 25))
        if freshness == "fresh_30d":
            return float(scores_config.get("job_board_30d", 15))
    if source_type == "search":
        if freshness == "fresh_7d":
            return float(scores_config.get("search_result_7d", 20))
        if freshness in ("fresh_30d", "probable_fresh_30d"):
            return float(scores_config.get("search_result_30d", 10))
    if freshness == "unknown":
        return float(scores_config.get("unknown_date_penalty", -30))
    return 0.0


def is_staffing_company(company_name: str) -> bool:
    lowered = (company_name or "").lower()
    return any(term in lowered for term in STAFFING_TERMS)


def score_source(source_type: str, has_apply_link: bool, company_name: str, scores_config: dict) -> float:
    score = 0.0
    if source_type == "official_job_bank":
        score += 10
    elif source_type in {"career_site", "ats"}:
        score += 12
    elif source_type == "job_board":
        score += 5
    elif source_type == "search":
        score += 3
    if not has_apply_link:
        score += float(scores_config.get("missing_apply_link_penalty", -20))
    if is_staffing_company(company_name):
        score += float(scores_config.get("staffing_penalty", -40))
    return score


def priority_from_score(total_score: float, thresholds: dict | None = None) -> str:
    thresholds = thresholds or {"high": 80, "good": 50, "possible": 30}
    if total_score >= float(thresholds.get("high", 80)):
        return "high"
    if total_score >= float(thresholds.get("good", 50)):
        return "good"
    if total_score >= float(thresholds.get("possible", 30)):
        return "possible"
    return "low"


def _job_tags(job: JobRecord) -> set[str]:
    tags = {job.freshness, f"{job.source_type}_source", f"{job.scores.priority}_priority"}
    if job.immigration_signals.visa_sponsorship:
        tags.add("visa_signal")
    if job.immigration_signals.relocation_support:
        tags.add("relocation_signal")
    if job.immigration_signals.work_permit_support:
        tags.add("work_permit_signal")
    return {tag for tag in tags if tag}


def score_job(job: JobRecord, role_keywords: list[str], scoring_config: dict) -> JobRecord:
    """Attach discovery priority scores to a job record (in place)."""
    scores = scoring_config.get("scores", scoring_config)
    thresholds = scoring_config.get("priority", {})
    relevance = score_role(job.job_title, job.description, role_keywords, scores)
    immigration = score_immigration(job.immigration_signals, scores)
    freshness = score_freshness(job.freshness, job.source_type, scores)
    source = score_source(job.source_type, bool(job.apply_url), job.company_name, scores)
    total = relevance + immigration + freshness + source
    job.scores = JobScore(
        relevance_score=relevance,
        immigration_score=immigration,
        freshness_score=freshness,
        source_score=source,
        total_score=total,
        priority=priority_from_score(total, thresholds),
    )
    job.tags = sorted(set(job.tags) | _job_tags(job))
    return job


__all__ = [
    "ROLE_EXPANSIONS",
    "NON_ROLE_TITLE_PHRASES",
    "STAFFING_TERMS",
    "score_role",
    "score_immigration",
    "score_freshness",
    "score_source",
    "is_staffing_company",
    "priority_from_score",
    "score_job",
]
