"""Normalize vendored JobSpy rows into ``JobRecord`` objects (Phase 2).

Provenance: copied from career-voyage ``job_boards/normalizer.py`` with imports
retargeted to the destination ETL package. Adds an optional
:class:`~etl.models.EtlProvenance` so every normalized job retains its batch id,
raw/normalized hashes, and source locator (traceability).

The single Pandas→Polars boundary lives in :mod:`etl.pipeline`; this module
accepts plain row dicts (already converted from the upstream DataFrame).
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime
from typing import Any

from src.etl.date_extractor import classify_freshness
from src.etl.models import EtlProvenance, JobRecord
from src.etl.scoring import score_job
from src.etl.signal_extractor import extract_immigration_signals


def normalize_jobspy_rows(
    rows: list[dict[str, Any]],
    country: str,
    role_keyword: str,
    days: int,
    country_terms: list[str],
    scoring_config: dict,
    role_keywords: list[str],
    *,
    provenance: EtlProvenance | None = None,
    reference: datetime | None = None,
) -> list[JobRecord]:
    jobs = []
    for row in rows:
        job = normalize_jobspy_row(
            row=row,
            country=country,
            role_keyword=role_keyword,
            days=days,
            country_terms=country_terms,
            scoring_config=scoring_config,
            role_keywords=role_keywords,
            provenance=provenance,
            reference=reference,
        )
        if job is not None:
            jobs.append(job)
    return jobs


def normalize_jobspy_row(
    row: dict[str, Any],
    country: str,
    role_keyword: str,
    days: int,
    country_terms: list[str],
    scoring_config: dict,
    role_keywords: list[str],
    *,
    provenance: EtlProvenance | None = None,
    reference: datetime | None = None,
) -> JobRecord | None:
    title = _text(row.get("title"))
    company = _text(row.get("company") or row.get("company_name"))
    raw_job_url = _text(row.get("job_url"))
    raw_job_url_direct = _text(row.get("job_url_direct"))
    job_url = raw_job_url or raw_job_url_direct
    job_url_direct = raw_job_url_direct
    source_site = _text(row.get("site"))
    if not title or not company:
        return None

    description = _text(row.get("description"))
    source_url = raw_job_url or raw_job_url_direct
    posting_date = _date_to_string(row.get("date_posted"))
    freshness = classify_freshness(posting_date, days=days, reference=reference)
    if freshness == "older":
        return None
    signals = extract_immigration_signals(description, country_terms=country_terms, source_url=source_url)
    resolved_provenance = provenance or EtlProvenance(
        provider="vendored_jobspy",
        site=source_site,
        query=role_keyword,
        source_locator=source_url or job_url,
    )
    # GCE-003: preserve source_url and job_url_direct separately; do not promote board URL to apply
    apply_url = job_url_direct or (job_url if source_site != "linkedin" else "")
    job = JobRecord(
        job_id=_job_id(job_url, company, title, country),
        country=country,
        company_name=company,
        job_title=title,
        location=_text(row.get("location")),
        posting_date=posting_date,
        freshness=freshness,
        apply_url=apply_url,
        source_url=source_url,
        job_url_direct=job_url_direct,
        job_url=raw_job_url,
        provider_id=_text(row.get('id')),
        detail_status=_text(row.get('detail_status')) or 'disabled',
        jd_refs=(["jd:sha256:" + hashlib.sha256(description.encode('utf-8')).hexdigest()] if description else []),
        source_type="job_board",
        source_provider="vendored_jobspy",
        source_site=source_site,
        role_keyword=role_keyword,
        description=description,
        tags=["job_board_source", f"job_board_vendored_jobspy_{source_site}".strip("_")],
        immigration_signals=signals,
        provenance=resolved_provenance,
    )
    scored = score_job(job, role_keywords, scoring_config)
    if scored.scores.relevance_score <= 0:
        return None
    return scored


def dataframe_to_rows(dataframe: Any) -> list[dict[str, Any]]:
    if dataframe is None:
        return []
    if hasattr(dataframe, "empty") and dataframe.empty:
        return []
    if hasattr(dataframe, "to_dict"):
        return dataframe.to_dict(orient="records")
    if isinstance(dataframe, list):
        return [row for row in dataframe if isinstance(row, dict)]
    return []


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and str(value) == "nan":
        return ""
    return str(value).strip()


def _date_to_string(value: Any) -> str | None:
    if value is None or _text(value) in {"", "NaT"}:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = _text(value)
    return text or None


def _job_id(job_url: str, company: str, title: str, country: str) -> str:
    raw = job_url or f"{country}|{company}|{title}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


__all__ = ["normalize_jobspy_rows", "normalize_jobspy_row", "dataframe_to_rows"]
