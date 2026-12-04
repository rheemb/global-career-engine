"""Deterministic dedupe helpers (Phase 2).

Provenance: copied from career-voyage ``storage/dedupe.py`` with the model import
retargeted to :mod:`etl.models`.

Deliberate destination change: ``_normalize_url`` no longer lowercases the whole
URL. Only the scheme and host are lowercased; the path and query keep their case
because they can identify genuinely different postings. A trailing slash and the
fragment are still dropped so trivial variations collapse.

Note: the country is already part of the last-resort ``job:`` key in the source
(CV), so no change was needed there.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit, urlunsplit

from src.etl.models import CompanyRecord, JobRecord


def dedupe_jobs(jobs: Iterable[JobRecord]) -> list[JobRecord]:
    deduped: dict[str, JobRecord] = {}
    for job in jobs:
        key = job_key(job)
        if key not in deduped:
            deduped[key] = job
            continue
        deduped[key] = _prefer_job(deduped[key], job)
    return sorted(deduped.values(), key=lambda item: (item.country.lower(), item.company_name.lower(), item.job_title.lower()))


def dedupe_companies(companies: Iterable[CompanyRecord]) -> list[CompanyRecord]:
    deduped: dict[str, CompanyRecord] = {}
    for company in companies:
        key = company_key(company)
        if key not in deduped:
            deduped[key] = company
            continue
        deduped[key] = _merge_company(deduped[key], company)
    return sorted(deduped.values(), key=lambda item: item.company_name.lower())


def job_key(job: JobRecord) -> str:
    if job.apply_url:
        return f"url:{_normalize_url(job.apply_url)}"
    if job.source_url:
        return f"source:{_normalize_url(job.source_url)}"
    parts = [job.country, job.company_name, job.job_title, job.posting_date or ""]
    return "job:" + "|".join(_slug(part) for part in parts)


def company_key(company: CompanyRecord) -> str:
    if company.company_website:
        return f"domain:{_normalize_url(company.company_website)}"
    if company.career_site_url:
        return f"career:{_normalize_url(company.career_site_url)}"
    normalized_name = _normalize_company_name(company.company_name)
    return f"company:{normalized_name}"


def _prefer_job(current: JobRecord, incoming: JobRecord) -> JobRecord:
    if incoming.scores.total_score > current.scores.total_score:
        return incoming
    if len(incoming.description) > len(current.description):
        return incoming
    return current


def _merge_company(current: CompanyRecord, incoming: CompanyRecord) -> CompanyRecord:
    countries = sorted(set(current.countries) | set(incoming.countries))
    sources = {source.source_url or f"{source.source_type}:{source.source_name}": source for source in current.source_records}
    for source in incoming.source_records:
        sources.setdefault(source.source_url or f"{source.source_type}:{source.source_name}", source)
    tags = sorted(set(current.tags) | set(incoming.tags))

    if incoming.scoring.total_score > current.scoring.total_score:
        base = incoming.model_copy(deep=True)
    else:
        base = current.model_copy(deep=True)
    base.countries = countries
    base.source_records = list(sources.values())
    base.tags = tags
    base.company_website = base.company_website or current.company_website or incoming.company_website
    base.career_site_url = base.career_site_url or current.career_site_url or incoming.career_site_url
    base.ats_platform = base.ats_platform or current.ats_platform or incoming.ats_platform

    if incoming.recent_hiring.recent_job_count_7d > base.recent_hiring.recent_job_count_7d:
        base.recent_hiring.recent_job_count_7d = incoming.recent_hiring.recent_job_count_7d
    if incoming.recent_hiring.recent_job_count_30d > base.recent_hiring.recent_job_count_30d:
        base.recent_hiring.recent_job_count_30d = incoming.recent_hiring.recent_job_count_30d
    if incoming.recent_hiring.matching_roles_count > base.recent_hiring.matching_roles_count:
        base.recent_hiring.matching_roles_count = incoming.recent_hiring.matching_roles_count

    base.immigration_signals.visa_sponsorship = current.immigration_signals.visa_sponsorship or incoming.immigration_signals.visa_sponsorship
    base.immigration_signals.relocation_support = current.immigration_signals.relocation_support or incoming.immigration_signals.relocation_support
    base.immigration_signals.work_permit_support = current.immigration_signals.work_permit_support or incoming.immigration_signals.work_permit_support
    base.immigration_signals.official_sponsor_match = current.immigration_signals.official_sponsor_match or incoming.immigration_signals.official_sponsor_match

    all_phrases = set(current.immigration_signals.signal_phrases) | set(incoming.immigration_signals.signal_phrases)
    base.immigration_signals.signal_phrases = sorted(all_phrases, key=str.lower)

    return base


def _normalize_url(value: str) -> str:
    text = str(value or "").strip()
    parts = urlsplit(text)
    if parts.scheme and parts.netloc:
        return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))
    # Non-URL fallback: drop a leading www. and a trailing slash, preserve case.
    lowered = re.sub(r"^www\.", "", text, flags=re.IGNORECASE)
    return lowered.rstrip("/")


def _normalize_company_name(name: str) -> str:
    normalized = name.lower().strip()
    normalized = re.sub(r"[^a-z0-9]+", "", normalized)
    for suffix in ("inc", "ltd", "llc", "corp", "gmbh", "ag", "bv", "nv", "sa", "co"):
        if normalized.endswith(suffix) and len(normalized) > len(suffix):
            normalized = normalized[: -len(suffix)]
    return normalized or "unknown"


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


__all__ = [
    "dedupe_jobs",
    "dedupe_companies",
    "job_key",
    "company_key",
    "_normalize_company_name",
]
