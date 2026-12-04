"""Base interfaces for job-board providers (Phase 2).

Provenance: copied from career-voyage ``job_boards/base.py`` with the model
import retargeted to :mod:`etl.models`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from src.etl.models import JobRecord


@dataclass(frozen=True)
class JobBoardSearchRequest:
    country_key: str
    country_name: str
    location: str
    indeed_country: str
    role_keyword: str
    days: int
    sites: list[str]
    results_wanted: int
    linkedin_fetch_description: bool = False
    limit: int | None = None
    country_terms: list[str] = field(default_factory=list)
    # stage-5: X-ray builder chips from discovery_profiles.xray_sites — the
    # Brave/SerpApi providers compose their boolean query from these; the
    # JobSpy adapter ignores the field.
    xray_sites: list[str] = field(default_factory=list)
    # Additive exact-hour contract. Legacy callers using days keep their window.
    posted_within_hours: int | None = None
    as_of: str = ''
    # GCE-014: richer profile and hard-filter preservation for provider requests
    search_query: str = ''
    provider_queries: dict[str, Any] = field(default_factory=dict)
    is_remote: bool = False
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str = ''
    salary_type: str = ''
    employment_types: list[str] = field(default_factory=list)
    hard_filters: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_hours(self) -> int:
        from src.etl.discovery.recency import exact_hours
        return exact_hours(self.posted_within_hours if self.posted_within_hours is not None else self.days * 24)


class JobBoardProvider:
    def search(self, request: JobBoardSearchRequest) -> list[JobRecord]:
        raise NotImplementedError


__all__ = ["JobBoardSearchRequest", "JobBoardProvider"]
